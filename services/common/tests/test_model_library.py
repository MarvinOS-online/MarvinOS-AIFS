"""The standard model library offers Ollama models that fit on the GPU."""

from __future__ import annotations

import sys
from pathlib import Path

_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
if str(_FILE_API) not in sys.path:
    sys.path.insert(0, str(_FILE_API))

from model_library import (  # noqa: E402
    annotate_library,
    estimate_bytes_from_chip,
    needs_deepthink,
    parse_download_bytes,
    parse_ollama_library,
    parse_ollama_tags,
)

LIBRARY_HTML = """
<a href="/library/qwen2.5" class="group w-full space-y-5">
  <span class="inline-flex items-center rounded-md bg-indigo-50 px-2 py-0.5 text-xs font-medium text-indigo-600">tools</span>
  <span class="inline-flex items-center rounded-md bg-[#ddf4ff] px-2 py-0.5 text-xs font-medium text-blue-600">7b</span>
  <span class="inline-flex items-center rounded-md bg-[#ddf4ff] px-2 py-0.5 text-xs font-medium text-blue-600">72b</span>
</a>
<a href="/library/nomic-embed-text" class="group">
  <span>embedding</span>
</a>
"""

TAGS_HTML = """
<span class="group-hover:underline">qwen2.5:7b</span>
<span class="font-mono">845dbda0</span> • 4.7GB • 32K context window
<span class="group-hover:underline">qwen2.5:72b</span>
<span class="font-mono">424bad2c</span> • 47GB • 32K context window
<span class="group-hover:underline">qwen2.5:cloud</span>
"""

def test_parse_ollama_library_keeps_size_chips() -> None:
    families = parse_ollama_library(LIBRARY_HTML)
    by_name = {row["family"]: row["chips"] for row in families}
    assert by_name["qwen2.5"] == ["7b", "72b"]
    assert by_name["nomic-embed-text"] == []


def test_parse_ollama_tags_reads_download_size_and_skips_cloud() -> None:
    tags = parse_ollama_tags("qwen2.5", TAGS_HTML)
    assert tags["qwen2.5:7b"]["size"] == parse_download_bytes("4.7GB")
    assert tags["qwen2.5:72b"]["size_label"] == "47GB"
    assert "qwen2.5:cloud" not in tags


def test_standard_library_keeps_only_ollama_models_that_fit() -> None:
    vram_32g = 32 * 1024 ** 3
    assert needs_deepthink(parse_download_bytes("4.7GB"), vram_32g) is False
    assert needs_deepthink(parse_download_bytes("47GB"), vram_32g) is True
    library = [
        {"name": "qwen2.5:7b", "size": parse_download_bytes("4.7GB"), "engine": "ollama"},
        {"name": "qwen2.5:72b", "size": parse_download_bytes("47GB"), "engine": "ollama"},
        {"name": "org/model:Q4", "size": parse_download_bytes("4.7GB"), "engine": "magnitude"},
    ]
    rows = annotate_library(library, installed_ollama={"qwen2.5:7b"}, vram_bytes=vram_32g)
    assert [row["name"] for row in rows] == ["qwen2.5:7b"]
    assert rows[0]["installed"] is True
    unknown = annotate_library(library, installed_ollama=set(), vram_bytes=0)
    assert [row["name"] for row in unknown] == ["qwen2.5:7b", "qwen2.5:72b"]


def test_moe_chip_estimate_is_positive() -> None:
    assert estimate_bytes_from_chip("8x7b") > estimate_bytes_from_chip("7b")
