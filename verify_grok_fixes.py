import json, os
from collections import defaultdict
from datetime import datetime, timezone

# 1) History session moves after refresh
syms = ['OKTA','BE','FTNT','MRNA','PANW','DELL','AMCR','DD','SHY']
print('=== Session moves (Dec 29 close vs Dec 28 close) ===')
for s in syms:
    p = f'/var/www/hedge-fund-website/history/{s}.json'
    h = json.load(open(p)).get('history', [])
    if len(h) >= 2:
        l, prev = h[-1], h[-2]
        print(f"{s}: {((l['close']/prev['close'])-1)*100:+.2f}% ({l['date']} {l['close']:.2f} vs {prev['date']} {prev['close']:.2f})")

# 2) Sold P&L dynamic from trades log
tr = json.load(open('/var/www/hedge-fund-website/trades_log.json'))
state = defaultdict(lambda: {'qty':0,'cost':0})
realized = defaultdict(float)
for t in sorted(tr.get('trades', []), key=lambda x: x.get('timestamp','')):
    s = t['symbol']; q = t.get('qty',0); p = t.get('price',0)
    if t['action'] == 'BUY':
        state[s]['qty'] += q; state[s]['cost'] += q*p
    elif t['action'] == 'SELL' and q > 0:
        avg = state[s]['cost']/state[s]['qty'] if state[s]['qty'] > 0 else 0
        rq = min(q, state[s]['qty'])
        realized[s] += rq*(p-avg)
        state[s]['qty'] -= q; state[s]['cost'] -= rq*avg
        if state[s]['qty'] <= 0: state[s]['qty'] = 0; state[s]['cost'] = 0

current = set(p['symbol'] for p in json.load(open('/var/www/hedge-fund-website/portfolio_data.json')).get('positions',[]))
fully = {s: pl for s, pl in realized.items() if state[s]['qty'] == 0 and s not in current}
print(f"\nTotal realized: +${sum(realized.values()):,.2f}")
print(f"MU realized: ${realized.get('MU', 0):,.2f}")
print(f"Fully sold names: {len(fully)}")

# 3) index_history SPY Dec 7-17 unadjusted
ih = json.load(open('/var/www/hedge-fund-website/index_history.json'))
expected = {'2026-12-07':721.14,'2026-12-08':724.36,'2026-12-09':724.75,'2026-12-10':703.50,'2026-12-11':705.29,'2026-12-14':697.43,'2026-12-15':688.57,'2026-12-16':696.15,'2026-12-17':719.14}
spy = {p['d']: p['c'] for p in ih.get('series',{}).get('SPY',[])}
print('\n=== SPY index_history Dec 7-17 ===')
all_ok = True
for d, exp in sorted(expected.items()):
    act = spy.get(d)
    ok = act is not None and abs(act - exp) < 0.01
    if not ok: all_ok = False
    print(f"{d}: {act} (expected {exp}) {'OK' if ok else 'MISMATCH'}")
print('All unadjusted OK:', all_ok)
print('Latest SPY point:', max(spy.items()))
print('index_history generated_at:', ih.get('generated_at'))
