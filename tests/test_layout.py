import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import unittest


class RepositoryLayoutTests(unittest.TestCase):
    def test_application_is_a_src_package(self):
        self.assertTrue((ROOT / "src" / "gtmo" / "__init__.py").is_file())
        self.assertTrue((ROOT / "src" / "gtmo" / "engine.py").is_file())
        self.assertTrue((ROOT / "src" / "gtmo" / "app.py").is_file())

    def test_development_resources_are_outside_the_root(self):
        self.assertTrue((ROOT / "tests").is_dir())
        self.assertTrue((ROOT / "docs").is_dir())
        self.assertFalse((ROOT / "gtmo.py").exists())
        self.assertFalse((ROOT / "app.py").exists())


if __name__ == "__main__":
    unittest.main()
