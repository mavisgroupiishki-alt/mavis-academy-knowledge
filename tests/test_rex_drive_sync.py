import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("rex_sync", ROOT / "scripts" / "sync_rex_drive.py")
rex_sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rex_sync)


class RexDriveSyncTests(unittest.TestCase):
    def test_config_is_scoped_to_the_rex_root(self):
        config = json.loads((ROOT / "sources" / "rex-drive.json").read_text(encoding="utf-8"))
        self.assertEqual(config["folder_id"], "1EMsLHo6iAIjiKLKVM99GzkGQ_NGm6WRp")
        self.assertEqual(config["destination"], "99 INBOX/РЭКС/Автосинхронизация")

    def test_generated_filename_is_stable_and_safe(self):
        name = rex_sync.stable_filename({"id": "abc123456789", "name": 'Прайс: РЭКС/2026.xlsx', "mimeType": "application/vnd.google-apps.spreadsheet"})
        self.assertEqual(name, "Прайс РЭКС 2026 — abc1234567.md")

    def test_front_matter_keeps_source_identity(self):
        header = rex_sync.front_matter({"id": "drive-id", "mimeType": "text/plain", "modifiedTime": "2026-11-30T00:00:00Z"}, "РЭКС/Регламенты/Тест", "hash")
        self.assertIn("drive_file_id: drive-id", header)
        self.assertIn("sync_managed: true", header)

    def test_failed_update_keeps_old_fingerprint_for_the_next_retry(self):
        original_root = rex_sync.REPO_ROOT
        with tempfile.TemporaryDirectory() as temporary:
            rex_sync.REPO_ROOT = Path(temporary)
            old_target = rex_sync.REPO_ROOT / "snapshots" / "old.md"
            old_target.parent.mkdir(parents=True)
            old_target.write_text("last verified", encoding="utf-8")
            manifest = rex_sync.REPO_ROOT / "state.json"
            manifest.write_text(json.dumps({"files": {"file": {"fingerprint": "old", "target": "snapshots/old.md"}}}), encoding="utf-8")
            config = {
                "source": "test",
                "folder_id": "folder",
                "destination": "snapshots",
                "state_file": "state.json",
                "include_mime_types": ["text/plain"],
            }
            item = {"id": "file", "name": "source.txt", "mimeType": "text/plain", "modifiedTime": "new"}
            with patch.object(rex_sync, "google_services", return_value=(object(), object())), patch.object(rex_sync, "walk_folder", return_value=[{**item, "drive_path": "РЭКС/source.txt"}]), patch.object(rex_sync, "download_text", side_effect=RuntimeError("temporary API error")):
                result = rex_sync.sync(config, "{}")
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(saved["files"]["file"]["fingerprint"], "old")
        rex_sync.REPO_ROOT = original_root

    def test_unchanged_drive_files_do_not_rewrite_the_manifest(self):
        original_root = rex_sync.REPO_ROOT
        with tempfile.TemporaryDirectory() as temporary:
            rex_sync.REPO_ROOT = Path(temporary)
            target = rex_sync.REPO_ROOT / "snapshots" / "source.md"
            target.parent.mkdir(parents=True)
            target.write_text("verified", encoding="utf-8")
            item = {"id": "file", "name": "source.txt", "mimeType": "text/plain", "modifiedTime": "same", "drive_path": "РЭКС/source.txt"}
            fingerprint = f"v{rex_sync.SNAPSHOT_FORMAT_VERSION}:same::source.txt:РЭКС/source.txt"
            original_manifest = {"source": "test", "folder_id": "folder", "synced_at": "original", "files": {"file": {"fingerprint": fingerprint, "target": "snapshots/source.md"}}}
            manifest = rex_sync.REPO_ROOT / "state.json"
            manifest.write_text(json.dumps(original_manifest), encoding="utf-8")
            config = {"source": "test", "folder_id": "folder", "destination": "snapshots", "state_file": "state.json", "include_mime_types": ["text/plain"]}
            with patch.object(rex_sync, "google_services", return_value=(object(), object())), patch.object(rex_sync, "walk_folder", return_value=[item]), patch.object(rex_sync, "download_text") as download:
                result = rex_sync.sync(config, "{}")
            self.assertEqual(result["unchanged"], 1)
            download.assert_not_called()
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), original_manifest)
        rex_sync.REPO_ROOT = original_root


if __name__ == "__main__":
    unittest.main()
