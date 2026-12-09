#!/usr/bin/env python3
"""Run Ask mode evaluation: 10 questions × {filesystem, rag, both}.

Writes:
  docs/ask-mode-eval-raw.json
  docs/ask-mode-eval-metrics.json
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

QUESTIONS = [
    {
        "id": 1,
        "question": "Photos of people",
        "intent": "multi-image gallery intent (filesystem multi-select strength)",
    },
    {
        "id": 2,
        "question": "Which photos were taken in Philadelphia or Pennypack Park?",
        "intent": "place/filename hybrid",
    },
    {
        "id": 3,
        "question": "Who appears most often across my indexed photos?",
        "intent": "entity / person_* style",
    },
    {
        "id": 4,
        "question": "Summarize what is in Atlantic City__DSCF0011 2.JPG",
        "intent": "single-file, filename-known",
    },
    {
        "id": 5,
        "question": "Find outdoor photos with trees or parks",
        "intent": "visual/tag semantic",
    },
    {
        "id": 6,
        "question": "What CSV files relate to LPL Financial?",
        "intent": "document/RAG content match",
    },
    {
        "id": 7,
        "question": "List realtor.com match list files and what they contain",
        "intent": "large CSV / RAG chunk recall",
    },
    {
        "id": 8,
        "question": "When was Philadelphia Mummers__DSCF0055 2.JPG taken, and what does it show?",
        "intent": "EXIF + fact card",
    },
    {
        "id": 9,
        "question": "Are there duplicate copies of the same photo under different names?",
        "intent": "SHA / hidden_duplicate awareness",
    },
    {
        "id": 10,
        "question": "What documents mention California matched lists?",
        "intent": "semantic text (RAG) vs filename FTS (filesystem)",
    },
]

MODES = ("filesystem", "rag", "both")
DEFAULT_BASE = "https://127.0.0.1/file-api"


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def post_ask(base: str, question: str, mode: str, limit: int = 12, timeout: float = 300.0) -> dict:
    url = f"{base.rstrip('/')}/ask"
    body = json.dumps(
        {
            "question": question,
            "mode": mode,
            "limit": limit,
            "search_again": True,
            "history": [],
            "reuse_paths": [],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    # Local ingress often uses a self-signed cert.
    ctx = None
    if url.startswith("https://"):
        import ssl

        ctx = ssl._create_unverified_context()
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            latency = time.perf_counter() - t0
            data["_eval"] = {
                "ok": True,
                "latency_sec": round(latency, 3),
                "http_status": getattr(resp, "status", 200),
            }
            return data
    except Exception as exc:
        latency = time.perf_counter() - t0
        detail = ""
        if isinstance(exc, urllib.error.HTTPError):
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:800]
            except Exception:
                detail = str(exc)
        else:
            detail = str(exc)
        return {
            "question": question,
            "mode": mode,
            "answer": "",
            "selected_paths": [],
            "results": [],
            "context_chars": 0,
            "assembled_context": "",
            "_eval": {
                "ok": False,
                "latency_sec": round(latency, 3),
                "error": detail,
            },
        }


def summarize_run(data: dict) -> dict:
    results = data.get("results") or []
    selected = list(data.get("selected_paths") or [])
    by_path = {r.get("path"): r for r in results if r.get("path")}
    selected_files = []
    for p in selected:
        r = by_path.get(p) or {}
        selected_files.append(
            {
                "path": p,
                "filename": r.get("filename") or Path(p).name,
                "sources": r.get("sources") or [],
                "fts_score": r.get("fts_score"),
                "rag_score": r.get("rag_score"),
                "content_type": r.get("content_type"),
            }
        )
    source_tags = sorted(
        {
            s
            for r in results
            for s in (r.get("sources") or [])
            if s in ("fsi", "rag")
        }
    )
    answer = (data.get("answer") or "").strip()
    return {
        "ok": bool((data.get("_eval") or {}).get("ok")),
        "latency_sec": (data.get("_eval") or {}).get("latency_sec"),
        "error": (data.get("_eval") or {}).get("error"),
        "mode": data.get("mode"),
        "context_chars": data.get("context_chars") or 0,
        "selected_count": len(selected),
        "selected_paths": selected,
        "selected_files": selected_files,
        "result_count": len(results),
        "source_tags": source_tags,
        "answer": answer,
        "answer_excerpt": (answer[:280] + ("…" if len(answer) > 280 else "")),
        "top_results": [
            {
                "filename": r.get("filename"),
                "path": r.get("path"),
                "sources": r.get("sources"),
                "fts_score": r.get("fts_score"),
                "rag_score": r.get("rag_score"),
            }
            for r in results[:8]
        ],
    }


def main() -> int:
    base = os.environ.get("ASK_EVAL_BASE", DEFAULT_BASE)
    root = Path(__file__).resolve().parents[1]
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    raw_path = docs / "ask-mode-eval-raw.json"
    metrics_path = docs / "ask-mode-eval-metrics.json"

    started = datetime.now(timezone.utc).isoformat()
    runs: list[dict] = []
    print(f"Ask eval base={base} questions={len(QUESTIONS)} modes={MODES}", flush=True)

    for q in QUESTIONS:
        for mode in MODES:
            print(f"[{q['id']}/10] mode={mode} :: {q['question'][:60]}…", flush=True)
            data = post_ask(base, q["question"], mode)
            summary = summarize_run(data)
            entry = {
                "question_id": q["id"],
                "question": q["question"],
                "intent": q["intent"],
                "mode": mode,
                "summary": summary,
                "raw": {
                    "answer": data.get("answer"),
                    "selected_paths": data.get("selected_paths"),
                    "context_chars": data.get("context_chars"),
                    "assembled_context": (data.get("assembled_context") or "")[:4000],
                    "results": [
                        {
                            "path": r.get("path"),
                            "filename": r.get("filename"),
                            "sources": r.get("sources"),
                            "fts_score": r.get("fts_score"),
                            "rag_score": r.get("rag_score"),
                            "content_type": r.get("content_type"),
                            "summary": (r.get("summary") or "")[:300],
                        }
                        for r in (data.get("results") or [])[:20]
                    ],
                    "_eval": data.get("_eval"),
                },
            }
            runs.append(entry)
            status = "ok" if summary["ok"] else f"FAIL {summary.get('error', '')[:120]}"
            print(
                f"  -> {status} latency={summary['latency_sec']}s "
                f"selected={summary['selected_count']} ctx={summary['context_chars']}",
                flush=True,
            )

    # Cross-mode metrics per question
    by_qid: dict[int, dict[str, dict]] = {}
    for run in runs:
        by_qid.setdefault(run["question_id"], {})[run["mode"]] = run["summary"]

    comparisons = []
    for q in QUESTIONS:
        qid = q["id"]
        modes = by_qid.get(qid, {})
        sets = {
            m: set((modes.get(m) or {}).get("selected_paths") or []) for m in MODES
        }
        comparisons.append(
            {
                "question_id": qid,
                "question": q["question"],
                "intent": q["intent"],
                "jaccard": {
                    "filesystem_vs_rag": round(jaccard(sets["filesystem"], sets["rag"]), 3),
                    "filesystem_vs_both": round(jaccard(sets["filesystem"], sets["both"]), 3),
                    "rag_vs_both": round(jaccard(sets["rag"], sets["both"]), 3),
                },
                "latency_sec": {m: (modes.get(m) or {}).get("latency_sec") for m in MODES},
                "context_chars": {m: (modes.get(m) or {}).get("context_chars") for m in MODES},
                "selected_count": {m: (modes.get(m) or {}).get("selected_count") for m in MODES},
                "selected_filenames": {
                    m: [f.get("filename") for f in ((modes.get(m) or {}).get("selected_files") or [])]
                    for m in MODES
                },
                "answer_excerpts": {
                    m: (modes.get(m) or {}).get("answer_excerpt") for m in MODES
                },
                "ok": {m: (modes.get(m) or {}).get("ok") for m in MODES},
            }
        )

    payload = {
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "base_url": base,
        "questions": QUESTIONS,
        "modes": list(MODES),
        "runs": runs,
        "comparisons": comparisons,
    }
    raw_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    metrics_path.write_text(
        json.dumps({"comparisons": comparisons, "started_at": started}, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote {raw_path}", flush=True)
    print(f"Wrote {metrics_path}", flush=True)
    failed = sum(1 for r in runs if not r["summary"]["ok"])
    print(f"Done. runs={len(runs)} failed={failed}", flush=True)
    return 1 if failed == len(runs) else 0


if __name__ == "__main__":
    sys.exit(main())
