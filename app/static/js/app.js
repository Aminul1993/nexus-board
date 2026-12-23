/* Nexus Board client: HTMX glue, Kanban drag-and-drop, task modal, toasts, Chart.js analytics. */
(() => {
  "use strict";

  // Workflow status is ordinal, so it uses one validated blue ramp (darkest = not started).
  const STATUS = [
    { key: "todo", label: "To Do", color: "#0f4a96" },
    { key: "in_progress", label: "In Progress", color: "#257de0" },
    { key: "done", label: "Done", color: "#84b9f3" },
  ];
  const INK = { primary: "#191919", secondary: "#666666", grid: "#e7e7e7", axis: "#c2c2c2", surface: "#ffffff" };

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";

  // ------------------------------------------------------------------ toasts

  const TOAST_STYLE = {
    success: { css: "text-bg-success", icon: "bi-check-circle-fill", role: "status" },
    info: { css: "text-bg-dark", icon: "bi-info-circle-fill", role: "status" },
    warning: { css: "text-bg-warning", icon: "bi-exclamation-triangle-fill", role: "status" },
    danger: { css: "text-bg-danger", icon: "bi-x-octagon-fill", role: "alert" },
  };

  function toast(message, level = "info") {
    const container = document.getElementById("toastContainer");
    if (!container || !message) return;
    const style = TOAST_STYLE[level] || TOAST_STYLE.info;
    const el = document.createElement("div");
    el.className = `toast align-items-center border-0 ${style.css}`;
    el.setAttribute("role", style.role);
    el.innerHTML = `<div class="d-flex"><div class="toast-body d-flex gap-2"><i class="bi ${style.icon}"></i><span></span></div>
      <button type="button" class="btn-close ${level === "warning" ? "" : "btn-close-white"} me-2 m-auto" data-bs-dismiss="toast" aria-label="Close"></button></div>`;
    el.querySelector(".toast-body span").textContent = message;
    container.appendChild(el);
    const instance = bootstrap.Toast.getOrCreateInstance(el, { delay: level === "danger" ? 8000 : 4500 });
    el.addEventListener("hidden.bs.toast", () => el.remove());
    instance.show();
  }

  // ------------------------------------------------------------------ HTMX plumbing

  document.addEventListener("htmx:configRequest", (evt) => {
    evt.detail.headers["X-CSRF-Token"] = csrfToken;
  });

  function errorMessage(xhr) {
    const type = xhr.getResponseHeader("content-type") || "";
    if (type.includes("application/json")) {
      try {
        const detail = JSON.parse(xhr.responseText).detail;
        if (typeof detail === "string") return detail;
      } catch (_) { /* fall through */ }
    }
    if (type.includes("text/plain") && xhr.responseText && xhr.responseText.length < 400) return xhr.responseText;
    return `Request failed (${xhr.status}).`;
  }

  document.addEventListener("htmx:responseError", (evt) => {
    // Server errors already carry a showToast trigger; only fall back for replies without one.
    if (!evt.detail.xhr.getResponseHeader("HX-Trigger")) toast(errorMessage(evt.detail.xhr), "danger");
    // A rejected drag leaves the card in the wrong column: reload the board's real state.
    if (evt.detail.elt?.classList?.contains("task-card")) refreshBoard();
  });
  document.addEventListener("htmx:sendError", () => toast("Network error: could not reach the server.", "danger"));

  // Events raised by the server through the HX-Trigger response header.
  document.body.addEventListener("showToast", (evt) => toast(evt.detail.message, evt.detail.level));
  document.body.addEventListener("closeModal", () => taskModal()?.hide());
  document.body.addEventListener("boardCountsChanged", () => updateColumnCounts());
  document.body.addEventListener("analyticsRefresh", () => refreshAnalytics());
  document.body.addEventListener("taskChanged", () => refreshAnalytics());

  function refreshBoard() {
    htmx.trigger(document.body, "taskChanged");
  }

  // ------------------------------------------------------------------ task modal

  const modalEl = document.getElementById("taskModal");
  const modalContent = document.getElementById("task-modal-content");
  const LOADING = '<div class="modal-body py-5 text-center text-secondary"><div class="spinner-border spinner-border-sm me-2"></div>Loading…</div>';
  const taskModal = () => (modalEl ? bootstrap.Modal.getOrCreateInstance(modalEl) : null);

  function openModal(url) {
    if (!modalContent) return;
    modalContent.innerHTML = LOADING;
    taskModal().show();
    htmx.ajax("GET", url, { target: "#task-modal-content", swap: "innerHTML" });
  }

  // Clearing the content also stops the comment thread's polling.
  modalEl?.addEventListener("hidden.bs.modal", () => { modalContent.innerHTML = LOADING; });

  // A swap inside the modal can remove the focused button, dropping focus to <body>; Bootstrap
  // then stops handling Escape and the focus trap. Move focus back into the dialog.
  document.addEventListener("htmx:afterSettle", (evt) => {
    if (!modalEl?.classList.contains("show") || !modalEl.contains(evt.detail.target)) return;
    if (modalEl.contains(document.activeElement)) return;
    // Task forms start on the title field; the read-only view focuses the dialog itself.
    (modalContent.querySelector('input[name="title"]') || modalEl).focus({ preventScroll: true });
  });

  let justDragged = false;

  document.addEventListener("click", (evt) => {
    const newTask = evt.target.closest("[data-task-new-url]");
    if (newTask) { openModal(newTask.dataset.taskNewUrl); return; }

    const tabOpener = evt.target.closest("[data-open-tab]");
    if (tabOpener) {
      const tab = document.querySelector(tabOpener.dataset.openTab);
      if (tab) bootstrap.Tab.getOrCreateInstance(tab).show();
      return;
    }

    const opener = evt.target.closest("[data-modal-url]");
    if (opener && !justDragged && !evt.target.closest("a, button, select, input, textarea")) {
      openModal(opener.dataset.modalUrl);
    }
  });

  document.addEventListener("keydown", (evt) => {
    if (evt.key !== "Enter" && evt.key !== " ") return;
    const opener = evt.target.closest?.("[data-modal-url]");
    if (opener && evt.target === opener) {
      evt.preventDefault();
      openModal(opener.dataset.modalUrl);
    }
  });

  // ------------------------------------------------------------------ Kanban (SortableJS)

  function updateColumnCounts(root = document) {
    root.querySelectorAll(".kanban-column").forEach((column) => {
      const body = column.querySelector(".kanban-column-body");
      const badge = column.querySelector("[data-count-for]");
      if (body && badge) badge.textContent = body.querySelectorAll(".task-card").length;
    });
  }

  function initKanban(root) {
    root.querySelectorAll(".kanban-column-body").forEach((column) => {
      if (column._sortable) return;
      column._sortable = Sortable.create(column, {
        group: "kanban",
        draggable: ".task-card",
        animation: 160,
        ghostClass: "drag-ghost",
        chosenClass: "drag-chosen",
        delay: 150,
        delayOnTouchOnly: true,
        onStart: () => { justDragged = true; },
        onEnd: (evt) => {
          setTimeout(() => { justDragged = false; }, 250);
          if (evt.from === evt.to && evt.oldIndex === evt.newIndex) return;
          const card = evt.item;
          const order = [...evt.to.querySelectorAll(".task-card")].map((c) => c.dataset.taskId).join(",");
          updateColumnCounts();
          htmx.ajax("PATCH", `/tasks/${card.dataset.taskId}/status`, {
            source: card,
            target: card,
            swap: "outerHTML",
            values: { status: evt.to.dataset.status, order, source: "board" },
          });
        },
      });
    });
  }

  // ------------------------------------------------------------------ analytics (Chart.js)

  if (window.Chart) {
    Chart.defaults.font.family = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
    Chart.defaults.font.size = 12;
    Chart.defaults.color = INK.secondary;
  }

  const panels = new Map(); // panel element -> { workload, categories, data, measure, stale }
  const fmtHours = (h) => `${Number(h || 0).toLocaleString(undefined, { maximumFractionDigits: 1 })}h`;
  const starString = (n) => (n ? "★".repeat(n) + "☆".repeat(5 - n) : "");
  const isVisible = (el) => !!(el && el.offsetParent !== null);

  function panelState(panel) {
    if (!panels.has(panel)) panels.set(panel, { measure: "hours", stale: true });
    return panels.get(panel);
  }

  async function loadAnalytics(panel) {
    const state = panelState(panel);
    const url = panel.dataset.analyticsUrl;
    if (!url) return;
    try {
      const res = await fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
      state.data = await res.json();
      state.stale = false;
      renderAnalytics(panel, state);
    } catch (err) {
      toast(`Could not load analytics: ${err.message}`, "danger");
    }
  }

  function refreshAnalytics() {
    for (const [panel, state] of panels) {
      if (!document.body.contains(panel)) { panels.delete(panel); continue; }
      state.stale = true;
      if (isVisible(panel)) loadAnalytics(panel);
    }
  }

  function renderAnalytics(panel, state) {
    const { kpis } = state.data;
    const set = (key, text) => panel.querySelectorAll(`[data-kpi="${key}"]`).forEach((el) => { el.textContent = text; });
    set("total_hours", fmtHours(kpis.total_hours));
    set("open_hours", fmtHours(kpis.open_hours));
    set("done_hours", fmtHours(kpis.done_hours));
    ["overdue_count", "due_soon_count", "unassigned_count", "open_task_count", "task_count", "matched_count", "assigned_count"]
      .forEach((key) => set(key, String(kpis[key])));
    set("match_rate", kpis.match_rate === null ? "—" : `${kpis.match_rate}%`);
    panel.querySelector('[data-kpi-tile="overdue"]')?.classList.toggle("is-critical", kpis.overdue_count > 0);

    renderWorkload(panel, state);
    renderCategories(panel, state);
    renderWorkloadTable(panel, state.data.workload);
  }

  function renderWorkload(panel, state) {
    const canvas = panel.querySelector('canvas[data-chart="workload"]');
    const box = canvas.parentElement;
    const { members } = state.data.workload;
    box.querySelector(".analytics-empty")?.remove();
    if (!members.length) {
      state.workload?.destroy();
      state.workload = null;
      canvas.classList.add("d-none");
      const empty = document.createElement("div");
      empty.className = "analytics-empty";
      empty.textContent = "No workforce members yet. Add people on the Team tab to see workload.";
      box.appendChild(empty);
      return;
    }
    canvas.classList.remove("d-none");
    // Horizontal bars keep names readable; give each person a fixed row height.
    box.style.height = `${Math.max(300, members.length * 46 + 70)}px`;

    const labels = members.map((m) => [
      m.name,
      m.rating
        ? `${starString(m.rating)}${m.rating_source === "account" ? " (avg)" : ""}${m.category ? " · " + m.category : ""}`
        : "manager",
    ]);
    const series = { todo: state.data.workload.todo, in_progress: state.data.workload.in_progress, done: state.data.workload.done };
    const isEnd = (ctx) => {
      // Round only the outer end of the last non-empty segment of each bar.
      const i = ctx.dataIndex;
      const keys = STATUS.map((s) => s.key);
      if (!series[keys[ctx.datasetIndex]][i]) return false;
      return keys.slice(ctx.datasetIndex + 1).every((k) => !series[k][i]);
    };
    const datasets = STATUS.map((s) => ({
      label: s.label,
      data: series[s.key],
      backgroundColor: s.color,
      hoverBackgroundColor: s.color,
      borderColor: INK.surface,
      borderWidth: { right: 2, left: 0, top: 0, bottom: 0 },
      borderSkipped: false,
      borderRadius: (ctx) => (isEnd(ctx) ? { topRight: 4, bottomRight: 4 } : 0),
      maxBarThickness: 22,
    }));

    if (state.workload) {
      state.workload.data.labels = labels;
      state.workload.data.datasets = datasets;
      state.workload.update();
      return;
    }
    state.workload = new Chart(canvas, {
      type: "bar",
      data: { labels, datasets },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        animation: { duration: 300 },
        interaction: { mode: "index", axis: "y", intersect: false },
        scales: {
          x: {
            stacked: true,
            beginAtZero: true,
            grid: { color: INK.grid },
            border: { color: INK.axis },
            ticks: { callback: (v) => `${v}h` },
            title: { display: true, text: "Estimated hours", color: INK.secondary },
          },
          y: {
            stacked: true,
            grid: { display: false },
            border: { color: INK.axis },
            ticks: { color: INK.primary, autoSkip: false },
          },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => items[0]?.label?.toString().replace(",", " — "),
              label: (item) => ` ${item.dataset.label}: ${fmtHours(item.raw)}`,
              footer: (items) => `Total: ${fmtHours(items.reduce((sum, it) => sum + Number(it.raw || 0), 0))}`,
            },
          },
        },
      },
    });
  }

  function renderCategories(panel, state) {
    const canvas = panel.querySelector('canvas[data-chart="categories"]');
    const legend = panel.querySelector('[data-legend="categories"]');
    const measure = state.measure;
    const slices = state.data.categories.filter((c) => c[measure] > 0);
    const total = slices.reduce((sum, c) => sum + c[measure], 0);
    const fmt = (v) => (measure === "hours" ? fmtHours(v) : `${v} task${v === 1 ? "" : "s"}`);

    panel.querySelectorAll("[data-category-measure]").forEach((btn) => {
      const active = btn.dataset.categoryMeasure === measure;
      btn.classList.toggle("btn-dark", active);
      btn.classList.toggle("btn-outline-secondary", !active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const measureLabel = panel.querySelector("[data-category-measure-label]");
    if (measureLabel) measureLabel.textContent = measure === "hours" ? "hours" : "tasks";

    // Direct labels: every slice is named with its value and share (the hue alone never carries identity).
    legend.replaceChildren();
    if (!slices.length) {
      const empty = document.createElement("div");
      empty.className = "small text-secondary-ink";
      empty.textContent = "No tasks yet.";
      legend.appendChild(empty);
    }
    slices.forEach((c) => {
      const row = document.createElement("div");
      row.className = "legend-row";
      const swatch = document.createElement("span");
      swatch.className = "swatch";
      swatch.style.background = c.color;
      const name = document.createElement("span");
      name.textContent = c.name;
      const value = document.createElement("span");
      value.className = "value";
      value.textContent = `${fmt(c[measure])} · ${Math.round((c[measure] / total) * 100)}%`;
      row.append(swatch, name, value);
      legend.appendChild(row);
    });

    const data = {
      labels: slices.map((c) => c.name),
      datasets: [{
        data: slices.map((c) => c[measure]),
        backgroundColor: slices.map((c) => c.color),
        hoverBackgroundColor: slices.map((c) => c.color),
        borderColor: INK.surface,
        borderWidth: 2,
        hoverOffset: 4,
      }],
    };
    if (state.categories) {
      state.categories.data = data;
      state.categories.update();
      return;
    }
    state.categories = new Chart(canvas, {
      type: "doughnut",
      data,
      options: {
        responsive: true,
        maintainAspectRatio: false,
        cutout: "62%",
        animation: { duration: 300 },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (item) => {
                const sum = item.dataset.data.reduce((a, b) => a + b, 0);
                return ` ${item.label}: ${fmt(item.raw)} (${Math.round((item.raw / sum) * 100)}%)`;
              },
            },
          },
        },
      },
    });
  }

  function renderWorkloadTable(panel, workload) {
    const tbody = panel.querySelector('[data-table="workload"] tbody');
    if (!tbody) return;
    tbody.replaceChildren();
    workload.members.forEach((m) => {
      const tr = document.createElement("tr");
      const cells = [
        `${m.name}${m.rating ? " " + starString(m.rating) : ""}${m.rating_source === "account" ? " (account avg)" : ""}`,
        m.category || "—",
        fmtHours(m.todo_hours),
        fmtHours(m.in_progress_hours),
        fmtHours(m.done_hours),
        fmtHours(m.todo_hours + m.in_progress_hours + m.done_hours),
      ];
      cells.forEach((text, i) => {
        const td = document.createElement("td");
        td.textContent = text;
        if (i >= 2) td.className = "num";
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  document.addEventListener("click", (evt) => {
    const measureBtn = evt.target.closest("[data-category-measure]");
    if (measureBtn) {
      const panel = measureBtn.closest(".analytics-panel");
      const state = panelState(panel);
      state.measure = measureBtn.dataset.categoryMeasure;
      if (state.data) renderCategories(panel, state);
      return;
    }
    const tableBtn = evt.target.closest("[data-toggle-table]");
    if (tableBtn) {
      const wrap = tableBtn.parentElement.querySelector('[data-table="workload"]');
      const hidden = wrap.classList.toggle("d-none");
      tableBtn.setAttribute("aria-expanded", hidden ? "false" : "true");
      tableBtn.innerHTML = hidden ? '<i class="bi bi-table me-1"></i>Show as table' : '<i class="bi bi-bar-chart me-1"></i>Hide table';
    }
  });

  document.addEventListener("change", (evt) => {
    const select = evt.target.closest("[data-analytics-switch]");
    if (!select) return;
    const panel = document.querySelector(".analytics-panel");
    if (!panel) return;
    panel.dataset.analyticsUrl = select.value;
    loadAnalytics(panel);
  });

  // Charts in a hidden tab are loaded when the tab is first shown (or if stale).
  document.addEventListener("shown.bs.tab", (evt) => {
    const pane = document.querySelector(evt.target.dataset.bsTarget);
    pane?.querySelectorAll(".analytics-panel").forEach((panel) => {
      const state = panelState(panel);
      if (state.stale || !state.data) loadAnalytics(panel);
    });
    if (evt.target.id) history.replaceState(null, "", `#${evt.target.id.replace(/^tab-/, "")}`);
  });

  function initAnalytics(root) {
    root.querySelectorAll(".analytics-panel").forEach((panel) => {
      panelState(panel);
      if (isVisible(panel)) loadAnalytics(panel);
    });
  }

  // Open the tab named in the URL hash (e.g. /projects/1#team).
  function openTabFromHash() {
    const name = location.hash.replace("#", "");
    if (!name) return;
    const tab = document.getElementById(`tab-${name}`);
    if (tab) bootstrap.Tab.getOrCreateInstance(tab).show();
  }

  // ------------------------------------------------------------------ boot

  htmx.onLoad((elt) => {
    initKanban(elt);
    if (elt === document.body) {
      openTabFromHash();
      initAnalytics(document);
    }
  });

  window.NB = { toast, openModal, refreshAnalytics };
})();
