#!/usr/bin/env python3
"""
Marchés crypto 15 minutes Polymarket <-> Kalshi : découverte automatique
des fenêtres et observation des écarts en paper trading.

Fenêtres alignées toutes les 15 minutes des deux côtés :
  Polymarket : {btc,eth,sol,xrp,doge}-updown-15m-<début unix>
               résolution Chainlink, TWAP 60 s début vs fin.
  Kalshi     : KX{BTC,ETH,SOL,XRP,DOGE}15M
               résolution CF Benchmarks, moyenne 60 s début vs fin.
⚠️ Oracles différents : près du prix de départ, les deux marchés peuvent
résoudre en sens opposé. Ce n'est pas un arbitrage sans risque.

Usage :
  python crypto15.py discover          # affiche les paires de la fenêtre en cours
  python crypto15.py observe 120       # observe les écarts 120 s (REST, paper)
"""

import json
import sys
import time
import urllib.error
import urllib.request

ASSETS = {
    # actif: (slug Polymarket, série Kalshi, taux frais taker Polymarket)
    "BTC": ("btc", "KXBTC15M", 0.05),
    "ETH": ("eth", "KXETH15M", 0.01),
    "SOL": ("sol", "KXSOL15M", 0.01),
    "XRP": ("xrp", "KXXRP15M", 0.01),
    "DOGE": ("doge", "KXDOGE15M", 0.01),
}
KALSHI_FEE_RATE = 0.07
WINDOW = 900


def get_json(url):
    # Sur 429 (limite de débit), on s'arrête et on attend : insister
    # ne fait que prolonger le blocage. Backoff 30 s, 60 s, 120 s,
    # ou la durée indiquée par l'en-tête Retry-After si elle existe.
    wait = 30
    for attempt in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": "arb-paper"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 3:
                raise
            retry_after = e.headers.get("Retry-After") if e.headers else None
            pause = int(retry_after) if retry_after and retry_after.isdigit() else wait
            print(f"⏸️ Limite de débit (429) : pause de {pause} s avant de reprendre",
                  flush=True)
            time.sleep(pause)
            wait *= 2


def current_window(now=None):
    now = int(now or time.time())
    return now - now % WINDOW


def discover(window_start=None):
    """Retourne les paires appariées de la fenêtre, prêtes pour pairs.json."""
    start = window_start or current_window()
    close_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + WINDOW))
    pairs = []
    for asset, (slug_asset, series, fee_rate) in ASSETS.items():
        slug = f"{slug_asset}-updown-15m-{start}"
        poly = get_json(f"https://gamma-api.polymarket.com/markets?slug={slug}")
        kal = get_json("https://external-api.kalshi.com/trade-api/v2/markets"
                       f"?series_ticker={series}&status=open&limit=10")
        market = next((m for m in kal["markets"] if m["close_time"] == close_iso), None)
        if not poly or not market:
            print(f"⚠️ {asset} : paire introuvable pour la fenêtre {start}")
            continue
        tokens = json.loads(poly[0]["clobTokenIds"])
        pairs.append({
            "id": f"{asset}-{start}",
            "asset": asset,
            "window_start": start,
            "window_end": start + WINDOW,
            "polymarket_slug": slug,
            "polymarket_yes_token": tokens[0],   # Up
            "polymarket_no_token": tokens[1],    # Down
            "kalshi_ticker": market["ticker"],
            "kalshi_target": market.get("floor_strike"),
            "fee_poly_rate": fee_rate,
            "fee_kalshi_rate": KALSHI_FEE_RATE,
        })
    return pairs


def poly_best(token):
    book = get_json(f"https://clob.polymarket.com/book?token_id={token}")
    asks = [(float(a["price"]), float(a["size"])) for a in book.get("asks", [])]
    return min(asks) if asks else (1.0, 0.0)


def kalshi_best(ticker):
    data = get_json("https://external-api.kalshi.com/trade-api/v2/markets/"
                    f"{ticker}/orderbook")
    ob = data.get("orderbook_fp") or {}
    yes_bids = [(float(p), float(s)) for p, s in ob.get("yes_dollars", [])]
    no_bids = [(float(p), float(s)) for p, s in ob.get("no_dollars", [])]
    best_yes_bid = max(yes_bids) if yes_bids else (0.0, 0.0)
    best_no_bid = max(no_bids) if no_bids else (0.0, 0.0)
    # ask YES = 1 - meilleur bid NO ; ask NO = 1 - meilleur bid YES
    return (round(1 - best_no_bid[0], 4), best_no_bid[1]), \
           (round(1 - best_yes_bid[0], 4), best_yes_bid[1])


def fee(price, rate):
    return rate * price * (1 - price)


def observe(seconds=120, min_edge=0.02, buffer=0.005):
    pairs = discover()
    print(f"Fenêtre {time.strftime('%H:%M', time.gmtime(pairs[0]['window_start']))}"
          f"–{time.strftime('%H:%M UTC', time.gmtime(pairs[0]['window_end']))} · "
          f"{len(pairs)} paires · observation {seconds} s (REST, paper uniquement)")
    best_seen = {}
    opportunities = 0
    deadline = time.time() + seconds
    while time.time() < deadline:
        if current_window() != pairs[0]["window_start"]:
            pairs = discover()
            best_seen = {}
            print("↻ Nouvelle fenêtre")
        for p in pairs:
            try:
                poly_up = poly_best(p["polymarket_yes_token"])
                poly_down = poly_best(p["polymarket_no_token"])
                kal_yes, kal_no = kalshi_best(p["kalshi_ticker"])
            except Exception as e:
                print(f"⚠️ {p['asset']} : {e}")
                continue
            combos = [
                ("Up poly + NO kalshi",
                 poly_up[0] + fee(poly_up[0], p["fee_poly_rate"])
                 + kal_no[0] + fee(kal_no[0], KALSHI_FEE_RATE) + 2 * buffer,
                 min(poly_up[1], kal_no[1])),
                ("YES kalshi + Down poly",
                 kal_yes[0] + fee(kal_yes[0], KALSHI_FEE_RATE)
                 + poly_down[0] + fee(poly_down[0], p["fee_poly_rate"]) + 2 * buffer,
                 min(kal_yes[1], poly_down[1])),
            ]
            for label, cost, depth in combos:
                edge = 1 - cost
                key = (p["asset"], label)
                if edge > best_seen.get(key, -9):
                    best_seen[key] = edge
                if edge >= min_edge and depth >= 10:
                    opportunities += 1
                    print(f"💡 {p['asset']} {label} coût={cost:.4f} edge={edge:.4f} "
                          f"profondeur={depth:.0f}")
        remaining = pairs[0]["window_end"] - int(time.time())
        summary = " · ".join(f"{a} {max(v for (aa, _), v in best_seen.items() if aa == a):+.3f}"
                             for a in ASSETS if any(aa == a for aa, _ in best_seen))
        print(f"[{remaining:3d} s avant clôture] meilleur edge net vu : {summary}")
        time.sleep(5)
    print(f"\nOpportunités ≥ {min_edge} vues : {opportunities}")
    for (asset, label), edge in sorted(best_seen.items()):
        print(f"  {asset} {label} : meilleur edge net {edge:+.4f} par contrat")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "discover"
    if cmd == "discover":
        print(json.dumps(discover(), indent=2))
    elif cmd == "observe":
        observe(int(sys.argv[2]) if len(sys.argv) > 2 else 120)
    else:
        sys.exit(__doc__)
