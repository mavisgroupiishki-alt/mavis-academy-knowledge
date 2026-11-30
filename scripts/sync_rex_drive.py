#!/usr/bin/env python3
"""Synchronise the approved Google Drive folder РЭКС into Mavis Knowledge.

Only content from the configured root folder is read. The script keeps a
manifest with Drive file IDs, revisions and content hashes, so a scheduled run
touches only new or changed files. Files created by this script live in a
separate directory: existing manually curated REX snapshots are never deleted.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "sources" / "rex-drive.json"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
SNAPSHOT_FORMAT_VERSION = "3"
NATIVE_EXPORTS = {
    "application/vnd.google-apps.document": ("text/plain", ".md"),
}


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


def stable_filename(item: dict[str, Any]) -> str:
    raw_name = str(item.get("name") or "")
    suffix = Path(raw_name).suffix.lower()
    if item.get("mimeType", "").startswith("application/vnd.google-apps."):
        suffix = ".md"
    if suffix not in {".md", ".txt", ".pdf", ".docx", ".pptx"}:
        suffix = ".md"
    stem = safe_segment(raw_name[: -len(Path(raw_name).suffix)] if Path(raw_name).suffix else raw_name)
    return f"{stem} — {item['id'][:10]}{suffix if suffix == '.md' else '.md'}"


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def front_matter(item: dict[str, Any], drive_path: str, digest: str) -> str:
    updated = item.get("modifiedTime", "")
    return (
        "---\n"
        "type: external_source_snapshot\n"
        "source: Google Drive · РЭКС\n"
        "visibility: assistant_only\n"
        f"drive_file_id: {item['id']}\n"
        f"drive_mime_type: {item.get('mimeType', '')}\n"
        f"drive_path: {json.dumps(drive_path, ensure_ascii=False)}\n"
        f"source_updated_at: {updated}\n"
        f"content_sha256: {digest}\n"
        "sync_managed: true\n"
        "---\n\n"
    )


def markdown_from_sheet(service: Any, spreadsheet_id: str) -> str:
    payload = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        includeGridData=True,
        fields="properties.title,sheets.properties.title,sheets.data.rowData.values.formattedValue",
    ).execute()
    blocks: list[str] = [f"# {payload.get('properties', {}).get('title', 'Google Sheets')}"]
    for sheet in payload.get("sheets", []):
        title = sheet.get("properties", {}).get("title", "Лист")
        rows = []
        for row in sheet.get("data", [{}])[0].get("rowData", []):
            values = [str(cell.get("formattedValue", "")).replace("|", "\\|").replace("\n", "<br>") for cell in row.get("values", [])]
            while values and not values[-1]:
                values.pop()
            if values:
                rows.append(values)
        blocks.append(f"\n## {title}")
        if not rows:
            blocks.append("_Пустой лист._")
            continue
        width = max(len(row) for row in rows)
        normalised = [row + [""] * (width - len(row)) for row in rows]
        blocks.append("| " + " | ".join(normalised[0]) + " |")
        blocks.append("| " + " | ".join(["---"] * width) + " |")
        blocks.extend("| " + " | ".join(row) + " |" for row in normalised[1:])
    return "\n".join(blocks).strip() + "\n"


def text_from_binary(item: dict[str, Any], content: bytes) -> str:
    mime = item.get("mimeType", "")
    if mime == "application/pdf":
        from pypdf import PdfReader

        return "\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages).strip() + "\n"
    if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        from docx import Document

        document = Document(io.BytesIO(content))
        parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                values = [cell.text.strip().replace("|", "\\|").replace("\n", "<br>") for cell in row.cells]
                parts.append("| " + " | ".join(values) + " |")
        return "\n\n".join(parts).strip() + "\n"
    if mime == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        from pptx import Presentation

        presentation = Presentation(io.BytesIO(content))
        slides = []
        for index, slide in enumerate(presentation.slides, 1):
            text = [shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False) and shape.text.strip()]
            slides.append(f"## Слайд {index}\n" + "\n".join(text))
        return "\n\n".join(slides).strip() + "\n"
    return content.decode("utf-8", errors="replace").strip() + "\n"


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


def list_folder(drive: Any, folder_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    page_token = None
    fields = "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,shortcutDetails(targetId,targetMimeType))"
    while True:
        response = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields=fields,
            orderBy="folder,name",
            pageToken=page_token,
            pageSize=1000,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        result.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return result


def walk_folder(drive: Any, folder_id: str, prefix: str, accepted: set[str]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for item in list_folder(drive, folder_id):
        path = "/".join(part for part in [prefix, safe_segment(item.get("name", ""))] if part)
        if item.get("mimeType") == FOLDER_MIME:
            files.extend(walk_folder(drive, item["id"], path, accepted))
        elif item.get("mimeType") != SHORTCUT_MIME and item.get("mimeType") in accepted:
            item["drive_path"] = path
            files.append(item)
    return files


def download_text(drive: Any, sheets: Any, item: dict[str, Any]) -> str:
    mime = item.get("mimeType", "")
    if mime == "application/vnd.google-apps.spreadsheet":
        return markdown_from_sheet(sheets, item["id"])
    if mime in NATIVE_EXPORTS:
        export_mime, _ = NATIVE_EXPORTS[mime]
        payload = drive.files().export(fileId=item["id"], mimeType=export_mime).execute()
        return payload.decode("utf-8", errors="replace").strip() + "\n"
    if mime == "application/vnd.google-apps.presentation":
        payload = drive.files().export(
            fileId=item["id"],
            mimeType="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ).execute()
        return text_from_binary({**item, "mimeType": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}, payload)
    payload = drive.files().get_media(fileId=item["id"], supportsAllDrives=True).execute()
    return text_from_binary(item, payload)


def sync(config: dict[str, Any], secret_json: str, dry_run: bool = False) -> dict[str, int]:
    destination = REPO_ROOT / config["destination"]
    manifest_path = REPO_ROOT / config["state_file"]
    previous = load_json(manifest_path, {"files": {}}).get("files", {})
    drive, sheets = google_services(secret_json)
    current_items = walk_folder(drive, config["folder_id"], "РЭКС", set(config["include_mime_types"]))
    current = {item["id"]: item for item in current_items}
    next_files: dict[str, Any] = {}
    counts = {"new": 0, "updated": 0, "unchanged": 0, "deleted": 0, "skipped": 0}

    for file_id, item in current.items():
        record = previous.get(file_id, {})
        fingerprint = f"v{SNAPSHOT_FORMAT_VERSION}:{item.get('modifiedTime', '')}:{item.get('md5Checksum', '')}:{item.get('name', '')}:{item.get('drive_path', '')}"
        target = destination / Path(item["drive_path"]).parent / stable_filename(item)
        old_target = REPO_ROOT / record.get("target", "") if record.get("target") else None
        if record.get("fingerprint") == fingerprint and old_target and old_target.is_file():
            # Keep the committed manifest byte-for-byte stable when the source
            # did not change. Otherwise each scheduled check would create an
            # empty Git commit merely because a "seen" timestamp changed.
            next_files[file_id] = record
            counts["unchanged"] += 1
            continue
        try:
            content = download_text(drive, sheets, item)
        except Exception as error:  # preserve last verified snapshot and report the file in the manifest
            # Do not save the new fingerprint after a failed read: otherwise a
            # transient Drive/API error would mark an out-of-date snapshot as
            # current and prevent the next scheduled run from retrying it.
            next_files[file_id] = {
                **record,
                "error": str(error),
                "seen_at": datetime.now(timezone.utc).isoformat(),
            }
            counts["skipped"] += 1
            continue
        # Preserve the source wording while removing invisible trailing spaces
        # that would create noisy repository diffs on every import.
        content = "\n".join(line.rstrip() for line in content.splitlines()).strip() + "\n"
        digest = sha256_bytes(content.encode("utf-8"))
        relative_target = target.relative_to(REPO_ROOT).as_posix()
        rendered = front_matter(item, item["drive_path"], digest) + f"# {item.get('name', 'Без названия')}\n\n" + content
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8")
            if old_target and old_target != target and old_target.is_file():
                old_target.unlink()
        next_files[file_id] = {
            "name": item.get("name", ""),
            "mime_type": item.get("mimeType", ""),
            "drive_path": item["drive_path"],
            "modified_time": item.get("modifiedTime", ""),
            "fingerprint": fingerprint,
            "sha256": digest,
            "target": relative_target,
            "seen_at": datetime.now(timezone.utc).isoformat(),
        }
        counts["updated" if record else "new"] += 1

    for file_id, record in previous.items():
        if file_id in current:
            continue
        old_target = REPO_ROOT / record.get("target", "")
        if old_target.is_file() and not dry_run:
            old_target.unlink()
        counts["deleted"] += 1

    if not dry_run and any(counts[key] for key in ("new", "updated", "deleted", "skipped")):
        write_json(manifest_path, {"source": config["source"], "folder_id": config["folder_id"], "synced_at": datetime.now(timezone.utc).isoformat(), "files": next_files})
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
        result = sync(config, secret, dry_run=args.dry_run)
    except Exception as error:
        print(f"REX sync failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
