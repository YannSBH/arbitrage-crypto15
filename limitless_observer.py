#!/usr/bin/env python3
"""
Arbitrage crypto 15 min / 1 h / journaliereure Limitless <-> Polymarket (+ Kalshi 15 min),
taker, 100 % virtuel. Version limitless-v1 (29/12/2026).
Aucun ordre réel, aucune clé API, APIs publiques en lecture seule.

Paires propres vérifiées le 29/12/2026 :
  Limitless publie des marchés "Up or Down" 15 min (BTC, ETH) et 1 heure
  (BTC, ETH, SOL, XRP, DOGE, BNB exclu) qui miroirisent les slugs Polymarket
  (metadata.externalSlug, ex. btc-updown-15m-<début>), même oracle Chainlink
  TWAP 60 s début vs fin. C'est la paire la plus propre : même question,
  même fenêtre, même oracle.
  Kalshi 15 min (BTC, ETH) : même fenêtre mais oracle CF Benchmarks
  (moyenne 60 s) différent -> risque de divergence près du prix de départ.
  Predict.fun : EXCLU. API mainnet exige une clé (HTTP 401 sans clé,
  vérifié 29/12/2026) et ses conditions interdisent le trading aux
  résidents de France. Aucun appel, aucun contournement.

Frais taker modélisés (par part) :
  Limitless (nouveaux marchés COLLATERAL) : 0,05 x p x (1-p)
    [= 5 % x (1-p) de la valeur, doc officielle].
  Polymarket : feeSchedule du marché, repli 0,05 BTC 15 min / 0,01 sinon,
    formule taux x p x (1-p).
  Kalshi : 0,07 x p x (1-p).
Coussin de slippage 0,5 centime par jambe, edge net >= 2 centimes,
confirmation 2 échantillons, profondeur >= 10, latence simulée 3 s
(re-vérification), journal contrefactuel à 0,3 s pour mesurer si les
edges survivraient à un petit serveur proche (0,2-0,5 s).
Capital virtuel séparé 500 $ par plateforme, taille <= profondeur et
50 % du solde de chaque jambe, plafond 100 contrats.

Fichiers : data/limitless_trades.csv, data/limitless_samples.csv,
data/limitless_latency.csv, data/limitless_state.json,
site/limitless/index.html. Ne touche à aucun autre bot.

Usage :
  python limitless_observer.py          # observe les fenêtres en cours
  python limitless_observer.py --demo   # tests synthétiques, aucun réseau
"""
import csv, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
import crypto15

VERSION = "limitless-v1"
ASSETS = {"BTC", "ETH", "SOL", "XRP", "DOGE"}
MIN_EDGE = float(os.environ.get("LIMITLESS_MIN_EDGE", "0.02"))
BUFFER = 0.005
MIN_QTY = 10
SAMPLE_EVERY_S = float(os.environ.get("LIMITLESS_SAMPLE_EVERY_S", "20"))
MAX_SECONDS = float(os.environ.get("OBSERVE_SECONDS", "0"))
CAPITAL_EACH = 500.0
LATENCY_S = float(os.environ.get("LATENCY_S", "3"))
FAST_LATENCY_S = 0.3
MIN_FILL_EDGE = 0.005
MAX_QTY = 100
STATE_FILE = "data/limitless_state.json"
TRADES_FILE = "data/limitless_trades.csv"
SAMPLES_FILE = "data/limitless_samples.csv"
LATENCY_FILE = "data/limitless_latency.csv"
DASHBOARD_FILE = "site/limitless/index.html"
TRADE_FIELDS = ["ts","asset","window","pair","combo","cost","edge","quantity","simulated_profit"]
SAMPLE_FIELDS = ["ts","asset","window","pair","combo","cost","edge","depth","fetch_ms"]
LATENCY_FIELDS = ["ts","asset","combo","edge_seen","edge_0_3s","depth_0_3s","edge_3s","depth_3s","filled_3s"]
FEE_LIMITLESS = 0.05

def fee(p, rate): return rate * p * (1 - p)

def limitless_best(slug):
    """Carnet YES (Up) public ; No déduit : ask No = 1 - meilleur bid Yes."""
    ob = crypto15.get_json(f"https://api.limitless.exchange/markets/{slug}/orderbook")
    bids = [(float(b["price"]), float(b["size"]) / 1e6) for b in ob.get("bids", [])]
    asks = [(float(a["price"]), float(a["size"]) / 1e6) for a in ob.get("asks", [])]
    up = min(asks) if asks else (1.0, 0.0)
    best_bid = max(bids) if bids else (0.0, 0.0)
    down = (round(1 - best_bid[0], 4), best_bid[1])
    return up, down

def discover():
    """Paires Limitless/Polymarket 15 min et 1 h en cours (+ Kalshi 15 min)."""
    now = int(time.time())
    data = crypto15.get_json("https://api.limitless.exchange/markets/active?limit=25")
    pairs = []
    for m in data.get("data", []):
        ext = (m.get("metadata") or {}).get("externalSlug") or ""
        parts = ext.split("-updown-")
        if len(parts) != 2: continue
        asset = parts[0].upper()
        if asset not in ASSETS: continue
        kind = parts[1]  # 15m-<début> ou 1h-<début>
        if not kind.startswith(("15m-", "1h-", "1d-")): continue
        window = "15min" if kind.startswith("15m-") else "1h" if kind.startswith("1h-") else "daily"
        try: start = int(kind.split("-", 1)[1])
        except ValueError: continue
        end = start + (900 if window == "15min" else 3600 if window == "1h" else 86400)
        if end - now < 90: continue
        try:
            poly = crypto15.get_json(f"https://gamma-api.polymarket.com/markets?slug={ext}")
        except Exception as e:
            print(f"⚠️ {asset} {window} Polymarket : {e}"); continue
        if not poly: continue
        pm = poly[0]
        tokens = json.loads(pm["clobTokenIds"])
        rate = (pm.get("feeSchedule") or {}).get("rate")
        if rate is None:
            rate = 0.05 if (asset == "BTC" and window == "15min") else 0.01
        pair = {"id": f"{asset}-{window}-{start}", "asset": asset, "window": window,
                "window_start": start, "window_end": end,
                "limitless_slug": m["slug"], "polymarket_slug": ext,
                "poly_up": tokens[0], "poly_down": tokens[1],
                "fee_poly_rate": float(rate), "kalshi_ticker": None}
        if window == "15min" and asset in ("BTC", "ETH"):
            series = crypto15.ASSETS[asset][1]
            close_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end))
            try:
                kal = crypto15.get_json("https://external-api.kalshi.com/trade-api/v2/markets"
                                        f"?series_ticker={series}&status=open&limit=10")
                km = next((x for x in kal["markets"] if x["close_time"] == close_iso), None)
                if km: pair["kalshi_ticker"] = km["ticker"]
            except Exception as e:
                print(f"⚠️ {asset} Kalshi : {e}")
        pairs.append(pair)
        print(f"{asset} {window} : Limitless {m['slug']} <-> Poly {ext}"
              + (f" + Kalshi {pair['kalshi_ticker']}" if pair["kalshi_ticker"] else ""))
    return pairs

def combos(p, lim_up, lim_down, poly_up, poly_down, kal=None):
    leg = lambda price, rate: price + fee(price, rate) + BUFFER
    raw = [
        ("Up Limitless + Down Poly", "limitless", leg(lim_up[0], FEE_LIMITLESS),
         "polymarket", leg(poly_down[0], p["fee_poly_rate"]), min(lim_up[1], poly_down[1])),
        ("Up Poly + Down Limitless", "polymarket", leg(poly_up[0], p["fee_poly_rate"]),
         "limitless", leg(lim_down[0], FEE_LIMITLESS), min(poly_up[1], lim_down[1])),
    ]
    if kal:
        kal_yes, kal_no = kal
        raw += [
            ("Up Limitless + NO Kalshi", "limitless", leg(lim_up[0], FEE_LIMITLESS),
             "kalshi", leg(kal_no[0], crypto15.KALSHI_FEE_RATE), min(lim_up[1], kal_no[1])),
            ("YES Kalshi + Down Limitless", "kalshi", leg(kal_yes[0], crypto15.KALSHI_FEE_RATE),
             "limitless", leg(lim_down[0], FEE_LIMITLESS), min(kal_yes[1], lim_down[1])),
        ]
    return [{"asset": p["asset"], "window": p["window"], "pair": p["id"], "combo": label,
             "venue_a": va, "leg_a": round(la, 4), "venue_b": vb, "leg_b": round(lb, 4),
             "cost": round(la + lb, 4), "edge": round(1 - la - lb, 4),
             "depth": round(depth, 1)} for label, va, la, vb, lb, depth in raw]

def fetch_pair(p):
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_lim = ex.submit(limitless_best, p["limitless_slug"])
        f_pu = ex.submit(crypto15.poly_best, p["poly_up"])
        f_pd = ex.submit(crypto15.poly_best, p["poly_down"])
        f_kal = ex.submit(crypto15.kalshi_best, p["kalshi_ticker"]) if p["kalshi_ticker"] else None
        lim_up, lim_down = f_lim.result()
        rows = combos(p, lim_up, lim_down, f_pu.result(), f_pd.result(),
                      f_kal.result() if f_kal else None)
    for r in rows: r["fetch_ms"] = round((time.time() - t0) * 1000)
    return rows

def default_state():
    return {"version": VERSION, "limitless": CAPITAL_EACH, "polymarket": CAPITAL_EACH,
            "kalshi": CAPITAL_EACH, "pending": [], "settled_profit": 0.0,
            "missed_latency": 0, "samples": 0, "best_edge": {},
            "best_executable_edge": {}, "updated": None}

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f: st = json.load(f)
        base = default_state(); base.update(st); return base
    return default_state()

def save_state(st):
    st["updated"] = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f: json.dump(st, f, indent=2)

def append_csv(path, rows, fields):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new: w.writeheader()
        w.writerows(rows)

def ensure_files(st):
    for path, fields in ((TRADES_FILE, TRADE_FIELDS), (SAMPLES_FILE, SAMPLE_FIELDS),
                         (LATENCY_FILE, LATENCY_FIELDS)):
        if not os.path.exists(path): append_csv(path, [], fields)
    save_state(st); build_dashboard(st)

def settle(st):
    """Règlement selon le résultat Polymarket (même oracle Chainlink que
    Limitless ; pour les jambes Kalshi, divergence CF Benchmarks non modélisée)."""
    still = []
    for t in st["pending"]:
        if time.time() < t["window_end"] + 180: still.append(t); continue
        try:
            poly = crypto15.get_json("https://gamma-api.polymarket.com/markets?slug="
                                     + t["polymarket_slug"])
            pm = poly[0] if poly else {}
            prices = [float(x) for x in json.loads(pm.get("outcomePrices") or "[]")]
        except Exception:
            prices = []
        if len(prices) < 2 or max(prices) < 0.99: still.append(t); continue
        up_wins = prices[0] > prices[1]
        # La jambe "Up/YES" gagne si Up gagne ; identifier les venues gagnante/perdante
        up_venue = t["venue_a"] if t["combo"].startswith(("Up", "YES")) else t["venue_b"]
        down_venue = t["venue_b"] if up_venue == t["venue_a"] else t["venue_a"]
        winner = up_venue if up_wins else down_venue
        st[winner] = round(st[winner] + t["quantity"], 2)
        st["settled_profit"] = round(st["settled_profit"] + t["edge"] * t["quantity"], 2)
        print(f"💰 Règlement {t['asset']} {t['window']} : Up={up_wins}, "
              f"+{t['quantity']:.0f} $ sur {winner}")
    st["pending"] = still

def build_dashboard(st):
    trades = []
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, encoding="utf-8") as f: trades = list(csv.DictReader(f))
    profit = sum(float(t["simulated_profit"]) for t in trades)
    locked = sum(t["quantity"] * t["cost"] for t in st["pending"])
    total = st["limitless"] + st["polymarket"] + st["kalshi"] + locked
    rows = "".join(f"<tr><td>{t['ts']}</td><td>{t['asset']}</td><td>{t['window']}</td>"
                   f"<td>{t['combo']}</td><td>{t['edge']}</td><td>{t['simulated_profit']} $</td></tr>"
                   for t in trades[-30:][::-1])
    best = " · ".join(f"{a} {v:+.3f}" for a, v in sorted(st.get("best_edge", {}).items())) or "—"
    best_ex = " · ".join(f"{a} {v:+.3f}" for a, v in sorted(st.get("best_executable_edge", {}).items())) or "—"
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbitrage Limitless 15 min / 1 h / journalier — virtuel</title>
<style>body{{font-family:system-ui;margin:1rem;max-width:720px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
.big{{font-size:1.6rem;font-weight:700}}</style></head><body>
<h1>Arbitrage Limitless 15 min / 1 h / journalier — virtuel</h1>
<p>Limitless ↔ Polymarket (même oracle Chainlink) + Kalshi 15 min (oracle différent) · taker · aucun ordre réel · {VERSION}</p>
<p>Predict.fun exclu : clé API requise et trading interdit aux résidents de France (conditions du 17/12/2026).</p>
<p class=big>Capital virtuel : {total:,.2f} $ ({total - 3 * CAPITAL_EACH:+.2f} $)</p>
<p>Limitless : {st['limitless']:,.2f} $ · Polymarket : {st['polymarket']:,.2f} $ · Kalshi : {st['kalshi']:,.2f} $
· engagé en attente de règlement : {locked:,.2f} $ · occasions perdues par la latence 3 s : {st['missed_latency']}</p>
<p>{len(trades)} trades simulés · profit verrouillé cumulé {profit:+.2f} $</p>
<p>Mesures : {st['samples']} · meilleur edge net vu : {best}
· meilleur edge exécutable (profondeur ≥ {MIN_QTY}, confirmé) : {best_ex}</p>
<p>Dernière mise à jour : {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}</p>
<table><tr><th>Date</th><th>Actif</th><th>Fenêtre</th><th>Combinaison</th><th>Edge</th><th>Profit simulé</th></tr>
{rows}</table></body></html>"""
    os.makedirs(os.path.dirname(DASHBOARD_FILE), exist_ok=True)
    with open(DASHBOARD_FILE, "w", encoding="utf-8") as f: f.write(html)

def main():
    st = load_state(); ensure_files(st); settle(st)
    pairs = discover()
    if not pairs:
        save_state(st); build_dashboard(st); print("Aucune paire trouvée, fin."); return
    deadline = min(p["window_end"] for p in pairs) - 75
    if MAX_SECONDS: deadline = min(deadline, time.time() + MAX_SECONDS)
    print(f"{len(pairs)} paires · échantillonnage toutes les {SAMPLE_EVERY_S:.0f} s")
    pending, traded = {}, set()
    backoff = 30
    while time.time() < deadline:
        cycle_start = time.time()
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                results = list(ex.map(fetch_pair, pairs))
            backoff = 30
        except Exception as e:
            print(f"⚠️ {e} — pause {backoff} s"); time.sleep(backoff)
            backoff = min(backoff * 2, 300); continue
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        samples, trades, latency_rows = [], [], []
        for combo_rows in results:
            for r in combo_rows:
                samples.append({"ts": ts, **r}); st["samples"] += 1
                key_asset = f"{r['asset']}-{r['window']}"
                if r["depth"] > 0:
                    st["best_edge"][key_asset] = max(st["best_edge"].get(key_asset, -9), r["edge"])
                key = (r["pair"], r["combo"])
                if r["edge"] >= MIN_EDGE and r["depth"] >= MIN_QTY:
                    pending[key] = pending.get(key, 0) + 1
                    if pending[key] >= 2 and key not in traded:
                        traded.add(key)
                        pair_obj = next(p for p in pairs if p["id"] == r["pair"])
                        def refetch():
                            try: return next(x for x in fetch_pair(pair_obj) if x["combo"] == r["combo"])
                            except Exception: return None
                        time.sleep(FAST_LATENCY_S); fast = refetch()
                        time.sleep(max(0, LATENCY_S - FAST_LATENCY_S)); fresh = refetch()
                        filled = bool(fresh and fresh["edge"] >= MIN_FILL_EDGE and fresh["depth"] >= MIN_QTY)
                        latency_rows.append({"ts": ts, "asset": r["asset"], "combo": r["combo"],
                            "edge_seen": r["edge"], "edge_0_3s": fast["edge"] if fast else "",
                            "depth_0_3s": fast["depth"] if fast else "",
                            "edge_3s": fresh["edge"] if fresh else "",
                            "depth_3s": fresh["depth"] if fresh else "", "filled_3s": filled})
                        if not filled:
                            st["missed_latency"] += 1
                            print(f"⏱️ Perdue à 3 s : {r['asset']} {r['edge']:.4f} -> "
                                  f"{fresh['edge'] if fresh else 'inconnu'} (à 0,3 s : "
                                  f"{fast['edge'] if fast else 'inconnu'})"); continue
                        st["best_executable_edge"][key_asset] = max(
                            st["best_executable_edge"].get(key_asset, -9), fresh["edge"])
                        qty = int(min(MAX_QTY, fresh["depth"],
                            0.5 * st[fresh["venue_a"]] / fresh["leg_a"],
                            0.5 * st[fresh["venue_b"]] / fresh["leg_b"]))
                        if qty < MIN_QTY: continue
                        st[fresh["venue_a"]] = round(st[fresh["venue_a"]] - qty * fresh["leg_a"], 2)
                        st[fresh["venue_b"]] = round(st[fresh["venue_b"]] - qty * fresh["leg_b"], 2)
                        st["pending"].append({"asset": r["asset"], "window": r["window"],
                            "combo": r["combo"], "venue_a": fresh["venue_a"], "venue_b": fresh["venue_b"],
                            "quantity": qty, "cost": fresh["cost"], "edge": fresh["edge"],
                            "polymarket_slug": pair_obj["polymarket_slug"],
                            "window_end": pair_obj["window_end"]})
                        trade = {"ts": ts, "asset": r["asset"], "window": r["window"],
                                 "pair": r["pair"], "combo": r["combo"], "cost": fresh["cost"],
                                 "edge": fresh["edge"], "quantity": qty,
                                 "simulated_profit": round(fresh["edge"] * qty, 2)}
                        trades.append(trade); print(f"📄 PAPER TRADE {trade}")
                else:
                    pending[key] = 0
        best = max((r["edge"] for rows in results for r in rows), default=0)
        print(f"[{ts}] meilleur edge net : {best:+.4f}")
        append_csv(SAMPLES_FILE, samples, SAMPLE_FIELDS)
        append_csv(TRADES_FILE, trades, TRADE_FIELDS)
        append_csv(LATENCY_FILE, latency_rows, LATENCY_FIELDS)
        save_state(st); build_dashboard(st)
        time.sleep(max(0, SAMPLE_EVERY_S - (time.time() - cycle_start)))
    settle(st); save_state(st); build_dashboard(st)
    print("Terminé pour ces fenêtres.")

def demo():
    p = {"id": "BTC-15min-1", "asset": "BTC", "window": "15min", "fee_poly_rate": 0.05}
    rows = combos(p, (0.47, 100), (0.54, 100), (0.54, 100), (0.47, 100),
                  ((0.54, 100), (0.47, 100)))
    assert len(rows) == 4 and rows[0]["edge"] > 0.02, rows
    rows = combos(p, (0.52, 100), (0.52, 100), (0.52, 100), (0.52, 100))
    assert all(x["edge"] < 0 for x in rows), rows
    # Frais Limitless à 0,50 : 1,25 centime par part
    assert abs(fee(0.5, FEE_LIMITLESS) - 0.0125) < 1e-9
    print("Démo OK : combos 15 min/1 h, frais Limitless/Poly/Kalshi, profondeur.")

if __name__ == "__main__":
    demo() if "--demo" in sys.argv else main()
