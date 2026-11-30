#!/usr/bin/env python3
"""Synchronise the current Bitrix24 deal schema through a read-only webhook.

Only field definitions, deal pipelines and stages are requested. The script
never requests or stores deals, companies, contacts, activities, recordings or
any client data. A failed request preserves the last verified schema snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "sources" / "bitrix-crm-schema.json"
SNAPSHOT_FORMAT_VERSION = "1"
WEBHOOK_ENV = "BITRIX_READONLY_WEBHOOK"
ALLOWED_PORTAL_HOSTS = {"mavisgroup.bitrix24.by"}


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalise_webhook_url(value: str) -> str:
    """Accept only the read-only incoming webhook endpoint for the Mavis portal."""
    parsed = urlparse(str(value or "").strip())
    if parsed.scheme != "https" or parsed.netloc.lower() not in ALLOWED_PORTAL_HOSTS:
        raise ValueError("invalid_bitrix_webhook_host")
    if not parsed.path.rstrip("/").startswith("/rest/"):
        raise ValueError("invalid_bitrix_webhook_path")
    if parsed.query or parsed.fragment:
        raise ValueError("invalid_bitrix_webhook_url")
    return value.rstrip("/")


def bitrix_call(webhook_url: str, method: str, params: dict[str, Any] | None = None) -> Any:
    payload = urlencode(params or {}).encode("utf-8")
    request = Request(
        f"{webhook_url}/{method}.json",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Mavis-Knowledge-ReadOnly"},
        method="POST",
    )
    with urlopen(request, timeout=30) as response:
        decoded = json.loads(response.read().decode("utf-8"))
    if decoded.get("error"):
        raise RuntimeError("bitrix_api_error")
    return decoded.get("result", [])


def as_bool(value: Any) -> str:
    return "да" if value in {True, "Y", "y", 1, "1"} else "нет"


def field_options(field: dict[str, Any]) -> str:
    items = field.get("items") or field.get("ITEMS") or []
    if not isinstance(items, list):
        return ""
    labels = [str(item.get("VALUE") or item.get("value") or "").strip() for item in items if isinstance(item, dict)]
    return "; ".join(label for label in labels if label)[:2_000]


def markdown_fields(fields: dict[str, Any]) -> str:
    rows = [
        "# Bitrix24 — текущие поля сделки",
        "",
        "> Автоматический read-only снимок. В нём нет сделок, компаний, контактов или клиентских данных.",
        "",
        "| Код | Название | Тип | Множественное | Обязательное | Варианты |",
        "|---|---|---|---|---|---|",
    ]
    for code, raw in sorted(fields.items(), key=lambda item: (str(item[1].get("title") or item[1].get("listLabel") or ""), item[0])):
        field = raw if isinstance(raw, dict) else {}
        title = str(field.get("title") or field.get("listLabel") or field.get("formLabel") or code).replace("|", "\\|")
        field_type = str(field.get("type") or field.get("userTypeId") or "—").replace("|", "\\|")
        options = field_options(field).replace("|", "\\|")
        rows.append(
            f"| {code} | {title} | {field_type} | {as_bool(field.get('isMultiple'))} | "
            f"{as_bool(field.get('isRequired'))} | {options or '—'} |"
        )
    return "\n".join(rows) + "\n"


def entity_id_for_category(category_id: int) -> str:
    return "DEAL_STAGE" if category_id == 0 else f"DEAL_STAGE_{category_id}"


def markdown_pipelines(categories: list[dict[str, Any]], stages_by_entity: dict[str, list[dict[str, Any]]]) -> str:
    rows = [
        "# Bitrix24 — текущие воронки и стадии сделок",
        "",
        "> Автоматический read-only снимок. Стадии показаны в порядке сортировки Bitrix24.",
        "",
    ]
    all_categories = [{"ID": 0, "NAME": "Продажи (основная воронка)"}] + list(categories)
    seen_ids: set[int] = set()
    for category in all_categories:
        category_id = int(category.get("ID") or 0)
        if category_id in seen_ids:
            continue
        seen_ids.add(category_id)
        name = str(category.get("NAME") or f"Воронка {category_id}")
        entity_id = entity_id_for_category(category_id)
        rows.extend([f"## {name} · ID {category_id}", "", "| Код стадии | Название | Сортировка | Системная |", "|---|---|---:|---|"])
        stages = sorted(stages_by_entity.get(entity_id, []), key=lambda stage: int(stage.get("SORT") or 0))
        if not stages:
            rows.append("| — | Нет доступных стадий | — | — |")
        for stage in stages:
            code = str(stage.get("STATUS_ID") or "—").replace("|", "\\|")
            stage_name = str(stage.get("NAME") or "—").replace("|", "\\|")
            rows.append(f"| {code} | {stage_name} | {stage.get('SORT') or '—'} | {as_bool(stage.get('SYSTEM'))} |")
        rows.append("")
    return "\n".join(rows).rstrip() + "\n"


def front_matter(config: dict[str, Any], kind: str, digest: str, synced_at: str) -> str:
    return (
        "---\n"
        "type: bitrix_crm_schema_snapshot\n"
        f"source: {config['source']}\n"
        "visibility: assistant_only\n"
        f"snapshot_kind: {kind}\n"
        f"snapshot_format_version: {SNAPSHOT_FORMAT_VERSION}\n"
        f"content_sha256: {digest}\n"
        f"source_updated_at: {synced_at}\n"
        "sync_managed: true\n"
        "---\n\n"
    )


def write_snapshot(destination: Path, filename: str, config: dict[str, Any], kind: str, content: str, synced_at: str) -> tuple[str, str]:
    digest = sha256_text(content)
    target = destination / filename
    rendered = front_matter(config, kind, digest, synced_at) + content
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    return target.relative_to(REPO_ROOT).as_posix(), digest


def sync(config: dict[str, Any], webhook_url: str, dry_run: bool = False) -> dict[str, int]:
    webhook = normalise_webhook_url(webhook_url)
    fields = bitrix_call(webhook, "crm.deal.fields")
    categories = bitrix_call(webhook, "crm.dealcategory.list")
    if not isinstance(fields, dict) or not isinstance(categories, list):
        raise RuntimeError("unexpected_bitrix_schema_response")
    stage_entities = [entity_id_for_category(0), *(entity_id_for_category(int(category.get("ID") or 0)) for category in categories if isinstance(category, dict))]
    stages_by_entity = {
        entity_id: bitrix_call(webhook, "crm.status.list", {"filter[ENTITY_ID]": entity_id})
        for entity_id in dict.fromkeys(stage_entities)
    }
    if not all(isinstance(stages, list) for stages in stages_by_entity.values()):
        raise RuntimeError("unexpected_bitrix_stage_response")

    synced_at = datetime.now(timezone.utc).isoformat()
    documents = {
        "fields": ("Поля сделок.md", markdown_fields(fields)),
        "pipelines": ("Воронки и стадии сделок.md", markdown_pipelines(categories, stages_by_entity)),
    }
    state_path = REPO_ROOT / config["state_file"]
    previous = load_json(state_path, {"documents": {}}).get("documents", {})
    next_documents: dict[str, Any] = {}
    counts = {"new": 0, "updated": 0, "unchanged": 0}
    destination = REPO_ROOT / config["destination"]

    for kind, (filename, content) in documents.items():
        digest = sha256_text(content)
        previous_doc = previous.get(kind, {})
        target = destination / filename
        if (
            previous_doc.get("sha256") == digest
            and previous_doc.get("snapshot_format_version") == SNAPSHOT_FORMAT_VERSION
            and target.is_file()
        ):
            next_documents[kind] = previous_doc
            counts["unchanged"] += 1
            continue
        relative_target = target.relative_to(REPO_ROOT).as_posix()
        if not dry_run:
            relative_target, digest = write_snapshot(destination, filename, config, kind, content, synced_at)
        next_documents[kind] = {
            "sha256": digest,
            "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
            "target": relative_target,
            "source_updated_at": synced_at,
        }
        counts["updated" if previous_doc else "new"] += 1

    if not dry_run and any(counts[key] for key in ("new", "updated")):
        write_json(
            state_path,
            {
                "source": config["source"],
                "portal": config["portal"],
                "synced_at": synced_at,
                "documents": next_documents,
            },
        )
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = load_json(CONFIG_PATH, {})
    webhook = os.environ.get(WEBHOOK_ENV, "").strip()
    if not webhook:
        print(f"{WEBHOOK_ENV} is required", file=sys.stderr)
        return 2
    try:
        result = sync(config, webhook, dry_run=args.dry_run)
    except Exception as error:
        print(f"Bitrix CRM schema sync failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
