import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("finance_sync", ROOT / "scripts" / "sync_finance_calendar.py")
finance_sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(finance_sync)


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def execute(self):
        return self.payload


class _Drive:
    def files(self):
        return self

    def get(self, **_kwargs):
        return _Response({"name": "Платёжный календарь 2026", "modifiedTime": "2026-11-30T10:00:00Z"})


class _Values:
    def batchGet(self, **_kwargs):
        return _Response({"valueRanges": [{"range": "'Отчеты'!A1:B2", "values": [["Дата", "Выручка"], ["30.11", "1 350"]]}]})


class _Sheets:
    def spreadsheets(self):
        return self

    def get(self, **_kwargs):
        return _Response({"sheets": [{"properties": {"sheetId": 1, "title": "Отчеты", "hidden": False}}]})

    def values(self):
        return _Values()


class FinanceCalendarSyncTests(unittest.TestCase):
    def test_config_scopes_out_raw_bank_tabs(self):
        config = json.loads((ROOT / "sources" / "finance-calendar.json").read_text(encoding="utf-8"))
        self.assertEqual(config["spreadsheet_id"], "1ZnOCcGjOGB9MjRRG8-cO1js7CoBSXAdBWfHtFnH99Mw")
        self.assertIn("Банк — реестр", config["exclude_sheets"])
        self.assertEqual(config["destination"], "99 INBOX/Финансы/Автосинхронизация")

    def test_markdown_has_coordinates_and_redacts_contacts(self):
        rendered = finance_sync.markdown_from_values("Календарь", "Отчеты", [["Контакт", "Поступление"], ["+375 29 123-45-67", "1 350"]])
        self.assertIn("| A1 | Контакт | Поступление |", rendered)
        self.assertIn("[контакт скрыт]", rendered)
        self.assertNotIn("123-45-67", rendered)

    def test_month_tab_reference_preserves_literal_apostrophe(self):
        self.assertEqual(finance_sync.a1_sheet_reference("07'"), "'07'''")
        self.assertEqual(finance_sync.a1_sheet_reference("11' "), "'11'' '")

    def test_snapshot_is_marked_as_context_only(self):
        rendered = finance_sync.front_matter(
            {"source": "test", "spreadsheet_id": "sheet"},
            {"sheetId": 1, "title": "Отчеты"},
            "2026-11-30T10:00:00Z",
            "digest",
            1,
            1,
        )
        self.assertIn("visibility: context_only", rendered)
        self.assertIn("snapshot_format_version: 2", rendered)

    def test_unchanged_sheet_does_not_rewrite_manifest(self):
        original_root = finance_sync.REPO_ROOT
        config = {
            "source": "test",
            "spreadsheet_id": "sheet",
            "destination": "snapshots",
            "state_file": "state.json",
            "exclude_sheets": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            finance_sync.REPO_ROOT = Path(temporary)
            with patch.object(finance_sync, "google_services", return_value=(_Drive(), _Sheets())):
                first = finance_sync.sync(config, "{}")
                manifest = finance_sync.REPO_ROOT / "state.json"
                first_manifest = manifest.read_text(encoding="utf-8")
                second = finance_sync.sync(config, "{}")
            self.assertEqual(first["new"], 1)
            self.assertEqual(second["unchanged"], 1)
            self.assertEqual(manifest.read_text(encoding="utf-8"), first_manifest)
            self.assertEqual(json.loads(first_manifest)["sheets"]["1"]["snapshot_format_version"], "2")
        finance_sync.REPO_ROOT = original_root


if __name__ == "__main__":
    unittest.main()
