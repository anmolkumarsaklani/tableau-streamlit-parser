const fields = ["x", "y", "w", "h"];
const drafts = {};
let currentName = null;
let submitting = false;
let screen = "welcome";
let workbookLoaded = false;

const SCREENS = ["welcome", "tips", "upload", "datasources", "worksheets", "calibration"];

const els = {
  pages: {
    welcome: document.getElementById("page-welcome"),
    tips: document.getElementById("page-tips"),
    upload: document.getElementById("page-upload"),
    datasources: document.getElementById("page-datasources"),
    worksheets: document.getElementById("page-worksheets"),
    calibration: document.getElementById("page-calibration"),
  },
  navItems: Array.from(document.querySelectorAll(".nav-item")),
  navFootnote: document.getElementById("nav-footnote"),
  beginBtn: document.getElementById("begin-btn"),
  tipsContinue: document.getElementById("tips-continue"),
  gotoUploadBtn: document.getElementById("goto-upload-btn"),
  uploadPanel: document.getElementById("upload-panel"),
  calibrationEmpty: document.getElementById("calibration-empty"),
  calibrationStatus: document.getElementById("calibration-status"),
  dropzone: document.getElementById("dropzone"),
  fileInput: document.getElementById("file-input"),
  uploadStatus: document.getElementById("upload-status"),
  fileChip: document.getElementById("file-chip"),
  completedList: document.getElementById("completed-list"),
  progress: document.getElementById("progress"),
  currentCard: document.getElementById("current-card"),
  launchCard: document.getElementById("launch-card"),
  boundsPrompt: document.getElementById("bounds-prompt"),
  dashboardName: document.getElementById("dashboard-name"),
  worksheetName: document.getElementById("worksheet-name"),
  xmlHint: document.getElementById("xml-hint"),
  currentKicker: document.getElementById("current-kicker"),
  submitBtn: document.getElementById("submit-btn"),
  streamlitLink: document.getElementById("streamlit-link"),
  veil: document.getElementById("veil"),
  veilText: document.getElementById("veil-text"),
  veilSub: document.getElementById("veil-sub"),
  veilStatusFeed: document.getElementById("veil-status-feed"),
  datasourcesEmpty: document.getElementById("datasources-empty"),
  datasourcesStatus: document.getElementById("datasources-status"),
  dsOverview: document.getElementById("ds-overview"),
  dsSummaryChip: document.getElementById("ds-summary-chip"),
  dsList: document.getElementById("ds-list"),
  dsActions: document.getElementById("ds-actions"),
  dsContinueBtn: document.getElementById("ds-continue-btn"),
  gotoUploadFromDs: document.getElementById("goto-upload-from-ds"),
  worksheetsEmpty: document.getElementById("worksheets-empty"),
  worksheetsStatus: document.getElementById("worksheets-status"),
  wsOverview: document.getElementById("ws-overview"),
  wsSummaryChip: document.getElementById("ws-summary-chip"),
  wsArtifacts: document.getElementById("ws-artifacts"),
  wsList: document.getElementById("ws-list"),
  wsMatrixWrap: document.getElementById("ws-matrix-wrap"),
  wsMatrixScroll: document.getElementById("ws-matrix-scroll"),
  wsActions: document.getElementById("ws-actions"),
  wsContinueBtn: document.getElementById("ws-continue-btn"),
  gotoUploadFromWs: document.getElementById("goto-upload-from-ws"),
};

let progressTimer = null;
let lastProgressCount = 0;

function stripStatusPrefix(line) {
  return String(line || "").replace(/^STATUS:\s*/, "");
}

function showVeil(text) {
  els.veil.hidden = false;
  els.veilText.textContent = text;
  if (els.veilSub) {
    els.veilSub.textContent = "Live parser status updates appear here.";
  }
  if (els.veilStatusFeed) {
    els.veilStatusFeed.innerHTML = "";
  }
  lastProgressCount = 0;
}

function hideVeil() {
  els.veil.hidden = true;
  stopProgressPolling();
}

function renderProgressFeed(data) {
  if (!els.veilStatusFeed) {
    return;
  }
  const lines = (data && data.lines) || [];
  if (lines.length === lastProgressCount) {
    if (data && data.current) {
      els.veilText.textContent = stripStatusPrefix(data.current);
    }
    return;
  }
  lastProgressCount = lines.length;
  const recent = lines.slice(-6);
  els.veilStatusFeed.innerHTML = "";
  recent.forEach((line, index) => {
    const item = document.createElement("p");
    item.className = "veil-status-line";
    if (index === recent.length - 1) {
      item.classList.add("current");
    } else {
      item.classList.add("fading");
    }
    item.textContent = stripStatusPrefix(line);
    els.veilStatusFeed.appendChild(item);
  });
  if (data && data.current) {
    els.veilText.textContent = stripStatusPrefix(data.current);
  }
  if (els.veilSub) {
    els.veilSub.textContent = data && data.active
      ? `${lines.length} steps logged · processing continues…`
      : "Processing finished.";
  }
}

async function pollProgress() {
  try {
    const response = await fetch("/api/progress");
    if (!response.ok) {
      return;
    }
    const data = await response.json();
    renderProgressFeed(data);
  } catch (_error) {
    // Ignore transient polling errors while upload is in flight.
  }
}

function startProgressPolling() {
  stopProgressPolling();
  progressTimer = window.setInterval(pollProgress, 450);
  pollProgress();
}

function stopProgressPolling() {
  if (progressTimer) {
    window.clearInterval(progressTimer);
    progressTimer = null;
  }
}

function inputEl(key) {
  return document.getElementById(`box-${key}`);
}

function isFilled(value) {
  return value.trim() !== "" && Number.isFinite(Number(value));
}

function formatDatasetTypes(types) {
  if (!types || !types.length) {
    return "Unknown";
  }
  return types
    .map((value) =>
      String(value)
        .replace(/_/g, " ")
        .replace(/\b\w/g, (char) => char.toUpperCase())
    )
    .join(" · ");
}

function statCard(label, value) {
  const card = document.createElement("div");
  card.className = "ds-stat";
  const name = document.createElement("span");
  name.textContent = label;
  const number = document.createElement("strong");
  number.textContent = String(value ?? 0);
  card.append(name, number);
  return card;
}

function renderPreviewTable(dataset) {
  const columns = dataset.columns || [];
  const rows = dataset.preview_rows || [];
  if (!columns.length || !rows.length) {
    const empty = document.createElement("p");
    empty.className = "ds-empty-note";
    empty.textContent = dataset.error
      ? `Preview unavailable: ${dataset.error}`
      : "No preview rows available for this dataset.";
    return empty;
  }

  const wrap = document.createElement("div");
  wrap.className = "ds-preview-wrap";
  const table = document.createElement("table");
  table.className = "ds-preview-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  columns.forEach((column) => {
    const th = document.createElement("th");
    th.textContent = column;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    columns.forEach((column) => {
      const td = document.createElement("td");
      const value = row[column];
      td.textContent = value == null ? "" : String(value);
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  return wrap;
}

function renderFieldList(title, rows, emptyText) {
  const section = document.createElement("div");
  section.className = "ds-detail-block";
  const heading = document.createElement("h4");
  heading.textContent = title;
  section.appendChild(heading);
  if (!rows || !rows.length) {
    const empty = document.createElement("p");
    empty.className = "ds-empty-note";
    empty.textContent = emptyText;
    section.appendChild(empty);
    return section;
  }
  const list = document.createElement("ul");
  list.className = "ds-field-list";
  rows.slice(0, 25).forEach((row) => {
    const li = document.createElement("li");
    const name = row.field_name || row.dataset_alias_name || row.dataset_original_name || "Unnamed";
    const meta = [
      row.field_role || row.column_role,
      row.field_datatype || row.column_datatype,
      row.raw_formula ? "calculated" : null,
    ]
      .filter(Boolean)
      .join(" · ");
    li.innerHTML = `<strong>${name}</strong>${meta ? `<span>${meta}</span>` : ""}`;
    list.appendChild(li);
  });
  if (rows.length > 25) {
    const more = document.createElement("p");
    more.className = "ds-empty-note";
    more.textContent = `Showing 25 of ${rows.length} items.`;
    section.append(list, more);
  } else {
    section.appendChild(list);
  }
  return section;
}

function renderDatasourceCard(item, index) {
  const card = document.createElement("article");
  card.className = "ds-card";
  const counts = item.counts || {};
  const header = document.createElement("button");
  header.type = "button";
  header.className = "ds-card-head";
  header.setAttribute("aria-expanded", "false");
  header.innerHTML = `
    <div class="ds-card-title">
      <span class="ds-index">${index + 1}</span>
      <div>
        <strong>${item.datasource_name || "Unnamed Data Source"}</strong>
        <span>${formatDatasetTypes(item.dataset_types)}</span>
      </div>
    </div>
    <div class="ds-card-stats">
      <span>${counts.datasets_parsed ?? 0} datasets</span>
      <span>${counts.calculations ?? 0} calcs</span>
      <span>${counts.dimensions ?? 0} dims</span>
      <span>${counts.metrics ?? 0} metrics</span>
    </div>
    <span class="ds-chevron" aria-hidden="true"></span>
  `;

  const body = document.createElement("div");
  body.className = "ds-card-body";
  body.hidden = true;

  const stats = document.createElement("div");
  stats.className = "ds-stat-grid";
  stats.append(
    statCard("Datasets parsed", counts.datasets_parsed),
    statCard("Calculations", counts.calculations),
    statCard("Metrics", counts.metrics),
    statCard("Dimensions", counts.dimensions),
    statCard("Raw fields", counts.raw_fields),
    statCard("Calculated fields", counts.calculated_fields)
  );
  body.appendChild(stats);

  const meta = document.createElement("div");
  meta.className = "ds-meta";
  meta.innerHTML = `
    <p><strong>Connection:</strong> ${item.connection_class || "n/a"}</p>
    <p><strong>Types:</strong> ${formatDatasetTypes(item.dataset_types)}</p>
    <p><strong>Tableau Server required:</strong> ${item.requires_tableau_server ? "Yes" : "No"}</p>
  `;
  body.appendChild(meta);

  const datasets = item.datasets || [];
  if (datasets.length) {
    const datasetSection = document.createElement("div");
    datasetSection.className = "ds-detail-block";
    const datasetHeading = document.createElement("h4");
    datasetHeading.textContent = "Datasets";
    datasetSection.appendChild(datasetHeading);
    datasets.forEach((dataset) => {
      const block = document.createElement("div");
      block.className = "ds-dataset-block";
      const title = document.createElement("p");
      title.className = "ds-dataset-title";
      title.textContent =
        dataset.relation_name ||
        dataset.parquet_path ||
        dataset.query_or_relation?.slice(0, 80) ||
        "Dataset";
      block.appendChild(title);
      const info = document.createElement("p");
      info.className = "ds-empty-note";
      const recordCount = dataset.record_count ?? dataset.snowflake_row_count;
      info.textContent = [
        dataset.relation_type ? `Type: ${dataset.relation_type}` : null,
        recordCount != null ? `Records: ${recordCount}` : null,
        dataset.snowflake_execution_status ? `Status: ${dataset.snowflake_execution_status}` : null,
        dataset.parquet_path ? `Parquet: ${dataset.parquet_path}` : null,
      ]
        .filter(Boolean)
        .join(" · ");
      block.appendChild(info);
      block.appendChild(renderPreviewTable(dataset));
      datasetSection.appendChild(block);
    });
    body.appendChild(datasetSection);
  }

  body.appendChild(renderFieldList("Dimensions", (item.fields || []).filter((row) => row.is_dimension), "No dimensions found."));
  body.appendChild(renderFieldList("Metrics", (item.fields || []).filter((row) => row.is_metric), "No metrics found."));
  body.appendChild(
    renderFieldList(
      "Calculations",
      (item.calculations || []).map((row) => ({
        field_name: row.field_name,
        field_role: row.field_role,
        field_datatype: row.field_datatype,
        raw_formula: row.raw_formula,
      })),
      "No calculations found."
    )
  );
  body.appendChild(renderFieldList("Aliases", item.aliases || [], "No alias mappings found."));

  header.addEventListener("click", () => {
    const expanded = header.getAttribute("aria-expanded") === "true";
    header.setAttribute("aria-expanded", expanded ? "false" : "true");
    body.hidden = expanded;
    card.classList.toggle("expanded", !expanded);
  });

  card.append(header, body);
  return card;
}

function renderDatasources(state) {
  const ready = state.phase !== "upload";
  els.datasourcesEmpty.hidden = ready;
  els.dsOverview.hidden = !ready;
  els.dsActions.hidden = !ready;

  if (!ready) {
    els.dsList.innerHTML = "";
    els.dsSummaryChip.hidden = true;
    return;
  }

  const payload = state.datasources;
  if (!payload) {
    els.datasourcesStatus.hidden = false;
    els.datasourcesStatus.textContent = "Data source catalog is not available for this workbook.";
    els.dsList.innerHTML = "";
    return;
  }

  els.datasourcesStatus.hidden = true;
  const summary = payload.summary || {};
  const datasourceRows = payload.datasources || [];
  els.dsSummaryChip.hidden = false;
  els.dsSummaryChip.textContent = `${summary.datasets_parsed_successfully ?? 0} datasets parsed · ${summary.datasource_count ?? datasourceRows.length} sources · ${summary.calculation_count ?? 0} calculations`;

  els.dsOverview.innerHTML = "";
  const overview = document.createElement("div");
  overview.className = "ds-stat-grid ds-stat-grid-wide";
  overview.append(
    statCard("Data sources", summary.datasource_count ?? datasourceRows.length),
    statCard("Datasets parsed", summary.datasets_parsed_successfully ?? 0),
    statCard("Calculations", summary.calculation_count ?? 0),
    statCard("Tableau Server", summary.tableau_server_configured ? "Configured" : "Not configured"),
    statCard("Snowflake", summary.snowflake_configured ? "Configured" : "Not configured")
  );
  els.dsOverview.appendChild(overview);

  els.dsList.innerHTML = "";
  datasourceRows.forEach((item, index) => {
    els.dsList.appendChild(renderDatasourceCard(item, index));
  });
}

function renderWorksheetMatrix(matrixPreview, tagsPreview) {
  if (!matrixPreview || !matrixPreview.length || !tagsPreview || !tagsPreview.length) {
    const empty = document.createElement("p");
    empty.className = "ws-empty-note";
    empty.textContent = "Tag matrix preview is not available yet.";
    return empty;
  }

  const table = document.createElement("table");
  table.className = "ws-matrix-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["Worksheet", ...tagsPreview].forEach((label) => {
    const th = document.createElement("th");
    th.textContent = label;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  matrixPreview.forEach((row) => {
    const tr = document.createElement("tr");
    const nameCell = document.createElement("td");
    nameCell.textContent = row.worksheet_name || "";
    tr.appendChild(nameCell);
    tagsPreview.forEach((tag) => {
      const td = document.createElement("td");
      td.textContent = row[tag] || "N";
      td.className = row[tag] === "Y" ? "yes" : "no";
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  return table;
}

function renderWorksheets(state) {
  const ready = state.phase !== "upload";
  els.worksheetsEmpty.hidden = ready;
  els.wsOverview.hidden = !ready;
  els.wsArtifacts.hidden = !ready;
  els.wsActions.hidden = !ready;
  els.wsMatrixWrap.hidden = !ready;

  if (!ready) {
    els.wsList.innerHTML = "";
    els.wsSummaryChip.hidden = true;
    return;
  }

  const payload = state.worksheets;
  if (!payload) {
    els.worksheetsStatus.hidden = false;
    els.worksheetsStatus.textContent = "Worksheet parse summary is not available for this workbook.";
    els.wsList.innerHTML = "";
    return;
  }

  els.worksheetsStatus.hidden = true;
  const summary = payload.summary || {};
  const worksheetRows = payload.worksheets || [];
  els.wsSummaryChip.hidden = false;
  els.wsSummaryChip.textContent = `${summary.worksheet_count ?? worksheetRows.length} worksheets · ${summary.tag_count ?? 0} unique tags`;

  els.wsOverview.innerHTML = "";
  const overview = document.createElement("div");
  overview.className = "ws-stat-grid";
  overview.append(
    statCard("Worksheets", summary.worksheet_count ?? worksheetRows.length),
    statCard("Unique tags", summary.tag_count ?? 0),
    statCard("Parsed JSON", payload.parsed_json_path ? "Ready" : "Missing"),
    statCard("Tag CSV", payload.tags_csv_path ? "Ready" : "Missing")
  );
  els.wsOverview.appendChild(overview);

  els.wsArtifacts.innerHTML = "";
  const artifacts = document.createElement("div");
  artifacts.className = "ws-meta";
  artifacts.innerHTML = `
    <p><strong>Parsed JSON:</strong> ${payload.parsed_json_path || "n/a"}</p>
    <p><strong>Tag CSV:</strong> ${payload.tags_csv_path || "n/a"}</p>
  `;
  els.wsArtifacts.appendChild(artifacts);

  els.wsList.innerHTML = "";
  worksheetRows.forEach((item) => {
    const card = document.createElement("article");
    card.className = "ws-card";
    card.innerHTML = `
      <strong>${item.worksheet_name || "Unnamed Worksheet"}</strong>
      <span>${item.tag_count ?? 0} tags · ${item.attribute_count ?? 0} attributes</span>
    `;
    els.wsList.appendChild(card);
  });

  els.wsMatrixScroll.innerHTML = "";
  els.wsMatrixScroll.appendChild(
    renderWorksheetMatrix(payload.matrix_preview || [], payload.tags_preview || [])
  );
}

function updateSidebar() {
  els.navItems.forEach((button) => {
    const target = button.dataset.screen;
    const active = target === screen;
    button.classList.toggle("active", active);
    button.setAttribute("aria-current", active ? "page" : "false");
  });

  if (workbookLoaded) {
    if (screen === "datasources") {
      els.navFootnote.textContent = "Review parsed datasets, then continue to Worksheets Info.";
    } else if (screen === "worksheets") {
      els.navFootnote.textContent = "Review worksheet tags, then continue to Enter Coordinates.";
    } else if (screen === "calibration") {
      els.navFootnote.textContent = "Enter pixel bounds for each dashboard reference sheet.";
    } else {
      els.navFootnote.textContent = "Workbook loaded. Continue through Data Sources and Worksheets Info.";
    }
  } else if (screen === "upload") {
    els.navFootnote.textContent = "Upload a workbook, then review Data Sources.";
  } else if (screen === "datasources") {
    els.navFootnote.textContent = "Upload a workbook first to parse data sources.";
  } else if (screen === "worksheets") {
    els.navFootnote.textContent = "Upload a workbook first to parse worksheet tags.";
  } else if (screen === "calibration") {
    els.navFootnote.textContent = "Upload a workbook first to calibrate pixel bounds.";
  } else {
    els.navFootnote.textContent = "Use the sidebar to move between workflow pages.";
  }
}

function showScreen(name) {
  if (!SCREENS.includes(name)) {
    return;
  }

  screen = name;
  SCREENS.forEach((pageName) => {
    const page = els.pages[pageName];
    if (!page) {
      return;
    }
    const isActive = pageName === name;
    page.hidden = !isActive;
    page.classList.toggle("active", isActive);
  });
  updateSidebar();
}

function syncBoxes() {
  const values = fields.map((key) => inputEl(key).value);
  const anyStarted = values.some((value) => value.trim() !== "");
  const allValid = values.every(isFilled);

  fields.forEach((key) => {
    const input = inputEl(key);
    const filled = isFilled(input.value);
    const invalid = input.value.trim() !== "" && !Number.isFinite(Number(input.value));
    const leftEmpty = anyStarted && input.value.trim() === "";
    input.classList.toggle("saved", filled && document.activeElement !== input);
    input.classList.toggle("error", invalid || leftEmpty);
  });

  els.submitBtn.hidden = !allValid;
  if (currentName) {
    drafts[currentName] = Object.fromEntries(fields.map((key) => [key, inputEl(key).value]));
  }
}

function replayCurrentAnimation() {
  els.currentCard.style.animation = "none";
  void els.currentCard.offsetWidth;
  els.currentCard.style.animation = "";
}

function fillCurrent(current) {
  const nextName = current.dashboard_name;
  const changed = nextName !== currentName;
  currentName = nextName;
  const sheet = current.worksheet_name || "selected";
  els.boundsPrompt.textContent = current.is_editing
    ? `Change the pixel values for the ${sheet} sheet on the ${current.dashboard_name} dashboard.`
    : `For ${current.dashboard_name} dashboard, enter the pixel values for the ${sheet} sheet.`;
  els.xmlHint.textContent = `XML bounds  x ${current.xml_x}  ·  y ${current.xml_y}  ·  w ${current.xml_w}  ·  h ${current.xml_h}`;

  const saved = current.values
    ? { x: current.values.x, y: current.values.y, w: current.values.w, h: current.values.h }
    : drafts[nextName];
  fields.forEach((key) => {
    inputEl(key).value = saved && saved[key] != null ? String(saved[key]) : "";
  });
  syncBoxes();
  if (changed) {
    replayCurrentAnimation();
    inputEl("x").focus();
  }
}

function renderCompleted(state) {
  els.completedList.innerHTML = "";
  els.progress.textContent = state.total ? `${state.completed.length} / ${state.total}` : "";

  state.completed.forEach((item) => {
    const li = document.createElement("li");
    li.className = "completed-item" + (item.editing ? " editing" : "");
    const tick = document.createElement("span");
    tick.className = "tick";
    tick.textContent = "✓";
    const copy = document.createElement("div");
    copy.className = "completed-copy";
    const title = document.createElement("strong");
    title.textContent = item.dashboard_name;
    const sheet = document.createElement("span");
    sheet.textContent = item.worksheet_name || "";
    copy.append(title, sheet);
    li.append(tick, copy);
    const change = document.createElement("button");
    change.type = "button";
    change.className = "change-btn";
    change.textContent = "Change";
    change.title = "Change";
    change.disabled = state.launched;
    change.addEventListener("click", () => editDashboard(item.dashboard_name));
    li.appendChild(change);
    els.completedList.appendChild(li);
  });
}

function renderCalibration(state) {
  const ready = state.phase !== "upload";
  els.calibrationEmpty.hidden = ready;
  els.completedList.hidden = !ready;
  els.currentCard.hidden = !ready;
  els.launchCard.hidden = true;

  if (!ready) {
    return;
  }

  renderCompleted(state);

  if (state.error && screen === "calibration") {
    els.calibrationStatus.hidden = false;
    els.calibrationStatus.textContent = state.error;
  } else if (screen === "calibration") {
    els.calibrationStatus.hidden = true;
  }

  if (state.phase === "launching" || (!state.current && state.launched)) {
    els.currentCard.hidden = true;
    els.launchCard.hidden = false;
    if (state.streamlit_url) {
      els.streamlitLink.href = state.streamlit_url;
    }
    return;
  }

  els.launchCard.hidden = true;
  els.currentCard.hidden = false;
  if (state.current) {
    fillCurrent(state.current);
  }
}

function renderUpload(state) {
  els.uploadPanel.hidden = false;
  if (state.error && screen === "upload") {
    els.uploadStatus.hidden = false;
    els.uploadStatus.textContent = state.error;
  } else if (screen === "upload") {
    els.uploadStatus.hidden = true;
  }
}

function renderState(state) {
  workbookLoaded = state.phase !== "upload";

  els.fileChip.hidden = !state.filename;
  els.fileChip.textContent = state.filename || "";

  renderUpload(state);
  renderDatasources(state);
  renderWorksheets(state);
  renderCalibration(state);
  updateSidebar();
}

async function fetchState() {
  const response = await fetch("/api/state");
  const state = await response.json();
  renderState(state);
  if (screen !== "welcome") {
    return;
  }
  if (state.phase === "calibrating" || state.phase === "launching") {
    showScreen("calibration");
  } else if (state.phase === "worksheets") {
    showScreen("worksheets");
  } else if (state.phase !== "upload") {
    showScreen("datasources");
  }
}

async function uploadFile(file) {
  els.uploadStatus.hidden = true;
  showVeil("Receiving uploaded workbook...");
  startProgressPolling();
  const body = new FormData();
  body.append("file", file);
  try {
    const response = await fetch("/api/upload", { method: "POST", body });
    const state = await response.json();
    if (!response.ok) {
      els.uploadStatus.hidden = false;
      els.uploadStatus.textContent = state.error || "Upload failed.";
      showScreen("upload");
      return;
    }
    renderProgressFeed({ lines: ["STATUS: Workbook parsing complete."], current: "STATUS: Workbook parsing complete.", active: false });
    renderState(state);
    showScreen("datasources");
  } catch (error) {
    els.uploadStatus.hidden = false;
    els.uploadStatus.textContent = error.message || "Upload failed.";
    showScreen("upload");
  } finally {
    hideVeil();
  }
}

async function continueToWorksheets() {
  showVeil("Opening Worksheets Info...");
  startProgressPolling();
  try {
    const response = await fetch("/api/datasources/continue", { method: "POST" });
    const state = await response.json();
    if (!response.ok) {
      els.datasourcesStatus.hidden = false;
      els.datasourcesStatus.textContent = state.error || "Could not continue.";
      return;
    }
    renderState(state);
    showScreen("worksheets");
  } finally {
    hideVeil();
  }
}

async function continueToCalibration() {
  showVeil("Preparing coordinate calibration...");
  startProgressPolling();
  try {
    const response = await fetch("/api/worksheets/continue", { method: "POST" });
    const state = await response.json();
    if (!response.ok) {
      els.worksheetsStatus.hidden = false;
      els.worksheetsStatus.textContent = state.error || "Could not continue.";
      return;
    }
    renderState(state);
    showScreen("calibration");
  } finally {
    hideVeil();
  }
}

async function submitCurrent() {
  if (submitting || !currentName || els.submitBtn.hidden) {
    return;
  }
  submitting = true;
  els.submitBtn.disabled = true;
  const payload = {
    dashboard_name: currentName,
    actual_x: Number(inputEl("x").value),
    actual_y: Number(inputEl("y").value),
    actual_w: Number(inputEl("w").value),
    actual_h: Number(inputEl("h").value),
  };
  try {
    const response = await fetch("/api/submit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const state = await response.json();
    if (!response.ok) {
      els.calibrationStatus.hidden = false;
      els.calibrationStatus.textContent = state.error || "Could not save calibration.";
      return;
    }
    delete drafts[currentName];
    currentName = null;
    renderState(state);
  } finally {
    submitting = false;
    els.submitBtn.disabled = false;
  }
}

async function editDashboard(name) {
  const response = await fetch("/api/edit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ dashboard_name: name }),
  });
  const state = await response.json();
  if (!response.ok) {
    return;
  }
  showScreen("calibration");
  renderState(state);
}

fields.forEach((key) => {
  const input = inputEl(key);
  input.addEventListener("input", syncBoxes);
  input.addEventListener("blur", syncBoxes);
  input.addEventListener("focus", syncBoxes);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !els.submitBtn.hidden) {
      event.preventDefault();
      submitCurrent();
    }
  });
});

els.submitBtn.addEventListener("click", submitCurrent);
els.beginBtn.addEventListener("click", () => showScreen("tips"));
els.tipsContinue.addEventListener("click", () => showScreen("upload"));
els.gotoUploadBtn.addEventListener("click", () => showScreen("upload"));
els.gotoUploadFromDs.addEventListener("click", () => showScreen("upload"));
els.gotoUploadFromWs.addEventListener("click", () => showScreen("upload"));
els.dsContinueBtn.addEventListener("click", continueToWorksheets);
els.wsContinueBtn.addEventListener("click", continueToCalibration);

els.navItems.forEach((button) => {
  button.addEventListener("click", () => {
    const target = button.dataset.screen;
    showScreen(target);
    if (target === "calibration" || target === "datasources" || target === "worksheets") {
      fetchState();
    }
  });
});

els.dropzone.addEventListener("click", () => els.fileInput.click());
els.fileInput.addEventListener("change", () => {
  const file = els.fileInput.files && els.fileInput.files[0];
  if (file) {
    uploadFile(file);
  }
});

["dragenter", "dragover"].forEach((type) => {
  els.dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    els.dropzone.classList.add("drag");
  });
});
["dragleave", "drop"].forEach((type) => {
  els.dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    els.dropzone.classList.remove("drag");
  });
});
els.dropzone.addEventListener("drop", (event) => {
  const file = event.dataTransfer.files && event.dataTransfer.files[0];
  if (file) {
    uploadFile(file);
  }
});

showScreen("welcome");
fetchState();
