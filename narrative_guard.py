"""Shared guardrails for LLM-generated narratives.

Provides fact-integrity, hallucination, banned-token, and cross-page consistency
checks used by market_analyzer.py, website/generate_sleeve_narratives_llm.py,
and generate_thinking_sleeve.py.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _read_json(path: str | Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def _age_hours(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts).total_seconds() / 3600
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Banned tokens common to financial prose
# ---------------------------------------------------------------------------
BANNED_TOKENS = [
    "rsi", "macd", "vwap", "ema", "moving average", "relative strength",
    "histogram", "overbought", "oversold", "dm-6", "readiness", "confirmation",
    "alpaca", "fmp", "sleeve", "market gate", "current price setup", "business backdrop",
]


def has_banned_tokens(text: str, extra: list[str] | None = None) -> list[str]:
    """Return list of banned tokens found in text (case-insensitive).

    Common false positives are excluded:
      - "EMA" when part of "FDA/EMA" pharmaceutical/regulatory context.
      - "EMA" when it appears as a substring of an ordinary word (e.g. "remain").
    """
    tokens = list(BANNED_TOKENS) + list(extra or [])
    low = text.lower()
    found = []
    for tok in tokens:
        tok_low = tok.lower()
        if tok_low not in low:
            continue
        # For single-word tokens, require a word boundary so "ema" does not
        # match "remain" or "demand".
        if re.fullmatch(r"[a-z0-9]+", tok_low):
            if not re.search(rf"\b{re.escape(tok_low)}\b", low):
                continue
        # Exclude "EMA" when it appears in "FDA ... EMA validation/approval"
        if tok_low == "ema":
            if re.search(r"fda[^a-z]*ema|ema[^a-z]*(validation|approval|acceptance|review)", low):
                continue
        found.append(tok)
    return found


# ---------------------------------------------------------------------------
# Number extraction
# ---------------------------------------------------------------------------
def extract_numbers(text: str) -> list[float]:
    """Extract all numeric values from text (int or decimal)."""
    # Remove common date/year ranges that are not financial figures.
    text = re.sub(r"\b20[0-9]{2}\b", "", text)
    return [
        float(m.group(1).replace(",", ""))
        for m in re.finditer(r"([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]+|[0-9]{1,3}(?:,[0-9]{3})*|[0-9]+\.[0-9]+)", text)
        if m.group(1).replace(",", "").replace(".", "").isdigit() or "," in m.group(1)
    ]


def extract_fear_greed_mentions(text: str) -> list[tuple[float, str]]:
    """Find FGI value/label mentions in generated text."""
    mentions = []
    # Match "Fear & Greed Index registers at exactly 35.94" or "FGI is 35.94" forms,
    # but keep the value close to the verb to avoid capturing unrelated numbers later
    # in the same sentence.
    pattern = re.compile(
        r"(?:fear\s*(?:&|and)?\s*greed\s*index|fgi\b)(?:[^.,;!?]{0,30})?(?:at|is|sits|reads|of|=)\s+(?:exactly\s+)?([0-9]+(?:\.[0-9]+)?)\b",
        re.IGNORECASE,
    )
    for m in pattern.finditer(text):
        try:
            val = float(m.group(1))
        except (TypeError, ValueError):
            continue
        mentions.append((val, ""))
    return mentions


def fgi_label_from_index(fgi: float) -> str:
    if fgi <= 25:
        return "Extreme Fear"
    if fgi <= 45:
        return "Fear"
    if fgi <= 55:
        return "Neutral"
    if fgi <= 75:
        return "Greed"
    return "Extreme Greed"


def market_brief_is_hallucinated(text: str, fgi: float | None, fg_label: str | None,
                                 regime: str | None = None, signal: str | None = None) -> str | None:
    """Return reason string if market brief contradicts input metrics, else None."""
    if not text or fgi is None:
        return None
    expected_label = (fg_label or fgi_label_from_index(fgi)).lower().replace(" ", "")
    mentions = extract_fear_greed_mentions(text)
    for val, label in mentions:
        if abs(val - fgi) > 3:
            return f"FGI value mismatch: text says {val}, data says {fgi}"
        if label:
            norm = label.lower().replace(" ", "")
            if expected_label not in norm and norm not in expected_label:
                return f"FGI label mismatch: text says '{label}', data says '{fg_label}'"
    # Optional regime/signal check
    if regime:
        low = text.lower()
        regime_low = str(regime).lower()
        # Only flag if a regime word is present and wrong; many briefs don't restate it.
        if regime_low not in low and any(r in low for r in ("risk-on", "risk off", "reduce", "defensive", "bullish", "bearish")):
            # Heuristic: if brief says "reduce" but data says "risk-on", flag.
            if ("reduce" in low or "defensive" in low or "bearish" in low) and regime_low in ("risk-on", "bullish"):
                return f"regime mismatch: text defensive, data {regime}"
            if ("risk-on" in low or "bullish" in low) and regime_low in ("reduce", "defensive", "risk-off"):
                return f"regime mismatch: text risk-on, data {regime}"
    return None


# ---------------------------------------------------------------------------
# Popup/watchlist field guards
# ---------------------------------------------------------------------------
def popup_field_is_valid(text: str, field: str, facts: dict, symbol: str,
                         allowed_extra_tokens: list[str] | None = None) -> tuple[bool, str]:
    """Validate one narrative field. Returns (ok, reason)."""
    if not isinstance(text, str) or not text.strip():
        return False, f"{symbol}.{field}: empty or non-string"
    low = text.lower()

    banned = has_banned_tokens(text, extra=allowed_extra_tokens)
    if banned:
        return False, f"{symbol}.{field}: banned tokens {banned}"

    # Extract numbers and compare against allowed set
    nums = extract_numbers(text)
    allowed: set[float] = set()

    # Whitelist standard portfolio slot and common drawdown/stop language
    allowed.update({10.0, 15.0, 25.0, 50.0})

    # Add rank numbers (1-25) for natural references
    allowed.update(range(1, 26))

    # Add percentages explicitly supplied in facts
    for key in ["sleeve_weight_pct", "entry_return_pct", "year_return_pct", "today_pct",
                "true_score_gap_to_rank8_points", "verified_relative_volume"]:
        v = facts.get(key)
        if v is not None:
            try:
                allowed.add(abs(round(float(v), 1)))
                allowed.add(round(abs(float(v)), 0))
            except Exception:
                pass

    # Business figures
    biz = facts.get("verified_business_figures") or {}
    for key in ("profit_growth_pct", "revenue_growth_pct", "return_on_equity_pct"):
        v = biz.get(key)
        if v is not None:
            try:
                allowed.add(abs(round(float(v), 1)))
                allowed.add(round(abs(float(v)), 0))
            except Exception:
                pass

    # Price trend returns
    for trend in facts.get("verified_price_trend", []):
        v = trend.get("return_pct")
        if v is not None:
            try:
                allowed.add(abs(round(float(v), 1)))
                allowed.add(round(abs(float(v)), 0))
            except Exception:
                pass

    # Allocation posture percentages
    allowed.update({round(p, 0) for p in facts.get("_allowed_posture_pcts", []) if p is not None})

    # Tolerance: values within 0.5 of a whitelisted value are acceptable (rounding).
    for n in nums:
        if n == 0:
            continue
        if not any(abs(n - a) <= 0.6 for a in allowed if a is not None):
            # Allow small integers that are likely sentence positions or ordinary counts
            if n > 25 and n not in (100, 2024, 2025, 2026):
                return False, f"{symbol}.{field}: unverified number {n} not in allowed set"

    return True, ""


# ---------------------------------------------------------------------------
# Source/output freshness locks
# ---------------------------------------------------------------------------
def source_freshness_hours(path: str | Path) -> float | None:
    data = _read_json(path)
    if not data:
        return None
    return _age_hours(data.get("timestamp") or data.get("last_date") or data.get("date"))


def _file_hash(path: Path) -> str:
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_data_mirror(web_path: str | Path, repo_path: str | Path,
                        grace_seconds: float = 300.0) -> str | None:
    """Return reason if web-root file content differs from repo source of truth.

    Compares MD5 hashes instead of mtimes because cp updates the destination
    mtime even when content hasn't changed, causing false alarms every sync.

    grace_seconds: if the web file was written within this window, suppress the
    alert (pipeline may still be syncing or a generator may have just finished).
    """
    from time import time as _now
    web_path = Path(web_path)
    repo_path = Path(repo_path)
    if not web_path.exists():
        return f"{web_path} missing"
    if not repo_path.exists():
        return f"{repo_path} mirror missing"
    web_hash = _file_hash(web_path)
    repo_hash = _file_hash(repo_path)
    if web_hash != repo_hash:
        # Grace period: if web file was written very recently, the pipeline
        # or a generator may still be in the process of syncing. Suppress.
        web_mtime = web_path.stat().st_mtime
        if _now() - web_mtime < grace_seconds:
            return None
        return f"{repo_path} content differs from web root"
    return None


def output_predates_source(output_path: str | Path, source_paths: list[str | Path],
                           max_skew_minutes: float = 5.0) -> str | None:
    """Return reason if output is older than any source (timestamp skew)."""
    from datetime import timedelta
    out = _read_json(output_path)
    if not out:
        return None  # missing output is handled elsewhere
    out_ts = out.get("timestamp") or out.get("last_date")
    if not out_ts:
        return f"{output_path} has no timestamp"
    try:
        out_dt = datetime.fromisoformat(out_ts.replace("Z", "+00:00"))
        if out_dt.tzinfo is None:
            out_dt = out_dt.replace(tzinfo=timezone.utc)
    except Exception:
        return f"{output_path} invalid timestamp {out_ts}"
    for src in source_paths:
        data = _read_json(src)
        if not data:
            continue
        # Prefer semantic data date over file-write timestamp. A state file
        # written at 02:00 UTC may carry last_date=previous close; narratives
        # for that close are not stale just because the file was touched.
        src_ts = data.get("last_date") or data.get("date") or data.get("timestamp")
        if not src_ts:
            continue
        try:
            src_dt = datetime.fromisoformat(str(src_ts).replace("Z", "+00:00"))
            if src_dt.tzinfo is None:
                src_dt = src_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if out_dt < src_dt - timedelta(minutes=max_skew_minutes):
            return f"{output_path} ({out_ts}) predates {src} ({src_ts})"
    return None


# ---------------------------------------------------------------------------
# Cross-page consistency checks
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Thinking-note allocation integrity
# ---------------------------------------------------------------------------
def thinking_allocation_issue(text: str, stocks_pct: float, shy_pct: float,
                              cash_pct: float) -> str | None:
    """Check a thinking-note's allocation description against the actual book.

    Catches two failure modes seen in the wild (Grok review 2026-12-21):
      - explicit percentages that don't match the real split, and
      - paraphrases ("half in stocks", "the rest in Treasuries") that were
        derived from the TARGET sleeve while the actual book sat mostly in
        cash because the defensive gate blocked new buys.

    Returns a reason string on mismatch, else None. Tolerances absorb normal
    price drift between the note's close date and the current state.
    """
    low = text.lower()

    def _mismatch(kind: str, stated: float, actual: float, tol: float) -> str | None:
        return (f"stated {kind} {stated}% vs actual {actual:.1f}%"
                if abs(stated - actual) > tol else None)

    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*%\s*(?:of the (?:book|portfolio)\s+)?in cash", low):
        r = _mismatch("cash", float(m.group(1)), cash_pct, 3.5)
        if r:
            return r
    for m in re.finditer(r"cash[^%.]{0,20}?(\d+(?:\.\d+)?)\s*%", low):
        r = _mismatch("cash", float(m.group(1)), cash_pct, 3.5)
        if r:
            return r
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*%\s*(?:of the (?:book|portfolio)\s+)?in stocks", low):
        r = _mismatch("stocks", float(m.group(1)), stocks_pct, 4.0)
        if r:
            return r
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*%\s*(?:of the (?:book|portfolio)\s+)?in (?:short-term\s+)?treasuries", low):
        r = _mismatch("Treasuries", float(m.group(1)), shy_pct, 4.0)
        if r:
            return r
    if re.search(r"\b(?:roughly|about|around)?\s*half\b[^.]*\bin stocks", low):
        if not (38 <= stocks_pct <= 62):
            return f"'half in stocks' claim vs actual {stocks_pct:.1f}% stocks"
    if re.search(r"(?:rest|remainder)\b[^.]*(?:parked\s+)?in (?:short-term\s+)?treasuries"
                 r"|most(?:ly)?\b[^.]*parked in (?:short-term\s+)?treasuries", low):
        if shy_pct < cash_pct - 5:
            return (f"claims rest/mostly in Treasuries but SHY is {shy_pct:.1f}% "
                    f"vs cash {cash_pct:.1f}%")
    return None


def _check_sleeve_rank_consistency(signal: dict, sw: dict, popup: dict) -> list[str]:
    """Validate sleeve engine rules: incoming rank <= 8, current holdings <= 12
    unless outgoing. Popup-vs-watchlist rank comparison is intentionally omitted
    because the frontend now resolves ranks live from sleeve_live_overlay.json.
    """
    issues: list[str] = []
    ranks = {it.get("symbol"): it.get("rank") for it in sw.get("watchlist", []) if it.get("symbol")}
    outgoing = set(signal.get("outgoing", []))
    for s in signal.get("incoming", []):
        r = ranks.get(s)
        if r is None:
            issues.append(f"incoming {s} not ranked in sleeve_watchlist")
        elif r > 8:
            issues.append(f"incoming {s} at rank {r} exceeds entry threshold 8 (backfill regression)")
    for s in signal.get("current", []):
        if s in ("CASH", "SHY", "QQQ", "GLD", "TLT") or s in outgoing:
            continue
        r = ranks.get(s)
        if r is None:
            issues.append(f"current holding {s} not ranked in sleeve_watchlist")
        elif r > 12:
            issues.append(f"current holding {s} at rank {r} exceeds retention threshold 12")
    return issues


def _check_company_names(watchlist: dict | None, popup: dict | None) -> list[str]:
    """Fail if any narrative uses the raw ticker as the display company name.

    This catches generator regressions or stale files where company_names.json
    was missing at generation time. Real company names must be present.
    """
    issues: list[str] = []
    narratives = (watchlist or {}).get("narratives", {})
    for symbol, item in narratives.items():
        company = (item or {}).get("company")
        if not company or company == symbol:
            issues.append(f"watchlist company missing/raw: {symbol}")
    for symbol, item in ((popup or {}).get("holdings", {}) or {}).items():
        company = (item or {}).get("company")
        if not company or company == symbol:
            issues.append(f"popup company missing/raw: {symbol}")
    return issues


def _detect_trade_round_trips(
    trades: dict | None,
    *,
    within_days: int | None = 7,
    after_date: str | None = None,
) -> list[str]:
    """Return symbols with both BUY and SELL on the same ET date.

    These round-trips can be narrated misleadingly as simple exits, so the
    trade bulletin (and thinking digest) must explicitly call out the add-then-exit.

    By default only scans the last `within_days` days so that old monthly
    rebalancing bookkeeping (e.g. Dec 7) does not keep warning forever in a
    digest that only discusses recent decisions. Pass `within_days=None` or
    `after_date` to override.
    """
    if not trades:
        return []
    from datetime import date as _date, timedelta

    cutoff = None
    if after_date:
        cutoff = after_date
    elif within_days is not None:
        cutoff = (_date.today() - timedelta(days=within_days)).isoformat()
    by_date_sym: dict[str, set[str]] = {}
    for t in trades.get("trades", []):
        ts = t.get("timestamp", "")
        if not ts or not isinstance(ts, str):
            continue
        date = ts[:10]
        if cutoff and date < cutoff:
            continue
        sym = t.get("symbol", "")
        action = (t.get("action") or "").upper()
        if not sym or action not in ("BUY", "SELL"):
            continue
        key = f"{date}:{sym}"
        if key not in by_date_sym:
            by_date_sym[key] = set()
        by_date_sym[key].add(action)
    round_trips = []
    for key, actions in by_date_sym.items():
        if "BUY" in actions and "SELL" in actions:
            round_trips.append(key.split(":", 1)[1])
    return sorted(set(round_trips))


def _check_internal_breadth_methodology(mr: dict | None) -> list[str]:
    """Warn if internal-breadth fields are custom-universe figures that differ from public trackers.

    These are methodology differences, not raw errors, but a sharp reader will
    compare them to exchange/StockCharts counts. Emit warnings so they are logged
    and surfaced without failing the pipeline closed.
    """
    issues: list[str] = []
    if not mr:
        return issues
    ib = mr.get("internal_breadth", {})
    if ib.get("mcClellan_oscillator") is not None and abs(ib.get("mcClellan_oscillator", 0)) > 200:
        issues.append(f"custom McClellan oscillator {ib['mcClellan_oscillator']} differs from public classic figure")
    if ib.get("new_highs") is not None and ib.get("new_highs") < 20 and ib.get("new_lows") == 0:
        issues.append(f"new highs/lows {ib.get('new_highs')}/{ib.get('new_lows')} on custom universe may not match exchange counts")
    vc = mr.get("vol_credit", {})
    if vc.get("vix_term_source") == "fred_vix_vxv" and vc.get("vix_term_ratio") is not None:
        issues.append(f"VIX term ratio uses VIX/VXV ({vc['vix_term_ratio']}); public trackers often use VIX/VIX3M")
    return issues


def _market_regime_component_schema(mr: dict) -> list[str]:
    """Validate that market_regime.json components contain the data the radar page expects."""
    issues: list[str] = []
    comp = mr.get("components", {})

    # Primary trend
    pt = comp.get("primary_trend", {})
    if not pt or pt.get("composite_score") is None:
        issues.append("primary_trend missing composite_score")
    if not pt.get("SPY") or not pt.get("QQQ"):
        issues.append("primary_trend missing SPY/QQQ detail")

    # Internal breadth
    ib = comp.get("internal_breadth", {})
    if ib.get("overall_score") is None:
        issues.append("internal_breadth missing overall_score")
    if not ib.get("ema50") or ib.get("ema50").get("total") is None:
        issues.append("internal_breadth missing ema50 detail")

    # Volatility & credit
    vc = comp.get("vol_credit", {})
    if vc.get("score") is None:
        issues.append("vol_credit missing score")
    if vc.get("vix_value") is None:
        issues.append("vol_credit missing vix_value")
    credit = vc.get("credit", {})
    if credit.get("spread_bp") is None and credit.get("ratio") is None:
        issues.append("vol_credit.credit missing spread_bp and ratio (no credit detail)")

    # Fundamentals
    fb = comp.get("fmp_fundamental_breadth", {})
    if not fb or fb.get("aggregate", {}).get("fcf_positive") is None:
        issues.append("fundamentals missing fmp_fundamental_breadth.aggregate.fcf_positive")

    # Lenses object must contain all 5 expected keys
    expected_lenses = {"trend_stress", "breadth", "credit_rates", "options_sentiment", "fundamentals"}
    actual_lenses = set(mr.get("lenses", {}).keys())
    missing = expected_lenses - actual_lenses
    if missing:
        issues.append(f"market_regime.json lenses missing {missing}")

    return issues


# ---------------------------------------------------------------------------
# Static asset mirror guard (HTML files can drift between repo and web root)
# ---------------------------------------------------------------------------
def ensure_html_mirror(web_path: str | Path, repo_path: str | Path) -> str | None:
    """Return reason if web-root HTML file content differs from repo source of truth."""
    web_path = Path(web_path)
    repo_path = Path(repo_path)
    if not web_path.exists():
        return f"{web_path} missing"
    if not repo_path.exists():
        return f"{repo_path} mirror missing"
    web_hash = _file_hash(web_path)
    repo_hash = _file_hash(repo_path)
    if web_hash != repo_hash:
        return f"{repo_path} content differs from web root"
    return None


def validate_js_balance(html_path: str | Path) -> str | None:
    """Basic brace/paren balance check for inline JS in an HTML file."""
    html = Path(html_path)
    if not html.exists():
        return f"{html} missing"
    content = html.read_text(encoding="utf-8")
    # Extract last/longest inline script block
    import re
    scripts = [
        m.group(2)
        for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", content, re.DOTALL)
        if not m.group(1).strip() and m.group(2).strip()
    ]
    if not scripts:
        return None
    js = max(scripts, key=len)
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for ch in js:
        if ch in pairs:
            stack.append(ch)
        elif ch in pairs.values():
            if not stack:
                return f"unexpected closing '{ch}' in {html} JS"
            last = stack.pop()
            if pairs[last] != ch:
                return f"mismatched '{last}' / '{ch}' in {html} JS"
    if stack:
        return f"unclosed '{stack[-1]}' in {html} JS"
    return None


def cross_page_audit(web_dir: str | Path = "/var/www/hedge-fund-website",
                     data_dir: str | Path = "/opt/stonk-ai/dm_paper") -> dict[str, Any]:
    """Run full cross-page consistency audit and return report dict."""
    web = Path(web_dir)
    data = Path(data_dir)
    failures = []
    warnings = []

    mr = _read_json(web / "dm_paper" / "market_regime.json") or _read_json(data / "market_regime.json")
    popup = _read_json(web / "popup_content.json")
    watchlist = _read_json(web / "watchlist_narratives.json")
    thinking = _read_json(web / "thinking_stream.json")
    state = _read_json(data / "sleeve_state.json")
    sw = _read_json(data / "sleeve_watchlist.json")
    signal = _read_json(data / "sleeve_rebalance_signal.json")
    trades = _read_json(web / "trades_log.json")

    if mr:
        brief = mr.get("market_brief", "")
        reason = market_brief_is_hallucinated(brief, mr.get("fear_greed_index"),
                                                mr.get("fear_greed_label"),
                                                mr.get("regime"), mr.get("signal_label"))
        if reason:
            failures.append(f"market_brief hallucinated: {reason}")
        if _age_hours(mr.get("timestamp")) is not None and _age_hours(mr.get("timestamp")) > 2:
            warnings.append("market_regime.json is >2h old")

    # Data-mirror guard: web root must match the repo source of truth.
    # For HTML files, the canonical source is /opt/stonk-ai/*.html (repo root).
    # For narrative JSON files, the canonical source is /opt/stonk-ai/website/*.json.
    # The sync script copies to /var/www/hedge-fund-website/website/ for JSON files.
    # NOT the /opt/stonk-ai/website/ mirror which is a build artifact.
    # The sync script copies repo root → web root directly.
    for web_file, repo_file in [
        (web / "portfolio_data.json", Path("/opt/stonk-ai/portfolio_data.json")),
        (web / "website" / "popup_content.json", Path("/opt/stonk-ai/website/popup_content.json")),
        (web / "website" / "watchlist_narratives.json", Path("/opt/stonk-ai/website/watchlist_narratives.json")),
        (web / "website" / "thinking_stream.json", Path("/opt/stonk-ai/website/thinking_stream.json")),
        (web / "market-analyzer.html", Path("/opt/stonk-ai/market-analyzer.html")),  # repo root is source
    ]:
        reason = ensure_data_mirror(web_file, repo_file)
        if reason:
            failures.append(reason)

    # HTML JS syntax guard: catch unbalanced braces/parens in inline scripts before deploy.
    for html_file in [web / "market-analyzer.html", web / "index.html", web / "thinking.html"]:
        reason = validate_js_balance(html_file)
        if reason:
            failures.append(reason)

    # Sleeve engine rule guard: catch backfill regression, universe shrinkage,
    # and stale narratives.
    if signal and sw:
        if sw.get("source") != "sleeve":
            failures.append(f"sleeve_watchlist source={sw.get('source')!r} (expected sleeve)")
        wl_len = len(sw.get("watchlist", []))
        if wl_len < 10:
            failures.append(f"sleeve_watchlist has only {wl_len} entries")
        elif wl_len < 25:
            warnings.append(f"sleeve_watchlist has only {wl_len} entries (expected >= 25 for full universe coverage)")
        rank_issues = _check_sleeve_rank_consistency(signal, sw, popup or {})
        failures.extend(rank_issues)
        company_issues = _check_company_names(watchlist, popup)
        failures.extend(company_issues)

    if mr:
        methodology_warnings = _check_internal_breadth_methodology(mr)
        warnings.extend(methodology_warnings)

    # Sleeve universe size guard: ensure the engine is actually scanning the
    # S&P 500 (~500 names) and not a silently-shrunk subset.
    universe_path = Path(data_dir) / "ndx_universe.json"
    if universe_path.exists():
        try:
            universe = json.loads(universe_path.read_text())
            universe_size = len(universe) if isinstance(universe, list) else 0
            if universe_size < 400:
                failures.append(f"sleeve universe size {universe_size} (expected >= 400 S&P 500 names)")
            # Universe freshness: warn if the file has not been refreshed in 14 days.
            mtime = universe_path.stat().st_mtime
            age_days = (datetime.now(timezone.utc).timestamp() - mtime) / 86400
            if age_days > 14:
                warnings.append(f"sleeve universe file is {age_days:.1f} days old; run refresh_sleeve_universe.py")
        except Exception as exc:
            failures.append(f"could not read sleeve universe file: {exc}")
    else:
        failures.append("sleeve universe file dm_paper/ndx_universe.json is missing")

    # Market regime component schema guard: ensure radar page has the data it expects.
    if mr:
        schema_issues = _market_regime_component_schema(mr)
        failures.extend(schema_issues)

    # Grace period after rebalance: holdings change at 22:35/02:35, narratives
    # refresh at 22:45/02:45/06:15/23:00. Skip holdings check for 35 min after
    # a rebalance to avoid false alerts during the expected transient gap.
    rebalance_ts = state.get("last_rebalance_at") if state else None
    since_rebalance = _age_hours(rebalance_ts)
    in_rebalance_grace = since_rebalance is not None and since_rebalance * 60 < 35

    if state and popup and not in_rebalance_grace:
        state_syms = {s for s in state.get("holdings", {}) if s != "CASH"}
        popup_syms = set(popup.get("holdings", {}).keys())
        if not state_syms.issubset(popup_syms):
            failures.append(f"popup missing holdings: {state_syms - popup_syms}")
        if not popup_syms.issubset(state_syms):
            warnings.append(f"popup has extra holdings: {popup_syms - state_syms}")
    elif in_rebalance_grace:
        # Intentionally no-op: transient mismatch expected after rebalance.
        pass

    # Rank is now resolved live from sleeve_live_overlay.json on the frontend,
    # so popup_content.json may contain placeholders. Do not compare popup ranks
    # to sleeve_watchlist ranks here.

    if sw and watchlist:
        wl_syms = set(watchlist.get("narratives", {}).keys())
        sw_syms = {w["symbol"] for w in sw.get("watchlist", []) if isinstance(w, dict)}
        if not wl_syms.issubset(sw_syms):
            failures.append(f"watchlist_narratives symbols not in sleeve_watchlist: {wl_syms - sw_syms}")

    if signal and mr:
        radar = signal.get("radar", {})
        if radar.get("fgi") is not None and mr.get("fear_greed_index") is not None:
            if abs(float(radar["fgi"]) - float(mr["fear_greed_index"])) > 5:
                warnings.append(f"radar FGI drift: rebalance_signal={radar['fgi']} vs market_regime={mr['fear_greed_index']}")

    # Freshness locks
    for out_path, src_paths in [
        (web / "popup_content.json", [data / "sleeve_state.json", data / "sleeve_holdings.json", data / "sleeve_watchlist.json"]),
        (web / "watchlist_narratives.json", [data / "sleeve_watchlist.json"]),
        (web / "thinking_stream.json", [data / "sleeve_state.json", web / "trades_log.json"]),
    ]:
        reason = output_predates_source(out_path, src_paths)
        if reason:
            failures.append(reason)

    if thinking and state:
        digests = [e for e in thinking.get("entries", [])
                   if e.get("type") == "digest" and e.get("text")]
        digests.sort(key=lambda e: str(e.get("ts", "")), reverse=True)
        eq = state.get("equity") or 0
        if digests and eq:
            h = state.get("holdings", {})
            shy_v = h.get("SHY") or 0
            stk_v = sum(v for k, v in h.items() if k not in ("CASH", "SHY"))
            csh_v = state.get("cash") or h.get("CASH") or 0
            reason = thinking_allocation_issue(
                digests[0]["text"],
                stk_v / eq * 100, shy_v / eq * 100, csh_v / eq * 100,
            )
            if reason:
                failures.append(f"thinking digest allocation mismatch: {reason}")

    if trades and thinking:
        recent_days = sorted({t.get("date") for t in trades.get("trades", []) if t.get("date")}, reverse=True)[:5]
        decision_days = {e.get("et_date") for e in thinking.get("entries", []) if e.get("type") == "decision" and e.get("et_date")}
        for d in recent_days:
            if d not in decision_days:
                warnings.append(f"trade day {d} missing in thinking_stream decisions")

    if trades and thinking:
        # Round-trip guard: only flag same-day BUY+SELL pairs that occurred on
        # the same ET date as the latest digest. The digest only describes the
        # current session, so ancient rebalancing bookkeeping (e.g. Dec 7) is
        # irrelevant to narrative accuracy.
        latest_digest = next((e for e in sorted(thinking.get("entries", []),
                                                key=lambda x: str(x.get("ts", "")),
                                                reverse=True)
                              if e.get("type") == "digest"), None)
        digest_date = str(latest_digest.get("et_date") or latest_digest.get("date") or "")[:10] if latest_digest else None
        rt = _detect_trade_round_trips(trades, after_date=digest_date) if digest_date else []
        if rt:
            warnings.append(f"same-day round-trip trades detected: {', '.join(rt)}")
            if latest_digest:
                digest_text = (latest_digest.get("text") or "").lower()
                for sym in rt:
                    # Only check if the digest actually discusses this symbol.
                    if sym.lower() not in digest_text:
                        continue
                    # Flag if the digest mentions the exit side without any buy/add/reversal framing.
                    exit_terms = (f"sold {sym.lower()}", f"exited {sym.lower()}",
                                  f"trimmed {sym.lower()}")
                    add_terms = (f"bought {sym.lower()}", f"added to {sym.lower()}",
                                 f"reversal", f"bought and then")
                    has_exit = any(t in digest_text for t in exit_terms)
                    has_add = any(t in digest_text for t in add_terms)
                    if has_exit and not has_add:
                        warnings.append(f"thinking digest may misrepresent {sym} round-trip as a simple exit")

    # Validate narrative figures match underlying data.
    figure_failures = _validate_narrative_figures(popup, watchlist, sw)
    failures.extend(figure_failures)

    return {
        "ok": not failures,
        "failures": failures,
        "warnings": warnings,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


MATERIAL_FAILURE_PATTERNS = [
    "market_brief hallucinated",
    "sleeve_watchlist source=",
    "sleeve_watchlist has only",
    "sleeve universe size",
    "sleeve universe file is",
    "popup missing holdings",
    "thinking digest allocation mismatch",
    "JS syntax error",
    "could not read sleeve universe",
    "sleeve universe file dm_paper/ndx_universe.json is missing",
]


def _is_material_failure(failure: str) -> bool:
    """Return True if a failure is material enough to alert on."""
    # Data-mirror diffs are usually transient deploy lag — not material.
    if "content differs from web root" in failure:
        return False
    for pat in MATERIAL_FAILURE_PATTERNS:
        if pat in failure:
            return True
    return False


def send_failure_alert(failures: list[str], log_dir: str | Path = "/opt/stonk-ai/logs") -> None:
    """Send a Telegram alert for material guard failures if configured."""
    material = [f for f in failures if _is_material_failure(f)]
    if not material:
        return
    try:
        env_file = Path("/opt/stonk-ai/.secrets/telegram.env")
        token = ""
        chat_id = ""
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("TELEGRAM_CHAT_ID="):
                chat_id = line.split("=", 1)[1].strip().strip('"')
        if not token or not chat_id:
            return
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        summary = "; ".join(material)
        message = (
            f"🚨 narrative_guard FAILED at {ts}\n"
            f"{summary}\n"
            f"Check /opt/stonk-ai/logs/narrative_audit_*.json for details."
        )
        import requests
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        requests.post(url, json={"chat_id": chat_id, "text": message}, timeout=15)
    except Exception:
        pass


def _validate_narrative_figures(popup: dict, watchlist: dict, sleeve_watchlist: dict | None) -> list[str]:
    """Validate that narrative figures match underlying data. Returns list of failures."""
    failures = []
    sw = (sleeve_watchlist or {}).get("watchlist", []) if isinstance(sleeve_watchlist, dict) else []
    sw_lookup = {w.get("symbol"): w for w in sw if isinstance(w, dict)}

    # Check popup holdings
    for sym, item in (popup.get("holdings") or {}).items():
        if not isinstance(item, dict):
            continue
        sw_item = sw_lookup.get(sym)
        if not sw_item:
            continue
        mo252 = sw_item.get("momentum_252d")
        text = " ".join(str(v) for v in item.values() if isinstance(v, str))
        # Look for suspiciously large year-return claims
        if mo252 is not None and mo252 < 50:
            # If the true 252-day return is modest, flag "doubled" / "tripled" claims
            if re.search(r"(more than doubled|tripled|quadrupled|more than tripled)", text, re.IGNORECASE):
                failures.append(f"{sym} popup claims large multi-year gain but 252d return is {mo252:.1f}%")
        # Flag contradictory hold/exit statements
        tier = sw_item.get("tier") or sw_item.get("display_tier") or sw_item.get("signal_tier")
        mo21 = sw_item.get("momentum_21d")
        is_exiting = tier == "EXITING" or (mo21 is not None and mo21 <= -10)
        if is_exiting:
            if re.search(r"(not a reason to exit|data still justifies ownership|exiting would lock in a loss|the broader uptrend remains intact|under short-term pressure but)", text, re.IGNORECASE):
                failures.append(f"{sym} popup contradicts exit signal (tier={tier}, mo21={mo21})")

    # Check watchlist narratives
    for sym, item in (watchlist.get("narratives") or {}).items():
        if not isinstance(item, dict):
            continue
        sw_item = sw_lookup.get(sym)
        if not sw_item:
            continue
        mo252 = sw_item.get("momentum_252d")
        text = " ".join(str(v) for v in item.values() if isinstance(v, str))
        if mo252 is not None and mo252 < 50:
            if re.search(r"(more than doubled|tripled|quadrupled|more than tripled)", text, re.IGNORECASE):
                failures.append(f"{sym} watchlist claims large multi-year gain but 252d return is {mo252:.1f}%")
        tier = sw_item.get("tier") or sw_item.get("display_tier") or sw_item.get("signal_tier")
        mo21 = sw_item.get("momentum_21d")
        is_exiting = tier == "EXITING" or (mo21 is not None and mo21 <= -10)
        if is_exiting:
            if re.search(r"(not a reason to exit|data still justifies ownership|exiting would lock in a loss|the broader uptrend remains intact|under short-term pressure but|investment case rests on|justifies continued ownership)", text, re.IGNORECASE):
                failures.append(f"{sym} watchlist contradicts exit signal (tier={tier}, mo21={mo21})")

    return failures


def persist_audit_report(report: dict, log_dir: str | Path = "/opt/stonk-ai/logs") -> Path:
    """Write a dated JSON copy of the cross-page audit report.

    Keeps the last 90 days so drift trends can be reviewed later.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = log_dir / f"narrative_audit_{day}.json"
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
    if not report.get("ok"):
        send_failure_alert(report.get("failures", []))
    return path


if __name__ == "__main__":
    import sys
    report = cross_page_audit()
    persist_audit_report(report)
    print(json.dumps(report, indent=2))
    sys.exit(0 if report["ok"] else 1)
