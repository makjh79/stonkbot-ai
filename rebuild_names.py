import json

wl = json.load(open("/var/www/hedge-fund-website/ai_watchlist_live.json"))
symbols = set()
for item in wl.get("watchlist", []):
    if isinstance(item, dict):
        symbols.add(item.get("symbol") or item.get("ticker"))
    elif isinstance(item, str):
        symbols.add(item)

pf = json.load(open("/var/www/hedge-fund-website/portfolio_data.json"))
for p in pf.get("positions", []):
    if p.get("symbol"):
        symbols.add(p["symbol"])

symbols = {s for s in symbols if s}
existing = json.load(open("/opt/stonk-ai/company_names.json"))
print(f"Total symbols to cover: {len(symbols)}")
print(f"Existing names: {len(existing)}")
print(f"Missing: {len(symbols - set(existing))}")
print(f"Sample missing: {sorted(symbols - set(existing))[:20]}")
