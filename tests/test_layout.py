import subprocess
import sys
from typing import get_args, get_type_hints
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class RepositoryLayoutTests(unittest.TestCase):
    def test_application_package_lives_at_repository_root(self):
        package = ROOT / "gtmo"
        self.assertTrue((package / "__init__.py").is_file())
        self.assertTrue((package / "__main__.py").is_file())
        self.assertTrue((package / "engine.py").is_file())
        self.assertTrue((package / "app.py").is_file())
        self.assertTrue((package / "cli.py").is_file())
        self.assertTrue((package / "android.py").is_file())
        self.assertTrue((package / "takeout.py").is_file())
        self.assertFalse((ROOT / "src").exists())

    def test_cli_is_a_separate_adapter_over_the_shared_engine(self):
        from gtmo import cli, engine

        self.assertTrue(callable(cli.main))
        self.assertFalse(hasattr(engine, "main"))
        self.assertTrue(callable(engine.run_pass))
        self.assertTrue(callable(engine.run_android_preview))
        from gtmo import android
        self.assertIs(engine.adb_run, android.adb_run)
        self.assertIs(engine._verify_android_transfer_batch, android._verify_android_transfer_batch)
        from gtmo import tools
        self.assertIs(engine.ExifToolImpl, tools.ExifToolImpl)
        self.assertIs(engine.SevenZipImpl, tools.SevenZipImpl)
        from gtmo import reports
        self.assertIs(engine.write_unified_audit, reports.write_unified_audit)
        self.assertIs(engine.write_metadata_accounting, reports.write_metadata_accounting)
        self.assertIs(engine.write_android_reports, reports.write_android_reports)
        self.assertIs(engine.reconcile_albums, reports.reconcile_albums)
        from gtmo import takeout
        self.assertIs(engine.build_manifest, takeout.build_manifest)
        self.assertIs(engine.write_manifest_files, takeout.write_manifest_files)
        self.assertIs(engine.extract_archives, takeout.extract_archives)
        self.assertIs(engine.RecoveryCheckpoint, takeout.RecoveryCheckpoint)
        self.assertIs(engine.FlattenedAlbumIndex, takeout.FlattenedAlbumIndex)
        self.assertIs(get_type_hints(takeout.build_manifest)["config"], engine.Config)
        self.assertIs(get_type_hints(takeout.extract_archives)["config"], engine.Config)
        self.assertEqual(engine.AUDIT_FILE_NAME, reports.AUDIT_FILE_NAME)
        self.assertEqual(engine.SUMMARY_FILE_NAME, reports.SUMMARY_FILE_NAME)
        self.assertIs(get_type_hints(android._inspect_remote_batch)["plan"], engine.AndroidTransferPlan)
        self.assertIs(get_type_hints(reports.write_android_reports)["plan"], engine.AndroidTransferPlan)
        self.assertIs(get_type_hints(cli.print_android_summary)["plan"], engine.AndroidTransferPlan)
        self.assertIs(get_type_hints(cli.print_repair_summary)["plan"], engine.RepairPlan)
        self.assertIn(engine.SevenZip, get_args(get_type_hints(reports.reconcile_albums)["sevenzip"]))

    def test_adapter_and_domain_modules_import_independently(self):
        commands = (
            "import gtmo.android; import gtmo.engine; import gtmo.reports",
            "import gtmo.takeout; import gtmo.engine",
            "import gtmo.engine; import gtmo.takeout",
            "import gtmo.reports; import gtmo.android; import gtmo.engine",
            "import gtmo.cli; import gtmo.app; import gtmo.engine",
        )
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-c", command],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_development_resources_are_outside_the_package(self):
        self.assertTrue((ROOT / "tests").is_dir())
        self.assertTrue((ROOT / "docs").is_dir())
        self.assertTrue((ROOT / "run.py").is_file())
        self.assertFalse((ROOT / "gtmo.py").exists())
        self.assertFalse((ROOT / "app.py").exists())


if __name__ == "__main__":
    unittest.main()
