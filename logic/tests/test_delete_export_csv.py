"""Tests for deleting a listed CSV from the Import CSV dropdown."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ui import AnalyzerState


class TestDeleteExportCsv(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exports = self.root / "exports"
        self.exports.mkdir()
        self.state = AnalyzerState()
        self.addCleanup(self.state.close)
        dirs = patch.object(self.state, "_export_dirs", return_value=[self.exports])
        dirs.start()
        self.addCleanup(dirs.stop)
        self.state.config["games_dir"] = str(self.root)
        self.first = self.exports / "First.CSV"
        self.second = self.exports / "Second.csv"
        self.first.write_text("UID;Note\n1;first\n2;overlap\n")
        self.second.write_text("UID;Note\n2;retained\n3;second\n")

    def test_delete_active_merge_then_last_csv(self):
        self.state.set_export_paths([str(self.first), str(self.second)])
        version = self.state.exports_version()
        result = self.state.delete_export_csv(str(self.first))
        self.assertFalse(self.first.exists())
        self.assertTrue(result["active_changed"])
        self.assertEqual([e["path"] for e in result["exports"]], [str(self.second)])
        self.assertEqual(result["active_export"]["paths"], [str(self.second)])
        self.assertEqual(self.state.active_export.uids, {2, 3})
        self.assertEqual(self.state.active_export.rows_by_uid[2]["Note"], "retained")
        self.assertGreater(result["exp_ver"], version)
        self.assertIsNone(self.state.delete_export_csv(str(self.second))["active_export"])

    def test_delete_inactive_csv_preserves_filter(self):
        self.state.set_export_path(str(self.first))
        active = self.state.active_export
        self.assertFalse(self.state.delete_export_csv(str(self.second))["active_changed"])
        self.assertIs(self.state.active_export, active)

    def test_only_listed_csv_files_can_be_deleted(self):
        outside = self.root / "other.csv"
        html = self.exports / "other.html"
        for path in (outside, html):
            path.write_text("keep")
            with self.assertRaises(ValueError):
                self.state.delete_export_csv(str(path))
            self.assertTrue(path.is_file())

    def test_failed_reload_preserves_file_and_filter(self):
        self.state.set_export_paths([str(self.first), str(self.second)])
        self.second.write_text("Missing UID column")
        active = self.state.active_export
        with self.assertRaises(ValueError):
            self.state.delete_export_csv(str(self.first))
        self.assertTrue(self.first.is_file())
        self.assertIs(self.state.active_export, active)
