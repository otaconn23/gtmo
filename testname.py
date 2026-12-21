import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ALLOWED_DIRS = {".github", ".git"}
ALLOWED_FILES = {".gitignore", "README.md"}


class NamingRulesTests(unittest.TestCase):
    def test_project_files_use_short_lowercase_names_without_underscores(self):
        for path in ROOT.rglob("*"):
            relative = path.relative_to(ROOT)
            if any(part in {".git", "__pycache__", ".venv", "venv", "build", "dist"} for part in relative.parts):
                continue

            if path.is_dir():
                if relative.parts[0] == ".github":
                    self.assertIn(relative.as_posix(), {".github", ".github/workflows"})
                else:
                    self.assertEqual(len(relative.parts), 1, str(relative))
                    self.assertNotIn(path.name, ALLOWED_DIRS)
                continue

            if path.name in ALLOWED_FILES:
                continue
            if relative.parts[0] == ".github":
                self.assertEqual(relative.parts[0:2], (".github", "workflows"))
            stem = path.stem
            self.assertEqual(stem, stem.lower(), str(relative))
            self.assertNotIn("_", stem, str(relative))
            self.assertLessEqual(len(stem), 8, str(relative))


if __name__ == "__main__":
    unittest.main()
