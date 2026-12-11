# tableau-streamlit-parser

An independent parser that reads Tableau workbook XML and converts supported workbook structures into Streamlit applications.

It ships with a guided **Studio** (a local web app) that walks you through uploading a `.twb`/`.twbx`, reviewing what was parsed, calibrating the dashboard layout to real pixels, generating per-sheet chart code with an LLM, and previewing the result in a **Streamlit layout viewer**.

![Streamlit layout viewer](docs/screenshots/11-viewer-canvas.png)

---

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Getting started](#getting-started)
- [Configuration (`app/.env`)](#configuration-appenv)
- [Walkthrough](#walkthrough)
- [Output files](#output-files)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [License](#license)

---

## How it works

`app/parse_tableau_pipeline.py` is the entry point. Running it starts the Studio on `http://127.0.0.1:8765`, which drives a six-stage parse:

| Stage | Module | What it produces |
|---|---|---|
| 1 | `1a_parse_db_components.py` | Full dashboard component hierarchy from the workbook XML |
| 2 | `1b_parse_db_device_layout.py` | Standard (non-device-specific) layout hierarchy |
| 3 | `1a_parse_viewpoints_v1.py` | Per-dashboard sheet / viewpoint definitions |
| 4 | `1a_fetch_worksheets.py` | Raw worksheet metadata blocks |
| 5 | `1a_parse_datasets.py` | Datasource inventory, calculations, optional Snowflake parquet extracts |
| 6 | `1a_parse_worksheets.py` | Standardized worksheet JSON and a tag-coverage CSV |

Stages 2 and 3 are joined by dashboard name, the XML bounds are calibrated to actual pixels using one reference sheet you measure, and the result is rendered in Streamlit. Each worksheet gets its own generated `render_sheet(...)` module, so charts can be debugged and replaced one at a time.

## Requirements

- Python 3.10+
- Core packages:

```bash
pip install flask streamlit pandas openpyxl pyarrow plotly openai
```

- Optional, depending on your data sources:
  - `requests`: download datasource definitions from Tableau Server via the REST API
  - `snowflake-connector-python`: run datasource queries against Snowflake and cache them as parquet
  - `fastparquet`: parquet fallback if incremental `pyarrow` writing isn't available

## Getting started

```bash
# 1. Clone
git clone https://github.com/anmolkumarsaklani/tableau-streamlit-parser.git
cd tableau-streamlit-parser

# 2. Create an environment and install dependencies
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install flask streamlit pandas openpyxl pyarrow plotly openai

# 3. (Optional) add app/.env, see Configuration below

# 4. Start the Studio
python app/parse_tableau_pipeline.py
```

Your browser opens `http://127.0.0.1:8765`. Follow the seven steps in the sidebar. When you choose **View Dashboard** or **Launch Streamlit Viewer**, the Studio starts Streamlit for you on `http://localhost:8501`.

To reopen the viewer later without the Studio (after a workbook has been calibrated at least once):

```bash
streamlit run app/parse_tableau_pipeline.py
```

## Configuration (`app/.env`)

Everything is optional for parsing layouts and metadata. Add the groups you need. The file is read from `app/.env` (falling back to `.env` in the current directory) and is already covered by `.gitignore`.

```dotenv
# LLM: any OpenAI-compatible endpoint (needed for "Generate Prompt", "Send to LLM", "Send feedback")
LLM_API_KEY=
LLM_BASE_URL=
LLM_MODEL_NAME=

# Tableau Server: needed for datasources/extracts published to Server
TABLEAU_SERVER_SITE_URL=        # or TABLEAU_SERVER_URL
TABLEAU_SITE_ID=                # optional if already in the site URL
TABLEAU_PAT_NAME=               # or TABLEAU_TOKEN_NAME
TABLEAU_PAT_TOKEN=              # or TABLEAU_TOKEN_SECRET
TABLEAU_VERIFY_SSL=true

# Snowflake: needed to pull real rows (filter values, chart previews)
SNOWFLAKE_ACCOUNT=
SNOWFLAKE_USER=
SNOWFLAKE_PASSWORD=             # or SNOWFLAKE_AUTHENTICATOR
SNOWFLAKE_WAREHOUSE=
SNOWFLAKE_DATABASE=
SNOWFLAKE_SCHEMA=
SNOWFLAKE_ROLE=
```

Tuning knobs (environment variables): `TABLEAU_REST_VERSION` (default `3.22`), `TABLEAU_PARSER_SNOWFLAKE_CHUNK_ROWS` (default `50000`), `TABLEAU_PARSER_SNOWFLAKE_QUERY_TIMEOUT` (default `0` = no timeout).

> **What works without any configuration:** upload, layout parsing, datasource/calculation inventory, worksheet tag coverage, calibration, render-prompt templates and the Streamlit layout viewer (component frames, text, filter controls, buttons). Chart code generation needs the LLM settings, and real data in charts and filter dropdowns needs Snowflake or Tableau Server.

## Walkthrough

The screenshots below come from a dry run with a public Superstore "Sales Performance" `.twbx` (1 dashboard, 9 worksheets, no LLM, Snowflake or Tableau Server configured).

### 1. Welcome

Starting point of the Studio. The sidebar lists every step; you can jump back to any completed step.

![Welcome](docs/screenshots/01-welcome.png)

### 2. Instructions

Guidance on what parses best: prefer `.twbx`, embedded data sources, and live Snowflake or Server-published Hyper extracts.

![Instructions](docs/screenshots/02-instructions.png)

### 3. Upload Workbook

Drop or choose a `.twbx`, `.twb` or `.xml`. Packaged workbooks are unzipped automatically so embedded images can be reused. All six parse stages run here; progress is printed in the terminal.

![Upload Workbook](docs/screenshots/03-upload.png)

### 4. Data Sources

Summary of data sources, parsed datasets, calculations, and whether Tableau Server and Snowflake are configured.

![Data Sources](docs/screenshots/04-data-sources.png)

Expand a data source to see its counts (calculations, metrics, dimensions, raw vs calculated fields), connection type, and each dataset's extraction status and parquet path.

![Data source detail](docs/screenshots/05-data-source-detail.png)

### 5. Worksheets Info

Every worksheet with its XML tag and attribute coverage, plus the paths to the parsed worksheet JSON and the tag-coverage CSV used for auditing.

![Worksheets Info](docs/screenshots/06-worksheets-info.png)

### 6. Enter Coordinates (calibration)

For each dashboard the Studio picks one reference sheet and shows its XML bounds. Enter that sheet's **actual pixel position and size** (X, Y, W, H) as it renders in Tableau, for example by measuring it with browser developer tools on Tableau Server or from a 100%-zoom screenshot. Every other component is scaled from this one measurement.

![Enter Coordinates](docs/screenshots/07-enter-coordinates.png)

If the workbook has several dashboards, you'll do this once per dashboard and then see a *Calibration complete* panel. With a single dashboard, the Studio goes straight to Inspect Sheets.

### 7. Inspect Sheets

Pick a dashboard and sheet to see the generated **render prompt** (mark type, placement, zoom rules, datasets, filters) and the **sheet data points** JSON. Optionally add a short view description, then **Generate Prompt** to have the LLM tighten it.

![Inspect Sheets](docs/screenshots/08-inspect-sheets.png)

**Send to LLM** generates the sheet's `render_sheet(container, data, filters, parameters, st, sheet_spec)` code, and **Run preview** renders it in the live preview pane. Use **Send feedback to LLM** to refine it, **Accept Sheet View** to keep it, and **Launch Streamlit Viewer** once you're done.

![Inspect actions and preview](docs/screenshots/09-inspect-preview.png)

### Streamlit layout viewer

The calibrated dashboard is drawn at real proportions: title text, parameter and filter controls, buttons and a frame for every viewpoint. Accepted sheet code renders inside those frames. The sidebar switches workbooks and dashboards and caps the canvas width.

![Streamlit viewer](docs/screenshots/10-streamlit-viewer.png)

![Calibrated canvas](docs/screenshots/11-viewer-canvas.png)

An **Ordered dashboard components** table lists every layer in source order with its type, filter bindings, value counts and layout flags. Use it to debug placement or missing filter values.

![Ordered dashboard components](docs/screenshots/12-viewer-components.png)

## Output files

Everything is written under `user_workbooks/` (ignored by git), one folder per workbook:

```
user_workbooks/
├── active_workbook.json               # which workbook the viewer opens by default
├── shared_images/                     # images extracted from .twbx packages
└── <Workbook>/
    ├── upload.twbx / extracted/       # the uploaded file and its unpacked contents
    ├── upload_tableau_parser_output.xlsx   # Excel audit: datasources, fields, calculations
    ├── upload_datasource_catalog.json
    ├── tableau_query_results/         # parquet extracts (when Snowflake/Server is configured)
    ├── <Workbook>_dashboards_hierarchy.json
    ├── <Workbook>_dashboards_device_layout.json
    ├── <Workbook>_combined_dashboards.json
    ├── <Workbook>_calibration.json
    ├── <Workbook>_calibrated_layouts.json  # what the Streamlit viewer renders
    ├── <Workbook>_worksheets.json / _worksheets_parsed.json
    ├── <Workbook>_worksheet_tags.csv
    ├── <Workbook>_parameters.csv / _parameter_controls.csv / _names.csv
    ├── <Workbook>_viewpoint_containers.csv
    ├── <Workbook>_sheet_render_specs.json
    └── <Workbook>_sheet_render_prompts/
```

Re-uploading a workbook with the same name overwrites its folder.

## Project structure

```
app/
├── parse_tableau_pipeline.py     # entry point: Studio launcher + Streamlit viewer
├── calibration_app.py            # Flask Studio backend (port 8765)
├── calibration_ui/               # Studio front end (templates/index.html, static/app.js, styles.css)
├── 1a_parse_db_components.py     # stage 1
├── 1b_parse_db_device_layout.py  # stage 2
├── 1a_parse_viewpoints_v1.py     # stage 3
├── 1a_fetch_worksheets.py        # stage 4
├── 1a_parse_datasets.py          # stage 5 (datasources, Tableau Server, Snowflake)
├── 1a_parse_worksheets.py        # stage 6
├── sheet_render_spec.py          # render specs, prompts, LLM code generation
├── sheet_inspect_service.py      # preview / refine / accept for Inspect Sheets
├── sheet_inspect_agents.py       # LLM helpers for view interpretation and code repair
├── json_utils.py, paths.py, status_log.py
└── tableau_dashboard_canvas/     # HTML canvas used by the viewer
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Missing LLM settings in app/.env: api_key, base_url, model_name` | Add the three `LLM_*` keys. The message appears in the Inspect Sheets status line, which may be scrolled out of view. |
| Filter dropdowns empty; banner says *"filter(s) have no values loaded"* | No parquet extracts in the datasource catalog. Configure Snowflake or Tableau Server, then re-upload so extraction and calibration share the same session folder. |
| Datasets show `Records: 0 · Status: skipped` | The workbook uses a local Hyper/Excel extract and no Server or Snowflake connection is configured. Layout parsing still works. |
| `Flask is required for the calibration studio` | `pip install flask` in the same environment as Streamlit. |
| Viewer says *"No calibrated layout file found"* | Run `python app/parse_tableau_pipeline.py`, then upload and calibrate a workbook first. |
| Port already in use | Another Studio (8765) or Streamlit (8501) is still running. Stop it and restart. |

## License

See [license.md](license.md).
