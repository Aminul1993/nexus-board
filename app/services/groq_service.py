"""BRD -> categorised sub-tasks via Groq (model from GROQ_MODEL, JSON mode).

The active SkillCategory names are injected into the system prompt, and every task the model
returns is validated against that list. Invalid output is sent back to the model with the
validation errors so it can correct itself, up to `groq_max_attempts` times.
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import ValidationError

from app.config import settings
from app.models import today
from app.schemas import GeneratedTask, GeneratedTaskEnvelope

log = logging.getLogger(__name__)


class GroqServiceError(RuntimeError):
    """Raised with a user-facing message when task generation fails."""


@dataclass
class GenerationResult:
    tasks: list[GeneratedTask]
    attempts: int
    dropped: list[str] = field(default_factory=list)
    truncated: bool = False


SYSTEM_PROMPT = """\
You are a senior delivery lead who turns Business Requirements Documents (BRDs) into an \
actionable engineering backlog.

Break the BRD into concrete, independently assignable sub-tasks. Each task must be small \
enough for one person (roughly 2-40 hours of work).

ALLOWED CATEGORIES - set "category_name" to exactly one of these names, spelled exactly \
as shown. Never invent a category. The text after a name says what work belongs there:
{categories}

Each task holds ONE kind of work and goes to the category that does that kind of work. When a \
requirement needs work from several categories (for example designing a screen, building it \
and testing it), create a separate task for each of those categories instead of folding them \
into one. Use every category whose kind of work the BRD calls for.

Respond with ONE JSON object and nothing else, in this shape:
{{
  "tasks": [
    {{
      "title": "Short imperative title (max 120 characters)",
      "description": "2-4 sentences: what to build and the acceptance criteria",
      "category_name": "one of the allowed categories",
      "complexity_rating": 3,
      "estimated_hours": 12,
      "suggested_days_to_complete": 5
    }}
  ]
}}

Field rules:
- complexity_rating: integer 1-5 for the skill level the task needs \
(1 = junior can do it, 3 = solid mid-level, 5 = expert only).
- estimated_hours: positive number, realistic effort for a mid-level engineer.
- suggested_days_to_complete: integer >= 1, calendar days from today to a sensible due date, \
respecting dependencies (foundations first, QA after the features it tests).
{deadline_rule}
- Cover every requirement in the BRD. Do not add tasks the BRD does not justify.
"""


def _system_prompt(
    categories: list[str], days_to_deadline: int | None, descriptions: dict[str, str] | None = None
) -> str:
    if days_to_deadline is not None and days_to_deadline > 0:
        deadline_rule = (
            f"- The project deadline is {days_to_deadline} days from today; "
            "keep suggested_days_to_complete within it where feasible."
        )
    else:
        deadline_rule = ""
    descriptions = descriptions or {}
    category_lines = "\n".join(
        f"- {name}: {descriptions[name]}" if descriptions.get(name) else f"- {name}" for name in categories
    )
    return SYSTEM_PROMPT.format(categories=category_lines, deadline_rule=deadline_rule)


def _validate_items(
    items: list[dict[str, Any]], categories: list[str]
) -> tuple[list[GeneratedTask], list[str]]:
    valid: list[GeneratedTask] = []
    problems: list[str] = []
    context = {"allowed_categories": categories}
    for index, item in enumerate(items, start=1):
        try:
            valid.append(GeneratedTask.model_validate(item, context=context))
        except ValidationError as exc:
            reasons = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
            )
            title = item.get("title") if isinstance(item, dict) else None
            problems.append(f"task #{index} ({title or 'untitled'}): {reasons}")
    return valid, problems


def _make_client():
    if not settings.groq_api_key:
        raise GroqServiceError(
            "GROQ_API_KEY is not configured. Add it to your .env file to enable BRD parsing."
        )
    from groq import Groq

    # No hidden SDK retries: every call and retry below counts against one time budget.
    return Groq(api_key=settings.groq_api_key, timeout=settings.groq_total_seconds, max_retries=0)


MIN_CALL_SECONDS = 5.0  # don't start a call with less time than this left in the budget


def generate_tasks_from_brd(
    brd_text: str,
    categories: list[str],
    *,
    project_name: str,
    project_deadline: date | None = None,
    category_descriptions: dict[str, str] | None = None,
    as_of: date | None = None,
    client: Any = None,
    clock: Callable[[], float] = time.monotonic,
) -> GenerationResult:
    """Ask Groq for a structured task breakdown of `brd_text`.

    The whole job, retries included, stops after GROQ_TOTAL_SECONDS. `client` and `clock`
    may be injected (tests); otherwise they come from settings and the system clock.
    """
    import groq

    if not categories:
        raise GroqServiceError("No active skill categories exist. An admin must add one first.")

    client = client or _make_client()
    as_of = as_of or today()
    days_to_deadline = (project_deadline - as_of).days if project_deadline else None
    deadline = clock() + settings.groq_total_seconds

    truncated = len(brd_text) > settings.brd_max_chars
    body = brd_text[: settings.brd_max_chars]

    messages: list[dict[str, str]] = [
        {"role": "system", "content": _system_prompt(categories, days_to_deadline, category_descriptions)},
        {
            "role": "user",
            "content": (
                f"Project: {project_name}\n\nBRD content"
                f"{' (truncated)' if truncated else ''}:\n\"\"\"\n{body}\n\"\"\""
            ),
        },
    ]

    best_valid: list[GeneratedTask] = []
    best_problems: list[str] = []
    last_error = "no response"
    attempt = 0

    while attempt < settings.groq_max_attempts:
        remaining = deadline - clock()
        if remaining < MIN_CALL_SECONDS:
            last_error = f"stopped after the {settings.groq_total_seconds:g} s time limit ({last_error})"
            break
        attempt += 1
        try:
            completion = client.chat.completions.create(
                model=settings.groq_model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0.2,
                max_completion_tokens=settings.groq_max_completion_tokens,
                timeout=remaining,
            )
        except groq.BadRequestError as exc:
            # JSON mode returns 400 json_validate_failed when the model emits broken JSON.
            if "json_validate_failed" in str(exc):
                log.warning("Groq JSON validation failed (attempt %s)", attempt)
                last_error = "model returned malformed JSON"
                continue
            raise GroqServiceError(f"Groq rejected the request: {exc}") from exc
        except groq.AuthenticationError as exc:
            raise GroqServiceError("Groq rejected the API key. Check GROQ_API_KEY.") from exc
        except groq.RateLimitError as exc:
            raise GroqServiceError("Groq rate limit reached. Try again in a minute.") from exc
        except groq.NotFoundError as exc:
            raise GroqServiceError(
                f"Groq has no model '{settings.groq_model}' for this API key (it may have been retired). "
                "Set GROQ_MODEL to a model listed in your Groq console."
            ) from exc
        except (groq.APIConnectionError, groq.InternalServerError) as exc:
            # Network trouble, timeouts and 5xx: worth another try while time remains.
            log.warning("Groq unavailable (attempt %s): %s", attempt, exc)
            last_error = f"Groq was unavailable ({exc.__class__.__name__})"
            continue
        except groq.APIError as exc:
            raise GroqServiceError(f"Could not reach Groq: {exc}") from exc

        choice = completion.choices[0]
        if choice.finish_reason == "length":
            # The JSON was cut off at the token cap; asking again hits the same cap.
            raise GroqServiceError(
                "The document produced more tasks than fit in one AI reply. Split it into smaller "
                "documents, or raise GROQ_MAX_COMPLETION_TOKENS."
            )
        content = (choice.message.content or "").strip()

        try:
            envelope = GeneratedTaskEnvelope.model_validate(json.loads(content))
        except (json.JSONDecodeError, ValidationError) as exc:
            last_error = f"response was not the expected JSON object ({exc.__class__.__name__})"
            feedback = (
                'Your reply must be a JSON object with a non-empty "tasks" array. '
                f"Problem: {exc}. Reply with the corrected JSON only."
            )
        else:
            valid, problems = _validate_items(envelope.tasks, categories)
            if valid and len(valid) >= len(best_valid):
                best_valid, best_problems = valid, problems
            if valid and not problems:
                return GenerationResult(tasks=valid, attempts=attempt, truncated=truncated)
            last_error = "; ".join(problems[:5]) or "no valid tasks"
            feedback = (
                "Some tasks were invalid:\n- "
                + "\n- ".join(problems[:20])
                + f"\nAllowed categories: {', '.join(categories)}."
                " Return the complete corrected JSON object (all tasks), and nothing else."
            )

        log.warning("Groq output invalid (attempt %s): %s", attempt, last_error)
        messages.append({"role": "assistant", "content": content[:20_000]})
        messages.append({"role": "user", "content": feedback})

    if best_valid:
        # Keep what was usable rather than failing the whole upload.
        return GenerationResult(tasks=best_valid, attempts=attempt, dropped=best_problems, truncated=truncated)
    raise GroqServiceError(
        f"The AI could not produce a valid task list ({attempt} attempt{'s' if attempt != 1 else ''}): {last_error}"
    )
