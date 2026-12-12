import os
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.env import env_path


class EnvPathTest(unittest.TestCase):
    def test_venture_env_overrides_path(self):
        path = Path("/x/custom.env")
        with mock.patch.dict(os.environ, {"VENTURE_ENV": str(path)}):
            self.assertEqual(env_path(), path)

    def test_default_path(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ["HOME"] = "/home/x"
            self.assertEqual(env_path(), Path("/home/x/.config/venture/.env"))


if __name__ == "__main__":
    unittest.main()
