"""Engine-neutral token scheduler for MarvinOS apps.

Apps call File API capability routes. This module ranks workers, fails over,
and talks to the configured token engine. Ollama is the first adapter.
"""

from __future__ import annotations

import os
from typing import Any, Protocol

from marvinos_common.config import get_settings
from marvinos_common.fleet import rank_ollama_urls
from marvinos_common.ollama_client import OllamaClient, PeerRateLimited


class EngineError(RuntimeError):
    def __init__(self, message: str, *, status: int = 502):
        super().__init__(message)
        self.status = status


class TokenEngine(Protocol):
    def health(self, role: str) -> dict[str, Any]: ...
    def models(self, url: str) -> list[str]: ...
    def chat(
        self,
        url: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        options: dict[str, Any] | None = None,
        keep_alive: str = "15m",
        role: str = "text",
        priority: str = "interactive",
        timeout: float = 240.0,
    ) -> dict[str, Any]: ...
    def generate(
        self,
        url: str,
        model: str,
        prompt: str,
        *,
        system: str | None = None,
        options: dict[str, Any] | None = None,
        role: str = "text",
        priority: str = "interactive",
        timeout: float = 240.0,
    ) -> str: ...
    def embed(
        self,
        url: str,
        model: str,
        text: str,
        *,
        role: str = "rag",
        priority: str = "interactive",
        timeout: float = 120.0,
    ) -> list[float]: ...
    def vision(
        self,
        url: str,
        model: str,
        prompt: str,
        images: list[str],
        *,
        options: dict[str, Any] | None = None,
        role: str = "vision",
        priority: str = "interactive",
        timeout: float = 240.0,
    ) -> str: ...


def engine_name() -> str:
    return (os.environ.get("MARVINOS_TOKEN_ENGINE") or "ollama").strip().lower() or "ollama"


def default_model(role: str) -> str:
    settings = get_settings()
    role = (role or "text").strip().lower()
    if role == "rag":
        return str(settings.embedding_model or "").strip()
    if role == "vision":
        return str(settings.vision_model or "").strip()
    return str(settings.answer_model or settings.summary_model or "").strip()


def ranked_engine_urls(role: str, want_model: str | None = None) -> list[str]:
    settings = get_settings()
    urls = settings.resolved_ollama_urls(role=role, rank=False)
    try:
        return rank_ollama_urls(urls, role=role or "text", want_model=want_model)
    except Exception:
        return urls


class OllamaEngine:
    """Current token engine. Swap by adding another adapter and changing config."""

    def _client(self, url: str, *, role: str, priority: str, timeout: float) -> OllamaClient:
        return OllamaClient(url, timeout=timeout, role=role, priority=priority)

    def models(self, url: str) -> list[str]:
        return self._client(url, role="text", priority="interactive", timeout=8.0).list_models()

    def health(self, role: str) -> dict[str, Any]:
        model = default_model(role)
        for url in ranked_engine_urls(role, want_model=model):
            names = self.models(url)
            if not names:
                continue
            usable = model if (not model or any(model in name or name in model for name in names)) else ""
            if model and not usable:
                # Endpoint is up; still usable if any model is present for this role.
                usable = names[0]
            return {"ok": True, "role": role, "model": usable or model, "engine": "ollama"}
        return {"ok": False, "role": role, "model": model, "engine": "ollama"}

    def chat(self, url: str, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        client = self._client(
            url,
            role=str(kwargs.get("role") or "text"),
            priority=str(kwargs.get("priority") or "interactive"),
            timeout=float(kwargs.get("timeout") or 240.0),
        )
        return client.chat(
            model,
            messages,
            kwargs.get("options"),
            keep_alive=str(kwargs.get("keep_alive") or "15m"),
            role=str(kwargs.get("role") or "text"),
            priority=str(kwargs.get("priority") or "interactive"),
        )

    def generate(self, url: str, model: str, prompt: str, **kwargs: Any) -> str:
        client = self._client(
            url,
            role=str(kwargs.get("role") or "text"),
            priority=str(kwargs.get("priority") or "interactive"),
            timeout=float(kwargs.get("timeout") or 240.0),
        )
        return client.generate(
            model,
            prompt,
            kwargs.get("options"),
            system=kwargs.get("system"),
            role=str(kwargs.get("role") or "text"),
            priority=str(kwargs.get("priority") or "interactive"),
        )

    def embed(self, url: str, model: str, text: str, **kwargs: Any) -> list[float]:
        client = self._client(
            url,
            role=str(kwargs.get("role") or "rag"),
            priority=str(kwargs.get("priority") or "interactive"),
            timeout=float(kwargs.get("timeout") or 120.0),
        )
        return client.embed(
            model,
            text,
            role=str(kwargs.get("role") or "rag"),
            priority=str(kwargs.get("priority") or "interactive"),
        )

    def vision(self, url: str, model: str, prompt: str, images: list[str], **kwargs: Any) -> str:
        client = self._client(
            url,
            role=str(kwargs.get("role") or "vision"),
            priority=str(kwargs.get("priority") or "interactive"),
            timeout=float(kwargs.get("timeout") or 240.0),
        )
        return client.chat_with_images(
            model,
            prompt,
            images,
            kwargs.get("options"),
            isolate=False,
            role=str(kwargs.get("role") or "vision"),
            priority=str(kwargs.get("priority") or "interactive"),
        )


def get_engine() -> TokenEngine:
    name = engine_name()
    if name == "ollama":
        return OllamaEngine()
    raise EngineError(f"Unknown token engine '{name}'", status=503)


def _try_urls(role: str, model: str, call) -> Any:
    urls = ranked_engine_urls(role, want_model=model)
    if not urls:
        raise EngineError("No ranked endpoint for that role is ready", status=503)
    last: Exception | None = None
    rate_limited: PeerRateLimited | None = None
    engine = get_engine()
    for url in urls:
        try:
            return call(engine, url)
        except PeerRateLimited as exc:
            rate_limited = exc
            last = exc
            continue
        except Exception as exc:  # noqa: BLE001
            last = exc
            continue
    if rate_limited is not None and last is rate_limited:
        raise EngineError(str(rate_limited) or "GPU admission refused", status=429) from rate_limited
    raise EngineError(str(last) if last else "Every ranked endpoint failed", status=502)


def engine_health(role: str = "text") -> dict[str, Any]:
    role = (role or "text").strip().lower() or "text"
    if role not in {"text", "rag", "vision"}:
        raise EngineError("unknown role", status=400)
    return get_engine().health(role)


def scheduled_chat(
    messages: list[dict[str, Any]],
    *,
    role: str = "text",
    model: str = "",
    options: dict[str, Any] | None = None,
    keep_alive: str = "15m",
    priority: str = "interactive",
    timeout: float = 240.0,
) -> dict[str, Any]:
    role = (role or "text").strip().lower() or "text"
    chosen = (model or "").strip() or default_model(role)
    if not chosen:
        raise EngineError("No default model is configured for that role", status=503)

    def _call(engine: TokenEngine, url: str) -> dict[str, Any]:
        body = engine.chat(
            url,
            chosen,
            messages,
            options=options,
            keep_alive=keep_alive,
            role=role,
            priority=priority,
            timeout=timeout,
        )
        msg = body.get("message") if isinstance(body, dict) else None
        content = ""
        if isinstance(msg, dict):
            content = str(msg.get("content") or "").strip()
            if not content:
                content = str(msg.get("thinking") or "").strip()
        if not content and isinstance(body, dict):
            content = str(body.get("response") or body.get("thinking") or "").strip()
        return {
            "model": str((body or {}).get("model") or chosen),
            "message": {"role": "assistant", "content": content},
            "done": True,
        }

    return _try_urls(role, chosen, _call)


def scheduled_generate(
    prompt: str,
    *,
    role: str = "text",
    model: str = "",
    system: str | None = None,
    options: dict[str, Any] | None = None,
    priority: str = "interactive",
    timeout: float = 240.0,
) -> dict[str, Any]:
    role = (role or "text").strip().lower() or "text"
    chosen = (model or "").strip() or default_model(role)
    if not chosen:
        raise EngineError("No default model is configured for that role", status=503)

    def _call(engine: TokenEngine, url: str) -> dict[str, Any]:
        text = engine.generate(
            url,
            chosen,
            prompt,
            system=system,
            options=options,
            role=role,
            priority=priority,
            timeout=timeout,
        )
        return {"model": chosen, "response": text, "done": True}

    return _try_urls(role, chosen, _call)


def scheduled_embed(
    text: str,
    *,
    role: str = "rag",
    model: str = "",
    priority: str = "interactive",
    timeout: float = 120.0,
) -> dict[str, Any]:
    role = (role or "rag").strip().lower() or "rag"
    chosen = (model or "").strip() or default_model(role)
    if not chosen:
        raise EngineError("No default model is configured for that role", status=503)

    def _call(engine: TokenEngine, url: str) -> dict[str, Any]:
        vector = engine.embed(
            url,
            chosen,
            text,
            role=role,
            priority=priority,
            timeout=timeout,
        )
        return {"model": chosen, "embedding": vector}

    return _try_urls(role, chosen, _call)


def scheduled_vision(
    prompt: str,
    images: list[str],
    *,
    model: str = "",
    options: dict[str, Any] | None = None,
    priority: str = "interactive",
    timeout: float = 240.0,
) -> dict[str, Any]:
    role = "vision"
    chosen = (model or "").strip() or default_model(role)
    if not chosen:
        raise EngineError("No default model is configured for that role", status=503)

    def _call(engine: TokenEngine, url: str) -> dict[str, Any]:
        text = engine.vision(
            url,
            chosen,
            prompt,
            images,
            options=options,
            role=role,
            priority=priority,
            timeout=timeout,
        )
        return {
            "model": chosen,
            "message": {"role": "assistant", "content": text},
            "done": True,
        }

    return _try_urls(role, chosen, _call)


class ScheduledClient:
    """Drop-in stand-in for the old process-pinned OllamaClient used by Ask."""

    def __init__(self, *, role: str = "text"):
        self.role = role

    def generate(self, model: str, prompt: str, options: dict[str, Any] | None = None, **kwargs: Any) -> str:
        result = scheduled_generate(
            prompt,
            role=str(kwargs.get("role") or self.role or "text"),
            model=model,
            system=kwargs.get("system"),
            options=options,
            priority=str(kwargs.get("priority") or "interactive"),
            timeout=600.0,
        )
        return str(result.get("response") or "")

    def embed(self, model: str, text: str, *, role: str | None = None, priority: str | None = None) -> list[float]:
        result = scheduled_embed(
            text,
            role=role or self.role or "rag",
            model=model,
            priority=priority or "interactive",
        )
        return list(result.get("embedding") or [])

    def chat_with_images(self, model: str, prompt: str, images: list[str], options: dict[str, Any] | None = None, **kwargs: Any) -> str:
        result = scheduled_vision(
            prompt,
            images,
            model=model,
            options=options,
            priority=str(kwargs.get("priority") or "interactive"),
        )
        return str((result.get("message") or {}).get("content") or "")

    def healthy(self) -> bool:
        try:
            return bool(engine_health(self.role).get("ok"))
        except Exception:
            return False
