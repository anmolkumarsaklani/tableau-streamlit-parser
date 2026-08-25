const fields = ["x", "y", "w", "h"];
const drafts = {};
let currentName = null;
let submitting = false;
let screen = "welcome";

const els = {
  welcome: document.getElementById("welcome"),
  tipsHero: document.getElementById("tips-hero"),
  beginBtn: document.getElementById("begin-btn"),
  tipsContinue: document.getElementById("tips-continue"),
  uploadPanel: document.getElementById("upload-panel"),
  workspace: document.getElementById("workspace"),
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
};

function showVeil(text) {
  els.veil.hidden = false;
  els.veilText.textContent = text;
}

function hideVeil() {
  els.veil.hidden = true;
}

function inputEl(key) {
  return document.getElementById(`box-${key}`);
}

function isFilled(value) {
  return value.trim() !== "" && Number.isFinite(Number(value));
}

function showScreen(name) {
  screen = name;
  els.welcome.hidden = name !== "welcome";
  els.tipsHero.hidden = name !== "tips";
  els.workspace.hidden = name !== "bounds";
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

function renderState(state) {
  if (state.phase !== "upload") {
    showScreen("bounds");
  }

  if (screen !== "bounds") {
    hideVeil();
    els.fileChip.hidden = true;
    return;
  }

  els.fileChip.hidden = !state.filename;
  els.fileChip.textContent = state.filename || "";
  renderCompleted(state);

  if (state.phase === "upload") {
    hideVeil();
    els.uploadPanel.hidden = false;
    els.currentCard.hidden = true;
    els.launchCard.hidden = true;
    if (state.error) {
      els.uploadStatus.hidden = false;
      els.uploadStatus.textContent = state.error;
    }
    return;
  }

  els.uploadPanel.hidden = true;
  if (state.error) {
    els.uploadStatus.hidden = false;
    els.uploadStatus.textContent = state.error;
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

async function fetchState() {
  const response = await fetch("/api/state");
  const state = await response.json();
  renderState(state);
}

async function uploadFile(file) {
  els.uploadStatus.hidden = true;
  const preparing = file.name.toLowerCase().endsWith(".twbx")
    ? "Extracting workbook and images…"
    : "Preparing workbook…";
  showVeil(preparing);
  const body = new FormData();
  body.append("file", file);
  try {
    const response = await fetch("/api/upload", { method: "POST", body });
    const state = await response.json();
    if (!response.ok) {
      els.uploadStatus.hidden = false;
      els.uploadStatus.textContent = state.error || "Upload failed.";
      return;
    }
    showScreen("bounds");
    renderState(state);
  } catch (error) {
    els.uploadStatus.hidden = false;
    els.uploadStatus.textContent = error.message || "Upload failed.";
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
      els.uploadStatus.hidden = false;
      els.uploadStatus.textContent = state.error || "Could not save calibration.";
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
els.tipsContinue.addEventListener("click", () => {
  showScreen("bounds");
  fetchState();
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
