"""A local platform takes its optional settings from `.local/env`."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import local


class LocalSettings(unittest.TestCase):
    def read(self, text: str | None, already: dict[str, str]) -> dict[str, str]:
        """The AIPM_ settings in effect after reading a `.local/env` holding `text`."""
        with tempfile.TemporaryDirectory() as directory:
            if text is not None:
                Path(directory, "env").write_text(text, encoding="utf-8")
            kept = {name: value for name, value in os.environ.items() if not name.startswith("AIPM_")}
            with patch.object(local, "LOCAL", Path(directory)), patch.dict(os.environ, {**kept, **already}, clear=True):
                local.local_settings()
                self.assertEqual({name: os.environ[name] for name in kept}, kept)
                return {name: value for name, value in os.environ.items() if name.startswith("AIPM_")}

    def test_settings_are_read_from_the_file(self):
        found = self.read(
            "# where SVN is\nAIPM_SVN_DEV = svn://host/repo/dev\nAIPM_SVN_BASE=svn://host/repo/base\n\n"
            "PATH=never\nnot a setting\n#AIPM_SVN_BIN=commented out\n", {},
        )
        self.assertEqual(found, {"AIPM_SVN_DEV": "svn://host/repo/dev", "AIPM_SVN_BASE": "svn://host/repo/base"})

    def test_the_environment_wins_over_the_file(self):
        found = self.read("AIPM_SVN_BIN=from-file\nAIPM_SVN_USER=reader\n", {"AIPM_SVN_BIN": "from-environment"})
        self.assertEqual(found, {"AIPM_SVN_BIN": "from-environment", "AIPM_SVN_USER": "reader"})

    def test_no_file_changes_nothing(self):
        self.assertEqual(self.read(None, {"AIPM_ACTOR": "someone"}), {"AIPM_ACTOR": "someone"})


if __name__ == "__main__":
    unittest.main()
