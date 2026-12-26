#!/usr/bin/env python3
"""Generate value-driver catalyst sentences for all tickers in company_knowledge.json.

Reads existing `note` fields, queries DeepInfra V4-Flash in batches,
and writes back `catalyst` fields that explain what drives the stock's value.

Usage:
    python3 prefill_catalysts.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

BASE_DIR = Path("/opt/stonk-ai")
CK_JSON = BASE_DIR / "company_knowledge.json"

LLM_BASE = os.environ.get("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
LLM_MODEL = os.environ.get("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")


def _load_api_key() -> str:
    key_file = os.environ.get("STONKBOT_LLM_KEY_FILE")
    if key_file and Path(key_file).exists():
        return Path(key_file).read_text().strip()
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("LLM_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("No LLM API key found")


def _llm_chat(messages: list[dict], api_key: str, temperature: float = 0.3) -> str:
    import requests
    resp = requests.post(
        f"{LLM_BASE}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": LLM_MODEL,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": 8192,
        },
        timeout=120,
    )
    resp.raise_for_status()
    payload = resp.json()
    choices = payload.get("choices", [])
    if not choices:
        raise RuntimeError(f"No choices: {payload}")
    return choices[0].get("message", {}).get("content", "").strip()


def _reframe_to_catalysts(batch: dict[str, str], api_key: str, retries: int = 1) -> dict[str, str]:
    """Reframe business descriptions into value-driver catalyst sentences."""
    # Build prompt as a numbered list for parseability
    items = [f"{i+1}. {sym}: {note}" for i, (sym, note) in enumerate(batch.items())]
    items_str = "\n".join(items)

    prompt = (
        "You are a senior equity analyst. For each company below, rewrite the business "
        "description into a ONE-SENTENCE VALUE DRIVER — what specifically could make the stock "
        "move up or down, not just what the company does.\n\n"
        "Requirements:\n"
        "- 1 sentence only\n"
        "- 20–45 words\n"
        "- Focus on the business event, product, or market dynamic that could re-rate the stock\n"
        "- Use active verbs: drives, determines, hinges on, could re-rate, is the swing factor\n"
        "- Do NOT just restate the business description\n\n"
        "Format your response as a numbered list matching the input numbers. "
        "Return ONLY the list — no preamble, no markdown blocks.\n\n"
        f"{items_str}\n\n"
        "Output:"
    )

    for attempt in range(retries + 1):
        text = _llm_chat([{"role": "user", "content": prompt}], api_key, temperature=0.3)

        # Parse numbered list: "1. SYM: ..." or "1. ..."
        results = {}
        pattern = re.compile(r"^\s*(\d+)\.\s*(?:[A-Z]+\s*:\s*)?(.+)$", re.MULTILINE)
        for m in pattern.finditer(text):
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(batch):
                sym = list(batch.keys())[idx]
                results[sym] = m.group(2).strip().rstrip(".") + "."

        if len(results) == len(batch):
            return results

        if attempt < retries:
            time.sleep(1.5)
            continue

        print(f"  ⚠️  Parsed {len(results)}/{len(batch)} catalysts", file=sys.stderr)
        return results

    return {}


def main() -> int:
    with open(CK_JSON) as f:
        ck = json.load(f)

    # Find tickers that lack a catalyst field or have an empty one
    missing = [sym for sym, data in ck.items() if not data.get("catalyst", "").strip()]
    if not missing:
        print("[✓] All tickers already have catalyst fields")
        return 0

    print(f"[*] Generating catalysts for {len(missing)} tickers")

    try:
        api_key = _load_api_key()
    except RuntimeError as e:
        print(f"[!] {e}", file=sys.stderr)
        return 1

    filled = 0
    batch_size = 15

    for i in range(0, len(missing), batch_size):
        batch_keys = missing[i : i + batch_size]
        batch = {sym: ck[sym]["note"] for sym in batch_keys if ck[sym].get("note", "").strip()}
        if not batch:
            continue

        print(f"  Batch {i // batch_size + 1}/{(len(missing) - 1) // batch_size + 1}: {', '.join(batch.keys())}")

        try:
            results = _reframe_to_catalysts(batch, api_key)
        except Exception as e:
            print(f"  ✗ Batch failed: {e}", file=sys.stderr)
            time.sleep(1.5)
            continue

        for sym, catalyst in results.items():
            ck[sym]["catalyst"] = catalyst
            filled += 1

        # Save incrementally
        with open(CK_JSON, "w") as f:
            json.dump(ck, f, indent=2)
        print(f"  ✓ Saved {len(results)} ({filled}/{len(missing)} total)")

        if i + batch_size < len(missing):
            time.sleep(1.5)

    print(f"\n[✓] Done. Added catalyst to {filled} tickers.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
