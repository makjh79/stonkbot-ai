#!/usr/bin/env python3
"""Prefill company_knowledge.json for all NDX universe tickers.

Uses DeepInfra DeepSeek-V4-Flash to generate business descriptions (note)
and risk summaries for tickers missing from company_knowledge.json.

Usage:
    python3 prefill_company_knowledge.py           # fill all missing
    python3 prefill_company_knowledge.py --guard   # only warn about gaps

Requires STONKBOT_LLM_KEY_FILE env or .env file with LLM_KEY.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# ── paths ──────────────────────────────────────────────────────────
BASE_DIR = Path("/opt/stonk-ai")
UNIVERSE_JSON = BASE_DIR / "dm_paper" / "ndx_universe.json"
CK_JSON = BASE_DIR / "company_knowledge.json"

# ── LLM config ─────────────────────────────────────────────────────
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
    raise RuntimeError("No LLM API key found. Set STONKBOT_LLM_KEY_FILE or LLM_KEY in .env")

# ── helpers ────────────────────────────────────────────────────────
def load_json(path: Path, default=None):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return default if default is not None else {}


def save_json(path: Path, data: dict):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def _llm_chat(messages: list[dict], api_key: str, temperature: float = 0.2) -> str:
    """Call DeepInfra chat completions."""
    import requests  # local import so script can still --guard without it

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
        raise RuntimeError(f"No choices in LLM response: {payload}")
    return choices[0].get("message", {}).get("content", "").strip()


def generate_one(symbol: str, api_key: str, retries: int = 2) -> dict | None:
    """Generate note + risk for a single ticker."""
    prompt = (
        f"Stock ticker: {symbol}\n\n"
        f"Write a ONE-SENTENCE business description (what the company does) and a ONE-SENTENCE "
        f"risk summary (the main thing that could go wrong).\n\n"
        f"Respond ONLY with valid JSON in this exact format — no markdown, no explanations:\n"
        f'{{"note": "...", "risk": "..."}}\n\n'
        f"Requirements:\n"
        f"- note: 1 sentence, 15–40 words, describing the core business.\n"
        f"- risk: 1 sentence, 10–30 words, on the primary business risk.\n"
        f"- Be specific to the company's actual business model.\n"
        f"- Return ONLY the JSON object, nothing else."
    )

    for attempt in range(retries + 1):
        text = _llm_chat(
            [{"role": "user", "content": prompt}],
            api_key,
            temperature=0.2,
        )

        # Strip markdown fences
        text = re.sub(r"^```(?:json)?\s*", "", text.strip())
        text = re.sub(r"\s*```$", "", text.strip())

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as e:
            print(f"    ⚠️  JSON error {symbol} (attempt {attempt + 1}): {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(1.0)
                continue
            return None

        if isinstance(parsed, dict) and parsed.get("note") and parsed.get("risk"):
            return {
                "note": parsed["note"].strip(),
                "risk": parsed["risk"].strip(),
            }

        if attempt < retries:
            time.sleep(1.0)
            continue

    print(f"    ⚠️  Failed after retries: {symbol}", file=sys.stderr)
    return None


def run_guard(ck: dict, universe: list[str]) -> bool:
    """Return True if all universe tickers are present."""
    missing = [t for t in universe if t not in ck]
    if missing:
        print(f"[!] company_knowledge.json missing {len(missing)} / {len(universe)} universe tickers")
        print(f"    First 10 missing: {missing[:10]}")
        return False
    print(f"[✓] All {len(universe)} universe tickers present in company_knowledge.json")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Prefill company_knowledge.json")
    parser.add_argument("--guard", action="store_true", help="Only check for gaps, don't fill")
    parser.add_argument("--batch-size", type=int, default=5, help="Tickers per LLM batch")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between LLM calls")
    args = parser.parse_args()

    universe = load_json(UNIVERSE_JSON, [])
    if not universe:
        print("[!] Universe file not found or empty", file=sys.stderr)
        return 1

    ck = load_json(CK_JSON, {})

    if args.guard:
        return 0 if run_guard(ck, universe) else 1

    missing = [t for t in universe if t not in ck]
    if not missing:
        print("[✓] All universe tickers already present — nothing to do")
        return 0

    print(f"[*] Filling {len(missing)} missing tickers (one-by-one, {args.delay}s delay)")

    try:
        api_key = _load_api_key()
    except RuntimeError as e:
        print(f"[!] {e}", file=sys.stderr)
        return 1

    filled = 0
    failed = []

    for idx, sym in enumerate(missing, 1):
        print(f"  [{idx}/{len(missing)}] {sym} ...", end=" ", flush=True)

        try:
            entry = generate_one(sym, api_key)
        except Exception as e:
            print(f"✗ error: {e}", file=sys.stderr)
            failed.append(sym)
            time.sleep(args.delay)
            continue

        if entry:
            ck[sym] = entry
            filled += 1
            print(f"✓")
        else:
            failed.append(sym)
            print(f"✗")

        # Save incrementally every 20 entries
        if idx % 20 == 0:
            save_json(CK_JSON, ck)
            print(f"  [checkpoint] Saved {filled} entries so far")

        if idx < len(missing):
            time.sleep(args.delay)

    # Final guard
    print(f"\n[*] Done. Filled {filled} entries. Re-running guard...")
    ok = run_guard(ck, universe)

    if failed:
        print(f"[!] {len(failed)} tickers failed: {failed}")
        return 1

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
