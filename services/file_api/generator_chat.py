"""Chat turns that call the local image, music, and code generators."""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import generator_client

Ask = Callable[[list[dict[str, str]]], str]
Status = Callable[[str], None]

_IMAGE_RE = re.compile(
    r"\b(?:draw|paint|sketch|illustrate)\b|"
    r"\b(?:generate|create|make|render)\b.{0,48}\b(?:image|picture|photo|illustration|drawing|artwork|logo)\b|"
    r"\b(?:image|picture|illustration|drawing)\b.{0,24}\b(?:of|showing)\b",
    re.I,
)
_MUSIC_RE = re.compile(
    r"\b(?:compose|generate|create|make|write)\b.{0,40}\b(?:song|music|melody|tune|track|jingle)\b|"
    r"\b(?:song|music|melody)\b.{0,24}\b(?:about|for)\b",
    re.I,
)
_CODE_RE = re.compile(
    r"\b(?:write|generate|create|implement)\b.{0,48}\b(?:code|script|program|function|module|class)\b|"
    r"\b(?:write|generate|create)\b.{0,24}\b(?:python|javascript|typescript|bash|shell|rust|go)\b|"
    r"\b(?:fix|debug|refactor)\b.{0,40}\b(?:code|bug|script|program)\b",
    re.I,
)
_FILE_SEARCH_RE = re.compile(
    r"\b(?:show|find|search|open|list)\b.{0,40}\b(?:pictures?|photos?|images?|files?|songs?)\b",
    re.I,
)


def looks_like_generate(question: str) -> str:
    text = (question or "").strip()
    if not text or _FILE_SEARCH_RE.search(text):
        return ""
    if _IMAGE_RE.search(text):
        return "image"
    if _MUSIC_RE.search(text):
        return "music"
    if _CODE_RE.search(text):
        return "code"
    return ""


def _json_object(text: str) -> dict[str, Any]:
    blob = (text or "").strip()
    if blob.startswith("```"):
        blob = re.sub(r"^```(?:json)?\s*", "", blob)
        blob = re.sub(r"\s*```$", "", blob)
    start = blob.find("{")
    end = blob.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(blob[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def plan_image(question: str, ask: Ask) -> str:
    reply = ask([
        {"role": "system", "content": "Turn the request into one image prompt. Return JSON only: {\"prompt\": \"...\"}."},
        {"role": "user", "content": question},
    ])
    prompt = str(_json_object(reply).get("prompt") or "").strip()
    return prompt or question.strip()


def plan_music(question: str, ask: Ask) -> dict[str, Any]:
    reply = ask([
        {
            "role": "system",
            "content": (
                "Turn the request into music generation fields. Return JSON only: "
                "{\"caption\": \"...\", \"lyrics\": \"...\", \"duration\": 15}. "
                "caption is the musical description. lyrics may be empty. duration is 5 to 60 seconds."
            ),
        },
        {"role": "user", "content": question},
    ])
    data = _json_object(reply)
    caption = str(data.get("caption") or "").strip() or question.strip()
    lyrics = str(data.get("lyrics") or "")
    try:
        duration = float(data.get("duration") or 15)
    except (TypeError, ValueError):
        duration = 15
    return {"caption": caption, "lyrics": lyrics, "duration": duration}


def plan_code(question: str, ask: Ask) -> dict[str, str]:
    reply = ask([
        {
            "role": "system",
            "content": (
                "Write the requested code. Return JSON only: "
                "{\"filename\": \"example.py\", \"language\": \"python\", \"source\": \"...\"}. "
                "source is the complete file. Do not wrap it in Markdown."
            ),
        },
        {"role": "user", "content": question},
    ])
    data = _json_object(reply)
    source = str(data.get("source") or "").strip()
    if not source:
        source = reply.strip()
    filename = str(data.get("filename") or "generated.py").strip() or "generated.py"
    return {"filename": filename, "source": source, "language": str(data.get("language") or "")}


def run_turn(uid: int, question: str, kind: str, *, ask: Ask, status: Status) -> dict[str, Any]:
    if kind == "image":
        status("Planning the image…")
        prompt = plan_image(question, ask)
        status("Generating the image…")
        made = generator_client.generate_image(uid, prompt)
        answer = f"I generated an image for: {prompt}"
    elif kind == "music":
        status("Planning the music…")
        plan = plan_music(question, ask)
        status("Generating the music…")
        made = generator_client.generate_music(
            uid, plan["caption"], lyrics=plan["lyrics"], duration=plan["duration"]
        )
        answer = f"I generated a song for: {plan['caption']}"
    elif kind == "code":
        status("Writing the code…")
        made = generator_client.generate_code(uid, question)
        source = str(made.get("source") or "").rstrip()
        answer = f"I wrote {made['name']}."
        if source:
            answer += f"\n\n```\n{source}\n```"
    else:
        raise generator_client.GeneratorError(400, "Unknown generator")
    return {
        "answer": answer,
        "generated": {"kind": kind, "files": [made]},
        "results": [],
        "selected_paths": [],
        "local_intent": "generate",
        "grounded": True,
    }
