import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtual_key_mapper.programs import find_program

NAME = "vkm-test-program"


class ProgramTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for folder in ("repository", "installed"):
            (self.root / folder).mkdir()
            self.program(folder).touch(mode=0o755)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root / "repository")

    def program(self, folder: str) -> Path:
        return self.root / folder / (NAME + (".cmd" if os.name == "nt" else ""))

    def test_the_program_on_path_is_found_and_not_one_in_the_current_folder(self):
        with patch.dict(os.environ, {"PATH": str(self.root / "installed")}):
            found = find_program(NAME)
        self.assertEqual(os.path.normcase(found), os.path.normcase(self.program("installed")))
        with patch.dict(os.environ, {"PATH": str(self.root)}):
            self.assertIsNone(find_program(NAME))

    @unittest.skipUnless(os.name == "nt", "Windows PATH syntax")
    def test_relative_path_entries_are_skipped_and_quoted_ones_read_on_windows(self):
        with patch.dict(os.environ, {"PATH": f'.;;repository;"{self.root / "installed"}"'}):
            found = find_program(NAME)
        self.assertEqual(os.path.normcase(found), os.path.normcase(self.program("installed")))


if __name__ == "__main__":
    unittest.main()
