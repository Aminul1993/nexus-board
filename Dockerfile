FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini seed.py ./
COPY alembic ./alembic
COPY app ./app

RUN useradd --create-home --uid 1000 nexus
USER nexus

EXPOSE 8000

# Migrate on every start. SEED_DEMO_DATA=true also loads the demo accounts (seed.py migrates
# first, and skips seeding when the demo admin already exists).
CMD ["sh", "-c", "if [ \"$SEED_DEMO_DATA\" = true ]; then python seed.py; else alembic upgrade head; fi && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
