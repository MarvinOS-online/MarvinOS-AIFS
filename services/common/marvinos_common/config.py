from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, AliasChoices
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_EXCLUSIONS = [
    ".git",
    ".cache",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "target",
    ".local",
    ".npm",
    ".cargo",
    "MarvinOS_Data",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        populate_by_name=True,
    )

    data_dir: Path = Field(
        default=Path("/data/indexer"),
        validation_alias=AliasChoices("INDEXER_DATA_DIR", "data_dir"),
    )
    prompts_dir: Path = Field(
        default=Path("/data/indexer/prompts"),
        validation_alias=AliasChoices("PROMPTS_DIR", "prompts_dir"),
    )
    config_dir: Path = Field(
        default=Path("/data/indexer/config"),
        validation_alias=AliasChoices("INDEXER_CONFIG_DIR", "config_dir"),
    )
    logs_dir: Path = Field(
        default=Path("/data/indexer/logs"),
        validation_alias=AliasChoices("INDEXER_LOGS_DIR", "logs_dir"),
    )
    db_path: Path = Field(
        default=Path("/data/indexer/fsi.db"),
        validation_alias=AliasChoices("FSI_DB_PATH", "db_path"),
    )

    host_home_mount: Path = Field(
        default=Path("/host/home"),
        validation_alias=AliasChoices("HOST_HOME_MOUNT", "host_home_mount"),
    )
    scan_roots: str = Field(default="", validation_alias=AliasChoices("SCAN_ROOTS", "scan_roots"))
    additional_scan_roots: str = Field(
        default="",
        validation_alias=AliasChoices("ADDITIONAL_SCAN_ROOTS", "additional_scan_roots"),
    )
    excluded_directories: str = Field(
        default="",
        validation_alias=AliasChoices("EXCLUDED_DIRECTORIES", "excluded_directories"),
    )
    exclude_hidden: bool = Field(
        default=True,
        validation_alias=AliasChoices("EXCLUDE_HIDDEN", "exclude_hidden"),
    )
    indexable_content_types: str = Field(
        default="text,document,image,audio,video",
        validation_alias=AliasChoices(
            "INDEXABLE_CONTENT_TYPES", "indexable_content_types"
        ),
    )

    ollama_base_url: str = Field(
        default="http://ollama:11434",
        validation_alias=AliasChoices("OLLAMA_BASE_URL", "ollama_base_url"),
    )
    # Comma-separated extras (optional). Prefer ollama_endpoints.json from the GNOME UI.
    ollama_extra_urls: str = Field(
        default="",
        validation_alias=AliasChoices("OLLAMA_EXTRA_URLS", "ollama_extra_urls"),
    )
    qdrant_uri: str = Field(
        default="http://qdrant:6333",
        validation_alias=AliasChoices("QDRANT_URI", "qdrant_uri"),
    )
    qdrant_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("QDRANT_API_KEY", "qdrant_api_key"),
    )
    qdrant_collection: str = Field(
        default="marvinos_files",
        validation_alias=AliasChoices("QDRANT_COLLECTION", "qdrant_collection"),
    )

    summary_model: str = Field(
        default="llama3.2",
        validation_alias=AliasChoices("SUMMARY_MODEL", "summary_model"),
    )
    # Ask answers (separate from indexing summaries so Ask speed/persona
    # does not influence file encoding).
    answer_model: str = Field(
        default="",
        validation_alias=AliasChoices("ANSWER_MODEL", "answer_model"),
    )
    ranking_model: str = Field(
        default="llama3.2",
        validation_alias=AliasChoices("RANKING_MODEL", "ranking_model"),
    )
    embedding_model: str = Field(
        default="qwen3-embedding:0.6b",
        validation_alias=AliasChoices("EMBEDDING_MODEL", "embedding_model"),
    )
    vision_model: str = Field(
        default="qwen3-vl:4b",
        validation_alias=AliasChoices("VISION_MODEL", "vision_model"),
    )

    rag_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("RAG_ENABLED", "rag_enabled"),
    )
    vision_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("VISION_ENABLED", "vision_enabled"),
    )
    face_match_threshold: float = Field(
        default=0.82,
        validation_alias=AliasChoices("FACE_MATCH_THRESHOLD", "face_match_threshold"),
    )
    object_match_threshold: float = Field(
        default=0.88,
        validation_alias=AliasChoices(
            "OBJECT_MATCH_THRESHOLD", "object_match_threshold"
        ),
    )
    vision_max_image_bytes: int = Field(
        default=12 * 1024 * 1024,
        validation_alias=AliasChoices(
            "VISION_MAX_IMAGE_BYTES", "vision_max_image_bytes"
        ),
    )
    # Per VL HTTP call. Slow/CPU remotes can take many minutes per image step.
    vision_ollama_timeout: float = Field(
        default=1800.0,
        validation_alias=AliasChoices(
            "VISION_OLLAMA_TIMEOUT", "vision_ollama_timeout"
        ),
    )
    # Per embedding HTTP call (RAG indexer sticky workers).
    rag_ollama_timeout: float = Field(
        default=300.0,
        validation_alias=AliasChoices(
            "RAG_OLLAMA_TIMEOUT", "rag_ollama_timeout"
        ),
    )

    max_file_size: int = Field(
        default=10 * 1024 * 1024,
        validation_alias=AliasChoices("MAX_FILE_SIZE", "max_file_size"),
    )
    max_text_chars: int = Field(
        default=200_000,
        validation_alias=AliasChoices("MAX_TEXT_CHARS", "max_text_chars"),
        description="Legacy per-extract hint; total extract budget is text_segment_chars * max_text_segments.",
    )
    text_segment_chars: int = Field(
        default=50_000,
        validation_alias=AliasChoices("TEXT_SEGMENT_CHARS", "text_segment_chars"),
        description="Split extracted text into segments of this size for fact-card passes.",
    )
    max_text_segments: int = Field(
        default=40,
        validation_alias=AliasChoices("MAX_TEXT_SEGMENTS", "max_text_segments"),
        description="Maximum number of text segments per file (coverage cap).",
    )
    max_summary_chars: int = Field(
        default=50_000,
        validation_alias=AliasChoices("MAX_SUMMARY_CHARS", "max_summary_chars"),
    )
    debounce_interval: float = Field(
        default=1.5,
        validation_alias=AliasChoices("DEBOUNCE_INTERVAL", "debounce_interval"),
    )
    settle_checks: int = Field(
        default=2,
        validation_alias=AliasChoices("SETTLE_CHECKS", "settle_checks"),
    )
    settle_interval: float = Field(
        default=0.75,
        validation_alias=AliasChoices("SETTLE_INTERVAL", "settle_interval"),
    )
    new_file_sidecar_delay: float = Field(
        default=5.0,
        validation_alias=AliasChoices("NEW_FILE_SIDECAR_DELAY", "new_file_sidecar_delay"),
    )
    queue_poll_interval: float = Field(
        default=0.5,
        validation_alias=AliasChoices("QUEUE_POLL_INTERVAL", "queue_poll_interval"),
    )
    max_retries: int = Field(
        default=3,
        validation_alias=AliasChoices("MAX_RETRIES", "max_retries"),
    )

    ranker_url: str = Field(
        default="http://marvinos-ranker:8091",
        validation_alias=AliasChoices("RANKER_URL", "ranker_url"),
    )
    context_builder_url: str = Field(
        default="http://marvinos-context-builder:8092",
        validation_alias=AliasChoices("CONTEXT_BUILDER_URL", "context_builder_url"),
    )
    file_api_url: str = Field(
        default="http://marvinos-file-api:8090",
        validation_alias=AliasChoices("FILE_API_URL", "file_api_url"),
    )
    desktop_agent_url: str = Field(
        default="http://127.0.0.1:8765",
        validation_alias=AliasChoices("DESKTOP_AGENT_URL", "desktop_agent_url"),
    )
    enforce_user_access: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "MARVINOS_ENFORCE_USER_ACCESS", "enforce_user_access"
        ),
        description=(
            "When true, search/ask/open/content only return files the "
            "request's OS user can read (X-MarvinOS-Uid / User / Gids)."
        ),
    )

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.prompts_dir, self.config_dir, self.logs_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def resolved_scan_roots(self) -> list[Path]:
        roots: list[Path] = []
        raw = self.scan_roots.strip() or str(self.host_home_mount)
        for part in raw.split(","):
            part = part.strip()
            if part:
                roots.append(Path(part))
        for part in self.additional_scan_roots.split(","):
            part = part.strip()
            if part:
                roots.append(Path(part))
        # de-dupe while preserving order
        seen: set[str] = set()
        out: list[Path] = []
        for root in roots:
            key = str(root.resolve()) if root.exists() else str(root)
            if key not in seen:
                seen.add(key)
                out.append(root)
        return out

    def _load_exclusions_file(self) -> dict:
        config_file = self.config_dir / "exclusions.json"
        if not config_file.exists():
            return {}
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(data, list):
            return {"exclude": data}
        return data if isinstance(data, dict) else {}

    def resolved_exclusions(self) -> set[str]:
        """Directory *name* exclusions (any path component)."""
        names = set(DEFAULT_EXCLUSIONS)
        if self.excluded_directories.strip():
            for part in self.excluded_directories.split(","):
                part = part.strip()
                # Absolute / home-relative paths belong in resolved_exclusion_paths.
                if not part or part.startswith("/") or part.startswith("~"):
                    continue
                names.add(part)
        data = self._load_exclusions_file()
        for item in data.get("exclude") or []:
            part = str(item).strip()
            if part and not part.startswith("/") and not part.startswith("~"):
                names.add(part)
        return names

    def resolved_exclusion_paths(self) -> list[str]:
        """Absolute directory prefixes excluded from scanning / indexing."""
        from marvinos_common.util import normalize_exclusion_prefix

        raw: list[str] = []
        if self.excluded_directories.strip():
            for part in self.excluded_directories.split(","):
                part = part.strip()
                if part.startswith("/") or part.startswith("~"):
                    raw.append(part)
        data = self._load_exclusions_file()
        for item in data.get("paths") or []:
            part = str(item).strip()
            if part:
                raw.append(part)
        seen: set[str] = set()
        out: list[str] = []
        for item in raw:
            pref = normalize_exclusion_prefix(item)
            if not pref or pref in seen:
                continue
            seen.add(pref)
            out.append(pref)
        out.sort()
        return out

    def resolved_indexable_types(self) -> set[str]:
        defaults = {"text", "document", "image", "audio", "video"}
        raw = self.indexable_content_types.strip()
        if not raw:
            return defaults
        return {part.strip().lower() for part in raw.split(",") if part.strip()}

    def ollama_endpoints_path(self) -> Path:
        return self.config_dir / "ollama_endpoints.json"

    def _load_ollama_endpoints_file(self) -> dict:
        config_file = self.ollama_endpoints_path()
        if not config_file.exists():
            return {}
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(data, list):
            return {"extra_urls": data}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _ollama_role_flags(raw: object | None) -> dict[str, bool]:
        flags = {"text": True, "rag": True, "vision": True}
        if not isinstance(raw, dict):
            return flags
        for key in flags:
            if key in raw:
                flags[key] = bool(raw.get(key))
        return flags

    def ollama_endpoint_roles(self) -> dict[str, dict[str, bool]]:
        """Map normalized URL → role flags (text/rag/vision). Local always included."""
        from marvinos_common.ollama_client import MAX_EXTRA_OLLAMA_URLS, normalize_ollama_url

        local = normalize_ollama_url(self.ollama_base_url) or "http://127.0.0.1:11434"
        data = self._load_ollama_endpoints_file()
        roles: dict[str, dict[str, bool]] = {
            local.lower(): self._ollama_role_flags(data.get("local")),
        }

        # Prefer structured endpoints[]; fall back to legacy URL lists.
        structured = data.get("endpoints")
        extras: list[tuple[str, dict[str, bool]]] = []
        if isinstance(structured, list) and structured:
            for item in structured:
                if isinstance(item, str):
                    extras.append((item, self._ollama_role_flags(None)))
                elif isinstance(item, dict) and item.get("url"):
                    extras.append((str(item.get("url")), self._ollama_role_flags(item)))
        else:
            raw_extras: list[str] = []
            if self.ollama_extra_urls.strip():
                raw_extras.extend(part.strip() for part in self.ollama_extra_urls.split(","))
            legacy = data.get("extra_urls") or data.get("urls") or []
            if isinstance(legacy, list):
                raw_extras = [str(item) for item in legacy] or raw_extras
            for item in raw_extras:
                extras.append((item, self._ollama_role_flags(None)))

        count = 0
        for raw_url, flags in extras:
            url = normalize_ollama_url(raw_url)
            if not url or url.lower() == local.lower():
                continue
            key = url.lower()
            if key in roles:
                continue
            roles[key] = flags
            count += 1
            if count >= MAX_EXTRA_OLLAMA_URLS:
                break
        return roles

    def resolved_extra_ollama_urls(self, role: str | None = None) -> list[str]:
        """Up to five supplemental Ollama servers (env + JSON, JSON wins order)."""
        from marvinos_common.ollama_client import MAX_EXTRA_OLLAMA_URLS, normalize_ollama_url

        local = normalize_ollama_url(self.ollama_base_url) or "http://127.0.0.1:11434"
        roles = self.ollama_endpoint_roles()
        out: list[str] = []
        # Preserve endpoints.json order via second pass on file.
        data = self._load_ollama_endpoints_file()
        ordered: list[str] = []
        structured = data.get("endpoints")
        if isinstance(structured, list) and structured:
            for item in structured:
                if isinstance(item, str):
                    ordered.append(item)
                elif isinstance(item, dict) and item.get("url"):
                    ordered.append(str(item.get("url")))
        else:
            legacy = data.get("extra_urls") or data.get("urls") or []
            if isinstance(legacy, list):
                ordered = [str(item) for item in legacy]
            elif self.ollama_extra_urls.strip():
                ordered = [part.strip() for part in self.ollama_extra_urls.split(",")]

        seen: set[str] = set()
        for raw in ordered:
            url = normalize_ollama_url(raw)
            key = url.lower()
            if not url or key == local.lower() or key in seen:
                continue
            flags = roles.get(key) or self._ollama_role_flags(None)
            if role and not flags.get(role, True):
                continue
            seen.add(key)
            out.append(url)
            if len(out) >= MAX_EXTRA_OLLAMA_URLS:
                break
        return out

    def resolved_ollama_urls(self, role: str | None = None) -> list[str]:
        """Local Ollama first, then extras. Optional role filters Text/RAG/Vision."""
        from marvinos_common.ollama_client import dedupe_ollama_urls, normalize_ollama_url

        local = normalize_ollama_url(self.ollama_base_url) or "http://127.0.0.1:11434"
        roles = self.ollama_endpoint_roles()
        local_flags = roles.get(local.lower()) or self._ollama_role_flags(None)
        urls: list[str] = []
        if not role or local_flags.get(role, True):
            urls.append(local)
        urls.extend(self.resolved_extra_ollama_urls(role=role))
        urls = dedupe_ollama_urls(urls)
        # Never leave a role with zero workers — fall back to local.
        if role and not urls:
            urls = [local]
        return urls

    def make_ollama_client(self, timeout: float = 120.0):
        """Local-only for chat/ranker; indexers should pass use_pool=True via helper below."""
        from marvinos_common.ollama_client import OllamaClient, is_loopback_url

        url = self.resolved_ollama_urls()[0]
        return OllamaClient(url, timeout=timeout, insecure=not is_loopback_url(url))

    def make_indexer_ollama_client(self, timeout: float = 120.0, *, role: str | None = "text"):
        """First sticky client (compat). Prefer make_sticky_ollama_clients()."""
        from marvinos_common.ollama_client import make_sticky_ollama_clients

        return make_sticky_ollama_clients(
            self.resolved_ollama_urls(role=role), timeout=timeout
        )[0]

    def make_sticky_ollama_clients(
        self,
        timeout: float = 120.0,
        *,
        role: str | None = None,
    ):
        """One sticky client per enabled Ollama host for pull-based workers.

        Each worker talks only to its preferred host (no cross-host failover).
        Failed jobs are requeued for another free sticky worker.
        """
        from marvinos_common.ollama_client import make_sticky_ollama_clients

        return make_sticky_ollama_clients(
            self.resolved_ollama_urls(role=role), timeout=timeout
        )

    def indexer_parallelism(self, role: str | None = None) -> int:
        """Ollama-bound workers: one sticky pull-worker per enabled endpoint."""
        return max(1, len(self.resolved_ollama_urls(role=role)))

    def filesystem_indexer_parallelism(self) -> int:
        """FS hash/metadata workers. Images no longer call Ollama here, so run hotter."""
        return max(6, self.indexer_parallelism(role="text") * 2)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def host_path_to_container(path: str | Path, settings: Settings | None = None) -> Path:
    """Map a host absolute path under $HOME to the container mount."""
    settings = settings or get_settings()
    p = Path(path)
    home = os.environ.get("HOST_HOME", "")
    if home and str(p).startswith(home):
        rel = Path(str(p)[len(home) :].lstrip("/"))
        return settings.host_home_mount / rel
    return p


def container_path_to_host(path: str | Path, settings: Settings | None = None) -> Path:
    """Map a container path under HOST_HOME_MOUNT back to host $HOME path."""
    settings = settings or get_settings()
    p = Path(path)
    mount = settings.host_home_mount
    home = os.environ.get("HOST_HOME", str(Path.home()))
    try:
        rel = p.relative_to(mount)
        return Path(home) / rel
    except ValueError:
        return p
