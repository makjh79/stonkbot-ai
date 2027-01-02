#!/usr/bin/env python3
"""
Sleeve-era thinking stream generator.

The old stream narrated the intraday strategy (tier caps, trims, cycles) which
no longer exists. This generator matches the actual strategy cadence:
monthly-rebalanced momentum with dual-threshold hysteresis (buy rank <= 8,
held until rank > 12, basket of 10).

Entry types (deterministic, no LLM):
  digest   - daily note after the morning scoring: what the bot did and why
             (trades with reasons, queued actions, book state)
  boundary - event: a name crosses a decision boundary (buy zone #8,
             top 10, exit buffer #11-12, exit line >#12)
  decision - event: real executions from trades_log.json, grouped by day
  gate     - event: DM-6 regime flip (risk-on <-> defensive)

Reads:  dm_paper/sleeve_watchlist.json  (rank, prev_rank, buy_status)
        dm_paper/sleeve_state.json      (equity, cash, holdings, gate)
        dm_paper/sleeve_rebalance_signal.json
        /var/www/hedge-fund-website/trades_log.json
Writes: website/thinking_stream.json + web root copy (atomic).
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

import market_calendar
from narrative_guard import thinking_allocation_issue

BASE = Path(os.environ.get("STONKBOT_BOT_DIR", "/opt/stonk-ai"))
DATA = Path(os.environ.get("STONKBOT_DATA_DIR", BASE))
WEB = Path(os.environ.get("STONKBOT_WEB_DIR", "/var/www/hedge-fund-website"))

WATCHLIST = DATA / "dm_paper" / "sleeve_watchlist.json"
STATE = DATA / "dm_paper" / "sleeve_state.json"
SIGNAL = DATA / "dm_paper" / "sleeve_rebalance_signal.json"
TRADES = WEB / "trades_log.json"
POPUP_OUT = WEB / "popup_content.json"
OUT_REPO = BASE / "website" / "thinking_stream.json"
OUT_WEB = WEB / "website" / "thinking_stream.json"
DIARY_REPO = BASE / "website" / "diary.json"
DIARY_WEB = WEB / "diary.json"

ERA = "sleeve-v2"
NOTE_VERSION = 4  # bump when trade-narration logic changes enough to invalidate old digests
SLEEVE_ERA_START = "2026-12-06"  # sleeve-v2 daily-momentum era start (first trades Mon Dec 7)
BUY_LINE = 8
EXIT_LINE = 12
TOP_N = 10
MAX_ENTRIES = 400


NUM2WORDS = {
    0: "zero", 1: "one", 2: "two", 3: "three", 4: "four",
    5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
    10: "ten", 11: "eleven", 12: "twelve", 13: "thirteen",
    14: "fourteen", 15: "fifteen", 16: "sixteen",
}


def num2words(n: int) -> str:
    """Convert small integers to words for narrative flow."""
    return NUM2WORDS.get(n, str(n))

MODEL = os.environ.get("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
LLM_BASE = os.environ.get("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
BANNED_TOKENS = [
    "rsi", "macd", "vwap", "moving average", "relative strength",
    "histogram", "overbought", "oversold", "dm-6", "readiness", "confirmation",
]


def load_llm_key() -> str | None:
    """Key file follows the configured provider. DeepInfra is primary since
    2026-12-15; Ollama Cloud and old SiliconFlow are fallbacks."""
    candidates = []
    if os.environ.get("STONKBOT_LLM_KEY_FILE"):
        candidates.append(os.environ["STONKBOT_LLM_KEY_FILE"])
    if "deepinfra" in LLM_BASE:
        candidates.append("/opt/stonk-ai/.secrets/deepinfra_narrative.key")
    candidates.append("/opt/stonk-ai/.secrets/ollama.key" if "ollama" in LLM_BASE
                      else "/opt/stonk-ai/.secrets/siliconflow.key")
    for p in candidates:
        try:
            return Path(p).read_text(encoding="utf-8").strip() or None
        except Exception:
            continue
    return None


def llm_day_note(facts: dict, prior_notes: list[str]) -> str | None:
    """Free-flowing analyst voice for the daily note. None on any failure."""
    api_key = load_llm_key()
    if not api_key:
        return None
    prior = "\n".join(f"- {n}" for n in prior_notes[:3]) or "(none yet)"
    prompt = f"""You are the portfolio analyst for a public $100K momentum-investing experiment at stonkbot.ai. Write today's short closing note for a retail-investor audience.

Voice (this matters most): a professional investment advisor walking a retail client through their statement. Warm, clear, and confident. Every move gets a reason a first-time investor can understand. Short sentences, plain words. No analyst stiffness, no jargon, no emojis, no hashtags. Do not start with the date, "As of today", "The portfolio", "It is worth noting", or "Overall".

How the strategy works (never name indicators): 25 stocks are ranked by momentum after every close; a name is bought once it reaches the top 8, held until it falls past 12, and the book holds 10 names.

Today's facts ({facts['label']} close):
- Book: {facts['n_held']} names, equity ${facts['equity_k']}. Current allocation: {facts['stk_pct']}% stocks, {facts['shy_pct']}% short-term Treasuries (SHY), {facts['cash_pct']}% cash. Use these exact numbers when you describe how the book is split — never round them into words like 'half', 'mostly', or 'the rest'.
- Market posture: {facts['posture']} The target stock sleeve is {facts['stock_pct']} of the book. {facts['gate_note']} Do not describe the portfolio as defensive unless the posture says defensive.
- Trades executed today, with reasons and ranks: {facts['trades'] or 'none'} (a symbol listed as both sold and bought today falls into one of two cases: if the sell is much larger than the buy or the symbol is no longer held, it is a SAME-DAY REVERSAL — the bot added then fully exited in one session, so narrate it once and explain the reversal; if the sell and buy are roughly equal, it is a bookkeeping refresh — narrate it once as a same-day reset, never as two separate decisions; and never say new buys are on hold or paused when buys appear in this list)
- Trade rationale recap (deterministic, already published to the site): {facts['trade_recap'] or 'no recap available'}
- Exact trade classification (use these counts and lists VERBATIM — never call an add a 'new name', and never write a count that disagrees with these lists): {facts['trade_counts']}
- Stock buys today (non-SHY symbols bought and not sold, counted by symbol, not by fill): {facts['n_stock_buys']} stock(s): {', '.join(facts['stock_buys']) if facts['stock_buys'] else 'none'}. SHY bought today: {'yes' if facts['shy_bought'] else 'no'}. Total fills today: {facts['n_fills']}. NEVER say SHY is a stock or that it ranked on the momentum screen. If stocks and SHY were both bought, say the stock count and name SHY separately (e.g., "We added to N existing stocks today — ... — and added to SHY, the short-term Treasury holding."). Only say a stock "ranked inside the top 8" when its recorded rank is 1 through 8. If a stock's recorded rank is 9 or higher, state the actual rank (e.g., "BE ranked #9").
- Next trading session: {facts['next_session']}. Never say 'tomorrow' when you mean the next session — markets may be closed for weekends/holidays. Say 'at the next session' or name the day ('{facts['next_session']}').
- Decision-boundary events affecting future trades: {facts['boundaries'] or 'none'}

Rules:
- 1-2 very short sentences. Write like a professional advisor explaining the day to a first-time visitor on the homepage. Say what the bot did today and the plain reason why. Short sentences, plain words. No jargon, no emojis, no hashtags. Must fit on a small mobile screen without wrapping to more than three lines.
- For each trade, mention the ticker, the action, and the plain-English reason: e.g. 'sold SBUX because it dropped past the top-12 retention line' or 'bought CSCO because it moved into the top-8 buy zone'. Do not list raw numbers without explaining what they mean.
- Never narrate leaderboard positions, rank changes, or which names climbed or slipped — rank mechanics are invisible plumbing, not the story. Mention a rank only when it directly caused or is about to cause a trade.
- Plain language only. Never use: {', '.join(BANNED_TOKENS)}.
- If nothing happened, say so plainly — honesty over drama. Quiet days are the strategy working.
- Mention specific tickers only when they were traded or sit on a decision boundary; skip the rest.
- Do not state the book is 'mostly parked in short-term Treasuries' unless the posture above explicitly says defensive.
- When you mention the allocation, give the real three-way split (stocks / Treasuries / cash) with the numbers above; never claim the non-stock portion is all in Treasuries when cash is significant.
- Do not reuse openings or phrasing from recent notes:
{prior}

Also write 'headline': one telegraphic line of at most 70 characters summarizing the day for a notification glance — e.g. 'Trimmed AMD for cash; defensive posture held' or 'Quiet day, no trades; accumulate posture continues'. Lead with the action (or the absence of one), then the posture. No period at the end, no jargon, no emojis.

Return JSON: {{"note": "...", "headline": "..."}}"""
    try:
        resp = requests.post(
            LLM_BASE + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": MODEL, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.7, "max_tokens": 6000, "response_format": {"type": "json_object"}},
            timeout=300,
        )
        if resp.status_code != 200:
            print(f"[WARN] day-note LLM HTTP {resp.status_code}: {resp.text[:160]}", file=sys.stderr)
            return None
        content = resp.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", content, re.DOTALL)
        data = json.loads(m.group(0)) if m else {}
        note = (data.get("note") or "").strip()
        low = note.lower()
        if not (80 <= len(note) <= 500):
            print(f"[WARN] day-note LLM length {len(note)} out of range; falling back", file=sys.stderr)
            return None
        banned_found = [tok for tok in BANNED_TOKENS if tok.lower() in low]
        if banned_found:
            print(f"[WARN] day-note LLM used banned jargon {banned_found}; note preview: {note[:200]}; falling back", file=sys.stderr)
            return None
        headline = (data.get("headline") or "").strip()
        if len(headline) > 80:
            headline = headline[:77].rsplit(" ", 1)[0].rstrip(" ,;—-") + "…"
        return {"note": note, "headline": headline}
    except Exception as exc:
        print(f"[WARN] day-note LLM failed: {exc}", file=sys.stderr)
        return None

ET = timezone(timedelta(hours=-4))  # display only; et_date comes from data files


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default if default is not None else {}


def atomic_write(path: Path, payload: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)
    os.chmod(path, 0o644)
    try:
        os.chown(path, 999, 999)  # stonkai
    except PermissionError:
        pass


def _correct_digest_text(note_text: str, headline: str, day_counts: dict,
                          rank_context: dict[str, dict], et_date: str) -> tuple[str, str]:
    """Post-generation correction: enforce consistent counts and rank claims.

    - Replace any count-of-positions that mixes SHY with stocks.
    - Ensure stock count matches day_counts['stock_buys'].
    - Ensure any 'ranked inside the top 8' claim only applies to symbols whose
      recorded rank is 1-8; for rank 9+ replace with actual rank; for missing
      rank remove the claim.
    - Ensure SHY is never described as ranked on the momentum screen.
    """
    n_stocks = len(day_counts["stock_buys"])
    stock_list = day_counts["stock_buys"]
    shy = day_counts["shy_bought"]

    # Correct common SHY-as-stock phrases.
    # e.g. "We added to ten existing positions today — DD, ... and SHY"
    if shy and stock_list:
        # If the note contains a list that ends with ", and SHY", rewrite it.
        note_text = re.sub(
            r"We added to (?:ten|\d+|ten existing|\d+ existing) (?:positions|names|stocks) today — ([^—.]+)(?:,)?\s+and SHY — because",
            f"We added to {num2words(n_stocks)} existing stocks today — {', '.join(stock_list)} — and added to SHY, the short-term Treasury holding;",
            note_text,
            flags=re.IGNORECASE,
        )
        note_text = re.sub(
            r"We added to (?:ten|\d+|ten existing|\d+ existing) (?:positions|names|stocks) today — ([^—.]+)(?:,)?\s+and SHY",
            f"We added to {num2words(n_stocks)} existing stocks today — {', '.join(stock_list)} — and added to SHY, the short-term Treasury holding",
            note_text,
            flags=re.IGNORECASE,
        )
        # Correct "because each one ranked inside the top 8 of our momentum screen"
        top8 = [s for s in stock_list if rank_context.get(s, {}).get("rank") in range(1, 9)]
        not_top8 = [s for s in stock_list if rank_context.get(s, {}).get("rank") not in range(1, 9)]
        if not_top8:
            rank_lines = []
            if top8:
                rank_lines.append(f"{', '.join(top8)} ranked inside the top 8 of the momentum screen")
            for s in not_top8:
                r = rank_context.get(s, {}).get("rank")
                rank_lines.append(f"{s} ranked #{r}" if r is not None else f"{s} ranked outside the top 8")
            note_text = re.sub(
                r"because each one ranked inside the top 8 of our momentum screen",
                ". ".join(rank_lines),
                note_text,
                flags=re.IGNORECASE,
            )
        # Never say SHY ranked on the momentum screen.
        note_text = re.sub(
            r"SHY[^.]*ranked[^.]*momentum screen\.?",
            "SHY is the short-term Treasury holding.",
            note_text,
            flags=re.IGNORECASE,
        )

    # Correct headline count if it mentions a position count that includes SHY.
    if shy and stock_list:
        headline = re.sub(
            r"Added to (\d+) positions",
            f"Added to {n_stocks} stocks and SHY",
            headline,
            flags=re.IGNORECASE,
        )
    return note_text, headline


def write_diary(note_text: str, today: str, now_iso: str, n_trades: int,
                equity: float, cash_pct: float) -> None:
    """The Bot Diary card on thinking.html — same analyst note as the stream
    digest. New era only: legacy-voice entries (no era flag) are dropped."""
    diary = load_json(DIARY_WEB, default={})
    keep = [e for e in diary.get("entries", [])
            if e.get("era") == ERA and e.get("date") != today]
    entry = {
        "date": today,
        "generated_at": now_iso,
        "era": ERA,
        "body": note_text,
        "stats": {
            "trades": n_trades,
            "pv": round(equity) if equity else None,
            "cash_pct": round(cash_pct, 1),
        },
    }
    payload = {"entries": [entry] + keep[:59]}
    atomic_write(DIARY_REPO, payload)
    atomic_write(DIARY_WEB, payload)


def fmt_qty(q: float) -> str:
    """Share counts are fractional (notional orders); trim trailing zeros."""
    s = f"{q:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _trade_ctx(rec: dict) -> str:
    q = fmt_qty(rec["qty"])
    sh = "share" if rec["qty"] == 1 else "shares"
    return f"{q} {sh} for ${rec['total']:,.0f}"


def _pre_day_holdings(et_date: str, trades: list[dict]) -> dict[str, float]:
    """Compute symbol->qty held immediately BEFORE et_date, using trades_log.
    Returns fractional share counts.
    """
    holdings: dict[str, float] = {}
    for t in trades:
        ts = t.get("timestamp") or t.get("ts") or ""
        if not ts:
            continue
        if ts[:10] >= et_date:
            continue
        sym = str(t.get("symbol", ""))
        if not sym:
            continue
        qty = float(t.get("qty") or 0)
        act = str(t.get("action", "")).upper()
        if act == "BUY":
            holdings[sym] = holdings.get(sym, 0) + qty
        elif act == "SELL":
            holdings[sym] = holdings.get(sym, 0) - qty
    return {k: v for k, v in holdings.items() if abs(v) > 0.001}


def _day_trade_counts(day_trades: dict | None, pre_holdings: dict[str, float] | None = None) -> dict:
    """Count fills, stock buys, SHY buys, and reversals for one ET day.

    Definitions:
    - fill = one execution row (one trade rec).
    - stock bought = non-SHY symbol bought today and not sold today, counted once.
    - SHY bought = SHY bought today and not sold today.
    - reversal = same-day buy+sell where the sell liquidates a new position (no prior holding).
    """
    if not day_trades:
        return {"n_fills": 0, "stock_buys": [], "shy_bought": False, "reversal_syms": [], "refresh_syms": []}
    pre = pre_holdings or {}
    reversal_syms, refresh_syms = _classify_round_trips(day_trades, pre)
    n_fills = len(day_trades.get("BUY", {})) + len(day_trades.get("SELL", {}))
    stock_buys = set()
    shy_bought = False
    for sym, rec in day_trades.get("BUY", {}).items():
        if sym in reversal_syms or sym in refresh_syms:
            continue
        if day_trades.get("SELL", {}).get(sym):
            continue
        if sym == "SHY":
            shy_bought = True
        else:
            stock_buys.add(sym)
    return {
        "n_fills": n_fills,
        "stock_buys": sorted(stock_buys),
        "shy_bought": shy_bought,
        "reversal_syms": sorted(reversal_syms),
        "refresh_syms": sorted(refresh_syms),
    }


def _classify_round_trips(
    day_trades: dict | None,
    pre_holdings: dict[str, float],
    qty_threshold: float = 0.05,
) -> tuple[set[str], set[str]]:
    """Split same-day BUY+SELL symbols into (reversals, refreshes).

    A reversal = the bot opened a NEW position today and then liquidated it
    entirely later the same day (sell > buy, and NO pre-existing position).

    A refresh = roughly equal-sized sell and repurchase of an EXISTING holding,
    typically a monthly rebalancing bookkeeping reset.

    If the symbol had a pre-existing position, a same-day sell>buy is NOT a
    reversal — it's a top-up followed by a partial/full exit, which should be
    narrated separately (counts as a top-up + exit/trim).
    """
    if not day_trades:
        return set(), set()
    reversal_syms = set()
    refresh_syms = set()
    for sym, buy_rec in day_trades.get("BUY", {}).items():
        sell_rec = day_trades.get("SELL", {}).get(sym)
        if not sell_rec:
            continue
        buy_qty = float(buy_rec.get("qty") or 0)
        sell_qty = float(sell_rec.get("qty") or 0)
        had_position = abs(pre_holdings.get(sym, 0)) > 0.001
        # Refresh: roughly equal sell+repurchase of an existing holding.
        if sell_qty <= buy_qty * (1 + qty_threshold) and had_position:
            refresh_syms.add(sym)
            continue
        # Reversal: NEW position opened and fully closed same-day (no prior holding).
        # If there WAS a prior holding, this is NOT a reversal — it's a top-up
        # then exit, which the caller should narrate as two separate actions.
        if sell_qty > buy_qty * (1 + qty_threshold) and not had_position:
            reversal_syms.add(sym)
    return reversal_syms, refresh_syms


def advisor_sell(sym: str, rec: dict, outgoing_set: set, rank_context: dict | None = None, full_exit: bool = False) -> str:
    """Plain-English, advisor-voice reason for a sell. No internal jargon."""
    ctx = _trade_ctx(rec)
    rs = (rec["reason"] + " " + rec["strategy"]).lower()
    rank = rank_context.get("rank") if rank_context else None
    rank_clause = f" (ranked #{rank})" if rank else ""
    if sym == "SHY":
        if full_exit:
            return (f"sold all of our SHY ({ctx}) — the short-term Treasury parking spot — "
                    f"to fund the new purchases, leaving the defensive sleeve empty for now")
        return (f"trimmed SHY ({ctx}) — SHY is the portfolio's short-term Treasury "
                f"parking spot; we freed up a little of it to help fund purchases")
    # Actual trade reason takes precedence over signal classification. A VWAP
    # or thesis stop should never be narrated as a rank-based exit.
    if "stop" in rs or "thesis" in rs:
        pct_match = re.search(r"([+-]?\d+\.?\d*)%", rec.get("reason", ""))
        pct_clause = f" at {pct_match.group(1)}%" if pct_match else ""
        return (f"exited {sym}{rank_clause} ({ctx}) after it hit our exit rule{pct_clause} — when a holding "
                f"stops meeting the criteria, we sell without second-guessing")
    if "cash" in rs:
        return f"trimmed a small slice of {sym} ({ctx}) to free up cash for new purchases"
    if "concentration" in rs or "conc" in rs:
        return (f"trimmed {sym} ({ctx}) — it had grown to an outsized share of the book, "
                f"and no single name is allowed to dominate")
    # Rank-based exit: only claim "fell past top-12" when the rank supports it.
    # If the symbol is in the outgoing set but still ranked <= 12, the reason is
    # a signal removal (risk rule / gate / stop already handled above), not rank.
    if sym in outgoing_set:
        if rank is not None and rank <= 12:
            return (f"sold {sym}{rank_clause} ({ctx}) — the signal removed it from the sleeve, "
                    f"so that capital moves to a stronger candidate")
        return (f"sold {sym}{rank_clause} ({ctx}) — it fell past the top-12 retention line in the latest "
                f"momentum rankings, so that capital moves to a stronger candidate")
    if full_exit:
        return (f"exited {sym}{rank_clause} ({ctx}) — the position is closed out entirely, "
                f"and that capital moves to stronger candidates")
    # Default trim: translate to plain-English position-size/risk adjustment.
    return (f"trimmed {sym}{rank_clause} ({ctx}) — a small position-size adjustment to keep the book "
            f"balanced and limit single-stock risk while conditions stay defensive")


def _rank_clause(rank: int | None) -> str:
    """Safe rank clause. Only claim top-8 when rank is 1-8."""
    if rank is None:
        return ""
    if 1 <= rank <= 8:
        return f" (ranked #{rank})"
    return f" (ranked #{rank})"


def advisor_buy(sym: str, rec: dict, incoming_set: set, rank_context: dict | None = None) -> str:
    """Plain-English, advisor-voice reason for a buy. No internal jargon."""
    ctx = _trade_ctx(rec)
    rs = (rec["reason"] + " " + rec["strategy"]).lower()
    rank = rank_context.get("rank") if rank_context else None
    if sym == "SHY":
        return (f"parked ${rec['total']:,.0f} in SHY, a short-term Treasury ETF — "
                f"the defensive holding while market conditions stay fragile")
    if sym in incoming_set or re.match(r"buy\s+\d", rs.strip()):
        rc = _rank_clause(rank)
        top8 = "it climbed into the top 8 in the latest momentum rankings, which is exactly the strategy's entry rule"
        outside = "momentum keeps building, so the position grew" if rank is None else f"it ranked #{rank} in the latest momentum screen"
        return f"bought {sym}{rc} ({ctx}) — {top8 if rank is not None and 1 <= rank <= 8 else outside}"
    if rec["qty"] < 5 or rec["total"] < 500:
        return f"added a small slice to {sym} ({ctx}) to bring the position up to its target weight"
    return f"added to {sym} ({ctx}) — momentum keeps building, so the position grew"


def et_date_of(ts: str) -> str:
    """UTC ISO -> ET calendar date."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(ET).date().isoformat()
    except Exception:
        return ts[:10]


def main() -> None:
    wl_doc = load_json(WATCHLIST)
    state = load_json(STATE)
    signal = load_json(SIGNAL)
    watchlist = wl_doc.get("watchlist", [])
    if not watchlist:
        print("[thinking-sleeve] no watchlist data; skipping")
        return

    today = wl_doc.get("date") or signal.get("date") or ""
    now_iso = datetime.now(timezone.utc).isoformat()

    stream = load_json(OUT_REPO, default={})
    meta = stream.get("meta", {})
    if meta.get("era") != ERA:
        entries = []  # fresh start: legacy intraday backlog cleared
        meta = {"era": ERA, "last_gate": None}
    else:
        entries = stream.get("entries", [])
        # Drop any legacy entries that pre-date the sleeve-v2 era; they may
        # have crept back in via a restored file or missing era reset.
        entries = [e for e in entries if (e.get("et_date") or SLEEVE_ERA_START) >= SLEEVE_ERA_START]

    existing_ids = {e.get("id") for e in entries}
    new_entries = []

    def add(entry_id: str, type_: str, text: str, symbol=None, ts=None):
        if entry_id in existing_ids:
            # If an existing entry has manual_override=True, preserve it regardless.
            existing = next((e for e in entries if e.get("id") == entry_id), None)
            if existing and existing.get("manual_override"):
                return
            return
        new_entries.append({
            "id": entry_id,
            "ts": ts or now_iso,
            "et_date": et_date_of(ts) if ts else today,
            "type": type_,
            **({"symbol": symbol} if symbol else {}),
            "text": text,
        })

    by_sym = {i["symbol"]: i for i in watchlist if i.get("symbol")}
    boundary_facts: list[str] = []

    # ---- boundary transitions -------------------------------------------------
    for i in watchlist:
        sym, rank, prev = i.get("symbol"), i.get("rank"), i.get("prev_rank")
        held = i.get("buy_status") == "hold"
        if not sym or not rank or prev is None or prev == rank:
            continue
        d = f"{today}-{sym}"
        if held and prev <= TOP_N < rank <= EXIT_LINE:
            txt = (f"{sym} slipped into the exit buffer at #{rank} (was #{prev}). "
                   f"Held names leave the basket if they fall past #{EXIT_LINE}.")
            boundary_facts.append(f"{sym} (held) slipped to #{rank}, inside the exit buffer")
            add(f"boundary-buffer-{d}", "boundary", txt, sym)
        elif held and rank > EXIT_LINE and prev <= EXIT_LINE:
            txt = (f"{sym} crossed the exit line at #{rank} (was #{prev}). "
                   f"It leaves the basket at the next execution.")
            boundary_facts.append(f"{sym} (held) crossed the exit line to #{rank}")
            add(f"boundary-exit-{d}", "boundary", txt, sym)
        elif not held and prev > BUY_LINE >= rank:
            txt = (f"{sym} entered the buy zone at #{rank} (was #{prev}) — "
                   f"qualifies for entry at the next review.")
            boundary_facts.append(f"{sym} reached #{rank}, inside the buy zone")
            add(f"boundary-buyzone-{d}", "boundary", txt, sym)
        elif not held and prev <= BUY_LINE < rank:
            txt = f"{sym} left the buy zone (#{prev} → #{rank})."
            boundary_facts.append(f"{sym} left the buy zone, now #{rank}")
            add(f"boundary-buyzone-out-{d}", "boundary", txt, sym)
        elif not held and prev > TOP_N >= rank:
            txt = (f"{sym} entered the top 10 at #{rank} (was #{prev}) — "
                   f"the buy line is #{BUY_LINE}.")
            boundary_facts.append(f"{sym} moved into the top 10 at #{rank} (buy line is #{BUY_LINE})")
            add(f"boundary-top10-{d}", "boundary", txt, sym)
        elif not held and prev <= TOP_N < rank:
            txt = f"{sym} dropped out of the top 10 (#{prev} → #{rank})."
            boundary_facts.append(f"{sym} dropped out of the top 10 to #{rank}")
            add(f"boundary-top10-out-{d}", "boundary", txt, sym)

    # ---- decisions (real executions, grouped by ET day) -----------------------
    trades_doc = load_json(TRADES, default=[])
    trades = trades_doc if isinstance(trades_doc, list) else trades_doc.get("trades", [])
    by_day: dict[str, dict] = {}
    for t in trades:
        ts = t.get("timestamp") or t.get("ts") or ""
        if not ts:
            continue
        qty = float(t.get("qty") or 0)
        if qty <= 0:
            continue
        day = et_date_of(ts)
        if day < SLEEVE_ERA_START:
            continue  # legacy intraday era — not part of the sleeve story
        slot = by_day.setdefault(day, {"BUY": {}, "SELL": {}, "first_ts": ts})
        act = str(t.get("action", "")).upper()
        if act in ("BUY", "SELL"):
            sym = str(t.get("symbol", "?"))
            # Keep the first non-empty rationale per symbol per action, or strategy name.
            reason = (t.get("rationale") or "").strip()
            strategy = (t.get("strategy") or "").strip()
            if sym not in slot[act]:
                slot[act][sym] = {"qty": 0, "price": 0.0, "total": 0.0, "reason": reason, "strategy": strategy}
            rec = slot[act][sym]
            rec["qty"] += qty
            rec["total"] += float(t.get("total_value") or 0)
            if not rec["reason"]:
                rec["reason"] = reason
            if not rec["strategy"]:
                rec["strategy"] = strategy
            slot["first_ts"] = min(slot["first_ts"], ts)
    for day, grp in sorted(by_day.items()):
        if not grp["BUY"] and not grp["SELL"]:
            continue
        bits = []
        incoming_set = set(signal.get("incoming") or [])
        outgoing_set = set(signal.get("outgoing") or [])
        # Monthly refresh days sell and immediately repurchase the same names —
        # narrate that as one bookkeeping reset, not fake exits + fake entries.
        refresh = sorted(set(grp["SELL"]) & set(grp["BUY"]))
        if refresh:
            bits.append("as part of a portfolio refresh we sold and immediately "
                        "repurchased " + ", ".join(refresh) +
                        " — a bookkeeping reset, not a change of view")
        for sym, rec in grp["SELL"].items():
            if sym in refresh:
                continue
            bits.append(advisor_sell(sym, rec, outgoing_set, by_sym.get(sym)))
        for sym, rec in grp["BUY"].items():
            if sym in refresh:
                continue
            bits.append(advisor_buy(sym, rec, incoming_set, by_sym.get(sym)))
        n_held = len([s for s in state.get("holdings", {}) if s != "CASH"])
        add(f"decision-{day}", "decision",
            "Here's what we did, and why: " + "; ".join(bits) +
            f". The book now stands at {n_held} names.",
            ts=grp["first_ts"])

    # ---- gate flips -----------------------------------------------------------
    gate = state.get("gate") or signal.get("gate")
    if gate:
        if meta.get("last_gate") and meta["last_gate"] != gate:
            direction = "risk-on" if gate == "QQQ" else f"defensive ({gate})"
            add(f"gate-{today}", "gate",
                f"DM-6 gate flipped to {direction}. "
                + ("The book can stay fully invested." if gate == "QQQ"
                   else "New buys pause; the book de-risks at the next execution."))
        meta["last_gate"] = gate

    # Pre-compute holdings before each trade day once, for net-change classification.
    _all_pre_holdings: dict[str, dict[str, float]] = {}
    for d in by_day:
        _all_pre_holdings[d] = _pre_day_holdings(d, trades)

    # ---- day note -------------------------------------------------------------
    popup_payload = load_json(POPUP_OUT, default={})
    todays_trade_summary = popup_payload.get("todaysTradesSummary", "")

    n_held = len([s for s in state.get("holdings", {}) if s != "CASH"])
    cash = state.get("cash") or 0
    equity = state.get("equity") or 0
    cash_pct = (cash / equity * 100) if equity else 0
    gate_txt = "risk-on" if gate == "QQQ" else (f"defensive ({gate})" if gate else "—")

    try:
        label = datetime.fromisoformat(today).strftime("%b %-d")
    except Exception:
        label = today

    # The note leads with WHAT the bot did and WHY — not rank mechanics.
    # Grok audit: the day note narrated same-day sell+buy of MRVL as two
    # contradictory stories ("sold past top-12" AND "bought into top-8"), and
    # called every buy "new" when several were adds. Merge same-day sell+buy
    # pairs and classify adds vs new entries from prior trade history.
    trades_today = by_day.get(today)
    trade_bits = []
    reversal_today = []
    refresh_today = []
    adds_today = []
    new_entries_today = []
    trims_today = []
    exits_today = []
    if trades_today:
        out_set = set(signal.get("outgoing") or [])
        inc_set = set(signal.get("incoming") or [])
        _cur_holdings = state.get("holdings", {})
        reversal_today, refresh_today_raw = _classify_round_trips(trades_today, _all_pre_holdings.get(today, {}))
        # Post-classification: same-day buy+sell of an existing holding is NOT a reversal.
        # Mark it back as a regular top-up + exit so the headline counts correctly.
        for sym in list(reversal_today):
            if abs(_all_pre_holdings.get(today, {}).get(sym, 0)) > 0.001:
                reversal_today.remove(sym)
        reversal_today = sorted(reversal_today)
        refresh_today = sorted(refresh_today_raw)
        if reversal_today:
            reversal_bits = []
            for sym in reversal_today:
                buy_rec = trades_today["BUY"][sym]
                sell_rec = trades_today["SELL"][sym]
                pct_match = re.search(r"([+-]?\d+\.?\d*)%", sell_rec.get("reason", ""))
                pct = pct_match.group(1) + "%" if pct_match else None
                add_time = "earlier in the day"
                exit_time = "later in the day"
                line = (f"the bot added to {sym} ({_trade_ctx(buy_rec)}) and then "
                        f"exited the full position ({_trade_ctx(sell_rec)})")
                if pct:
                    line += f" at {pct}"
                line += " — a same-day reversal, not two separate decisions"
                reversal_bits.append(line)
            trade_bits.append("Reversal: " + "; ".join(reversal_bits))
        if refresh_today:
            trade_bits.append("sold and re-entered " + ", ".join(refresh_today) +
                              " during the same session — a same-day position reset, not a change of view")
        for sym, rec in trades_today["SELL"].items():
            if sym in reversal_today or sym in refresh_today:
                continue
            # Full exit = sold today and no remaining position in current state.
            _full = not _cur_holdings.get(sym)
            (exits_today if _full else trims_today).append(sym)
            trade_bits.append(advisor_sell(sym, rec, out_set, by_sym.get(sym), full_exit=_full))
        # A buy is an ADD if the symbol was traded before today or sold earlier
        # today; otherwise it is a NEW entry. Used for honest headline counts.
        prior_buy_syms = set()
        for d, grp in by_day.items():
            if d < today:
                prior_buy_syms.update(grp["BUY"].keys())
        for sym, rec in trades_today["BUY"].items():
            if sym in reversal_today or sym in refresh_today:
                continue
            trade_bits.append(advisor_buy(sym, rec, inc_set, by_sym.get(sym)))
            (adds_today if sym in prior_buy_syms else new_entries_today).append(sym)
    # ---- deterministic day-note builder --------------------------------------
    def _summarize_trades(sell_recs, buy_recs, out_set, inc_set, refresh_syms, reversal_syms):
        """Return a concise, non-repetitive trade summary.

        Same-day sell+buy pairs fall into two buckets:
        - reversals: bot added then fully exited the same day (narrate once as a reversal)
        - refreshes: roughly equal sell+repurchase bookkeeping reset
        """
        _cur_holdings = state.get("holdings", {})
        sell_items = [(sym, advisor_sell(sym, rec, out_set, by_sym.get(sym), full_exit=not _cur_holdings.get(sym)))
                      for sym, rec in sell_recs.items() if sym not in refresh_syms and sym not in reversal_syms]
        buys = [advisor_buy(sym, rec, inc_set, by_sym.get(sym))
                for sym, rec in buy_recs.items() if sym not in refresh_syms and sym not in reversal_syms]
        parts = []
        if reversal_syms:
            for sym in sorted(reversal_syms):
                buy_rec = buy_recs.get(sym) or sell_recs.get(sym, {})
                sell_rec = sell_recs.get(sym) or {}
                buy_rec = buy_rec if buy_rec.get("action") == "BUY" else buy_recs.get(sym, sell_rec)
                # recover actual buy rec from today trades
                buy_rec = trades_today.get("BUY", {}).get(sym, buy_rec)
                sell_rec = trades_today.get("SELL", {}).get(sym, sell_rec)
                pct_match = re.search(r"([+-]?\d+\.?\d*)%", sell_rec.get("reason", ""))
                pct = pct_match.group(1) + "%" if pct_match else None
                line = (f"added to {sym} ({_trade_ctx(buy_rec)}) and then "
                        f"exited the full position ({_trade_ctx(sell_rec)})")
                if pct:
                    line += f" at {pct}"
                line += " — a same-day reversal, not two separate decisions"
                parts.append(line)
        if refresh_syms:
            parts.append("sold and re-entered " + ", ".join(sorted(refresh_syms)) +
                         " during the same session — a same-day position reset, not a change of view")
        if not sell_items and not buys and not parts:
            return "No trades today — nothing crossed a decision boundary, and quiet days are part of the plan."
        # Group similar trims to avoid repetition. Symbols come from the trade
        # keys, not from parsing the rendered sentence (the old parsing turned
        # "trimmed a small slice of AMD" into "a").
        outgoing = [txt for _, txt in sell_items if txt.startswith("sold ") or txt.startswith("exited ")]
        trims = [(sym, txt) for sym, txt in sell_items if txt.startswith("trimmed ")]
        if trims:
            if len(trims) > 3:
                syms = ", ".join(sym for sym, _ in trims)
                parts.append(f"trimmed {syms} — small position-size adjustments to keep the book balanced and limit single-stock risk while conditions stay defensive")
            else:
                parts.append("; ".join(txt for _, txt in trims))
        if outgoing:
            parts.append("; ".join(outgoing))
        if buys:
            parts.append("; ".join(buys))
        return "Here's what we did today, and why: " + ". We also ".join(parts) + "."

    trades_txt = "; ".join(trade_bits)
    trade_summary = _summarize_trades(trades_today["SELL"], trades_today["BUY"], out_set, inc_set, set(refresh_today), set(reversal_today)) if trades_today else "No trades today — nothing crossed a decision boundary, and quiet days are part of the plan."

    parts = [f"{label} close: "]
    parts.append(trade_summary + " ")
    if signal.get("signal"):
        inc, out = signal.get("incoming") or [], signal.get("outgoing") or []
        act = []
        if out:
            act.append("sell " + ", ".join(out))
        if inc:
            act.append("buy " + ", ".join(inc))
        if act:
            parts.append("At the next scheduled execution we'll " + " and ".join(act) + ", per the latest after-close review. ")
        else:
            # signal=true with empty incoming/outgoing used to render the broken
            # sentence "we'll , per the latest after-close review" (Dec 11).
            parts.append("The after-close review queued no changes. ")
    else:
        parts.append("No new orders are queued. ")

    # Stance follows the target sleeve posture; the book's actual three-way
    # split is stated separately so the note never implies the non-stock
    # portion is all in Treasuries while the defensive gate leaves it in cash.
    stock_pct = signal.get("stock_pct") or (1.0 - cash_pct / 100.0 if equity else 0.5)
    holdings = state.get("holdings", {})
    shy_val = holdings.get("SHY") or 0
    stock_val = sum(v for k, v in holdings.items() if k not in ("CASH", "SHY"))
    stk_pct = (stock_val / equity * 100) if equity else 0
    shy_pct = (shy_val / equity * 100) if equity else 0
    if stock_pct >= 0.70:
        stance = "the strategy is in an Accumulate posture, leaning heavily into leading stocks"
    elif stock_pct >= 0.55:
        stance = "the strategy holds a balanced mix of leading stocks and defensive assets"
    elif stock_pct >= 0.40:
        stance = "the strategy is leaning defensive, keeping the stock sleeve small until the gate reopens"
    else:
        stance = "the strategy stays defensive until conditions improve"
    parts.append(
        f"The book holds {n_held} names: about {stk_pct:.0f}% in stocks, "
        f"{shy_pct:.0f}% in short-term Treasuries (SHY), and {cash_pct:.1f}% in cash. "
        f"{stance[0].upper() + stance[1:]}."
    )

    det_text = "".join(parts)
    posture_word = "defensive" if stock_pct < 0.55 else ("balanced" if stock_pct < 0.70 else "accumulate")
    if trades_today and (trades_today["SELL"] or trades_today["BUY"]):
        _bits = []
        # Use net-change classification for headline accuracy (exit vs trim).
        _exits = []
        _trims_head = []
        for sym in set(trades_today["SELL"]) - set(refresh_today) - set(reversal_today):
            net = (trades_today["BUY"].get(sym, {}).get("qty", 0)
                   - trades_today["SELL"].get(sym, {}).get("qty", 0))
            held_before = _all_pre_holdings.get(today, {}).get(sym, 0)
            held_after = held_before + net
            if abs(held_after) < 0.01:
                _exits.append(sym)
            else:
                _trims_head.append(sym)
        if new_entries_today and adds_today:
            _bits.append(f"added {len(new_entries_today)} names, topped up {len(adds_today)}")
        elif new_entries_today:
            _bits.append(f"added {len(new_entries_today)} names")
        elif adds_today:
            _bits.append(f"topped up {len(adds_today)} names")
        if reversal_today:
            _bits.append("reversed " + "/".join(reversal_today))
        if refresh_today and not (new_entries_today or adds_today):
            _bits.append("reset " + "/".join(refresh_today))
        if _exits:
            _bits.append("exited " + "/".join(_exits))
        # Merge trim count into headline if any (truncated to avoid long lines).
        if _trims_head:
            trim_label = f"trimmed {len(_trims_head)}" if len(_trims_head) > 2 else "trimmed " + "/".join(_trims_head)
            _bits.insert(max(0, len(_bits) - (_exits and 1 or 0)), trim_label)
        det_headline = ("; ".join(_bits)).capitalize() + f" — {posture_word} posture held"
    else:
        det_headline = f"Quiet day, no trades — {posture_word} posture held"
    existing_digest = next((e for e in entries if e.get("id") == f"digest-{today}"), None)
    digest_stale = False
    if existing_digest and existing_digest.get("manual_override"):
        # Pinned entries are never stale — they override auto-regeneration.
        print("[thinking-sleeve] digest is pinned (manual_override); skipping stale checks")
    elif existing_digest:
        old_stock_pct = existing_digest.get("stock_pct")
        old_gate = existing_digest.get("gate")
        old_cash_pct = existing_digest.get("cash_pct")
        if old_stock_pct is not None and abs(float(old_stock_pct) - stock_pct) > 0.02:
            digest_stale = True
            print(f"[thinking-sleeve] digest stock_pct changed {old_stock_pct:.0%} -> {stock_pct:.0%}; regenerating")
        if old_gate is not None and old_gate != gate:
            digest_stale = True
            print(f"[thinking-sleeve] digest gate changed {old_gate} -> {gate}; regenerating")
        # Text-stat consistency: if the existing text doesn't contain the
    # current cash_pct (to 1 decimal), it is stale regardless of the raw
    # numeric delta. This prevents a 39.5% text from persisting when the
    # live figure has moved to 39.7%.
    cash_str = f"{cash_pct:.1f}%"
    if old_cash_pct is not None and abs(float(old_cash_pct) - cash_pct) > 3:
        digest_stale = True
        print(f"[thinking-sleeve] digest cash_pct changed {float(old_cash_pct):.1f} -> {cash_pct:.1f}; regenerating")
    elif existing_digest and cash_str not in existing_digest.get("text", ""):
        digest_stale = True
        print(f"[thinking-sleeve] digest text missing current cash {cash_str}; regenerating")
        if existing_digest.get("note_version") != NOTE_VERSION:
            digest_stale = True
            print(f"[thinking-sleeve] digest note_version {existing_digest.get('note_version')} != {NOTE_VERSION}; regenerating")
        alloc_issue = thinking_allocation_issue(existing_digest.get("text", ""), stk_pct, shy_pct, cash_pct)
        if alloc_issue:
            digest_stale = True
            print(f"[thinking-sleeve] digest allocation mismatch ({alloc_issue}); regenerating")

    if existing_digest and not digest_stale:
        # Already narrated today and regime is unchanged: reuse the same note for the diary
        # so the diary card and the stream digest stay identical (and skip the LLM call).
        note_text = existing_digest.get("text", det_text)
        print("[thinking-sleeve] day note: reused existing digest")
    else:
        if existing_digest:
            # add() skips ids that already exist, so a stale digest must be
            # dropped first or the regeneration below silently no-ops and the
            # stale text persists forever.
            entries[:] = [e for e in entries if e.get("id") != f"digest-{today}"]
            existing_ids.discard(f"digest-{today}")
        prior_notes = [e.get("text", "") for e in entries if e.get("type") == "digest"]
        _buys_today = bool(trades_today and trades_today["BUY"])
        # Exact trade classification for the LLM so it can't call adds "new
        # names" or write a count that disagrees with its own list (Dec 23 audit).
        _counts = []
        if new_entries_today:
            _counts.append(f"{len(new_entries_today)} NEW entries ({', '.join(new_entries_today)})")
        if adds_today:
            _counts.append(f"{len(adds_today)} adds to existing positions ({', '.join(adds_today)})")
        if trims_today:
            _counts.append(f"{len(trims_today)} trims ({', '.join(trims_today)})")
        if exits_today:
            _counts.append(f"{len(exits_today)} full exits ({', '.join(exits_today)})")
        # Grok audit: count stocks and SHY separately so the day note cannot mix them.
        _day_counts = _day_trade_counts(trades_today, _all_pre_holdings.get(today, {}))
        _stock_buy_list = _day_counts["stock_buys"]
        _shy_buy_flag = _day_counts["shy_bought"]
        _n_fills = _day_counts["n_fills"]
        try:
            _next_sess = market_calendar.next_trading_day(today)
            _next_sess_lbl = _next_sess.strftime('%a %b %-d')
        except Exception:
            _next_sess_lbl = "the next trading day"
        facts = {
            "label": label, "n_held": n_held, "cash_pct": f"{cash_pct:.1f}",
            "stk_pct": f"{stk_pct:.0f}", "shy_pct": f"{shy_pct:.0f}",
            "equity_k": f"{equity/1000:.1f}K" if equity else "—", "gate_txt": gate_txt,
            "stock_pct": f"{stock_pct*100:.0f}%", "posture": stance,
            "trade_counts": "; ".join(_counts) or "no trades today",
            "stock_buys": _stock_buy_list,
            "n_stock_buys": len(_stock_buy_list),
            "shy_bought": _shy_buy_flag,
            "n_fills": _n_fills,
            "next_session": _next_sess_lbl,
            # Grok audit: the old line said "new buys are blocked" unconditionally,
            # so the note listed eight buys and then claimed buys were on hold.
            "gate_note": (
                "The defensive gate is active, yet today's scheduled buys still executed; the cautious stance applies to the NEXT session, not to what already traded. Never say buys are on hold today."
                if _buys_today else
                "The defensive gate can hold actual stock exposure below target while new buys are blocked, leaving the unfilled portion in cash."
            ),
            "boundaries": "; ".join(boundary_facts), "trades": trades_txt,
            "trade_recap": todays_trade_summary,
        }
        llm_res = llm_day_note(facts, prior_notes)
        llm_text = (llm_res or {}).get("note")
        note_text = llm_text or det_text
        headline = ((llm_res or {}).get("headline") or "").strip() or det_headline
        # Grok audit: deterministic post-generation correction for counts/ranks.
        note_text, headline = _correct_digest_text(note_text, headline, _day_counts, by_sym, today)
        if llm_text:
            add(f"digest-{today}", "digest", note_text)
            for e in new_entries:
                if e["id"] == f"digest-{today}":
                    e["rule_text"] = det_text  # audit: keep the deterministic version
            print("[thinking-sleeve] day note: LLM voice")
        else:
            add(f"digest-{today}", "digest", note_text)
            print("[thinking-sleeve] day note: deterministic fallback")
        for e in new_entries:
            if e.get("id") == f"digest-{today}":
                e["headline"] = headline

    # Tag the digest with the regime so we can detect stale notes on future runs.
    for e in new_entries:
        if e.get("id") == f"digest-{today}":
            e["stock_pct"] = round(stock_pct, 4)
            e["cash_pct"] = round(cash_pct, 2)
            e["gate"] = gate
            e["note_version"] = NOTE_VERSION

    n_trades_today = len(trades_today["BUY"]) + len(trades_today["SELL"]) if trades_today else 0
    write_diary(note_text, today, now_iso, n_trades_today, equity, cash_pct)

    # ---- write ----------------------------------------------------------------
    entries = sorted(entries + new_entries, key=lambda e: e.get("ts", ""), reverse=True)[:MAX_ENTRIES]
    payload = {
        "timestamp": now_iso,
        "generated_at": now_iso,
        "generated_at_ts": int(datetime.now(timezone.utc).timestamp()),
        "meta": meta,
        "entries": entries,
    }
    atomic_write(OUT_REPO, payload)
    atomic_write(OUT_WEB, payload)
    print(f"[thinking-sleeve] {len(new_entries)} new entries, {len(entries)} total, era {ERA}")


if __name__ == "__main__":
    main()
