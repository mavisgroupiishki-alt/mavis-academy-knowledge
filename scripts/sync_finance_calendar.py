#!/usr/bin/env python3
"""Synchronise the approved payment calendar into context-only Mavis sources.

The original Google Sheet is never changed.  Each included tab becomes a
separate Markdown snapshot for the company context. Raw bank registers and
reconciliation tabs are intentionally excluded from every AI context.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "sources" / "finance-calendar.json"
SNAPSHOT_FORMAT_VERSION = "2"
MAX_SNAPSHOT_CHARS = 900_000
EMAIL_PATTERN = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+?375|8)\s*(?:\(?\d{2}\)?[\s-]*)\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)")


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def safe_segment(value: str) -> str:
    value = re.sub(r"[\\/:*?\"<>|]+", " ", str(value or "")).strip()
    value = re.sub(r"\s+", " ", value).strip(". ")
    return value[:120] or "без названия"


def a1_sheet_reference(title: str) -> str:
    """Quote an A1 tab name without losing a literal apostrophe in its title."""
    return "'" + str(title).replace("'", "''") + "'"


def sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def redact_personal_contacts(value: Any) -> str:
    """Do not send e-mail addresses or phone numbers from finance tabs to the AI."""
    text = str(value or "")
    text = EMAIL_PATTERN.sub("[контакт скрыт]", text)
    return PHONE_PATTERN.sub("[контакт скрыт]", text)


def markdown_from_values(workbook_title: str, sheet_title: str, values: list[list[Any]]) -> str:
    """Preserve displayed values with their spreadsheet coordinates for retrieval."""
    display_title = str(sheet_title).strip()
    lines = [f"# {workbook_title} — {display_title}", "", f"> Лист платёжного календаря: {display_title}", ""]
    for row_index, row in enumerate(values, 1):
        cells = [f"A{row_index}"]
        cells.extend(
            redact_personal_contacts(cell).replace("|", "\\|").replace("\n", "<br>")
            for cell in row
        )
        while len(cells) > 1 and not cells[-1].strip():
            cells.pop()
        if len(cells) > 1:
            lines.append("| " + " | ".join(cells) + " |")
    if len(lines) == 4:
        lines.append("_На листе пока нет значений._")
    return "\n".join(lines).rstrip() + "\n"


def split_markdown(content: str, max_chars: int = MAX_SNAPSHOT_CHARS) -> list[str]:
    """Split only between complete spreadsheet rows; each snapshot stays readable."""
    if len(content) <= max_chars:
        return [content]
    header, *rows = content.splitlines(keepends=True)
    preamble = header + "\n\n"
    parts: list[str] = []
    current = preamble
    for row in rows:
        if len(current) > len(preamble) and len(current) + len(row) > max_chars:
            parts.append(current.rstrip() + "\n")
            current = preamble
        current += row
    if current.strip():
        parts.append(current.rstrip() + "\n")
    return parts


def front_matter(config: dict[str, Any], sheet: dict[str, Any], spreadsheet_modified_at: str, digest: str, part: int, parts_total: int) -> str:
    return (
        "---\n"
        "type: external_source_snapshot\n"
        f"source: {config['source']}\n"
        "visibility: context_only\n"
        f"spreadsheet_id: {config['spreadsheet_id']}\n"
        f"sheet_id: {sheet['sheetId']}\n"
        f"sheet_title: {json.dumps(sheet['title'], ensure_ascii=False)}\n"
        f"source_updated_at: {spreadsheet_modified_at}\n"
        f"content_sha256: {digest}\n"
        f"snapshot_format_version: {SNAPSHOT_FORMAT_VERSION}\n"
        f"snapshot_part: {part}\n"
        f"snapshot_parts_total: {parts_total}\n"
        "sync_managed: true\n"
        "---\n\n"
    )


def google_services(secret_json: str) -> tuple[Any, Any]:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    credentials = service_account.Credentials.from_service_account_info(
        json.loads(secret_json),
        scopes=["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/spreadsheets.readonly"],
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False), build(
        "sheets", "v4", credentials=credentials, cache_discovery=False
    )


def read_spreadsheet(drive: Any, sheets: Any, config: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, list[list[Any]]]]:
    spreadsheet_id = config["spreadsheet_id"]
    drive_meta = drive.files().get(
        fileId=spreadsheet_id,
        fields="id,name,modifiedTime,mimeType",
        supportsAllDrives=True,
    ).execute()
    metadata = sheets.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        includeGridData=False,
        fields="properties.title,sheets.properties(sheetId,title,hidden)",
    ).execute()
    excluded = set(config.get("exclude_sheets", []))
    included = [
        sheet["properties"]
        for sheet in metadata.get("sheets", [])
        if not sheet.get("properties", {}).get("hidden") and sheet.get("properties", {}).get("title") not in excluded
    ]
    # A sheet-only A1 range returns its non-empty used cells and avoids reading
    # the blank tail of a 10k-row payment-calendar tab.
    ranges = [a1_sheet_reference(sheet["title"]) for sheet in included]
    response = sheets.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id,
        ranges=ranges,
        valueRenderOption="FORMATTED_VALUE",
        majorDimension="ROWS",
    ).execute() if ranges else {"valueRanges": []}
    # Google returns valueRanges in the same order as the requested ranges.
    # Do not parse its quoted `range` back into a title: month tabs such as
    # `07'` contain a literal apostrophe, which makes that reverse operation
    # ambiguous and previously produced empty snapshots.
    returned_ranges = response.get("valueRanges", [])
    values_by_title = {
        sheet["title"]: (returned_ranges[index].get("values", []) if index < len(returned_ranges) else [])
        for index, sheet in enumerate(included)
    }
    return drive_meta, included, values_by_title


def sync(config: dict[str, Any], secret_json: str, dry_run: bool = False) -> dict[str, int]:
    destination = REPO_ROOT / config["destination"]
    manifest_path = REPO_ROOT / config["state_file"]
    previous = load_json(manifest_path, {"sheets": {}}).get("sheets", {})
    drive, sheets = google_services(secret_json)
    drive_meta, current_sheets, values_by_title = read_spreadsheet(drive, sheets, config)
    next_sheets: dict[str, Any] = {}
    counts = {"new": 0, "updated": 0, "unchanged": 0, "deleted": 0}
    current_ids = set()

    for sheet in current_sheets:
        sheet_id = str(sheet["sheetId"])
        current_ids.add(sheet_id)
        content = markdown_from_values(drive_meta.get("name", "Платёжный календарь"), sheet["title"], values_by_title[sheet["title"]])
        digest = sha256_text(content)
        record = previous.get(sheet_id, {})
        previous_targets = [REPO_ROOT / target for target in record.get("targets", [])]
        if (
            record.get("snapshot_format_version") == SNAPSHOT_FORMAT_VERSION
            and record.get("sha256") == digest
            and previous_targets
            and all(target.is_file() for target in previous_targets)
        ):
            next_sheets[sheet_id] = record
            counts["unchanged"] += 1
            continue

        chunks = split_markdown(content)
        targets = []
        for index, chunk in enumerate(chunks, 1):
            suffix = "" if len(chunks) == 1 else f" · часть {index}"
            filename = f"{safe_segment(sheet['title'])} — {sheet_id}{suffix}.md"
            target = destination / filename
            rendered = front_matter(config, sheet, drive_meta.get("modifiedTime", ""), digest, index, len(chunks)) + chunk
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(rendered, encoding="utf-8")
            targets.append(target.relative_to(REPO_ROOT).as_posix())
        if not dry_run:
            for old_target in previous_targets:
                if old_target not in [REPO_ROOT / target for target in targets] and old_target.is_file():
                    old_target.unlink()
        next_sheets[sheet_id] = {
            "name": sheet["title"],
            "sha256": digest,
            "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
            "source_updated_at": drive_meta.get("modifiedTime", ""),
            "targets": targets,
        }
        counts["updated" if record else "new"] += 1

    for sheet_id, record in previous.items():
        if sheet_id in current_ids:
            continue
        for target in record.get("targets", []):
            path = REPO_ROOT / target
            if path.is_file() and not dry_run:
                path.unlink()
        counts["deleted"] += 1

    if not dry_run and any(counts[key] for key in ("new", "updated", "deleted")):
        write_json(
            manifest_path,
            {
                "source": config["source"],
                "spreadsheet_id": config["spreadsheet_id"],
                "synced_at": datetime.now(timezone.utc).isoformat(),
                "sheets": next_sheets,
            },
        )
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = load_json(CONFIG_PATH, {})
    secret = os.environ.get("REX_GOOGLE_SERVICE_ACCOUNT", "").strip()
    if not secret:
        print("REX_GOOGLE_SERVICE_ACCOUNT is required", file=sys.stderr)
        return 2
    try:
        print(json.dumps(sync(config, secret, dry_run=args.dry_run), ensure_ascii=False))
        return 0
    except Exception as error:
        print(f"finance calendar sync failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
