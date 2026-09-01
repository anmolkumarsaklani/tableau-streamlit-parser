"""
Tableau workbook parser.

Required dependencies:
- pandas
- openpyxl

Optional dependencies:
- requests: Tableau REST API datasource download support
- snowflake.connector: optional Snowflake query execution
- pyarrow: preferred incremental parquet writing for large Snowflake result sets
- fastparquet: optional parquet fallback when incremental pyarrow writing is unavailable

Expected environment variables from a .env file path you configure below (commonly in the current working directory):
- TABLEAU_PAT_NAME / TABLEAU_TOKEN_NAME
- TABLEAU_PAT_TOKEN / TABLEAU_TOKEN_SECRET
- TABLEAU_SERVER_SITE_URL or TABLEAU_SERVER_URL
- TABLEAU_SITE_ID (optional when already embedded in site URL)
- TABLEAU_VERIFY_SSL=true|false (optional, default true)
- SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD or SNOWFLAKE_AUTHENTICATOR
- SNOWFLAKE_WAREHOUSE, SNOWFLAKE_DATABASE, SNOWFLAKE_SCHEMA, SNOWFLAKE_ROLE (optional)

The script parses Tableau TWB/TWBX metadata, preserves raw calculation formulas exactly as
stored in workbook XML, optionally enriches datasource SQL from Tableau Server, and writes a
single Excel workbook with inventory and extraction tabs.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import pandas as pd

from json_utils import dumps_json_safe, sanitize_for_json
from paths import APP_DIR
from status_log import log_status

LOG = logging.getLogger("tableau_workbook_parser")
TABLEAU_REST_VERSION = os.getenv("TABLEAU_REST_VERSION", "3.22")
SERVER_RESOLVED_CLASSES = {"federated", "sqlproxy"}
LOCAL_DATA_EXTENSIONS = {".csv", ".txt", ".xlsx", ".xls", ".hyper", ".tde"}
DEFAULT_SNOWFLAKE_CHUNK_ROWS = int(os.getenv("TABLEAU_PARSER_SNOWFLAKE_CHUNK_ROWS", "50000"))
DEFAULT_QUERY_TIMEOUT_SECONDS = int(os.getenv("TABLEAU_PARSER_SNOWFLAKE_QUERY_TIMEOUT", "0"))


def get_default_env_path() -> Path:
    app_env = APP_DIR / ".env"
    if app_env.exists():
        return app_env
    return Path.cwd() / ".env"


@dataclass
class WorkbookPayload:
    workbook_path: Path
    extracted_dir: Path | None
    twb_path: Path
    xml_text: str
    package_files: list[str]


class TableauWorkbookParser:
    def __init__(self, workbook_path: str | Path, env_path: str | Path | None = None) -> None:
        self.workbook_path = Path(workbook_path).expanduser().resolve()
        self.env_path = Path(env_path).expanduser().resolve() if env_path else get_default_env_path()
        self.env = self.load_dotenv(self.env_path)
        self.payload = self._load_workbook(self.workbook_path)
        self.root = ET.fromstring(self.payload.xml_text)

    @staticmethod
    def load_dotenv(path: Path) -> dict[str, str]:
        values: dict[str, str] = {}
        if not path.exists():
            return values
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key:
                values[key] = value
                os.environ.setdefault(key, value)
        return values

    @staticmethod
    def _strip(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    def _iter_tag(self, node: ET.Element, tag: str) -> Iterable[ET.Element]:
        for element in node.iter():
            if self._strip(element.tag) == tag:
                yield element

    def _first_child(self, node: ET.Element, tag: str) -> ET.Element | None:
        for child in list(node):
            if self._strip(child.tag) == tag:
                return child
        return None

    def _load_workbook(self, workbook_path: Path) -> WorkbookPayload:
        if not workbook_path.exists():
            raise FileNotFoundError(f"Workbook not found: {workbook_path}")
        suffix = workbook_path.suffix.lower()
        if suffix == ".twb":
            package_files: list[str] = []
            extracted_dir: Path | None = None
            parent = workbook_path.parent
            sibling_assets = [
                path
                for path in parent.rglob("*")
                if path.is_file() and self._file_extension(str(path)) in LOCAL_DATA_EXTENSIONS
            ]
            if parent.name == "extracted" or sibling_assets:
                extracted_dir = parent
                package_files = sorted(
                    str(path.relative_to(parent)).replace("\\", "/")
                    for path in parent.rglob("*")
                    if path.is_file()
                )
            return WorkbookPayload(
                workbook_path,
                extracted_dir,
                workbook_path,
                workbook_path.read_text(encoding="utf-8-sig"),
                package_files,
            )
        if suffix == ".xml":
            return WorkbookPayload(
                workbook_path,
                None,
                workbook_path,
                workbook_path.read_text(encoding="utf-8-sig"),
                [],
            )
        if suffix != ".twbx":
            raise ValueError("Input must be a .twb, .twbx, or .xml Tableau workbook.")

        extracted_dir = Path(tempfile.mkdtemp(prefix="tableau_workbook_"))
        with zipfile.ZipFile(workbook_path) as archive:
            archive.extractall(extracted_dir)
        twb_candidates = sorted(extracted_dir.rglob("*.twb"))
        if not twb_candidates:
            raise ValueError("No .twb file found inside the .twbx package.")
        twb_path = twb_candidates[0]
        package_files = sorted(str(p.relative_to(extracted_dir)).replace("\\", "/") for p in extracted_dir.rglob("*") if p.is_file())
        return WorkbookPayload(workbook_path, extracted_dir, twb_path, twb_path.read_text(encoding="utf-8-sig"), package_files)

    @staticmethod
    def _normalize_path(value: str | None) -> str | None:
        return value.replace("\\", "/").strip() if value else None

    @staticmethod
    def _file_extension(path: str | None) -> str:
        return os.path.splitext((path or "").lower())[1]

    @staticmethod
    def _masked_secret(value: str | None) -> str:
        if not value:
            return ""
        return f"****{value[-4:]}" if len(value) >= 4 else "****"

    @staticmethod
    def _dedupe(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
        seen: set[tuple[Any, ...]] = set()
        output: list[dict[str, Any]] = []
        for row in rows:
            signature = tuple(row.get(key) for key in keys)
            if signature in seen:
                continue
            seen.add(signature)
            output.append(row)
        return output

    def datasource_label(self, datasource: ET.Element) -> str:
        return datasource.attrib.get("caption") or datasource.attrib.get("name") or datasource.attrib.get("id") or "Unnamed Data Source"

    def relation_text_value(self, relation: ET.Element) -> str:
        text = "".join(relation.itertext()).strip()
        relation_type = (relation.attrib.get("type") or "").lower()
        if relation_type in {"text", "custom-sql"} and text:
            return text
        return relation.attrib.get("table") or text or relation.attrib.get("name") or ""

    def build_dashboards_by_sheet(self) -> dict[str, list[str]]:
        mapping: dict[str, set[str]] = {}
        for dashboard in self._iter_tag(self.root, "dashboard"):
            dashboard_name = dashboard.attrib.get("name", "Unnamed Dashboard")
            xml = ET.tostring(dashboard, encoding="unicode", method="xml")
            for worksheet in self._iter_tag(self.root, "worksheet"):
                sheet_name = worksheet.attrib.get("name")
                if not sheet_name:
                    continue
                if sheet_name in xml:
                    mapping.setdefault(sheet_name, set()).add(dashboard_name)
        return {key: sorted(value) for key, value in sorted(mapping.items())}

    def extract_datasource_inventory(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            if datasource.attrib.get("name") == "Parameters":
                continue
            connection = next(self._iter_tag(datasource, "connection"), None)
            attrs = connection.attrib if connection is not None else {}
            connection_class = attrs.get("class")
            rows.append({
                "datasource_name": self.datasource_label(datasource),
                "datasource_internal_name": datasource.attrib.get("name"),
                "datasource_caption": datasource.attrib.get("caption"),
                "is_inline": datasource.attrib.get("inline"),
                "connection_class": connection_class,
                "requires_tableau_server": datasource.attrib.get("inline") == "false" or (connection_class or "").lower() in SERVER_RESOLVED_CLASSES,
                "server": attrs.get("server"),
                "database": attrs.get("dbname") or attrs.get("database"),
                "schema": attrs.get("schema"),
                "filename": attrs.get("filename"),
                "workbook_path": str(self.workbook_path),
            })
        return self._dedupe(rows, ("datasource_name", "datasource_internal_name", "connection_class"))

    def extract_alias_mapping(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            ds_name = self.datasource_label(datasource)
            ds_internal = datasource.attrib.get("name")
            for column in self._iter_tag(datasource, "column"):
                original_name = column.attrib.get("name")
                alias_name = column.attrib.get("caption") or column.attrib.get("alias")
                if not original_name and not alias_name:
                    continue
                rows.append({
                    "datasource_name": ds_name,
                    "datasource_internal_name": ds_internal,
                    "dataset_original_name": original_name,
                    "dataset_alias_name": alias_name,
                    "column_role": column.attrib.get("role"),
                    "column_datatype": column.attrib.get("datatype"),
                    "column_type": column.attrib.get("type"),
                })
        return self._dedupe(rows, ("datasource_name", "dataset_original_name", "dataset_alias_name"))

    def extract_snowflake_connections(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            for connection in self._iter_tag(datasource, "connection"):
                attrs = connection.attrib
                if attrs.get("class", "").lower() != "snowflake":
                    continue
                server = attrs.get("server") or attrs.get("account") or attrs.get("host")
                account = server.replace(".snowflakecomputing.com", "") if server else None
                rows.append({
                    "datasource_name": self.datasource_label(datasource),
                    "account": account,
                    "server": server,
                    "warehouse": attrs.get("warehouse") or attrs.get("warehouseName"),
                    "database": attrs.get("dbname") or attrs.get("database"),
                    "schema": attrs.get("schema") or attrs.get("schemaName"),
                    "authentication": attrs.get("authentication"),
                    "workbook_user": attrs.get("username"),
                    "env_user": self.env.get("SNOWFLAKE_USER", ""),
                    "env_role": self.env.get("SNOWFLAKE_ROLE", ""),
                    "env_warehouse": self.env.get("SNOWFLAKE_WAREHOUSE", ""),
                })
        return rows

    def extract_local_data_manifest(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            source_name = self.datasource_label(datasource)
            for connection in self._iter_tag(datasource, "connection"):
                attrs = connection.attrib
                for candidate in [attrs.get("filename"), attrs.get("dbname"), attrs.get("server"), attrs.get("directory")]:
                    normalized = self._normalize_path(candidate)
                    ext = self._file_extension(normalized)
                    if ext not in LOCAL_DATA_EXTENSIONS:
                        continue
                    rows.append({
                        "datasource_name": source_name,
                        "asset_path": normalized,
                        "asset_file_name": os.path.basename(normalized or ""),
                        "asset_extension": ext.lstrip("."),
                        "connection_class": attrs.get("class"),
                        "asset_source": "workbook_connection",
                        "packaged_in_twbx": False,
                    })
        for packaged_path in self.payload.package_files:
            ext = self._file_extension(packaged_path)
            if ext in LOCAL_DATA_EXTENSIONS:
                rows.append({
                    "datasource_name": "Packaged workbook asset",
                    "asset_path": packaged_path,
                    "asset_file_name": os.path.basename(packaged_path),
                    "asset_extension": ext.lstrip("."),
                    "connection_class": ext.lstrip("."),
                    "asset_source": "twbx_package",
                    "packaged_in_twbx": True,
                })
        return self._dedupe(rows, ("datasource_name", "asset_path", "asset_source"))

    def extract_published_sources(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            inline = datasource.attrib.get("inline")
            datasource_name = datasource.attrib.get("name", "")
            repository = self._first_child(datasource, "repository-location")
            repository_attrs = repository.attrib if repository is not None else {}
            connection_classes = {
                connection.attrib.get("class", "").lower()
                for connection in self._iter_tag(datasource, "connection")
                if connection.attrib.get("class")
            }
            if datasource_name.startswith("sqlproxy."):
                connection_classes.add("sqlproxy")
            if datasource_name.startswith("federated."):
                connection_classes.add("federated")
            has_extract = any(
                self._file_extension(connection.attrib.get("dbname")) in {".hyper", ".tde"}
                or connection.attrib.get("class", "").lower() in {"hyper", "dataengine"}
                for connection in self._iter_tag(datasource, "connection")
            )
            requires_server_resolution = bool(connection_classes & SERVER_RESOLVED_CLASSES)
            has_repository_location = repository is not None
            if inline != "false" and not has_extract and not requires_server_resolution and not has_repository_location:
                continue
            rows.append({
                "datasource_name": self.datasource_label(datasource),
                "datasource_internal_name": datasource.attrib.get("name"),
                "is_inline": inline,
                "has_hyper_or_extract": has_extract,
                "requires_tableau_server": inline == "false" or has_extract or requires_server_resolution or has_repository_location,
                "server_resolution_reason": ", ".join(reason for reason in [
                    "published_datasource" if inline == "false" else "",
                    "repository_location" if has_repository_location else "",
                    "hyper_or_tde_extract" if has_extract else "",
                    "federated_or_sqlproxy" if requires_server_resolution else "",
                ] if reason),
                "connection_classes": ", ".join(sorted(connection_classes)),
                "repository_id": repository_attrs.get("id") or datasource.attrib.get("id") or datasource.attrib.get("luid"),
                "repository_name": repository_attrs.get("name"),
                "repository_site": repository_attrs.get("site"),
                "repository_project": repository_attrs.get("project"),
                "repository_url": repository_attrs.get("url") or repository_attrs.get("web-url"),
            })
        return self._dedupe(rows, ("datasource_name", "repository_id", "datasource_internal_name"))

    def extract_sql_query_candidates(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            source_name = self.datasource_label(datasource)
            datasource_name = datasource.attrib.get("name", "")
            repository = self._first_child(datasource, "repository-location")
            repository_attrs = repository.attrib if repository is not None else {}
            connection_classes = sorted({
                connection.attrib.get("class", "").lower()
                for connection in self._iter_tag(datasource, "connection")
                if connection.attrib.get("class")
            })
            inferred_classes = set(connection_classes)
            if datasource_name.startswith("sqlproxy."):
                inferred_classes.add("sqlproxy")
            if datasource_name.startswith("federated."):
                inferred_classes.add("federated")
            connection_classes = sorted(inferred_classes)
            requires_server = bool(set(connection_classes) & SERVER_RESOLVED_CLASSES) or datasource.attrib.get("inline") == "false" or repository is not None
            for relation in self._iter_tag(datasource, "relation"):
                relation_type = relation.attrib.get("type")
                relation_value = self.relation_text_value(relation)
                if not relation_value:
                    continue
                looks_like_sql = bool(re.search(r"\b(select|with|from|join|where|group\s+by)\b", relation_value, re.I))
                if relation_type in {"text", "custom-sql"} or looks_like_sql or requires_server:
                    rows.append({
                        "datasource_name": source_name,
                        "relation_name": relation.attrib.get("name"),
                        "relation_type": relation_type,
                        "connection_classes": ", ".join(connection_classes),
                        "published_datasource_id": repository_attrs.get("id"),
                        "published_datasource_site": repository_attrs.get("site"),
                        "published_datasource_path": repository_attrs.get("path"),
                        "published_datasource_url": repository_attrs.get("derived-from") or repository_attrs.get("url"),
                        "server_lookup_key": repository_attrs.get("id") or source_name,
                        "requires_tableau_server": requires_server,
                        "query_or_relation": relation_value,
                        "workbook_placeholder": relation_value if "sqlproxy" in relation_value.lower() else None,
                        "resolution_status": "needs_tableau_server" if requires_server else "available_in_workbook_xml",
                    })
        return self._dedupe(rows, ("datasource_name", "relation_name", "relation_type", "query_or_relation"))

    def extract_queries_from_tds_xml(self, xml_text: str) -> dict[str, Any]:
        root = ET.fromstring(xml_text)
        custom_sql_blocks: list[str] = []
        candidates: list[str] = []
        relation_rows: list[dict[str, Any]] = []
        for relation in self._iter_tag(root, "relation"):
            relation_type = relation.attrib.get("type")
            relation_value = self.relation_text_value(relation)
            relation_rows.append({
                "relation_name": relation.attrib.get("name"),
                "relation_type": relation_type,
                "relation_table": relation.attrib.get("table"),
                "relation_value": relation_value,
            })
            if not relation_value:
                continue
            if (relation_type or "").lower() == "text" and relation_value not in custom_sql_blocks:
                custom_sql_blocks.append(relation_value)
            if re.search(r"\b(select|join|union|with)\b", relation_value, re.I) and relation_value not in candidates:
                candidates.append(relation_value)
        main_query = custom_sql_blocks[0] if custom_sql_blocks else (max(candidates, key=len) if candidates else "")
        return {
            "main_query": main_query,
            "custom_sql_blocks": custom_sql_blocks,
            "other_queries": [q for q in candidates if q != main_query],
            "relation_rows": relation_rows,
        }

    def _field_refs(self, formula: str) -> list[str]:
        return re.findall(r"\[([^\]]+)\]", formula or "")

    @staticmethod
    def _stable_id(*parts: Any) -> str:
        import hashlib
        raw = "|".join("" if part is None else str(part) for part in parts)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _display_name(value: str | None) -> str:
        text = str(value or "").strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        return text or "Unnamed Field"

    def _sheets_using_calculation(self, datasource_internal: str | None, field_name: str, formula: str) -> list[str]:
        needles = {field_name, f"[{field_name}]", formula}
        if datasource_internal:
            needles.add(datasource_internal)
        used: list[str] = []
        for worksheet in self._iter_tag(self.root, "worksheet"):
            xml = ET.tostring(worksheet, encoding="unicode", method="xml")
            if any(needle and needle in xml for needle in needles):
                used.append(worksheet.attrib.get("name", "Unnamed Worksheet"))
        return sorted(set(used))

    def extract_raw_calculations(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        dashboards_by_sheet = self.build_dashboards_by_sheet()
        for datasource in self._iter_tag(self.root, "datasource"):
            ds_name = self.datasource_label(datasource)
            ds_internal = datasource.attrib.get("name")
            for column in self._iter_tag(datasource, "column"):
                calculation = self._first_child(column, "calculation")
                if calculation is None:
                    continue
                formula = calculation.attrib.get("formula") or calculation.text or ""
                field_name = self._display_name(column.attrib.get("caption") or column.attrib.get("name"))
                used_sheets = self._sheets_using_calculation(ds_internal, field_name, formula)
                used_dashboards = sorted({dashboard for sheet in used_sheets for dashboard in dashboards_by_sheet.get(sheet, [])})
                rows.append({
                    "calculation_id": self._stable_id(ds_name, field_name, formula),
                    "datasource_name": ds_name,
                    "datasource_internal_name": ds_internal,
                    "field_name": field_name,
                    "field_caption": column.attrib.get("caption"),
                    "field_internal_name": column.attrib.get("name"),
                    "field_role": column.attrib.get("role"),
                    "field_datatype": column.attrib.get("datatype"),
                    "field_type": column.attrib.get("type"),
                    "raw_formula": formula,
                    "formula_field_refs": ", ".join(self._field_refs(formula)),
                    "used_in_sheets": ", ".join(used_sheets),
                    "used_in_dashboards": ", ".join(used_dashboards),
                })
        return self._dedupe(rows, ("calculation_id",))

    def _tableau_env_defaults(self) -> dict[str, str]:
        server_url = self.env.get("TABLEAU_SERVER_SITE_URL") or self.env.get("TABLEAU_SERVER_URL") or self.env.get("TABLEAU_SERVER") or ""
        site_id = self.env.get("TABLEAU_SITE_ID") or self.env.get("TABLEAU_SITE") or ""
        if server_url and not re.match(r"^https?://", server_url, flags=re.I):
            server_url = f"https://{server_url}"
        return {
            "server_site_url": server_url.rstrip("/"),
            "site_id": site_id.strip("/"),
            "pat_name": self.env.get("TABLEAU_PAT_NAME") or self.env.get("TABLEAU_TOKEN_NAME") or "",
            "pat_token": self.env.get("TABLEAU_PAT_TOKEN") or self.env.get("TABLEAU_TOKEN_SECRET") or "",
        }

    def _parse_site_url(self, server_site_url: str) -> tuple[str, str]:
        parsed = urlparse(server_site_url)
        server_base = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else server_site_url
        path = parsed.path or ""
        match = re.search(r"/site/([^/]+)$", path)
        return server_base.rstrip("/"), match.group(1) if match else ""

    def _requests_module(self):
        try:
            import requests
            return requests
        except ImportError:
            return None

    def tableau_rest_sign_in(self) -> dict[str, str] | None:
        requests = self._requests_module()
        if requests is None:
            LOG.warning("requests is not installed; skipping Tableau REST sign-in.")
            return None
        defaults = self._tableau_env_defaults()
        if not defaults["server_site_url"] or not defaults["pat_name"] or not defaults["pat_token"]:
            return None
        server_base, site_from_url = self._parse_site_url(defaults["server_site_url"])
        site_id = defaults["site_id"] or site_from_url
        url = f"{server_base}/api/{TABLEAU_REST_VERSION}/auth/signin"
        payload = {
            "credentials": {
                "personalAccessTokenName": defaults["pat_name"],
                "personalAccessTokenSecret": defaults["pat_token"],
                "site": {"contentUrl": site_id},
            }
        }
        verify_ssl = str(self.env.get("TABLEAU_VERIFY_SSL", "true")).lower() in {"1", "true", "yes", "y", "on"}
        response = requests.post(url, json=payload, headers={"Accept": "application/json", "Content-Type": "application/json"}, timeout=60, verify=verify_ssl)
        response.raise_for_status()
        body = response.json()
        credentials = body.get("credentials", {})
        site = credentials.get("site", {})
        user = credentials.get("user", {})
        if not credentials.get("token"):
            raise ValueError("Tableau sign-in succeeded without a token in the response.")
        return {
            "server_base": server_base,
            "site_id": site.get("id") or site_id,
            "token": credentials.get("token"),
            "user_id": user.get("id", ""),
            "verify_ssl": str(verify_ssl),
            "pat_name": defaults["pat_name"],
        }

    def tableau_get_datasources(self, auth: dict[str, str]) -> list[dict[str, Any]]:
        requests = self._requests_module()
        if requests is None:
            return []
        url = f"{auth['server_base']}/api/{TABLEAU_REST_VERSION}/sites/{auth['site_id']}/datasources"
        response = requests.get(url, headers={"X-Tableau-Auth": auth["token"], "Accept": "application/json"}, timeout=60, verify=auth["verify_ssl"].lower() == "true")
        response.raise_for_status()
        body = response.json()
        datasources = body.get("datasources", {}).get("datasource", [])
        return datasources if isinstance(datasources, list) else [datasources]

    def tableau_download_datasource_content(self, auth: dict[str, str], datasource_id: str) -> tuple[str, bytes]:
        requests = self._requests_module()
        if requests is None:
            raise RuntimeError("requests is not installed")
        url = f"{auth['server_base']}/api/{TABLEAU_REST_VERSION}/sites/{auth['site_id']}/datasources/{datasource_id}/content"
        response = requests.get(url, headers={"X-Tableau-Auth": auth["token"]}, timeout=120, verify=auth["verify_ssl"].lower() == "true")
        response.raise_for_status()
        disposition = response.headers.get("content-disposition", "")
        match = re.search(r'filename="?([^";]+)"?', disposition)
        filename = match.group(1) if match else f"{datasource_id}.tdsx"
        return filename, response.content

    def resolve_tableau_server_queries(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        log_status("Signing in to Tableau Server REST API...")
        try:
            auth = self.tableau_rest_sign_in()
        except Exception as exc:
            LOG.warning("Tableau REST authentication failed: %s", exc)
            auth = None
        if not auth:
            log_status("Skipping Tableau Server query resolution because credentials are unavailable.")
            return []

        lookup = {}
        try:
            log_status("Listing published datasources from Tableau Server...")
            for datasource in self.tableau_get_datasources(auth):
                for key in [datasource.get("id"), datasource.get("name"), datasource.get("contentUrl")]:
                    if key:
                        lookup[str(key)] = datasource
        except Exception as exc:
            LOG.warning("Unable to enumerate Tableau datasources: %s", exc)
            return []

        rows: list[dict[str, Any]] = []
        for candidate in candidates:
            if not candidate.get("requires_tableau_server"):
                continue
            ds_name = candidate.get("datasource_name") or "Unnamed Data Source"
            log_status(f"Downloading published datasource content for {ds_name}...")
            datasource = lookup.get(str(candidate.get("published_datasource_id") or "")) or lookup.get(str(candidate.get("datasource_name") or ""))
            if not datasource:
                rows.append({**candidate, "resolved_query": None, "resolution_source": "tableau_server", "resolution_result": "datasource_not_found"})
                continue
            datasource_id = datasource.get("id")
            if not datasource_id:
                rows.append({**candidate, "resolved_query": None, "resolution_source": "tableau_server", "resolution_result": "missing_datasource_id"})
                continue
            try:
                filename, content = self.tableau_download_datasource_content(auth, datasource_id)
                xml_text = None
                if filename.lower().endswith(".tdsx"):
                    with zipfile.ZipFile(io.BytesIO(content)) as archive:
                        tds_names = [name for name in archive.namelist() if name.lower().endswith(".tds")]
                        if tds_names:
                            xml_text = archive.read(tds_names[0]).decode("utf-8-sig", errors="replace")
                elif filename.lower().endswith(".tds"):
                    xml_text = content.decode("utf-8-sig", errors="replace")
                if not xml_text:
                    rows.append({**candidate, "resolved_query": None, "resolution_source": "tableau_server", "resolution_result": "no_tds_xml_found"})
                    continue
                extracted = self.extract_queries_from_tds_xml(xml_text)
                rows.append({
                    **candidate,
                    "resolved_query": extracted.get("main_query"),
                    "resolved_custom_sql_blocks": json.dumps(extracted.get("custom_sql_blocks", []), ensure_ascii=False),
                    "resolved_other_queries": json.dumps(extracted.get("other_queries", []), ensure_ascii=False),
                    "resolution_source": "tableau_server",
                    "resolution_result": "resolved" if extracted.get("main_query") else "no_query_found",
                })
            except Exception as exc:
                rows.append({**candidate, "resolved_query": None, "resolution_source": "tableau_server", "resolution_result": f"error: {exc}"})
        return rows

    @staticmethod
    def _safe_filename(value: str | None, max_length: int = 120) -> str:
        text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip()).strip("._")
        return (text[:max_length].rstrip("._") or "unnamed")

    @staticmethod
    def _truncate_error(exc: Exception | str, max_length: int = 2000) -> str:
        text = str(exc)
        return text[:max_length] + ("..." if len(text) > max_length else "")

    def _query_output_root(self) -> Path:
        configured = self.env.get("TABLEAU_PARSER_QUERY_OUTPUT_DIR") or "tableau_query_results"
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = self.workbook_path.parent / path
        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()

    def _next_dataset_part_path(
        self,
        candidate: dict[str, Any],
        dataset_part_counters: dict[str, int],
        chunk_index: int | None = None,
    ) -> Path:
        datasource_part = self._safe_filename(candidate.get("datasource_name"))
        relation_part = self._safe_filename(candidate.get("relation_name") or "query")
        identifier = self._safe_filename(candidate.get("query_id") or uuid4().hex[:12], max_length=24)
        dataset_part = dataset_part_counters.get(datasource_part, 0) + 1
        dataset_part_counters[datasource_part] = dataset_part
        directory = self._query_output_root() / datasource_part
        directory.mkdir(parents=True, exist_ok=True)
        chunk_suffix = f"_chunk_{chunk_index:03d}" if chunk_index is not None else ""
        return directory / f"{dataset_part:03d}_{relation_part}_{identifier}{chunk_suffix}.parquet"

    def _prepare_query_output_dirs(self, candidates: list[dict[str, Any]]) -> dict[str, Path]:
        directories: dict[str, Path] = {}
        for candidate in candidates:
            datasource_part = self._safe_filename(candidate.get("datasource_name"))
            if datasource_part in directories:
                continue
            directory = self._query_output_root() / datasource_part
            if directory.exists():
                shutil.rmtree(directory)
            directory.mkdir(parents=True, exist_ok=True)
            directories[datasource_part] = directory
        return directories

    @staticmethod
    def _query_text(candidate: dict[str, Any]) -> str:
        return str(candidate.get("resolved_query") or candidate.get("query_or_relation") or "").strip()

    @staticmethod
    def _is_likely_executable_sql(query: str) -> tuple[bool, str]:
        normalized = (query or "").strip().strip(";")
        if not normalized:
            return False, "empty_query"
        if not re.match(r"^(select|with)\b", normalized, flags=re.I | re.S):
            return False, "query_not_select_or_cte"
        if re.search(r"\b(insert|update|delete|merge|copy|put|remove|alter|drop|truncate|create|grant|revoke|call|execute|use)\b", normalized, flags=re.I):
            return False, "query_contains_non_readonly_sql"
        if re.search(r"<[^>]+>|\[.+?\]|\$\{.+?\}", normalized):
            return False, "query_contains_placeholders"
        if "sqlproxy" in normalized.lower():
            return False, "query_contains_sqlproxy_placeholder"
        return True, "ok"

    @staticmethod
    def _snowflake_connector_module():
        try:
            import snowflake.connector  # type: ignore
            return snowflake.connector
        except ImportError:
            return None

    @staticmethod
    def _parquet_support() -> tuple[str | None, Any]:
        try:
            import pyarrow as pa  # type: ignore
            import pyarrow.parquet as pq  # type: ignore
            return "pyarrow", (pa, pq)
        except ImportError:
            try:
                import fastparquet  # type: ignore
                return "fastparquet", fastparquet
            except ImportError:
                return None, None

    def _snowflake_connect(self):
        connector = self._snowflake_connector_module()
        if connector is None:
            raise RuntimeError("snowflake.connector not installed")
        user = self.env.get("SNOWFLAKE_USER")
        password = self.env.get("SNOWFLAKE_PASSWORD")
        account = self.env.get("SNOWFLAKE_ACCOUNT")
        authenticator = self.env.get("SNOWFLAKE_AUTHENTICATOR")
        if not user or not account or not (password or authenticator):
            raise RuntimeError("Snowflake environment variables are incomplete")
        connection_kwargs = {
            "user": user,
            "password": password,
            "account": account,
            "warehouse": self.env.get("SNOWFLAKE_WAREHOUSE") or None,
            "database": self.env.get("SNOWFLAKE_DATABASE") or None,
            "schema": self.env.get("SNOWFLAKE_SCHEMA") or None,
            "role": self.env.get("SNOWFLAKE_ROLE") or None,
            "authenticator": authenticator or None,
            "client_session_keep_alive": bool(str(self.env.get("SNOWFLAKE_CLIENT_SESSION_KEEP_ALIVE", "false")).lower() in {"1", "true", "yes", "y", "on"}),
        }
        timeout = DEFAULT_QUERY_TIMEOUT_SECONDS or None
        if timeout:
            connection_kwargs["network_timeout"] = timeout
            connection_kwargs["login_timeout"] = min(timeout, 60)
        return connector.connect(**connection_kwargs)

    def _write_query_results_to_parquet(
        self,
        cursor: Any,
        candidate: dict[str, Any],
        dataset_part_counters: dict[str, int],
        chunk_rows: int,
    ) -> tuple[int | None, list[str], str | None, list[str]]:
        engine_name, _ = self._parquet_support()
        if engine_name is None:
            raise RuntimeError("Neither pyarrow nor fastparquet is installed for parquet output")
        columns = [str(description[0]) for description in (cursor.description or [])]
        total_rows = 0
        output_paths: list[str] = []
        chunk_index = 0
        wrote_any_rows = False
        while True:
            rows = cursor.fetchmany(chunk_rows)
            if not rows:
                break
            wrote_any_rows = True
            frame = pd.DataFrame.from_records(rows, columns=columns)
            total_rows += len(frame.index)
            output_path = self._next_dataset_part_path(candidate, dataset_part_counters, chunk_index=chunk_index)
            frame.to_parquet(output_path, index=False, engine=engine_name)
            output_paths.append(str(output_path))
            chunk_index += 1
        if not wrote_any_rows:
            output_path = self._next_dataset_part_path(candidate, dataset_part_counters)
            pd.DataFrame(columns=columns).to_parquet(output_path, index=False, engine=engine_name)
            output_paths.append(str(output_path))
        return total_rows, columns, f"{engine_name}_partitioned", output_paths

    def resolve_snowflake_queries(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        log_status("Preparing Snowflake query output directories...")
        chunk_rows = int(self.env.get("TABLEAU_PARSER_SNOWFLAKE_CHUNK_ROWS", str(DEFAULT_SNOWFLAKE_CHUNK_ROWS)))
        connector = self._snowflake_connector_module()
        parquet_engine, _ = self._parquet_support()
        self._prepare_query_output_dirs(candidates)
        dataset_part_counters: dict[str, int] = {}
        base_rows: list[dict[str, Any]] = []
        for candidate in candidates:
            query = self._query_text(candidate)
            executable, reason = self._is_likely_executable_sql(query)
            datasource_part = self._safe_filename(candidate.get("datasource_name"))
            directory = self._query_output_root() / datasource_part
            base_rows.append({
                **candidate,
                "snowflake_execution_attempted": False,
                "snowflake_execution_status": "skipped",
                "snowflake_execution_reason": reason,
                "snowflake_row_count": None,
                "snowflake_result_columns": None,
                "snowflake_parquet_path": str(directory),
                "snowflake_parquet_name": directory.name,
                "snowflake_parquet_engine": parquet_engine or "unavailable",
                "snowflake_error": None,
                "snowflake_parquet_files": "",
            })
        if not base_rows:
            return []
        if connector is None:
            for row in base_rows:
                if row["snowflake_execution_reason"] == "ok":
                    row["snowflake_execution_reason"] = "snowflake_connector_not_installed"
            log_status("Skipping Snowflake execution because snowflake.connector is not installed.")
            LOG.info("snowflake.connector not installed; Snowflake query execution skipped.")
            return base_rows
        if parquet_engine is None:
            for row in base_rows:
                if row["snowflake_execution_reason"] == "ok":
                    row["snowflake_execution_reason"] = "parquet_dependency_not_installed"
            log_status("Skipping Snowflake execution because no parquet engine is available.")
            LOG.warning("No parquet engine available; Snowflake query execution skipped.")
            return base_rows
        try:
            log_status("Connecting to Snowflake...")
            connection = self._snowflake_connect()
        except Exception as exc:
            for row in base_rows:
                if row["snowflake_execution_reason"] == "ok":
                    row["snowflake_execution_reason"] = "snowflake_not_configured"
                    row["snowflake_error"] = self._truncate_error(exc)
            log_status("Skipping Snowflake execution because credentials or connection failed.")
            LOG.info("Snowflake query execution skipped: %s", exc)
            return base_rows
        try:
            for row in base_rows:
                query = self._query_text(row)
                executable, reason = self._is_likely_executable_sql(query)
                row["snowflake_execution_reason"] = reason
                if not executable:
                    continue
                ds_name = row.get("datasource_name") or "Unnamed Data Source"
                relation_name = row.get("relation_name") or "query"
                log_status(f"Executing Snowflake query for {ds_name} · {relation_name}...")
                row["snowflake_execution_attempted"] = True
                cursor = connection.cursor()
                try:
                    LOG.info("Executing Snowflake query for datasource=%s relation=%s", row.get("datasource_name"), row.get("relation_name"))
                    cursor.execute(query)
                    log_status(f"Writing parquet results for {ds_name} · {relation_name}...")
                    row_count, columns, parquet_mode, output_paths = self._write_query_results_to_parquet(
                        cursor,
                        row,
                        dataset_part_counters,
                        chunk_rows=chunk_rows,
                    )
                    row["snowflake_execution_status"] = "success"
                    row["snowflake_execution_reason"] = "executed"
                    row["snowflake_row_count"] = row_count
                    row["snowflake_result_columns"] = ", ".join(columns)
                    row["snowflake_parquet_engine"] = parquet_mode or row["snowflake_parquet_engine"]
                    row["snowflake_parquet_path"] = output_paths[0] if len(output_paths) == 1 else str(Path(output_paths[0]).parent)
                    row["snowflake_parquet_name"] = Path(row["snowflake_parquet_path"]).name
                    row["snowflake_parquet_files"] = "\n".join(output_paths)
                    log_status(f"Saved {row_count} Snowflake rows for {ds_name} · {relation_name}.")
                except Exception as exc:
                    row["snowflake_execution_status"] = "failed"
                    row["snowflake_error"] = self._truncate_error(exc)
                    log_status(f"Snowflake query failed for {ds_name} · {relation_name}.")
                    LOG.warning("Snowflake query failed for datasource=%s relation=%s: %s", row.get("datasource_name"), row.get("relation_name"), exc)
                finally:
                    cursor.close()
        finally:
            log_status("Closing Snowflake connection...")
            connection.close()
        return base_rows

    def extract_all_fields(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for datasource in self._iter_tag(self.root, "datasource"):
            if datasource.attrib.get("name") == "Parameters":
                continue
            ds_name = self.datasource_label(datasource)
            ds_internal = datasource.attrib.get("name")
            for column in self._iter_tag(datasource, "column"):
                calculation = self._first_child(column, "calculation")
                formula = ""
                if calculation is not None:
                    formula = calculation.attrib.get("formula") or calculation.text or ""
                field_name = self._display_name(column.attrib.get("caption") or column.attrib.get("name"))
                role = (column.attrib.get("role") or "").lower()
                rows.append({
                    "datasource_name": ds_name,
                    "datasource_internal_name": ds_internal,
                    "field_name": field_name,
                    "field_caption": column.attrib.get("caption"),
                    "field_internal_name": column.attrib.get("name"),
                    "field_role": column.attrib.get("role"),
                    "field_datatype": column.attrib.get("datatype"),
                    "field_type": column.attrib.get("type"),
                    "is_calculated": calculation is not None,
                    "is_dimension": role == "dimension",
                    "is_metric": role == "measure",
                    "raw_formula": formula or None,
                })
        return self._dedupe(rows, ("datasource_name", "field_internal_name", "field_name"))

    def get_fields_for_datasource(self, datasource_name: str) -> list[dict[str, Any]]:
        return [row for row in self.extract_all_fields() if row["datasource_name"] == datasource_name]

    def get_calculations_for_datasource(self, datasource_name: str) -> list[dict[str, Any]]:
        return [row for row in self.extract_raw_calculations() if row["datasource_name"] == datasource_name]

    def get_dimensions_for_datasource(self, datasource_name: str) -> list[dict[str, Any]]:
        return [row for row in self.get_fields_for_datasource(datasource_name) if row.get("is_dimension")]

    def get_metrics_for_datasource(self, datasource_name: str) -> list[dict[str, Any]]:
        return [row for row in self.get_fields_for_datasource(datasource_name) if row.get("is_metric")]

    def get_aliases_for_datasource(self, datasource_name: str) -> list[dict[str, Any]]:
        return [row for row in self.extract_alias_mapping() if row["datasource_name"] == datasource_name]

    @staticmethod
    def _infer_dataset_types(
        inventory_row: dict[str, Any],
        local_assets: list[dict[str, Any]],
        query_rows: list[dict[str, Any]],
    ) -> list[str]:
        types: list[str] = []
        connection_class = (inventory_row.get("connection_class") or "").lower()
        filename = (inventory_row.get("filename") or "").lower()
        ds_name = inventory_row.get("datasource_name") or ""

        if inventory_row.get("is_inline") == "true" and not inventory_row.get("requires_tableau_server"):
            types.append("local_embedded")
        if inventory_row.get("requires_tableau_server"):
            types.append("published_extract" if inventory_row.get("is_inline") == "false" else "server_resolved")

        ext = os.path.splitext(filename)[1]
        if ext in {".hyper", ".tde"} or connection_class in {"hyper", "dataengine"}:
            types.append("hyper_extract")
        if ext in {".xlsx", ".xls"} or connection_class in {"excel-direct", "excel"}:
            types.append("excel")
        if connection_class in {"google-sheets", "googlesheets"}:
            types.append("google_sheets")
        if connection_class == "snowflake":
            types.append("snowflake_live")

        for asset in local_assets:
            if asset.get("datasource_name") != ds_name:
                continue
            asset_ext = (asset.get("asset_extension") or "").lower()
            if asset_ext in {"hyper", "tde"}:
                types.append("hyper_extract")
            elif asset_ext in {"xlsx", "xls"}:
                types.append("excel")
            elif asset_ext == "csv":
                types.append("csv")

        for query_row in query_rows:
            if query_row.get("datasource_name") != ds_name:
                continue
            if query_row.get("snowflake_execution_status") == "success":
                types.append("snowflake_parquet")
            elif query_row.get("has_hyper_or_extract"):
                types.append("extract")

        return sorted(set(types)) or ["unknown"]

    @staticmethod
    def preview_parquet_records(parquet_path: str | Path, limit: int = 10) -> dict[str, Any]:
        path = Path(parquet_path)
        if not path.exists():
            return {"path": str(path), "record_count": 0, "columns": [], "preview_rows": [], "error": "file_not_found"}
        try:
            log_status(f"Loading parquet preview from {path.name}...")
            frame = pd.read_parquet(path)
            preview_slice = frame.head(limit)
            preview = sanitize_for_json(preview_slice.where(pd.notnull(preview_slice), None).to_dict(orient="records"))
            return sanitize_for_json({
                "path": str(path),
                "record_count": int(len(frame)),
                "columns": [str(column) for column in frame.columns],
                "preview_rows": preview,
            })
        except Exception as exc:
            return {"path": str(path), "record_count": 0, "columns": [], "preview_rows": [], "error": str(exc)}

    def _collect_extraction_context(self) -> dict[str, Any]:
        log_status("Building datasource inventory from workbook XML...")
        inventory = self.extract_datasource_inventory()
        log_status("Extracting field alias mappings...")
        aliases = self.extract_alias_mapping()
        log_status("Collecting raw calculation formulas...")
        calculations = self.extract_raw_calculations()
        log_status("Scanning published datasource references...")
        published = self.extract_published_sources()
        log_status("Building local asset manifest...")
        local_assets = self.extract_local_data_manifest()
        log_status("Reading Snowflake connection metadata...")
        snowflake = self.extract_snowflake_connections()
        log_status("Extracting SQL query candidates from datasource relations...")
        query_candidates = self.extract_sql_query_candidates()
        tableau_resolved = self.resolve_tableau_server_queries(query_candidates)
        execution_inputs = tableau_resolved or query_candidates
        snowflake_results = self.resolve_snowflake_queries(execution_inputs)
        query_summary = snowflake_results or execution_inputs
        return {
            "inventory": inventory,
            "aliases": aliases,
            "calculations": calculations,
            "published": published,
            "local_assets": local_assets,
            "snowflake": snowflake,
            "query_candidates": query_candidates,
            "tableau_resolved": tableau_resolved,
            "execution_inputs": execution_inputs,
            "snowflake_results": snowflake_results,
            "query_summary": query_summary,
        }

    def build_datasource_catalog(self, context: dict[str, Any] | None = None) -> dict[str, Any]:
        ctx = context or self._collect_extraction_context()
        log_status("Extracting all workbook fields and roles...")
        inventory = ctx["inventory"]
        aliases = ctx["aliases"]
        calculations = ctx["calculations"]
        local_assets = ctx["local_assets"]
        query_summary = ctx["query_summary"]

        inventory_by_name = {row["datasource_name"]: row for row in inventory}
        calculations_by_ds: dict[str, list[dict[str, Any]]] = {}
        fields_by_ds: dict[str, list[dict[str, Any]]] = {}
        fields = self.extract_all_fields()
        aliases_by_ds: dict[str, list[dict[str, Any]]] = {}
        queries_by_ds: dict[str, list[dict[str, Any]]] = {}
        datasets_by_ds: dict[str, list[dict[str, Any]]] = {}

        for row in calculations:
            calculations_by_ds.setdefault(row["datasource_name"], []).append(row)
        for row in fields:
            fields_by_ds.setdefault(row["datasource_name"], []).append(row)
        for row in aliases:
            aliases_by_ds.setdefault(row["datasource_name"], []).append(row)
        for row in query_summary:
            queries_by_ds.setdefault(row["datasource_name"], []).append(row)

        for row in query_summary:
            ds_name = row.get("datasource_name") or "Unknown"
            parquet_path = row.get("snowflake_parquet_path")
            dataset_entry = {
                "relation_name": row.get("relation_name"),
                "relation_type": row.get("relation_type"),
                "query_or_relation": row.get("query_or_relation") or row.get("resolved_query"),
                "resolution_status": row.get("resolution_result") or row.get("resolution_status"),
                "snowflake_execution_status": row.get("snowflake_execution_status"),
                "snowflake_row_count": row.get("snowflake_row_count"),
                "parquet_path": parquet_path,
                "parquet_files": row.get("snowflake_parquet_files"),
            }
            if parquet_path:
                dataset_entry.update(self.preview_parquet_records(parquet_path, limit=10))
            datasets_by_ds.setdefault(ds_name, []).append(sanitize_for_json(dataset_entry))

        log_status("Summarizing datasource counts and drill-down metadata...")
        datasource_names = sorted(
            name for name in (
                set(inventory_by_name)
                | set(calculations_by_ds)
                | set(fields_by_ds)
                | set(queries_by_ds)
            )
            if name != "Parameters"
        )

        datasources: list[dict[str, Any]] = []
        parsed_dataset_count = 0
        for ds_name in datasource_names:
            inv = inventory_by_name.get(ds_name, {"datasource_name": ds_name})
            ds_fields = fields_by_ds.get(ds_name, [])
            ds_calcs = calculations_by_ds.get(ds_name, [])
            ds_datasets = datasets_by_ds.get(ds_name, [])
            raw_fields = [row for row in ds_fields if not row.get("is_calculated")]
            calculated_fields = [row for row in ds_fields if row.get("is_calculated")]
            dimensions = [row for row in ds_fields if row.get("is_dimension")]
            metrics = [row for row in ds_fields if row.get("is_metric")]
            successful_datasets = [
                item for item in ds_datasets
                if item.get("snowflake_execution_status") == "success" or item.get("record_count")
            ]
            parsed_dataset_count += len(successful_datasets)

            datasources.append({
                "datasource_name": ds_name,
                "datasource_internal_name": inv.get("datasource_internal_name"),
                "connection_class": inv.get("connection_class"),
                "dataset_types": self._infer_dataset_types(inv, local_assets, query_summary),
                "requires_tableau_server": bool(inv.get("requires_tableau_server")),
                "counts": {
                    "datasets_parsed": len(successful_datasets),
                    "datasets_total": len(ds_datasets),
                    "calculations": len(ds_calcs),
                    "metrics": len(metrics),
                    "dimensions": len(dimensions),
                    "raw_fields": len(raw_fields),
                    "calculated_fields": len(calculated_fields),
                    "aliases": len(aliases_by_ds.get(ds_name, [])),
                },
                "fields": ds_fields,
                "calculations": ds_calcs,
                "aliases": aliases_by_ds.get(ds_name, []),
                "queries": queries_by_ds.get(ds_name, []),
                "datasets": ds_datasets,
                "local_assets": [row for row in local_assets if row.get("datasource_name") == ds_name],
            })

        summary = self.workbook_summary_rows()[0]
        summary["datasets_parsed_successfully"] = parsed_dataset_count
        summary["datasource_count"] = len(datasources)
        summary["calculation_count"] = len(calculations)

        return sanitize_for_json({
            "summary": summary,
            "datasources": datasources,
        })

    def write_catalog_json(self, output_path: str | Path, context: dict[str, Any] | None = None) -> Path:
        output_path = Path(output_path).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        catalog = self.build_datasource_catalog(context=context)
        output_path.write_text(dumps_json_safe(catalog, indent=2), encoding="utf-8")
        return output_path

    def run_full_extraction(self) -> tuple[dict[str, pd.DataFrame], dict[str, Any], dict[str, Any]]:
        context = self._collect_extraction_context()
        log_status("Formatting parser output frames...")
        frames = self.build_output_frames(context=context)
        log_status("Building datasource catalog summary...")
        catalog = self.build_datasource_catalog(context=context)
        return frames, catalog, context

    def workbook_summary_rows(self) -> list[dict[str, Any]]:
        defaults = self._tableau_env_defaults()
        return [{
            "workbook_path": str(self.workbook_path),
            "workbook_file_name": self.workbook_path.name,
            "input_type": self.workbook_path.suffix.lower(),
            "twb_path": str(self.payload.twb_path),
            "twbx_extracted_dir": str(self.payload.extracted_dir) if self.payload.extracted_dir else None,
            "packaged_file_count": len(self.payload.package_files),
            "worksheet_count": sum(1 for _ in self._iter_tag(self.root, "worksheet")),
            "dashboard_count": sum(1 for _ in self._iter_tag(self.root, "dashboard")),
            "datasource_count": len(self.extract_datasource_inventory()),
            "calculation_count": len(self.extract_raw_calculations()),
            "tableau_server_configured": bool(defaults["server_site_url"] and defaults["pat_name"] and defaults["pat_token"]),
            "tableau_server_url": defaults["server_site_url"],
            "tableau_pat_name": defaults["pat_name"],
            "tableau_pat_token_masked": self._masked_secret(defaults["pat_token"]),
            "snowflake_configured": bool(self.env.get("SNOWFLAKE_ACCOUNT") and self.env.get("SNOWFLAKE_USER")),
            "snowflake_account": self.env.get("SNOWFLAKE_ACCOUNT", ""),
            "snowflake_user": self.env.get("SNOWFLAKE_USER", ""),
            "snowflake_chunk_rows": int(self.env.get("TABLEAU_PARSER_SNOWFLAKE_CHUNK_ROWS", str(DEFAULT_SNOWFLAKE_CHUNK_ROWS))),
            "query_output_dir": str(self._query_output_root()),
        }]

    def build_output_frames(self, context: dict[str, Any] | None = None) -> dict[str, pd.DataFrame]:
        ctx = context or self._collect_extraction_context()
        inventory = ctx["inventory"]
        aliases = ctx["aliases"]
        calculations = ctx["calculations"]
        published = ctx["published"]
        local_assets = ctx["local_assets"]
        snowflake = ctx["snowflake"]
        query_summary = ctx["query_summary"]
        execution_tracking = ctx["snowflake_results"]
        frames = {
            "Workbook Summary": pd.DataFrame(self.workbook_summary_rows()),
            "Datasource Inventory": pd.DataFrame(inventory),
            "Alias Mapping": pd.DataFrame(aliases),
            "Raw Calculations": pd.DataFrame(calculations),
            "Connection Detail": pd.DataFrame(snowflake),
            "Published Sources": pd.DataFrame(published),
            "Local Assets": pd.DataFrame(local_assets),
            "Query Summary": pd.DataFrame(query_summary),
            "Snowflake Query Runs": pd.DataFrame(execution_tracking),
        }
        return {name: (frame if not frame.empty else pd.DataFrame([{"status": "No rows detected"}])) for name, frame in frames.items()}

    def write_excel(self, output_path: str | Path | None = None, context: dict[str, Any] | None = None) -> Path:
        output_path = Path(output_path) if output_path else self.workbook_path.with_name(f"{self.workbook_path.stem}_tableau_parser_output.xlsx")
        output_path = output_path.expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        frames = self.build_output_frames(context=context)
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            for sheet_name, frame in frames.items():
                safe_sheet_name = sheet_name[:31]
                frame.to_excel(writer, sheet_name=safe_sheet_name, index=False)
                worksheet = writer.sheets[safe_sheet_name]
                worksheet.freeze_panes = "A2"
                for column_cells in worksheet.columns:
                    header = str(column_cells[0].value or "")
                    width = min(max(len(header) + 2, 16), 52)
                    worksheet.column_dimensions[column_cells[0].column_letter].width = width
        return output_path


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")


def parse_tableau_workbook(workbook_path: str | Path, output_excel_path: str | Path | None = None, env_path: str | Path | None = None) -> Path:
    parser = TableauWorkbookParser(workbook_path=workbook_path, env_path=env_path)
    return parser.write_excel(output_excel_path)


def run_dataset_extraction(
    workbook_path: str | Path,
    output_dir: str | Path,
    *,
    env_path: str | Path | None = None,
    query_output_subdir: str = "datasets",
) -> dict[str, Any]:
    """
    Parse datasource metadata, optionally resolve Tableau Server queries and Snowflake
    datasets, and persist Excel + JSON catalog artifacts under ``output_dir``.
    """
    workbook_path = Path(workbook_path).expanduser().resolve()
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_env = Path(env_path).expanduser().resolve() if env_path else get_default_env_path()
    query_root = output_dir / query_output_subdir
    os.environ["TABLEAU_PARSER_QUERY_OUTPUT_DIR"] = str(query_root)

    log_status("Initializing Tableau workbook parser...")
    parser = TableauWorkbookParser(workbook_path=workbook_path, env_path=resolved_env)
    excel_path = output_dir / f"{workbook_path.stem}_tableau_parser_output.xlsx"
    catalog_path = output_dir / f"{workbook_path.stem}_datasource_catalog.json"
    frames, catalog, _context = parser.run_full_extraction()
    log_status("Writing Excel audit workbook...")
    with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
        for sheet_name, frame in frames.items():
            safe_sheet_name = sheet_name[:31]
            frame.to_excel(writer, sheet_name=safe_sheet_name, index=False)
            worksheet = writer.sheets[safe_sheet_name]
            worksheet.freeze_panes = "A2"
            for column_cells in worksheet.columns:
                header = str(column_cells[0].value or "")
                width = min(max(len(header) + 2, 16), 52)
                worksheet.column_dimensions[column_cells[0].column_letter].width = width
    log_status("Writing datasource catalog JSON...")
    catalog_path.write_text(dumps_json_safe(catalog, indent=2), encoding="utf-8")
    log_status("Dataset extraction complete.")
    return {
        "workbook_path": str(workbook_path),
        "excel_path": str(excel_path),
        "catalog_path": str(catalog_path),
        "query_output_dir": str(query_root),
        "catalog": catalog,
    }


def load_datasource_catalog(catalog_path: str | Path) -> dict[str, Any]:
    return json.loads(Path(catalog_path).read_text(encoding="utf-8"))


def get_datasource_from_catalog(catalog: dict[str, Any], datasource_name: str) -> dict[str, Any] | None:
    for item in catalog.get("datasources", []):
        if item.get("datasource_name") == datasource_name:
            return item
    return None


def resolve_column_alias(
    catalog: dict[str, Any],
    datasource_name: str,
    name_or_alias: str,
) -> dict[str, Any] | None:
    datasource = get_datasource_from_catalog(catalog, datasource_name)
    if not datasource:
        return None
    needle = (name_or_alias or "").strip().lower()
    for field in datasource.get("fields", []):
        candidates = [
            field.get("field_name"),
            field.get("field_caption"),
            field.get("field_internal_name"),
        ]
        if any(str(value or "").strip().lower() == needle for value in candidates):
            return field
    for alias_row in datasource.get("aliases", []):
        candidates = [
            alias_row.get("dataset_original_name"),
            alias_row.get("dataset_alias_name"),
        ]
        if any(str(value or "").strip().lower() == needle for value in candidates):
            return alias_row
    return None


def list_fields(
    catalog: dict[str, Any],
    datasource_name: str,
    *,
    calculated: bool | None = None,
    role: str | None = None,
) -> list[dict[str, Any]]:
    datasource = get_datasource_from_catalog(catalog, datasource_name)
    if not datasource:
        return []
    rows = datasource.get("fields", [])
    if calculated is True:
        rows = [row for row in rows if row.get("is_calculated")]
    elif calculated is False:
        rows = [row for row in rows if not row.get("is_calculated")]
    if role:
        role_lower = role.lower()
        if role_lower in {"dimension", "dimensions"}:
            rows = [row for row in rows if row.get("is_dimension")]
        elif role_lower in {"measure", "metric", "metrics"}:
            rows = [row for row in rows if row.get("is_metric")]
    return rows


def list_calculations(catalog: dict[str, Any], datasource_name: str) -> list[dict[str, Any]]:
    datasource = get_datasource_from_catalog(catalog, datasource_name)
    return list(datasource.get("calculations", [])) if datasource else []


def list_metrics(catalog: dict[str, Any], datasource_name: str) -> list[dict[str, Any]]:
    return list_fields(catalog, datasource_name, role="metric")


def list_dimensions(catalog: dict[str, Any], datasource_name: str) -> list[dict[str, Any]]:
    return list_fields(catalog, datasource_name, role="dimension")

# ==============================
# Notebook / module configuration
# Edit these variables directly in a notebook cell or before running this module.
# ==============================

if __name__ == "__main__":
    workbook_path = "Travel & Entertainment Expense Dashboard.twb"
    env_file = ".env"
    output_excel = "tableau_workbook_audit_v2.xlsx"
    log_level = "INFO"
    query_output_dir = "tableau_query_results"
    snowflake_chunk_rows = 50000

    os.environ.setdefault("TABLEAU_PARSER_QUERY_OUTPUT_DIR", str(query_output_dir))
    os.environ.setdefault("TABLEAU_PARSER_SNOWFLAKE_CHUNK_ROWS", str(snowflake_chunk_rows))

    configure_logging(log_level)
    result = parse_tableau_workbook(
        workbook_path=workbook_path,
        output_excel_path=output_excel,
        env_path=env_file,
    )
    print(f"Excel workbook created: {result}")