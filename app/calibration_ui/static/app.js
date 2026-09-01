const fields = ["x", "y", "w", "h"];
const drafts = {};
let currentName = null;
let submitting = false;
let screen = "welcome";
let workbookLoaded = false;

let inspectContext = null;
let inspectBasePrompt = "";
let inspectPromptBusy = false;

const SCREENS = ["welcome", "tips", "upload", "datasources", "worksheets", "calibration", "inspect"];
const FILTER_ALL_VALUES = "__ALL_VALUES__";
const FILTER_ALL_VALUES_LABEL = "(All values)";

function filterOptionLabel(value) {
  return value === FILTER_ALL_VALUES ? FILTER_ALL_VALUES_LABEL : String(value);
}

const els = {
  pages: {
    welcome: document.getElementById("page-welcome"),
    tips: document.getElementById("page-tips"),
    upload: document.getElementById("page-upload"),
    datasources: document.getElementById("page-datasources"),
    worksheets: document.getElementById("page-worksheets"),
    calibration: document.getElementById("page-calibration"),
    inspect: document.getElementById("page-inspect"),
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
  calibrationViewDashboardBtn: document.getElementById("calibration-view-dashboard-btn"),
  calibrationContinueBtn: document.getElementById("calibration-continue-btn"),
  inspectEmpty: document.getElementById("inspect-empty"),
  inspectToolbar: document.getElementById("inspect-toolbar"),
  inspectLayout: document.getElementById("inspect-layout"),
  inspectSummaryChip: document.getElementById("inspect-summary-chip"),
  inspectStatus: document.getElementById("inspect-status"),
  inspectDashboardSelect: document.getElementById("inspect-dashboard-select"),
  inspectSheetSelect: document.getElementById("inspect-sheet-select"),
  inspectAcceptedPill: document.getElementById("inspect-accepted-pill"),
  inspectViewDescription: document.getElementById("inspect-view-description"),
  inspectUserIntent: document.getElementById("inspect-user-intent"),
  inspectPromptEditor: document.getElementById("inspect-prompt-editor"),
  inspectResetPromptBtn: document.getElementById("inspect-reset-prompt-btn"),
  inspectGeneratePromptBtn: document.getElementById("inspect-generate-prompt-btn"),
  inspectSpecPreview: document.getElementById("inspect-spec-preview"),
  inspectControls: document.getElementById("inspect-controls"),
  inspectGenerateBtn: document.getElementById("inspect-generate-btn"),
  inspectPreviewBtn: document.getElementById("inspect-preview-btn"),
  inspectCodePreview: document.getElementById("inspect-code-preview"),
  inspectFeedback: document.getElementById("inspect-feedback"),
  inspectRefineBtn: document.getElementById("inspect-refine-btn"),
  inspectAcceptBtn: document.getElementById("inspect-accept-btn"),
  inspectPreviewFrame: document.getElementById("inspect-preview-frame"),
  inspectIterationLabel: document.getElementById("inspect-iteration-label"),
  inspectFinalizeBtn: document.getElementById("inspect-finalize-btn"),
  inspectFinalActions: document.getElementById("inspect-final-actions"),
  inspectStreamlitLink: document.getElementById("inspect-streamlit-link"),
  gotoCalibrationBtn: document.getElementById("goto-calibration-btn"),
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
    } else if (screen === "inspect") {
      els.navFootnote.textContent = "Generate, preview, refine, and accept sheet views.";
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
  } else if (screen === "inspect") {
    els.navFootnote.textContent = "Complete coordinate calibration first.";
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

function canContinueToInspectSheets(state) {
  return Boolean(
    state.calibration_ready ||
      state.phase === "inspect_sheets" ||
      state.phase === "launching" ||
      (state.inspect && state.inspect.ready)
  );
}

function openInspectSheetsPage(state) {
  els.inspectDashboardSelect.innerHTML = "";
  renderState(state);
  showScreen("inspect");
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

  const calibrationDone = canContinueToInspectSheets(state) && !state.current;

  if (calibrationDone) {
    els.currentCard.hidden = true;
    els.launchCard.hidden = screen !== "calibration";
    if (els.streamlitLink) {
      if (state.streamlit_url) {
        els.streamlitLink.href = state.streamlit_url;
      }
      els.streamlitLink.hidden = !state.launched;
    }
    if (els.calibrationViewDashboardBtn) {
      els.calibrationViewDashboardBtn.textContent = state.launched
        ? "Open Dashboard"
        : "View Dashboard";
    }
    return;
  }

  els.launchCard.hidden = true;
  els.currentCard.hidden = false;
  if (state.current) {
    fillCurrent(state.current);
  }
}

function syncInspectPromptSize() {
  const editor = els.inspectPromptEditor;
  if (!editor) {
    return;
  }
  editor.style.height = "auto";
  const lineCount = String(editor.value || "").split("\n").length;
  const minHeight = Math.max(280, Math.min(720, lineCount * 18 + 40));
  editor.style.height = `${minHeight}px`;
}

function resetDownstreamInspectFilters(changedNode) {
  const cards = Array.from(els.inspectControls.querySelectorAll(".inspect-control-card"));
  const changedCard = changedNode.closest(".inspect-control-card");
  if (!changedCard) {
    return;
  }
  const startIndex = cards.indexOf(changedCard);
  if (startIndex < 0) {
    return;
  }
  for (let index = startIndex + 1; index < cards.length; index += 1) {
    const card = cards[index];
    const select = card.querySelector("select[data-control-type='filter']");
    if (!select) {
      continue;
    }
    const allOption = Array.from(select.options).find(
      (option) => option.value === FILTER_ALL_VALUES || option.value === "All"
    );
    if (allOption) {
      select.value = allOption.value === "All" ? FILTER_ALL_VALUES : allOption.value;
    }
  }
}

function attachInspectControlListeners() {
  els.inspectControls.querySelectorAll("select, input").forEach((node) => {
    node.addEventListener("change", () => {
      if (!inspectContext || !inspectContext.generated_code) {
        return;
      }
      if (node.matches("select[data-control-type='filter']")) {
        resetDownstreamInspectFilters(node);
      }
      previewInspectSheet().catch((error) => {
        els.inspectStatus.hidden = false;
        els.inspectStatus.textContent = error.message;
      });
    });
  });
}

function renderInspectControls(context) {
  els.inspectControls.innerHTML = "";
  const controls = [
    ...(context.filter_controls || []),
    ...(context.parameter_controls || []),
  ];
  if (!controls.length) {
    const empty = document.createElement("p");
    empty.className = "ws-empty-note";
    empty.textContent = "No dashboard filters share a datasource with this sheet.";
    els.inspectControls.appendChild(empty);
    return;
  }

  controls.forEach((control) => {
    const card = document.createElement("div");
    card.className = "inspect-control-card";
    const label = document.createElement("label");
    const title = document.createElement("span");
    title.textContent =
      control.display_name || control.caption || control.field_name || control.param;
    label.appendChild(title);

    if (control.control_type === "parameter") {
      const input = document.createElement("input");
      input.type = "text";
      input.dataset.controlType = "parameter";
      input.dataset.param = control.param || "";
      input.value = control.current_value == null ? "" : String(control.current_value);
      label.appendChild(input);
    } else if (control.render_as === "multiselect") {
      const list = document.createElement("div");
      list.className = "inspect-checkbox-list";
      (control.values || []).forEach((value) => {
        const row = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = value;
        checkbox.dataset.controlType = "filter";
        checkbox.dataset.param = control.param || "";
        const applied = control.applied_values || [];
        const useAll =
          applied.length === 1 && applied[0] === FILTER_ALL_VALUES;
        checkbox.checked = useAll || applied.includes(value);
        row.append(checkbox, document.createTextNode(filterOptionLabel(value)));
        list.appendChild(row);
      });
      label.appendChild(list);
    } else {
      const select = document.createElement("select");
      select.dataset.controlType = "filter";
      select.dataset.param = control.param || "";
      (control.values || []).forEach((value) => {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = filterOptionLabel(value);
        const applied = (control.applied_values || [])[0];
        if (applied === value || (applied === FILTER_ALL_VALUES && value === FILTER_ALL_VALUES)) {
          option.selected = true;
        }
        select.appendChild(option);
      });
      label.appendChild(select);
    }
    card.appendChild(label);
    els.inspectControls.appendChild(card);
  });
  attachInspectControlListeners();
}

function collectInspectAppliedValues() {
  const appliedFilters = {};
  const appliedParameters = {};
  els.inspectControls.querySelectorAll("[data-control-type='filter']").forEach((node) => {
    const param = node.dataset.param || "";
    if (!param) {
      return;
    }
    if (node.type === "checkbox") {
      if (!appliedFilters[param]) {
        appliedFilters[param] = [];
      }
      if (node.checked) {
        appliedFilters[param].push(node.value);
      }
      return;
    }
    appliedFilters[param] = [node.value];
  });
  Object.keys(appliedFilters).forEach((param) => {
    const card = els.inspectControls.querySelector(`[data-param="${param}"]`)?.closest(".inspect-control-card");
    const checkboxes = card ? card.querySelectorAll(".filter-option-checkbox, input[type='checkbox'][data-control-type='filter']") : [];
    if (checkboxes.length) {
      const selected = appliedFilters[param] || [];
      if (!selected.length || selected.length >= checkboxes.length) {
        appliedFilters[param] = [FILTER_ALL_VALUES];
      }
    }
  });
  els.inspectControls.querySelectorAll("[data-control-type='parameter']").forEach((node) => {
    const param = node.dataset.param || "";
    if (param) {
      appliedParameters[param] = node.value;
    }
  });
  return { appliedFilters, appliedParameters };
}

function wrapInspectPreviewHtml(fragment, viewport) {
  const widthPx = Number(viewport?.width_px || viewport?.width || 0);
  const heightPx = Number(viewport?.height_px || viewport?.height || 0);
  const zoomType = String(viewport?.zoom_mode || viewport?.zoom_type || "entire-view").toLowerCase();
  const isFitWidth = zoomType === "fit-width";
  let sized;
  if (isFitWidth) {
    const widthRule = widthPx > 0 ? `width:${widthPx}px;max-width:100%;` : "width:100%;";
    const heightRule = heightPx > 0 ? `max-height:${heightPx}px;` : "";
    sized = `html,body{${widthRule}${heightRule}margin:0;padding:0;overflow-x:hidden;overflow-y:auto;box-sizing:border-box;}`;
  } else if (widthPx > 0 && heightPx > 0) {
    sized = `html,body{width:${widthPx}px;height:${heightPx}px;max-width:100%;max-height:100%;margin:0;padding:0;overflow:hidden;box-sizing:border-box;}`;
  } else {
    sized = "html,body{margin:0;padding:0;overflow:hidden;box-sizing:border-box;}";
  }
  const rootRules = isFitWidth
    ? ".sheet-preview-root{width:100%;max-width:100%;height:auto;max-height:none;overflow-x:hidden;overflow-y:visible;box-sizing:border-box;position:relative;}" +
      ".sheet-preview-root *{max-width:100%;box-sizing:border-box;}"
    : ".sheet-preview-root{width:100%;height:100%;max-width:100%;max-height:100%;overflow:hidden;box-sizing:border-box;position:relative;}" +
      ".sheet-preview-root *{max-width:100%;box-sizing:border-box;}";
  return `<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><style>${sized} body{background:#0b1518;color:#e8f0f2;} ${rootRules}</style></head><body>${fragment}</body></html>`;
}

function renderInspectPreview(context) {
  const html = context.preview_html;
  const error = context.preview_error;
  const viewport = context.viewport || context.sheet_spec?.viewport || {};
  els.inspectPreviewFrame.innerHTML = "";
  if (error) {
    const err = document.createElement("p");
    err.className = "inspect-preview-empty";
    err.textContent = error;
    els.inspectPreviewFrame.appendChild(err);
    return;
  }
  if (!html) {
    const empty = document.createElement("p");
    empty.className = "inspect-preview-empty";
    empty.textContent = "Generate code and run preview to see the chart here.";
    els.inspectPreviewFrame.appendChild(empty);
    return;
  }
  const iframe = document.createElement("iframe");
  iframe.className = "inspect-preview-iframe";
  iframe.title = "Live sheet preview";
  iframe.sandbox = "allow-scripts allow-same-origin";
  iframe.srcdoc = wrapInspectPreviewHtml(html, viewport);
  els.inspectPreviewFrame.appendChild(iframe);
}

function updateInspectFinalizeVisibility(context) {
  const accepted = Boolean(context && context.accepted);
  if (els.inspectFinalActions) {
    els.inspectFinalActions.hidden = !accepted;
  }
}

function renderInspectContext(context) {
  inspectContext = context;
  inspectBasePrompt = context.base_prompt || context.prompt || "";
  els.inspectViewDescription.value = context.view_description || "";
  renderInspectUserIntent(context.user_directive || "");
  els.inspectPromptEditor.value = context.prompt || "";
  syncInspectPromptSize();
  els.inspectSpecPreview.textContent = JSON.stringify(
    context.data_points_preview || {},
    null,
    2
  );
  els.inspectCodePreview.textContent = context.generated_code || "No generated code yet.";
  els.inspectIterationLabel.textContent = context.iteration
    ? `Iteration ${context.iteration}`
    : "";
  els.inspectAcceptedPill.hidden = !context.accepted;
  updateInspectFinalizeVisibility(context);
  renderInspectControls(context);
  renderInspectPreview(context);
}

async function loadInspectDashboards(state) {
  const inspect = state.inspect || {};
  const dashboards = inspect.dashboards || [];
  els.inspectDashboardSelect.innerHTML = "";
  dashboards.forEach((row) => {
    const option = document.createElement("option");
    option.value = row.dashboard_name;
    option.textContent = `${row.dashboard_name} (${row.accepted_count}/${row.sheet_count} accepted)`;
    els.inspectDashboardSelect.appendChild(option);
  });
  if (dashboards.length) {
    await loadInspectSheets(dashboards[0].dashboard_name);
  } else {
    els.inspectSheetSelect.innerHTML = "";
  }
}

async function loadInspectSheets(dashboardName) {
  const response = await fetch(`/api/inspect/dashboards/${encodeURIComponent(dashboardName)}/sheets`);
  const data = await response.json();
  if (!response.ok) {
    throw new Error(data.error || "Could not load sheets.");
  }
  els.inspectSheetSelect.innerHTML = "";
  (data.sheets || []).forEach((sheet) => {
    const option = document.createElement("option");
    option.value = sheet.sheet_name;
    option.textContent = sheet.sheet_name;
    els.inspectSheetSelect.appendChild(option);
  });
  if ((data.sheets || []).length) {
    await loadInspectContext(dashboardName, data.sheets[0].sheet_name);
  }
}

async function loadInspectContext(dashboardName, sheetName) {
  const query = new URLSearchParams({ dashboard: dashboardName, sheet: sheetName });
  const response = await fetch(`/api/inspect/context?${query.toString()}`);
  const data = await response.json();
  if (!response.ok) {
    throw new Error(data.error || "Could not load inspect context.");
  }
  renderInspectContext(data);
}

function renderInspect(state) {
  const ready = Boolean(state.inspect && state.inspect.ready);
  els.inspectEmpty.hidden = ready;
  els.inspectLayout.hidden = !ready;
  if (!ready) {
    els.inspectSummaryChip.hidden = true;
    els.inspectSummaryChip.textContent = "";
    return;
  }
  const inspect = state.inspect || {};
  els.inspectSummaryChip.hidden = false;
  els.inspectSummaryChip.textContent = `${inspect.accepted_count || 0} accepted · ${inspect.sheet_count || 0} sheets`;
  if (state.streamlit_url && els.inspectStreamlitLink) {
    els.inspectStreamlitLink.href = state.streamlit_url;
  }
  if (!els.inspectDashboardSelect.options.length) {
    loadInspectDashboards(state).catch((error) => {
      els.inspectStatus.hidden = false;
      els.inspectStatus.textContent = error.message;
    });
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
  renderInspect(state);
  updateSidebar();
}

async function fetchState() {
  const response = await fetch("/api/state");
  const state = await readJsonResponse(response);
  renderState(state);
  if (screen !== "welcome") {
    return;
  }
  if (state.phase === "calibrating" || state.phase === "launching") {
    showScreen("calibration");
  } else if (state.phase === "inspect_sheets") {
    showScreen("inspect");
  } else if (state.phase === "worksheets") {
    showScreen("worksheets");
  } else if (state.phase !== "upload") {
    showScreen("datasources");
  }
}

async function readJsonResponse(response) {
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    return response.json();
  }
  const text = await response.text();
  if (text.trim().startsWith("<!doctype") || text.trim().startsWith("<html")) {
    throw new Error("Upload failed due to a server error. Restart the calibration studio and try again.");
  }
  throw new Error(text.slice(0, 240) || "Unexpected server response.");
}

async function uploadFile(file) {
  els.uploadStatus.hidden = true;
  showVeil("Receiving uploaded workbook...");
  startProgressPolling();
  const body = new FormData();
  body.append("file", file);
  try {
    const response = await fetch("/api/upload", { method: "POST", body });
    const state = await readJsonResponse(response);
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

async function viewCalibrationDashboard() {
  showVeil("Preparing Streamlit dashboard...");
  try {
    const response = await fetch("/api/calibration/view-dashboard", { method: "POST" });
    const state = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(state.error || "Could not launch dashboard.");
    }
    renderState(state);
    if (state.streamlit_url) {
      window.open(state.streamlit_url, "_blank", "noopener,noreferrer");
    }
  } catch (error) {
    els.calibrationStatus.hidden = false;
    els.calibrationStatus.textContent = error.message;
  } finally {
    hideVeil();
  }
}

async function continueToInspectSheets() {
  try {
    const response = await fetch("/api/calibration/continue", { method: "POST" });
    const state = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(state.error || "Could not continue.");
    }
    openInspectSheetsPage(state);
  } catch (error) {
    try {
      const fallbackResponse = await fetch("/api/state");
      const fallbackState = await readJsonResponse(fallbackResponse);
      if (canContinueToInspectSheets(fallbackState)) {
        openInspectSheetsPage(fallbackState);
        return;
      }
    } catch (fallbackError) {
      // Fall through to the primary error message.
    }
    els.calibrationStatus.hidden = false;
    els.calibrationStatus.textContent = error.message;
  }
}

function renderInspectUserIntent(directive) {
  if (!els.inspectUserIntent) {
    return;
  }
  const text = String(directive || "").trim();
  if (!text) {
    els.inspectUserIntent.hidden = true;
    els.inspectUserIntent.textContent = "";
    return;
  }
  els.inspectUserIntent.hidden = false;
  els.inspectUserIntent.textContent = `Understood User Intent : - ${text}`;
}

function showInspectAgentStatus(data, fallbackMessage) {
  const parts = [];
  if (data?.agent_note) {
    parts.push(data.agent_note);
  }
  if (fallbackMessage) {
    parts.push(fallbackMessage);
  }
  if (!parts.length) {
    return;
  }
  els.inspectStatus.hidden = false;
  els.inspectStatus.textContent = parts.join(" · ");
}

async function interpretInspectViewDescription() {
  if (!inspectContext || !els.inspectViewDescription.value.trim()) {
    return;
  }
  try {
    const response = await fetch("/api/inspect/interpret-view", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        view_description: els.inspectViewDescription.value,
      }),
    });
    const data = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(data.error || "Could not interpret view description.");
    }
    if (data.user_directive) {
      inspectContext.user_directive = data.user_directive;
      renderInspectUserIntent(data.user_directive);
    }
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  }
}

async function saveInspectSessionFields() {
  if (!inspectContext || inspectPromptBusy) {
    return;
  }
  await fetch("/api/inspect/prompt", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      dashboard_name: inspectContext.dashboard_name,
      sheet_name: inspectContext.sheet_name,
      prompt: els.inspectPromptEditor.value,
      view_description: els.inspectViewDescription.value,
    }),
  });
  inspectContext.view_description = els.inspectViewDescription.value;
}

async function applyInspectPrompt(prompt, meta = {}) {
  const nextPrompt = String(prompt || "");
  inspectContext = inspectContext || {};
  inspectContext.prompt = nextPrompt;
  if (els.inspectPromptEditor) {
    els.inspectPromptEditor.value = nextPrompt;
    syncInspectPromptSize();
    els.inspectPromptEditor.classList.add("prompt-updated");
    window.setTimeout(() => {
      els.inspectPromptEditor.classList.remove("prompt-updated");
    }, 1200);
    els.inspectPromptEditor.focus();
    els.inspectPromptEditor.scrollTop = 0;
  }
  if (inspectContext.dashboard_name && inspectContext.sheet_name) {
    await fetch("/api/inspect/prompt", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        prompt: nextPrompt,
        view_description: els.inspectViewDescription.value,
      }),
    });
  }
  els.inspectStatus.hidden = false;
  if (meta.warning) {
    els.inspectStatus.textContent = `Prompt updated (${meta.source || "local"}). ${meta.warning}`;
  } else if (meta.source === "llm") {
    els.inspectStatus.textContent = `Prompt updated from LLM (${nextPrompt.length} chars). Review it, then click Send to LLM.`;
  } else if (meta.source === "local_fallback") {
    els.inspectStatus.textContent = meta.prompt_changed
      ? `Prompt updated from local template (${nextPrompt.length} chars). LLM was not used.`
      : `Prompt unchanged — local template matches the current text. Check ZLLAMA settings in app/.env if you expected an LLM rewrite.`;
  } else {
    els.inspectStatus.textContent = `Prompt updated (${nextPrompt.length} chars). Review it, then click Send to LLM.`;
  }
}

async function generateStrictInspectPrompt() {
  if (!inspectContext || !inspectContext.dashboard_name || !inspectContext.sheet_name) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = "Select a dashboard and sheet before generating a prompt.";
    return;
  }
  inspectPromptBusy = true;
  if (els.inspectGeneratePromptBtn) {
    els.inspectGeneratePromptBtn.disabled = true;
  }
  showVeil("Generating prompt via LLM...");
  try {
    const response = await fetch("/api/inspect/generate-prompt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        view_description: els.inspectViewDescription.value,
        base_prompt: inspectBasePrompt || inspectContext.prompt || els.inspectPromptEditor.value,
      }),
    });
    const data = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(data.error || "Could not generate prompt.");
    }
    if (!data.prompt) {
      throw new Error("Server returned an empty prompt.");
    }
    if (data.base_prompt) {
      inspectBasePrompt = data.base_prompt;
    }
    await applyInspectPrompt(data.prompt, {
      source: data.source,
      warning: data.warning,
      prompt_changed: data.prompt_changed,
    });
    if (data.user_directive) {
      inspectContext.user_directive = data.user_directive;
      renderInspectUserIntent(data.user_directive);
      showInspectAgentStatus(data, "Prompt generated with interpreted view intent.");
    }
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  } finally {
    inspectPromptBusy = false;
    if (els.inspectGeneratePromptBtn) {
      els.inspectGeneratePromptBtn.disabled = false;
    }
    hideVeil();
  }
}

async function generateInspectCode() {
  if (!inspectContext) {
    return;
  }
  showVeil("Sending prompt to LLM...");
  try {
    await saveInspectSessionFields();
    const response = await fetch("/api/inspect/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        view_description: els.inspectViewDescription.value,
        prompt: els.inspectPromptEditor.value,
      }),
    });
    const data = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(data.error || "LLM generation failed.");
    }
    inspectContext.generated_code = data.generated_code;
    inspectContext.iteration = data.iteration;
    if (data.user_directive) {
      inspectContext.user_directive = data.user_directive;
      renderInspectUserIntent(data.user_directive);
    }
    els.inspectCodePreview.textContent = data.generated_code || "";
    els.inspectIterationLabel.textContent = `Iteration ${data.iteration || 0}`;
    showInspectAgentStatus(data);
    await previewInspectSheet(data.generated_code);
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  } finally {
    hideVeil();
  }
}

async function previewInspectSheet(codeOverride) {
  if (!inspectContext) {
    return;
  }
  const { appliedFilters, appliedParameters } = collectInspectAppliedValues();
  const response = await fetch("/api/inspect/preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      dashboard_name: inspectContext.dashboard_name,
      sheet_name: inspectContext.sheet_name,
      code: codeOverride || inspectContext.generated_code || els.inspectCodePreview.textContent,
      applied_filters: appliedFilters,
      applied_parameters: appliedParameters,
    }),
  });
  const data = await readJsonResponse(response);
  if (!response.ok) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = data.error || "Preview failed.";
    return;
  }
  inspectContext.preview_html = data.html;
  inspectContext.preview_error = data.error;
  if (data.generated_code) {
    inspectContext.generated_code = data.generated_code;
    els.inspectCodePreview.textContent = data.generated_code;
  }
  renderInspectPreview(inspectContext);
  showInspectAgentStatus(data, data.error ? "Preview failed." : null);
}

async function refineInspectSheet() {
  if (!inspectContext) {
    return;
  }
  const feedback = els.inspectFeedback.value.trim();
  if (!feedback) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = "Enter feedback before sending to the LLM.";
    return;
  }
  showVeil("Sending feedback to LLM...");
  try {
    const { appliedFilters, appliedParameters } = collectInspectAppliedValues();
    const response = await fetch("/api/inspect/refine", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        feedback,
        code: inspectContext.generated_code,
        applied_filters: appliedFilters,
        applied_parameters: appliedParameters,
      }),
    });
    const data = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(data.error || "Refine request failed.");
    }
    inspectContext.generated_code = data.generated_code;
    inspectContext.iteration = data.iteration;
    inspectContext.preview_html = data.preview_html;
    inspectContext.preview_error = data.preview_error;
    if (data.refine_directive) {
      inspectContext.refine_directive = data.refine_directive;
    }
    els.inspectCodePreview.textContent = data.generated_code || "";
    els.inspectIterationLabel.textContent = `Iteration ${data.iteration || 0}`;
    renderInspectPreview(inspectContext);
    showInspectAgentStatus(data, "Refinement applied.");
    els.inspectFeedback.value = "";
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  } finally {
    hideVeil();
  }
}

async function acceptInspectSheet() {
  if (!inspectContext) {
    return;
  }
  showVeil("Accepting sheet view...");
  try {
    const response = await fetch("/api/inspect/accept", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dashboard_name: inspectContext.dashboard_name,
        sheet_name: inspectContext.sheet_name,
        code: inspectContext.generated_code || els.inspectCodePreview.textContent,
      }),
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.error || "Could not accept sheet view.");
    }
    inspectContext.accepted = true;
    els.inspectAcceptedPill.hidden = false;
    updateInspectFinalizeVisibility(inspectContext);
    const state = await (await fetch("/api/state")).json();
    renderState(state);
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  } finally {
    hideVeil();
  }
}

async function finalizeInspectAndLaunch(openTab = false) {
  showVeil(openTab ? "Opening Streamlit viewer..." : "Launching Streamlit viewer...");
  try {
    const response = await fetch("/api/inspect/finalize", { method: "POST" });
    const state = await readJsonResponse(response);
    if (!response.ok) {
      throw new Error(state.error || "Could not launch viewer.");
    }
    renderState(state);
    showScreen("inspect");
    if (openTab) {
      const url = state.streamlit_url || els.inspectStreamlitLink?.href || "http://localhost:8501";
      window.setTimeout(() => {
        window.open(url, "_blank", "noopener,noreferrer");
      }, 1200);
    }
  } catch (error) {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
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
    const state = await readJsonResponse(response);
    if (!response.ok) {
      els.calibrationStatus.hidden = false;
      els.calibrationStatus.textContent = state.error || "Could not save calibration.";
      return;
    }
    delete drafts[currentName];
    currentName = null;
    if (canContinueToInspectSheets(state)) {
      openInspectSheetsPage(state);
      return;
    }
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
if (els.calibrationViewDashboardBtn) {
  els.calibrationViewDashboardBtn.addEventListener("click", viewCalibrationDashboard);
}
els.calibrationContinueBtn.addEventListener("click", continueToInspectSheets);
els.gotoCalibrationBtn.addEventListener("click", () => showScreen("calibration"));
els.inspectDashboardSelect.addEventListener("change", () => {
  loadInspectSheets(els.inspectDashboardSelect.value).catch((error) => {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  });
});
els.inspectSheetSelect.addEventListener("change", () => {
  loadInspectContext(els.inspectDashboardSelect.value, els.inspectSheetSelect.value).catch((error) => {
    els.inspectStatus.hidden = false;
    els.inspectStatus.textContent = error.message;
  });
});
els.inspectResetPromptBtn.addEventListener("click", () => {
  els.inspectPromptEditor.value = inspectBasePrompt || "";
  syncInspectPromptSize();
});
if (els.inspectGeneratePromptBtn) {
  els.inspectGeneratePromptBtn.addEventListener("click", generateStrictInspectPrompt);
}
els.inspectGenerateBtn.addEventListener("click", generateInspectCode);
els.inspectPreviewBtn.addEventListener("click", () => previewInspectSheet());
els.inspectRefineBtn.addEventListener("click", refineInspectSheet);
els.inspectAcceptBtn.addEventListener("click", acceptInspectSheet);
els.inspectFinalizeBtn.addEventListener("click", () => finalizeInspectAndLaunch(false));
if (els.inspectStreamlitLink) {
  els.inspectStreamlitLink.addEventListener("click", (event) => {
    event.preventDefault();
    finalizeInspectAndLaunch(true);
  });
}
els.inspectPromptEditor.addEventListener("input", syncInspectPromptSize);
els.inspectPromptEditor.addEventListener("blur", () => {
  if (!inspectPromptBusy) {
    saveInspectSessionFields();
  }
});
els.inspectViewDescription.addEventListener("blur", () => {
  if (!els.inspectViewDescription.value.trim()) {
    renderInspectUserIntent("");
  }
  if (!inspectPromptBusy) {
    saveInspectSessionFields()
      .then(() => interpretInspectViewDescription())
      .catch(() => {});
  }
});

els.navItems.forEach((button) => {
  button.addEventListener("click", () => {
    const target = button.dataset.screen;
    showScreen(target);
    if (
      target === "calibration" ||
      target === "datasources" ||
      target === "worksheets" ||
      target === "inspect"
    ) {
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
