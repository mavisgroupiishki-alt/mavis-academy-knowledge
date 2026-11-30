import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("bitrix_schema_sync", ROOT / "scripts" / "sync_bitrix_crm_schema.py")
bitrix_sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bitrix_sync)


class BitrixCrmSchemaSyncTests(unittest.TestCase):
    def test_workflow_stages_untracked_snapshots_before_commit(self):
        workflow = (ROOT / ".github" / "workflows" / "bitrix-crm-schema-sync.yml").read_text(encoding="utf-8")
        self.assertIn("git status --porcelain", workflow)

    def test_rejects_any_webhook_except_the_mavis_portal(self):
        self.assertEqual(
            bitrix_sync.normalise_webhook_url("https://mavisgroup.bitrix24.by/rest/12/read-only-token/"),
            "https://mavisgroup.bitrix24.by/rest/12/read-only-token",
        )
        with self.assertRaises(ValueError):
            bitrix_sync.normalise_webhook_url("https://example.com/rest/12/token")

    def test_renders_fields_without_client_data(self):
        rendered = bitrix_sync.markdown_fields(
            {
                "UF_CRM_TEST": {
                    "title": "Тип клиента",
                    "type": "enumeration",
                    "isMultiple": False,
                    "isRequired": True,
                    "items": [{"VALUE": "Новый"}, {"VALUE": "Действующий"}],
                }
            }
        )
        self.assertIn("| UF_CRM_TEST | Тип клиента | enumeration | нет | да | Новый; Действующий |", rendered)
        self.assertNotIn("Компания", rendered)

    def test_writes_only_fields_and_pipelines(self):
        original_root = bitrix_sync.REPO_ROOT
        config = {
            "source": "Bitrix24 · CRM schema",
            "portal": "https://mavisgroup.bitrix24.by",
            "destination": "snapshots",
            "state_file": "state.json",
        }
        responses = {
            "crm.deal.fields": {"TITLE": {"title": "Название", "type": "string"}},
            "crm.dealcategory.list": [{"ID": 20, "NAME": "Реанимация"}],
            "crm.status.list": [
                {"STATUS_ID": "NEW", "NAME": "Новая", "SORT": 10, "SYSTEM": "Y"},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            bitrix_sync.REPO_ROOT = Path(temporary)
            with patch.object(bitrix_sync, "bitrix_call", side_effect=lambda _webhook, method, _params=None: responses[method]):
                first = bitrix_sync.sync(config, "https://mavisgroup.bitrix24.by/rest/12/token/")
                second = bitrix_sync.sync(config, "https://mavisgroup.bitrix24.by/rest/12/token/")
            self.assertEqual(first, {"new": 2, "updated": 0, "unchanged": 0})
            self.assertEqual(second, {"new": 0, "updated": 0, "unchanged": 2})
            state = json.loads((Path(temporary) / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(set(state["documents"]), {"fields", "pipelines"})
            snapshots = sorted((Path(temporary) / "snapshots").glob("*.md"))
            self.assertEqual(len(snapshots), 2)
            self.assertTrue(all("visibility: assistant_only" in file.read_text(encoding="utf-8") for file in snapshots))
        bitrix_sync.REPO_ROOT = original_root


if __name__ == "__main__":
    unittest.main()
