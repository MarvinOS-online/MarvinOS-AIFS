"""Chat generator routing stays off ordinary file searches."""

from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path

_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
if str(_FILE_API) not in sys.path:
    sys.path.insert(0, str(_FILE_API))

import generator_chat  # noqa: E402
import generator_client  # noqa: E402


class GenerateIntentTests(unittest.TestCase):
    def test_image_request(self):
        self.assertEqual(generator_chat.looks_like_generate("Draw a ceramic mug on a wooden desk"), "image")
        self.assertEqual(generator_chat.looks_like_generate("Generate an image of a red bicycle"), "image")

    def test_music_request(self):
        self.assertEqual(generator_chat.looks_like_generate("Compose a short song about rain"), "music")

    def test_code_request(self):
        self.assertEqual(generator_chat.looks_like_generate("Write a Python script that renames photos"), "code")

    def test_installed_root_beats_generators_json(self):
        with unittest.mock.patch.object(generator_client, "_config", return_value={"coder": "/tmp/marvinos-coder-dev"}):
            with unittest.mock.patch.dict("os.environ", {"MARVINOS_CODER_ROOT": ""}, clear=False):
                root = generator_client.coder_root()
        if Path("/opt/marvinos-coder").is_dir():
            self.assertEqual(root, Path("/opt/marvinos-coder"))
        elif Path("/usr/lib/marvinos-coder").is_dir():
            self.assertEqual(root, Path("/usr/lib/marvinos-coder"))

    def test_file_search_is_not_generation(self):
        self.assertEqual(generator_chat.looks_like_generate("Show me pictures of trees"), "")
        self.assertEqual(generator_chat.looks_like_generate("Find the song files in Documents"), "")
        self.assertEqual(generator_chat.looks_like_generate("Where are the Python scripts?"), "")


if __name__ == "__main__":
    unittest.main()
