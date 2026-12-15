#!/usr/bin/env python3
"""A/B-quality scoring stub for generated narratives.

Samples a few fields from the latest popup/watchlist/thinking outputs and scores
readability (Flesch Reading Ease proxy) + factual density (numbers per 100 words)
+ hallucination risk (banned-token check). Writes a dated JSON report to
logs/ so model degradation can be tracked over time.

This is intentionally lightweight: it does not call an LLM to grade prose, so it
can run every pipeline pass for pennies.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from narrative_guard import BANNED_TOKENS, has_banned_tokens


BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
LOG_DIR = BASE / "logs"

POPUP_FIELDS = ["whyWeOwnIt", "howItsDoing", "catalyst", "risk", "todays_trade"]
WATCHLIST_FIELDS = ["whyOnWatchlist", "whatTriggersBuy", "catalyst", "risk", "todays_trade"]


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def _sentence_count(text: str) -> int:
    return max(1, len(re.findall(r"[.!?]+", text)))


def _syllable_count(word: str) -> int:
    """Crude syllable estimate; good enough for trend tracking."""
    word = word.lower().strip(".,!?;:'\"")
    if len(word) <= 3:
        return 1
    vowels = "aeiouy"
    count = 0
    prev = False
    for ch in word:
        is_vowel = ch in vowels
        if is_vowel and not prev:
            count += 1
        prev = is_vowel
    if word.endswith("e"):
        count -= 1
    return max(1, count)


def flesch_reading_ease(text: str) -> float:
    """Higher = easier to read (0-100 scale, roughly)."""
    words = _word_count(text)
    sentences = _sentence_count(text)
    syllables = sum(_syllable_count(w) for w in re.findall(r"\b\w+\b", text))
    if words == 0 or sentences == 0:
        return 0.0
    return 206.835 - 1.015 * (words / sentences) - 84.6 * (syllables / words)


def sample_fields(payload: dict, fields: list[str], n: int = 3) -> list[tuple[str, str, str]]:
    """Yield (symbol, field, text) tuples."""
    out = []
    for sym, entry in payload.items():
        if not isinstance(entry, dict):
            continue
        for f in fields:
            text = entry.get(f)
            if isinstance(text, str) and text.strip():
                out.append((sym, f, text.strip()))
    return out[:n]


def score_text(text: str) -> dict[str, Any]:
    words = _word_count(text)
    sentences = _sentence_count(text)
    numbers = len(re.findall(r"[+-]?\d+(?:\.\d+)?%?", text))
    banned = has_banned_tokens(text)
    flesch = flesch_reading_ease(text)
    return {
        "word_count": words,
        "sentence_count": sentences,
        "numbers": numbers,
        "numbers_per_100_words": round(numbers / max(words, 1) * 100, 2),
        "flesch_reading_ease": round(flesch, 2),
        "banned_tokens_found": banned,
        "hallucination_flag": bool(banned),
    }


def main() -> int:
    popup = _read_json(WEB / "popup_content.json")
    watchlist = _read_json(WEB / "watchlist_narratives.json")
    thinking = _read_json(WEB / "thinking_stream.json")

    samples: list[dict[str, Any]] = []

    if popup:
        for sym, f, text in sample_fields(popup.get("holdings", {}), POPUP_FIELDS, n=3):
            samples.append({"source": "popup", "symbol": sym, "field": f, **score_text(text)})
    if watchlist:
        for sym, f, text in sample_fields(watchlist.get("narratives", {}), WATCHLIST_FIELDS, n=3):
            samples.append({"source": "watchlist", "symbol": sym, "field": f, **score_text(text)})
    if thinking:
        digests = [e for e in thinking.get("entries", []) if e.get("type") == "digest"][:1]
        for e in digests:
            samples.append({"source": "thinking", "symbol": None, "field": "digest", **score_text(e.get("text", ""))})

    report = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sample_count": len(samples),
        "samples": samples,
        "summary": {
            "avg_flesch": round(sum(s["flesch_reading_ease"] for s in samples) / max(len(samples), 1), 2),
            "avg_numbers_per_100_words": round(sum(s["numbers_per_100_words"] for s in samples) / max(len(samples), 1), 2),
            "hallucination_flags": sum(1 for s in samples if s["hallucination_flag"]),
        },
    }

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = LOG_DIR / f"narrative_quality_{day}.json"
    entries = []
    if path.exists():
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entries, list):
                entries = [entries]
        except Exception:
            entries = []
    entries.append(report)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    os.chmod(path, 0o644)

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
