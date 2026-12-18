"""apply-ollama-gpus.sh must pin CUDA ordinal 0 and disable Vulkan."""

from __future__ import annotations

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "native" / "bin" / "apply-ollama-gpus.sh"


def test_cuda_pin_uses_ordinal_zero_and_no_vulkan():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'GPU_DEVICE_ORDINAL=0' in text
    assert "OLLAMA_VULKAN=0" in text
    assert "GGML_VK_VISIBLE_DEVICES" not in text
    assert "needs_vulkan_pin" not in text
    assert "GPU_DEVICE_ORDINAL={idx}" not in text
    assert "systemctl try-restart" in text
    assert "marvinos-vision-indexer.service" in text
