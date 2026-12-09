# Cron Architecture Audit & Migration Proposal — 2026-12-09

**Status: PROPOSAL — no changes executed. Owner review gate before Phase 1.**
Author: Einstein (OpenClaw) · Requested by: Howie (Telegram 13:06 HKT)

## 1. Executive summary

The STONK.AI schedule runs from **three parallel definitions**, two of which are live and
overlapping, plus systemd units nobody documented in cron terms:

| Source | Entries | State |
|---|---|---|
| root user crontab (`crontab -l`) | 28 | **LIVE** — carries everything, incl. jobs that fail by design |
| stonkai user crontab | 19 | **LIVE** — overlaps root on ~11 jobs, sole carrier of others |
| `/etc/cron.d/stonkai` | 25 | **INERT** — missing user field, never executed (marked 2026-12-09) |
| systemd | 6 services + 3 timers | live; out of cron scope, mapped in §6 |

Net effect: **11 jobs run twice**, jobs fight over file ownership, the trading bot has a
dead root entry, and the "fixed" cron.d file has been a trap since 2026-12-07.

## 2. Active duplicates (root + stonkai both execute)

| Job | Root | Stonkai | Conflict evidence |
|---|---|---|---|
| health_check */5min | ✓ | ✓ | wasteful double-run, same output file |
| backup.sh 02:00 | ✓ | ✓ | double backup |
| sync_alpaca_trades */5min | ✓ | ✓ | wasteful |
| update_market_status * * * * * | ✓ | ✓ | **file fight**: market_status.json owned by orphan uid 1001; stonkai copy fails EACCES every minute (13:07 log) |
| auto_recovery */10min | ✓ | ✓ | wasteful |
| update_sparkline_history 23:00 | ✓ | ✓ | wasteful |
| dm_tracker 06:05 Tue–Sat | ✓ | ✓ | **double signal generation**, racy on sleeve state files |
| enrich_watchlist_with_alpaca 06:10 | ✓ | ✓ | wasteful |
| generate_sleeve_narratives 06:11 | ✓ | ✓ | wasteful |
| sync_bot_state | 08:00 + 08:30 Tue–Sat | */15min always | different cadences — see Q2 |
| rebalance_bot | 06:15 Tue–Sat | 22:35 Mon–Fri, 02:35 Tue–Sat | **root copy is dead**: `ERROR: rebalance_bot.py must not run as root` (guard fired 2× in current log). See Q1. |

## 3. Single-carrier jobs

**Root only:** market_analyzer (05:30 + hourly 09–20, env-fixed today), signal_enricher ×4
slots, thinking_journal */5, generate_thinking_explainers */5, risk_stats→factor_attribution→
pnl_attribution chain, outcome_tracker */15, entry_factor_snapshots */15, trade_quality_report,
earnings_calendar, generate_history, DWM (watchlist_rotation) */5.

**Stonkai only:** rebalance_bot (the real executions: 22:35 + 02:35), sync_bot_state */15,
sleeve_narratives_llm, generate_thinking_sleeve, enrich_watchlist --prices-only (2 windows),
live_price_updater (2 windows).

## 4. Failure modes observed today (2026-12-09)

1. **Env starvation**: root's analyzer lines never sourced `.env` → FRED silently dead
   (fixed this morning; verified by 13:00 run + health guard).
2. **Root-guard dead entry**: root's 06:15 rebalance can never succeed — pure noise.
3. **Ownership fights**: market_status.json (orphan uid 1001) EACCES for stonkai every minute;
   analyzer outputs flip-flopped root/stonkai ownership (12:00 root-owned regime JSON).
4. **Inert cron.d trap**: 25 jobs that look live but never run.
5. **Module crash invisible for ~6h**: DWM `Tuple` NameError (fixed f91b1a6).
6. **Dead-script cron entries ×3** (added during Phase 1 validation): `thinking_journal.py` */5min,
   `generate_thinking_explainers.py` */5min (both retired in 29601e0, Oct 2), and `generate_history.py`
   daily — all erroring every run for months; entries never cleaned. Dropped from the consolidated schedule.
7. **market_status EACCES root cause found**: `update_market_status.py` hardcoded `STONKAI_UID/GID = 1001`
   (stonkai was uid 1001 before the account was recreated as 999:988). Root's minute job chowned the file
   to the orphan uid every minute; stonkai's copy then failed. Fixed by resolving uid/gid dynamically
   (`pwd.getpwnam`), commit 1b5033b; verified file now stays stonkai-owned with zero EACCES.

**Phase status:** Phase 0 (snapshots in `/opt/stonk-ai/backups/cron-audit-20261209/`) and Phase 1
(staged `/etc/cron.d/stonkai.new`, 33 jobs, field/user/script validation clean) complete 2026-12-09 13:35 HKT.
The `.new` extension makes the file invisible to cron — nothing is live until cutover.

## 5. Proposed target state

**Single canonical schedule: `/etc/cron.d/stonkai`, every line `stonkai`-owned, format-fixed.**
Rationale: stonkai owns `/opt/stonk-ai` and `/var/www/hedge-fund-website`; the trading bot
*refuses* root; the env-sourcing pattern is already documented there; file-based = auditable,
versionable (repo `stonkai.crontab` becomes its exact mirror).

**Nothing in the current estate actually requires root** — every job writes to
stonkai-owned dirs. Root crontab ends with zero STONK entries.

Per-job disposition (all → cron.d/stonkai as `stonkai`):

| Job | Surviving schedule | Dropped |
|---|---|---|
| market_analyzer | 05:30 daily + hourly 09–20 Mon–Fri, `.env` sourced, `&& sync_market_analyzer.sh` appended | — |
| health_check | */5 | root copy |
| backup.sh | 02:00 | root copy |
| sync_alpaca_trades | */5 | root copy |
| update_market_status | * * * * * + chown fix of market_status.json | root copy (EACCES generator) |
| auto_recovery | */10 | root copy |
| sparkline | 23:00 | root copy |
| dm_tracker | **both** 06:05 Tue–Sat (dm log) + 06:05 Mon–Fri (sleeve log) | root duplicates |
| enrich_watchlist | 06:10 + prices-only windows | root 06:10 |
| sleeve_narratives | 06:11 + 22:40 (+llm) | root 06:11 |
| sync_bot_state | */15 (superset) | root 08:00/08:30 — **confirm Q2** |
| rebalance_bot | stonkai 22:35 Mon–Fri + 02:35 Tue–Sat | root 06:15 (dead) — **confirm Q1** |
| signal_enricher ×4, risk chain, outcome_tracker, entry_factor_snapshots, trade_quality, earnings, DWM */5, live_price_updater ×2, thinking_sleeve, sleeve_narratives_llm, watchlist prices-only ×2 | unchanged schedules | — |
| generate_history, thinking_journal, generate_thinking_explainers | — | **dropped** (scripts retired Oct 2, commit 29601e0) |

## 6. systemd inventory (no changes proposed)

- **Daemons (active):** stonk-ai-data, stonk-ai-live-quotes, stonk-ai-market-status
  (`market_status_api.py` as stonkai — serves, doesn't write the JSON), stonk-ai-markets,
  stonk-ai-watchlist-price, stonkbot-db-ready.
- **Timers:** stonk-ai-monitor (5min), stonk-ai-signal-update, stonk-ai-x-sentiment (daily 00:30).
- Note: `live_price_updater.py` (stonkai cron) and `live_quotes_poller.py` (systemd daemon)
  are DIFFERENT scripts — do not "dedupe" them.

## 7. Migration plan

- **Phase 0 — Freeze & snapshot.** Back up root crontab, stonkai crontab, cron.d to
  `/opt/stonk-ai/backups/cron-audit-20261209/`. Record `crontab -l` outputs in git.
- **Phase 1 — Stage.** Write the consolidated `/etc/cron.d/stonkai.new` (user fields, merged
  schedule, env sourcing on analyzer), syntax-check, install as `.new` (inert). **Owner review gate.**
- **Phase 2 — Ownership sweep.** `chown stonkai:stonkai` on orphan/root-owned files under
  `/var/www/hedge-fund-website` (incl. market_status.json) and `/opt/stonk-ai/dm_paper`.
- **Phase 3 — Non-trading cutover.** Enable monitoring/data jobs in cron.d; simultaneously
  remove them from both user crontabs. Watch 24h: one run per schedule per job (no double
  timestamps in logs), health_check stays HEALTHY.
- **Phase 4 — Trading cutover.** dm_tracker, rebalance_bot, sync_bot_state move last, after a
  successful Phase 3 day. Verify next trading window (06:05/22:35/02:35 logs, Alpaca fills).
- **Phase 5 — Cleanup.** 48h quiet watch → delete commented entries; repo `stonkai.crontab`
  becomes the versioned mirror; add a health_check item that alerts if >1 scheduler source
  contains STONK jobs (anti-sprawl tripwire).

**Rollback:** restore Phase-0 crontab backups (`crontab <file>` per user), remove cron.d file.
Every phase is independently reversible; worst case = today's (working) duplicated state.

## 8. Open questions (owner decisions)

- **Q1 — Rebalance cadence:** keep stonkai's 22:35 (09:35 ET) + 02:35 (13:35 ET) as the two
  live sessions, or did you want a post-close (06:15 HKT) execution too? Root's 06:15 entry is
  dead-on-arrival (root guard) — if post-close execution is desired, it must be re-added as stonkai.
- **Q2 — sync_bot_state:** stonkai */15 always-on is a superset of root's 08:00/08:30 post-close
  syncs — OK to keep only */15?
- **Q3 — dm_tracker Monday:** root runs a Monday–Friday copy (sleeve_tracker.log) that stonkai
  lacks; proposal keeps both weekday variants in cron.d. Confirm sleeve scoring should run Mondays.

## 9. Acceptance criteria

- Zero duplicate executions (log timestamp audit).
- Zero EACCES in any cron log for 48h.
- rebalance_bot executes at approved times and Alpaca paper fills reconcile.
- health_check reports HEALTHY throughout cutover; credit-feed guard stays quiet.
- One file — `/etc/cron.d/stonkai` — is the whole schedule; root/stonkai user crontabs contain
  no STONK entries.
