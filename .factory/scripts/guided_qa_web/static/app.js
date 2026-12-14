let csrfToken = "";
let currentScenarioId = null;
let sessionKind = "";
let sessionNativeLinked = false;
let sessionDemoMode = true;
let planBaselineOfficial = false;
let scenarioOrder = [];
let summaryDetailOpen = false;
let verdictSubmitInFlight = false;
let guidedOnlyAcknowledged = true;

const THEME_STORAGE_KEY = "guided_qa_theme";
const LANGUAGE_LABELS = { python: "Python", shell: "Terminal", text: "Texte" };
const BANNER_OFFICIAL_MANUAL =
  "QA manuelle officielle — Vos verdicts sont enregistrés dans la session QA. Les actions sont réalisées manuellement et ne constituent pas une preuve d'exécution automatique.";
const BANNER_PLAN_DEMO =
  "Mode démonstration — Les verdicts ne sont pas enregistrés dans une session QA officielle.";

function refreshSessionMode(data) {
  sessionKind = data.session_kind || "";
  sessionNativeLinked = Boolean(data.native_linked);
  sessionDemoMode = Boolean(data.demo_mode);
  planBaselineOfficial =
    sessionKind === "plan_baseline" && sessionNativeLinked && !sessionDemoMode;
}

function modeBadgeLabel(data) {
  if (data.session_kind === "plan_baseline") {
    return planBaselineOfficial
      ? "QA manuelle officielle — session native"
      : "Mode démonstration — parcours guidé";
  }
  if (data.demo_mode) {
    return "Mode démonstration (verdicts locaux)";
  }
  if (data.native_linked) {
    return "Session QA native liée";
  }
  return "Mode autonome";
}

function applySessionBanner(banner, data) {
  refreshSessionMode(data);
  if (sessionKind !== "plan_baseline") {
    banner.textContent = "";
    banner.className = "session-banner hidden";
    return;
  }
  banner.textContent = planBaselineOfficial ? BANNER_OFFICIAL_MANUAL : BANNER_PLAN_DEMO;
  banner.className = planBaselineOfficial
    ? "session-banner official"
    : "session-banner";
  banner.classList.remove("hidden");
}

function verdictLabelFr(verdict) {
  return statusLabel(verdict);
}

function syncVerdictButtonDisabled() {
  document.querySelectorAll("[data-verdict]").forEach((btn) => {
    const guidedGate = sessionKind === "plan_baseline" && !guidedOnlyAcknowledged;
    btn.disabled = verdictSubmitInFlight || guidedGate;
  });
}

function setVerdictFeedback(phase, options) {
  const el = document.getElementById("verdictFeedback");
  const nextBtn = document.getElementById("btnNextScenario");
  const verdict = options && options.verdict;
  document.querySelectorAll("[data-verdict]").forEach((btn) => {
    btn.classList.toggle(
      "selected",
      phase === "saved" && verdict && btn.dataset.verdict === verdict
    );
  });
  el.className = "verdict-feedback";
  if (phase === "pending") {
    el.classList.add("pending");
    el.textContent = "Enregistrement…";
  } else if (phase === "saved") {
    el.classList.add("saved");
    el.textContent =
      (options && options.message) ||
      "Verdict enregistré : " + verdictLabelFr(verdict);
    if (nextBtn) {
      nextBtn.classList.add("verdict-next-hint");
    }
  } else if (phase === "error") {
    el.classList.add("error");
    el.textContent = options && options.message ? options.message : "Échec d'enregistrement.";
    if (nextBtn) {
      nextBtn.classList.remove("verdict-next-hint");
    }
  } else {
    el.textContent = "";
    if (nextBtn) {
      nextBtn.classList.remove("verdict-next-hint");
    }
    document.querySelectorAll("[data-verdict]").forEach((btn) => {
      btn.classList.remove("selected");
    });
  }
}

function savedVerdictMessage(status, summaryRow) {
  const label = verdictLabelFr(status);
  if (planBaselineOfficial || (summaryRow && summaryRow.official_evidence)) {
    return "Verdict enregistré : " + label;
  }
  if (sessionKind === "plan_baseline" || sessionDemoMode) {
    return "Verdict enregistré localement (non officiel) : " + label;
  }
  if (sessionNativeLinked) {
    return "Verdict enregistré : " + label;
  }
  return "Verdict enregistré localement : " + label;
}

function showPersistedScenarioVerdict(status) {
  if (status !== "pass" && status !== "fail" && status !== "blocked") {
    setVerdictFeedback("idle");
    return;
  }
  setVerdictFeedback("saved", {
    verdict: status,
    message: savedVerdictMessage(status, null),
  });
}

function applyTheme(theme) {
  const resolved = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", resolved);
  const btn = document.getElementById("btnThemeToggle");
  if (btn) {
    const isDark = resolved === "dark";
    btn.textContent = isDark ? "Thème clair" : "Thème sombre";
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
  }
  try {
    localStorage.setItem(THEME_STORAGE_KEY, resolved);
  } catch (e) {
    /* ignore */
  }
}

function initThemeToggle() {
  applyTheme(document.documentElement.getAttribute("data-theme") || "dark");
  document.getElementById("btnThemeToggle").addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme");
    applyTheme(current === "dark" ? "light" : "dark");
  });
}

async function apiGet(path) {
  const res = await fetch(path, { credentials: "same-origin" });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error_fr || "Erreur réseau");
  return data;
}

async function apiPost(path, body) {
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...body, csrf_token: csrfToken }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error_fr || "Erreur");
  return data;
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 4000);
}

function statusLabel(status) {
  const map = {
    pass: "Conforme",
    fail: "Non conforme",
    blocked: "Bloqué",
    in_progress: "En cours",
    not_tested: "À faire",
    done_or_unknown: "—",
  };
  return map[status] || status;
}

function progressChipText(summary) {
  const completed = summary.completed;
  const total = summary.total;
  const chip = document.getElementById("progressChip");
  chip.setAttribute(
    "aria-label",
    "Scénarios avec verdict : " + completed + " sur " + total
  );
  if (sessionKind === "plan_baseline") {
    return completed + " / " + total;
  }
  return completed + " / " + total + " tests traités";
}

function appendText(parent, tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  el.textContent = text;
  parent.appendChild(el);
  return el;
}

function languageLabel(language) {
  if (Object.prototype.hasOwnProperty.call(LANGUAGE_LABELS, language)) {
    return LANGUAGE_LABELS[language];
  }
  return "Texte";
}

function selectElementText(element) {
  const range = document.createRange();
  range.selectNodeContents(element);
  const selection = window.getSelection();
  if (!selection) return;
  selection.removeAllRanges();
  selection.addRange(range);
}

async function copySource(source, button, status, code) {
  if (button._copyTimer) {
    clearTimeout(button._copyTimer);
    button._copyTimer = 0;
  }
  let copied = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(source);
      copied = true;
    }
  } catch (e) {
    copied = false;
  }
  if (!copied) {
    selectElementText(code);
    status.className = "copy-status warn";
    status.textContent = "Copie impossible. Le texte est sélectionné : utilisez Ctrl+C.";
    button.textContent = "Copier";
    return;
  }
  button.textContent = "Copié";
  status.className = "copy-status success";
  status.textContent = "Copié";
  button._copyTimer = setTimeout(() => {
    button.textContent = "Copier";
    status.textContent = "";
    status.className = "copy-status";
    button._copyTimer = 0;
  }, 2000);
}

function renderCommandBlock(parent, step, index) {
  const source = typeof step.text === "string" ? step.text : "";
  const label = languageLabel(step.language);
  const block = document.createElement("div");
  block.className = "command-block";
  if (step.language === "python" || step.language === "shell" || step.language === "text") {
    block.dataset.language = step.language;
  }
  const toolbar = document.createElement("div");
  toolbar.className = "command-toolbar";
  appendText(toolbar, "span", "command-lang", label);
  const button = document.createElement("button");
  button.type = "button";
  button.className = "btn secondary";
  button.textContent = "Copier";
  button.setAttribute("aria-label", "Copier l'action " + index + ", bloc " + label);
  const status = document.createElement("span");
  status.className = "copy-status";
  status.setAttribute("aria-live", "polite");
  const pre = document.createElement("pre");
  const code = document.createElement("code");
  code.textContent = source;
  code.tabIndex = 0;
  code.setAttribute("aria-label", "Texte à copier");
  pre.appendChild(code);
  button.addEventListener("click", () => copySource(source, button, status, code));
  toolbar.append(button, status);
  block.append(toolbar, pre);
  parent.appendChild(block);
}

function renderUiAction(parent, step, index) {
  const box = document.createElement("div");
  box.className = "ui-action";
  appendText(box, "p", null, "Écran : " + (step.screen_fr || ""));
  appendText(box, "p", null, "Contrôle : " + (step.control_fr || ""));
  appendText(box, "p", null, "Action : " + (step.action_fr || ""));
  if (step.input_fr) {
    appendText(box, "p", null, "Saisie :");
    renderCommandBlock(box, { language: "text", text: step.input_fr }, index);
  }
  parent.appendChild(box);
}

function renderManualStep(list, step, index) {
  const item = document.createElement("li");
  if (step.context_fr) appendText(item, "p", "step-context", step.context_fr);
  if (step.kind === "command") {
    renderCommandBlock(item, step, index);
  } else if (step.kind === "ui_action") {
    renderUiAction(item, step, index);
  } else if (step.kind === "check") {
    appendText(item, "p", "check-step", step.text || "");
  } else {
    appendText(item, "p", "check-step", "Étape ignorée : type non pris en charge.");
  }
  if (step.observation_fr) {
    const observed = document.createElement("p");
    observed.className = "step-observation";
    appendText(observed, "span", "section-label", "À observer");
    observed.appendChild(document.createTextNode(" " + step.observation_fr));
    item.appendChild(observed);
  }
  list.appendChild(item);
}

function renderScenarioList(scenarios) {
  const ul = document.getElementById("scenarioList");
  ul.replaceChildren();
  scenarios.forEach((s, index) => {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    const dot = document.createElement("span");
    dot.className = "status-dot";
    dot.setAttribute("aria-hidden", "true");
    if (typeof s.status === "string" && /^[a-z_]+$/.test(s.status)) {
      dot.classList.add(s.status);
    }
    const title = document.createElement("span");
    title.className = "scenario-title";
    const code = document.createElement("span");
    code.className = "scenario-index";
    code.textContent = String(index + 1).padStart(2, "0");
    title.appendChild(code);
    title.appendChild(document.createTextNode(" " + (s.title || "")));
    const status = document.createElement("span");
    status.className = "scenario-status";
    status.textContent = statusLabel(s.status);
    btn.append(dot, title, status);
    btn.dataset.id = s.id;
    if (s.id === currentScenarioId) {
      btn.classList.add("active");
      btn.setAttribute("aria-current", "true");
    }
    if (!s.supported && s.execution_capability !== "guided_only") {
      btn.classList.add("muted");
    }
    if (s.required === false) {
      const optional = document.createElement("span");
      optional.className = "optional-tag";
      optional.textContent = "Facultatif";
      btn.appendChild(optional);
    }
    btn.addEventListener("click", () => openScenario(s.id));
    li.appendChild(btn);
    ul.appendChild(li);
  });
}

function setGuidedChrome(guidedOnly) {
  document.getElementById("executableStep").classList.toggle("hidden", guidedOnly);
  document.getElementById("observationGrid").classList.toggle("hidden", guidedOnly);
  document.getElementById("btnAcknowledge").classList.toggle("hidden", !guidedOnly);
  document.getElementById("ackNote").classList.toggle("hidden", !guidedOnly);
  document.getElementById("technicalDetails").open = false;
}

function renderManualInstructions(data) {
  const list = document.getElementById("actionList");
  const fallback = document.getElementById("planInstructionFallback");
  const prereqBlock = document.getElementById("prerequisiteBlock");
  const prereqList = document.getElementById("prerequisiteList");
  list.replaceChildren();
  prereqList.replaceChildren();
  const manual = data.manual_instructions;
  if (!manual || !manual.available || !Array.isArray(manual.steps) || !manual.steps.length) {
    list.classList.add("hidden");
    prereqBlock.classList.add("hidden");
    fallback.classList.remove("hidden");
    document.getElementById("planInstructionText").textContent = data.instructions_fr || "";
    document.getElementById("scenarioObjective").textContent =
      "Instruction du plan, sans actions détaillées.";
    return;
  }
  fallback.classList.add("hidden");
  list.classList.remove("hidden");
  document.getElementById("scenarioObjective").textContent = manual.objective_fr || "";
  const prerequisites = Array.isArray(manual.prerequisites_fr) ? manual.prerequisites_fr : [];
  if (prerequisites.length) {
    prereqBlock.classList.remove("hidden");
    prerequisites.forEach((line) => {
      if (!line) return;
      const item = document.createElement("li");
      item.textContent = line;
      prereqList.appendChild(item);
    });
  } else {
    prereqBlock.classList.add("hidden");
  }
  manual.steps.forEach((step, offset) => renderManualStep(list, step, offset + 1));
}

function renderScenario(data) {
  document.getElementById("welcomeView").classList.add("hidden");
  document.getElementById("summaryView").classList.add("hidden");
  document.getElementById("scenarioView").classList.remove("hidden");

  const guidedOnly = data.execution_capability === "guided_only";
  guidedOnlyAcknowledged = !guidedOnly || Boolean(data.acknowledgment_recorded);
  const index = data.scenario_index || 0;
  const total = data.scenario_total || scenarioOrder.length;
  document.getElementById("scenarioKicker").textContent =
    (index && total ? "Scénario " + index + " / " + total + " · " : "") +
    (data.id || "");
  document.getElementById("scenarioTitle").textContent = data.title || "";
  setGuidedChrome(guidedOnly);

  const coverage = document.getElementById("coverageNote");
  coverage.classList.add("hidden");
  coverage.textContent = "";

  const note = document.getElementById("tasks12Note");
  if (!guidedOnly && data.qa_tasks_12_note_fr) {
    note.textContent = data.qa_tasks_12_note_fr;
    note.classList.remove("hidden");
  } else {
    note.textContent = "";
    note.classList.add("hidden");
  }

  const form = document.getElementById("stepForm");
  form.replaceChildren();
  const wt = data.walkthrough;
  if (guidedOnly) {
    renderManualInstructions(data);
    document.getElementById("stepExpected").textContent = data.global_expected_fr || "";
    document.getElementById("stepVerify").textContent = "";
    const ack = document.getElementById("btnAcknowledge");
    const confirmed = Boolean(data.acknowledgment_recorded);
    ack.disabled = confirmed;
    ack.textContent = confirmed
      ? "Actions confirmées"
      : "J'ai effectué ces actions moi-même";
    syncVerdictButtonDisabled();
  } else {
    document.getElementById("actionList").classList.add("hidden");
    document.getElementById("planInstructionFallback").classList.add("hidden");
    document.getElementById("prerequisiteBlock").classList.add("hidden");
    document.getElementById("scenarioObjective").textContent = data.global_expected_fr
      ? "Objectif : " + data.global_expected_fr
      : "";
    guidedOnlyAcknowledged = true;
    syncVerdictButtonDisabled();
    if (wt) {
      document.getElementById("stepBadge").textContent = "Étape " + wt.index + " / " + wt.total;
      document.getElementById("stepDo").textContent = wt.do_fr;
      document.getElementById("stepAction").textContent = wt.action_label || "—";
      document.getElementById("stepExpected").textContent = wt.expected_fr;
      document.getElementById("stepVerify").textContent = wt.verify_fr || "";
      wt.fields.forEach((field) => {
        const label = document.createElement("label");
        label.textContent = field.label;
        label.setAttribute("for", "field_" + field.name);
        const input = document.createElement("input");
        input.id = "field_" + field.name;
        input.name = field.name;
        input.value = field.value || "";
        input.placeholder = field.help || "";
        form.appendChild(label);
        form.appendChild(input);
      });
    } else {
      document.getElementById("stepBadge").textContent = "Parcours indisponible";
      document.getElementById("stepDo").textContent =
        data.unsupported_reason_fr || "Utilisez le menu libre ou enregistrez un verdict manuel.";
      document.getElementById("stepAction").textContent = "—";
      document.getElementById("stepExpected").textContent = data.global_expected_fr || "";
      document.getElementById("stepVerify").textContent = "";
    }
  }

  document.getElementById("observedText").textContent =
    data.last_observed_fr ||
    data.observed_placeholder_fr ||
    "(aucune action exécutée pour l'instant)";
  document.getElementById("expectedRefText").textContent = data.last_expected_fr || "—";
  if (guidedOnly) {
    const parts = ["Aucune opération n'a été lancée par la Factory."];
    if (data.manual_instructions && data.manual_instructions.available && data.instructions_fr) {
      parts.unshift("Instruction source du plan :\n" + data.instructions_fr);
    }
    document.getElementById("technicalText").textContent = parts.join("\n\n");
  } else {
    document.getElementById("technicalText").textContent = data.last_technical_detail_fr || "—";
  }
  document.getElementById("verdictHint").textContent =
    data.verdict_hint_fr || "Comparez vos observations avant de valider.";
  if (data.progress && data.progress.label_fr) {
    document.getElementById("stepProgress").textContent = data.progress.label_fr;
  } else if (data.progress) {
    document.getElementById("stepProgress").textContent =
      "Étapes obligatoires réalisées : " +
      data.progress.completed_steps +
      " / " +
      data.progress.required_steps;
  } else {
    document.getElementById("stepProgress").textContent = "";
  }

  const position = scenarioOrder.indexOf(data.id);
  const next = document.getElementById("btnNextScenario");
  const last = position >= 0 && position === scenarioOrder.length - 1;
  next.textContent = last ? "Voir le bilan" : "Scénario suivant";
  next.dataset.mode = last ? "summary" : "next";
  if (verdictSubmitInFlight) {
    return;
  }
  const scenarioStatus = data.scenario_status;
  if (
    scenarioStatus === "pass" ||
    scenarioStatus === "fail" ||
    scenarioStatus === "blocked"
  ) {
    showPersistedScenarioVerdict(scenarioStatus);
  } else {
    setVerdictFeedback("idle");
  }
}

async function bootstrap() {
  const data = await apiGet("/api/bootstrap");
  csrfToken = data.csrf_token;
  refreshSessionMode(data);
  scenarioOrder = Array.isArray(data.scenarios) ? data.scenarios.map((s) => s.id) : [];
  document.getElementById("sessionSubtitle").textContent = data.workspace_label;
  applySessionBanner(document.getElementById("sessionBanner"), data);
  const welcome = document.getElementById("welcomeText");
  if (welcome && sessionKind === "plan_baseline") {
    if (planBaselineOfficial) {
      welcome.textContent =
        "Choisissez un scénario. Les verdicts seront enregistrés dans la session QA officielle après confirmation de vos actions.";
    } else {
      welcome.textContent = data.operator_guide_bound
        ? "Choisissez un scénario. Copiez les commandes, exécutez-les vous-même dans l'environnement indiqué, puis revenez enregistrer le verdict (démonstration, non officiel)."
        : "Choisissez un scénario. L'instruction du plan est affichée telle quelle : aucune commande n'est déduite de ce texte.";
    }
  }
  const launchBlock = document.getElementById("launchBlock");
  const launch = document.getElementById("launchList");
  launch.replaceChildren();
  const lines = Array.isArray(data.launch_instructions_fr) ? data.launch_instructions_fr : [];
  if (sessionKind === "plan_baseline" && lines.length) {
    launchBlock.classList.remove("hidden");
    lines.forEach((line) => {
      if (!line) return;
      const item = document.createElement("li");
      item.textContent = line;
      launch.appendChild(item);
    });
  } else {
    launchBlock.classList.add("hidden");
  }
  document.getElementById("progressChip").textContent = progressChipText(data.summary);
  document.getElementById("modeBadge").textContent = modeBadgeLabel(data);
  renderScenarioList(data.scenarios);
}

async function openScenario(id) {
  currentScenarioId = id;
  const boot = await apiGet("/api/bootstrap");
  refreshSessionMode(boot);
  document.getElementById("modeBadge").textContent = modeBadgeLabel(boot);
  const data = await apiPost("/api/scenario/open", { scenario_id: id });
  const listed = Array.isArray(boot.scenarios)
    ? boot.scenarios.find((s) => s.id === id)
    : null;
  if (listed && listed.status) {
    data.scenario_status = listed.status;
  }
  renderScenario(data);
  scenarioOrder = Array.isArray(boot.scenarios) ? boot.scenarios.map((s) => s.id) : scenarioOrder;
  renderScenarioList(boot.scenarios);
  document.getElementById("scenarioTitle").focus();
}

async function navigate(direction) {
  const data = await apiPost("/api/walkthrough/navigate", { direction });
  renderScenario(data);
}

async function acknowledgeInstruction() {
  const data = await apiPost("/api/baseline/acknowledge", {
    scenario_id: currentScenarioId,
  });
  renderScenario(data);
  toast("Confirmation enregistrée. La Factory n'a rien exécuté.");
}

async function executeStep() {
  const form = document.getElementById("stepForm");
  const inputs = {};
  form.querySelectorAll("input").forEach((input) => {
    inputs[input.name] = input.value;
  });
  const data = await apiPost("/api/step/execute", { inputs });
  renderScenario(data);
  toast("Étape exécutée — comparez observé et attendu.");
}

async function resetStore() {
  const data = await apiPost("/api/store/reset", {});
  if (data.title) renderScenario(data);
  else await bootstrap();
  toast("Données de test réinitialisées.");
}

async function submitVerdict(verdict) {
  if (verdictSubmitInFlight) {
    return;
  }
  verdictSubmitInFlight = true;
  setVerdictFeedback("pending");
  syncVerdictButtonDisabled();
  const observation_fr = document.getElementById("observationField").value;
  try {
    const summary = await apiPost("/api/verdict", { verdict, observation_fr });
    const row = Array.isArray(summary.rows)
      ? summary.rows.find((item) => item.scenario_id === currentScenarioId)
      : null;
    const status =
      row && (row.status === "pass" || row.status === "fail" || row.status === "blocked")
        ? row.status
        : verdict;
    setVerdictFeedback("saved", {
      verdict: status,
      message: savedVerdictMessage(status, row),
    });
    const boot = await apiGet("/api/bootstrap");
    refreshSessionMode(boot);
    document.getElementById("modeBadge").textContent = modeBadgeLabel(boot);
    document.getElementById("progressChip").textContent = progressChipText(boot.summary);
    renderScenarioList(boot.scenarios);
  } catch (e) {
    setVerdictFeedback("error", {
      message:
        "Échec : le verdict n'a pas été enregistré. " +
        (e && e.message ? e.message : "Erreur réseau"),
    });
    document.querySelectorAll("[data-verdict]").forEach((btn) => {
      btn.classList.remove("selected");
    });
  } finally {
    verdictSubmitInFlight = false;
    syncVerdictButtonDisabled();
  }
}

function metric(label, value, kind) {
  const el = document.createElement("div");
  el.className = kind ? "metric " + kind : "metric";
  const strong = document.createElement("strong");
  strong.textContent = String(value);
  const span = document.createElement("span");
  span.textContent = label;
  el.append(strong, span);
  return el;
}

function renderSummaryDetail(rows) {
  const body = document.getElementById("summaryBody");
  body.replaceChildren();
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    if (row.status === "fail" || row.status === "blocked") {
      tr.className = "row-" + row.status;
    }
    const titleCell = document.createElement("td");
    titleCell.textContent = row.title || "";
    const verdictCell = document.createElement("td");
    verdictCell.textContent = statusLabel(row.status);
    const observationCell = document.createElement("td");
    observationCell.textContent = row.observation_fr || "—";
    tr.append(titleCell, verdictCell, observationCell);
    body.appendChild(tr);
  });
}

function setSummaryDetail(open) {
  summaryDetailOpen = open;
  document.getElementById("summaryDetail").classList.toggle("hidden", !open);
  const button = document.getElementById("btnSummaryDetail");
  button.setAttribute("aria-expanded", open ? "true" : "false");
  button.textContent = open
    ? "Masquer le détail des scénarios"
    : "Afficher le détail des scénarios";
}

async function showSummary() {
  const data = await apiGet("/api/summary");
  document.getElementById("scenarioView").classList.add("hidden");
  document.getElementById("welcomeView").classList.add("hidden");
  document.getElementById("summaryView").classList.remove("hidden");
  document.getElementById("summaryNote").textContent = data.note_fr || "";
  const counts = data.counts || {};
  const pass = counts.pass || 0;
  const fail = counts.fail || 0;
  const blocked = counts.blocked || 0;
  const pending = counts.pending || 0;
  const completed = counts.completed != null ? counts.completed : pass + fail + blocked;
  const box = document.getElementById("summaryCounts");
  box.replaceChildren(
    metric("Terminés", completed, ""),
    metric("Conformes", pass, "pass"),
    metric("Non conformes", fail, "fail"),
    metric("Bloqués", blocked, "blocked"),
    metric("Restants", pending, "")
  );
  const attention = document.getElementById("summaryAttention");
  attention.replaceChildren();
  const flagged = (data.rows || []).filter(
    (row) => row.status === "fail" || row.status === "blocked"
  );
  if (flagged.length) {
    const heading = document.createElement("h3");
    heading.textContent = "À revoir";
    const list = document.createElement("ul");
    list.className = "attention-list";
    flagged.forEach((row) => {
      const item = document.createElement("li");
      item.className = "attention-" + row.status;
      const title = document.createElement("strong");
      title.textContent = (row.scenario_id ? row.scenario_id + " — " : "") + (row.title || "");
      const detail = document.createElement("p");
      detail.textContent =
        statusLabel(row.status) + " — " + (row.observation_fr || "Sans commentaire");
      item.append(title, detail);
      list.appendChild(item);
    });
    attention.append(heading, list);
  }
  renderSummaryDetail(data.rows || []);
  setSummaryDetail(summaryDetailOpen);
}

document.getElementById("btnPrev").addEventListener("click", () =>
  navigate("prev").catch((e) => toast(e.message))
);
document.getElementById("btnNext").addEventListener("click", () =>
  navigate("next").catch((e) => toast(e.message))
);
document.getElementById("btnExecute").addEventListener("click", () =>
  executeStep().catch((e) => toast(e.message))
);
document.getElementById("btnAcknowledge").addEventListener("click", () =>
  acknowledgeInstruction().catch((e) => toast(e.message))
);
document.getElementById("btnReset").addEventListener("click", () =>
  resetStore().catch((e) => toast(e.message))
);
document.getElementById("btnSummary").addEventListener("click", () =>
  showSummary().catch((e) => toast(e.message))
);
document.getElementById("btnSummaryDetail").addEventListener("click", () => {
  setSummaryDetail(!summaryDetailOpen);
});
document.getElementById("btnBackFromSummary").addEventListener("click", () => {
  document.getElementById("summaryView").classList.add("hidden");
  if (currentScenarioId) {
    document.getElementById("scenarioView").classList.remove("hidden");
  } else {
    document.getElementById("welcomeView").classList.remove("hidden");
  }
});
document.getElementById("btnNextScenario").addEventListener("click", () => {
  const next = document.getElementById("btnNextScenario");
  if (next.dataset.mode === "summary") {
    showSummary().catch((e) => toast(e.message));
    return;
  }
  const idx = scenarioOrder.indexOf(currentScenarioId);
  if (idx >= 0 && idx + 1 < scenarioOrder.length) {
    openScenario(scenarioOrder[idx + 1]).catch((e) => toast(e.message));
  }
});
document.querySelectorAll("[data-verdict]").forEach((btn) => {
  btn.addEventListener("click", () => submitVerdict(btn.dataset.verdict));
});
document.getElementById("btnEndSession").addEventListener("click", async () => {
  await apiPost("/api/shutdown", {});
  toast("Session terminée — vous pouvez fermer cette fenêtre.");
  window.close();
});

const title = document.getElementById("scenarioTitle");
if (title) title.tabIndex = -1;

initThemeToggle();
bootstrap().catch((e) => toast(e.message));
