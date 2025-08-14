
# ====== bot.py (PATCH: Always-trade mode) ======
import time, os, sys, itertools
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Tuple

import httpx
from tenacity import retry, wait_exponential, stop_after_attempt

from config import *
HEADERS = {"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET}

def now_utc(): return datetime.now(timezone.utc)

def get_clock(c): 
    r=c.get(f"{BROKER_BASE_URL}/v2/clock",headers=HEADERS,timeout=15.0); r.raise_for_status(); return r.json()
def get_account(c):
    r=c.get(f"{BROKER_BASE_URL}/v2/account",headers=HEADERS,timeout=15.0); r.raise_for_status(); return r.json()
def get_positions(c):
    r=c.get(f"{BROKER_BASE_URL}/v2/positions",headers=HEADERS,timeout=20.0); 
    return [] if r.status_code==404 else (r.raise_for_status() or r.json())
def get_open_orders(c):
    r=c.get(f"{BROKER_BASE_URL}/v2/orders",headers=HEADERS,timeout=20.0,params={"status":"open"}); r.raise_for_status(); return r.json()
def list_assets_universe(c):
    r=c.get(f"{BROKER_BASE_URL}/v2/assets",headers=HEADERS,timeout=30.0,params={"status":"active","asset_class":"us_equity"}); r.raise_for_status(); 
    return sorted({a["symbol"] for a in r.json() if a.get("tradable")})

def load_universe(c):
    if UNIVERSE_MODE.upper()=="AUTO":
        print("[UNIVERSE] AUTO: fetching all active tradable US equities...")
        syms=list_assets_universe(c); print(f"[UNIVERSE] Loaded {len(syms)} symbols."); return syms
    if not os.path.exists(UNIVERSE_FILE):
        print(f"[WARN] Universe file {UNIVERSE_FILE} missing. Using mega-caps fallback.")
        return ["AAPL","MSFT","NVDA","AMZN","META","GOOGL","TSLA","AMD","NFLX","COST"]
    with open(UNIVERSE_FILE,"r") as f:
        syms=[ln.strip().upper() for ln in f if ln.strip() and not ln.startswith("#")]
    syms=sorted(set(syms)); print(f"[UNIVERSE] Loaded {len(syms)} from file."); return syms

@retry(wait=wait_exponential(multiplier=0.5,min=0.5,max=8), stop=stop_after_attempt(5))
def get_snapshots(c, symbols):
    r=c.get(f"{DATA_BASE_URL}/v2/stocks/snapshots", params={"symbols": ",".join(symbols)}, headers=HEADERS, timeout=30.0)
    if r.status_code==429: raise httpx.HTTPStatusError("429", request=r.request, response=r)
    r.raise_for_status(); return r.json().get("snapshots",{})

def submit_order(c, sym, qty, limit_price):
    payload={"symbol":sym,"qty":qty,"side":"buy","type":"limit","time_in_force":"day","limit_price":round(float(limit_price),4),"extended_hours":bool(USE_EXTENDED_HOURS)}
    r=c.post(f"{BROKER_BASE_URL}/v2/orders",headers=HEADERS,json=payload,timeout=20.0); r.raise_for_status(); return r.json()
def submit_trailing_stop(c, sym, qty, trail_percent):
    payload={"symbol":sym,"qty":qty,"side":"sell","type":"trailing_stop","time_in_force":"day","trail_percent":round(float(trail_percent),4),"extended_hours":bool(USE_EXTENDED_HOURS)}
    r=c.post(f"{BROKER_BASE_URL}/v2/orders",headers=HEADERS,json=payload,timeout=20.0); r.raise_for_status(); return r.json()

def submit_market_close(c, sym, qty):
    r=c.post(f"{BROKER_BASE_URL}/v2/orders",headers=HEADERS,json={"symbol":sym,"qty":qty,"side":"sell","type":"market","time_in_force":"day"},timeout=20.0); return r
def submit_limit_close(c, sym, qty, price, pct_under=0.5):
    r=c.post(f"{BROKER_BASE_URL}/v2/orders",headers=HEADERS,json={"symbol":sym,"qty":qty,"side":"sell","type":"limit","time_in_force":"day","limit_price":round(price*(1-pct_under/100),4),"extended_hours":bool(USE_EXTENDED_HOURS)},timeout=20.0); return r

def dollars_to_qty(price, dollars):
    if not price or price<=0: return "0"
    return f"{max(dollars/price,0.0):.4f}"

def minute_gain_pct(snp):
    m=(snp or {}).get("minuteBar") or {}; o=m.get("o") or 0; c=m.get("c") or 0
    if o and c: return (c-o)/o*100.0
    lt=(snp or {}).get("latestTrade") or {}; prev=(snp or {}).get("prevDailyBar") or {}
    p=lt.get("p") or 0; pc=prev.get("c") or 0; return (p-pc)/pc*100.0 if p and pc else 0.0

def qualifies_price_only(snp):
    # PATCH: qualify if we have ANY last price, ignore prev close / volume entirely
    if not snp: return (False, 0.0, 0.0)
    lt=snp.get("latestTrade") or {}; price=lt.get("p")
    if not price: return (False, 0.0, 0.0)
    # compute pct_up only if prev close exists (for logging)
    pc=(snp.get("prevDailyBar") or {}).get("c") or 0
    pct=((price-pc)/pc*100.0) if pc else 0.0
    return (True, pct, price)

def limit_price_from_last(p): return p*(1.0+LIMIT_SLIPPAGE_BPS/10000.0)

def ensure_trailing_stops(c, trail_percent):
    try:
        oo=get_open_orders(c); has_sell={o.get("symbol"):True for o in oo if o.get("side")=="sell"}
    except Exception as e:
        print(f"[WARN] get_open_orders: {e}"); has_sell={}
    try:
        positions=get_positions(c)
    except Exception as e:
        print(f"[WARN] get_positions: {e}"); positions=[]
    for pos in positions:
        sym=pos.get("symbol"); qty=pos.get("qty")
        if not has_sell.get(sym):
            try: submit_trailing_stop(c, sym, qty, trail_percent); print(f"[EXIT] Trailing stop submitted for {sym} trail {trail_percent}%")
            except Exception as e: print(f"[WARN] trailing stop {sym}: {e}")

def main():
    adaptive_delay=BASE_SCAN_INTERVAL_SECONDS
    first_loop=True
    print("=== Grandmaster Global Sweep Bot — PATCH Always-Trade ===")
    with httpx.Client() as c:
        acct=get_account(c); print(f"[ACCOUNT] {acct.get('account_number')} | BP: {acct.get('buying_power')} | Cash: {acct.get('cash')}")
        universe=load_universe(c)
        if not universe: print("[FATAL] No symbols."); sys.exit(1)

        def batches(seq,n):
            it=iter(seq)
            while True:
                chunk=tuple(itertools.islice(it,n))
                if not chunk: return
                yield chunk

        batch_iter=itertools.cycle(list(batches(universe, SCAN_BATCH_SIZE)))

        while True:
            batch=next(batch_iter)
            print(f"[SCAN] {len(batch)} symbols | delay={adaptive_delay:.2f}s | {datetime.now().strftime('%H:%M:%S')}")
            try:
                snaps=get_snapshots(c, list(batch))
                print(f"[DEBUG] snapshots received: {len(snaps)}")
            except httpx.HTTPStatusError as e:
                if e.response is not None and e.response.status_code==429:
                    adaptive_delay=min(adaptive_delay+1, MAX_SCAN_INTERVAL_SECONDS); print(f"[THROTTLE] 429 → delay {adaptive_delay:.2f}s")
                else:
                    print(f"[WARN] snapshot HTTP error: {e}")
                time.sleep(adaptive_delay); continue
            except Exception as e:
                print(f"[WARN] snapshot error: {e}"); time.sleep(adaptive_delay); continue

            # Build ranked list (but patched qualifier only needs price)
            ranked=[]
            for sym in batch:
                snp=snaps.get(sym)
                ok,pct,price=qualifies_price_only(snp)
                if not ok: continue
                mg=minute_gain_pct(snp)
                ranked.append((sym,mg,pct,price,snp))
            ranked.sort(key=lambda x: x[1], reverse=True)

            # Show radar
            if ranked:
                top=" | ".join([f"{s}:1m {mg:+.2f}% tot {pu:+.2f}% @ {pr:.2f}" for s,mg,pu,pr,_ in ranked[:15]])
                print(f"[TOP] {top}")
            else:
                print("[TOP] No priced symbols in this batch.")

            # Positions
            try:
                positions=get_positions(c)
            except Exception as e:
                print(f"[WARN] get_positions: {e}"); positions=[]

            slots=max(MAX_OPEN_POSITIONS - len(positions), 0)
            to_take=min(slots, TAKE_PER_SCAN)

            # Force picks even if ranked is empty by taking any symbol with price
            picks = ranked[:to_take]
            if to_take>0 and not picks and snaps:
                priced=[]
                for sym,snp in snaps.items():
                    p=(snp or {}).get("latestTrade",{}).get("p")
                    if p: priced.append((sym,0.0,0.0,float(p),snp))
                priced.sort(key=lambda x:x[3], reverse=True)
                picks=priced[:to_take]

            for sym,mg,pu,price,snp in picks:
                qty=dollars_to_qty(price, DOLLARS_PER_TRADE)
                if float(qty)<=0: continue
                lim=limit_price_from_last(price)
                try:
                    order=submit_order(c, sym, qty, lim)
                    print(f"[ENTRY] {sym} qty={qty} lim~{lim:.4f} | 1m {mg:+.2f}% tot {pu:+.2f}%")
                except Exception as e:
                    print(f"[ERR] submit_order {sym}: {e}")

            try: ensure_trailing_stops(c, TRAIL_PERCENT)
            except Exception as e: print(f"[WARN] ensure_trailing: {e}")

            adaptive_delay=max(BASE_SCAN_INTERVAL_SECONDS, adaptive_delay-0.2)
            time.sleep(adaptive_delay)

if __name__=='__main__':
    try: main()
    except KeyboardInterrupt: print("Exiting...")
