from __future__ import annotations

import os
import unittest
from unittest import mock

from marvinos_common.ollama_client import merge_inference_options


class OllamaGpuOnlyTests(unittest.TestCase):
    def test_default_forces_all_layers_on_gpu(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MARVINOS_FORCE_DEVICE", None)
            os.environ.pop("MARVINOS_OLLAMA_NUM_GPU", None)
            opts = merge_inference_options({"temperature": 0.2})
        self.assertEqual(opts["num_gpu"], 999)
        self.assertEqual(opts["temperature"], 0.2)

    def test_caller_num_gpu_wins(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MARVINOS_FORCE_DEVICE", None)
            opts = merge_inference_options({"num_gpu": 12})
        self.assertEqual(opts["num_gpu"], 12)

    def test_force_device_cpu_skips(self) -> None:
        with mock.patch.dict(os.environ, {"MARVINOS_FORCE_DEVICE": "cpu"}, clear=False):
            os.environ.pop("MARVINOS_OLLAMA_NUM_GPU", None)
            opts = merge_inference_options({"temperature": 0.1})
        self.assertNotIn("num_gpu", opts)

    def test_auto_disables_override(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"MARVINOS_OLLAMA_NUM_GPU": "auto"},
            clear=False,
        ):
            os.environ.pop("MARVINOS_FORCE_DEVICE", None)
            opts = merge_inference_options()
        self.assertNotIn("num_gpu", opts)


if __name__ == "__main__":
    unittest.main()
