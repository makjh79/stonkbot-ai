import json, urllib.request, ssl

CFG = json.load(open("/opt/stonk-ai/alpaca_config.json"))
KEY = CFG["api_key"]
SECRET = CFG["api_secret"]

def fetch_assets():
    url = "https://paper-api.alpaca.markets/v2/assets?status=active&asset_class=us_equity"
    req = urllib.request.Request(url)
    req.add_header("APCA-API-KEY-ID", KEY)
    req.add_header("APCA-API-SECRET-KEY", SECRET)
    ctx = ssl.create_default_context()
    resp = urllib.request.urlopen(req, context=ctx)
    return json.loads(resp.read())

assets = fetch_assets()
name_map = {a["symbol"]: a["name"] for a in assets if a.get("symbol") and a.get("name")}

# Load existing names so we preserve any custom ones
existing = {}
try:
    existing = json.load(open("/opt/stonk-ai/company_names.json"))
except Exception:
    pass

# Load universe from signal_engine
import sys
sys.path.insert(0, "/opt/stonk-ai")
import signal_engine
universe = set(signal_engine.DEFAULT_UNIVERSE)

# Build full map
full = dict(existing)
for sym in sorted(universe):
    if sym not in full and sym in name_map:
        full[sym] = name_map[sym]

missing = sorted(universe - set(full))
print(f"Names: {len(full)} / {len(universe)} universe")
print(f"Still missing: {len(missing)}")
if missing:
    print("Sample missing:", missing[:20])

with open("/opt/stonk-ai/company_names.json", "w") as f:
    json.dump(full, f, indent=2)
