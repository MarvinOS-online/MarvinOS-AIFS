from __future__ import annotations

import hashlib
import re
from pathlib import Path


class PromptLoader:
    """Load editable prompt files with mtime-based cache invalidation."""

    def __init__(self, prompts_dir: Path):
        self.prompts_dir = Path(prompts_dir)
        self._cache: dict[str, tuple[float, str, str]] = {}

    def _version_for(self, text: str, mtime: float) -> str:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return f"{int(mtime)}-{digest}"

    def load(self, name: str) -> tuple[str, str]:
        """Return (prompt_text, prompt_version)."""
        path = self.prompts_dir / name
        if not path.exists():
            # try without assuming extension
            if not name.endswith(".txt"):
                path = self.prompts_dir / f"{name}.txt"
        if not path.exists():
            raise FileNotFoundError(f"Prompt file not found: {path}")
        mtime = path.stat().st_mtime
        key = str(path)
        cached = self._cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1], cached[2]
        text = path.read_text(encoding="utf-8")
        version = self._version_for(text, mtime)
        self._cache[key] = (mtime, text, version)
        return text, version

    def render(self, name: str, **variables: str) -> tuple[str, str]:
        template, version = self.load(name)
        rendered = template
        for key, value in variables.items():
            rendered = rendered.replace(f"{{{{{key}}}}}", value)
        # Leave unknown placeholders intact for visibility
        return rendered, version

    def version(self, name: str) -> str:
        _, version = self.load(name)
        return version


_VAR_RE = re.compile(r"\{\{(\w+)\}\}")
