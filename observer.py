#!/usr/bin/env python3
"""
Observateur virtuel d'arbitrage crypto 15 min Polymarket <-> Kalshi.
Conçu pour GitHub Actions (gratuit) : aucun ordre réel, aucune clé API.

À chaque fenêtre de 15 minutes, il échantillonne les prix des deux
plateformes toutes les ~15 secondes, calcule l'écart net (frais taker et
coussin de slippage compris) et ne journalise un trade simulé que si
l'écart est présent sur DEUX mesures consécutives (anti faux écart).
Résultats : data/paper_trades.csv, data/samples.csv, site/index.html.
"""

import csv
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import crypto15

MIN_EDGE = float(os.environ.get("MIN_EDGE", "0.02"))
BUFFER = float(os.environ.get("SLIPPAGE_BUFFER", "0.005"))
QUANTITY = float(os.environ.get("QUANTITY", "10"))
SAMPLE_EVERY_S = float(os.environ.get("SAMPLE_EVERY_S", "15"))
STOP_BEFORE_CLOSE_S = 75     # éviter la dernière minute (moyenne de résolution)
MAX_SECONDS = float(os.environ.get("OBSERVE_SECONDS", "0"))  # 0 = jusqu'à la clôture
CAPITAL_EACH = float(os.environ.get("CAPITAL_EACH", "500"))  # USDC virtuels par plateforme
MAX_TRADE_FRACTION = 0.50   # jusqu a 50 % d un solde par trade (occasions rares)
LATENCY_S = float(os.environ.get("LATENCY_S", "3"))  # délai simulé avant exécution
MIN_FILL_EDGE = 0.005       # après latence, l'écart doit rester >= 0,5 centime
CAPITAL_FILE = "data/capital.json"


def fetch_pair(p):
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_up = ex.submit(crypto15.poly_best, p["polymarket_yes_token"])
        f_down = ex.submit(crypto15.poly_best, p["polymarket_no_token"])
        f_kal = ex.submit(crypto15.kalshi_best, p["kalshi_ticker"])
        poly_up, poly_down = f_up.result(), f_down.result()
        kal_yes, kal_no = f_kal.result()
    skew_ms = (time.time() - t0) * 1000
    leg = lambda price, rate: price + crypto15.fee(price, rate) + BUFFER
    combos = [
        ("Up poly + NO kalshi", leg(poly_up[0], p["fee_poly_rate"]),
         leg(kal_no[0], crypto15.KALSHI_FEE_RATE), min(poly_up[1], kal_no[1])),
        ("YES kalshi + Down poly", leg(poly_down[0], p["fee_poly_rate"]),
         leg(kal_yes[0], crypto15.KALSHI_FEE_RATE), min(kal_yes[1], poly_down[1])),
    ]
    return [{"asset": p["asset"], "pair": p["id"], "combo": label,
             "cost": round(lp + lk, 4), "edge": round(1 - lp - lk, 4),
             "leg_poly": round(lp, 4), "leg_kalshi": round(lk, 4),
             "depth": round(depth, 1), "fetch_ms": round(skew_ms)}
            for label, lp, lk, depth in combos]


def append_csv(path, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        if new:
            w.writeheader()
        w.writerows(rows)



def load_capital():
    if os.path.exists(CAPITAL_FILE):
        with open(CAPITAL_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"polymarket": CAPITAL_EACH, "kalshi": CAPITAL_EACH,
            "pending": [], "settled_profit": 0.0, "missed_latency": 0}


def save_capital(cap):
    os.makedirs(os.path.dirname(CAPITAL_FILE), exist_ok=True)
    with open(CAPITAL_FILE, "w", encoding="utf-8") as f:
        json.dump(cap, f, indent=2)


def settle(cap):
    """Crédite les trades dont la fenêtre est close, selon le résultat Kalshi
    (on suppose les deux oracles d'accord ; divergence non modélisée)."""
    still = []
    for t in cap["pending"]:
        if time.time() < t["window_end"] + 120:
            still.append(t)
            continue
        try:
            m = crypto15.get_json("https://external-api.kalshi.com/trade-api/v2/markets/"
                                  + t["kalshi_ticker"])["market"]
            result = m.get("result")
        except Exception:
            result = None
        if result not in ("yes", "no"):
            still.append(t)
            continue
        kalshi_wins = (result == "no") == t["combo"].endswith("NO kalshi")
        cap["kalshi" if kalshi_wins else "polymarket"] += t["quantity"]
        cap["settled_profit"] = round(cap["settled_profit"] + t["edge"] * t["quantity"], 2)
        print(f"💰 Règlement {t['asset']} : résultat {result}, "
              f"+{t['quantity']:.0f} $ sur {'Kalshi' if kalshi_wins else 'Polymarket'}")
    cap["pending"] = still


def build_dashboard():
    trades = []
    if os.path.exists("data/paper_trades.csv"):
        with open("data/paper_trades.csv", encoding="utf-8") as f:
            trades = list(csv.DictReader(f))
    best = {}
    samples = 0
    if os.path.exists("data/samples.csv"):
        with open("data/samples.csv", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                samples += 1
                a = row["asset"]
                best[a] = max(best.get(a, -9), float(row["edge"]))
    profit = sum(float(t["simulated_profit"]) for t in trades)
    cap = load_capital()
    locked = sum(t["quantity"] * t["cost"] for t in cap["pending"])
    total_cap = cap["polymarket"] + cap["kalshi"] + locked
    cap_txt = (f"<p class=big>Capital virtuel : {total_cap:,.2f} $ "
               f"({total_cap - 2 * CAPITAL_EACH:+.2f} $)</p>"
               f"<p>Polymarket : {cap['polymarket']:,.2f} $ · Kalshi : {cap['kalshi']:,.2f} $"
               f" · engagé en attente de règlement : {locked:,.2f} $"
               f" · occasions perdues par la latence : {cap['missed_latency']}</p>")
    rows = "".join(
        f"<tr><td>{t['ts']}</td><td>{t['asset']}</td><td>{t['combo']}</td>"
        f"<td>{t['edge']}</td><td>{t['simulated_profit']} $</td></tr>"
        for t in trades[-30:][::-1])
    best_txt = " · ".join(f"{a} {v:+.3f}" for a, v in sorted(best.items())) or "—"
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbitrage crypto 15 min — virtuel</title>
<style>body{{font-family:system-ui;margin:1rem;max-width:720px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
.big{{font-size:1.6rem;font-weight:700}}</style></head><body>
<h1>Arbitrage crypto 15 min — virtuel</h1>
<p>Polymarket ↔ Kalshi · BTC ETH SOL XRP DOGE · aucun ordre réel</p>
{cap_txt}
<p>{len(trades)} trades simulés · profit verrouillé cumulé {profit:+.2f} $</p>
<p>Mesures : {samples} · meilleur edge net vu par actif : {best_txt}</p>
<p>Dernière mise à jour : {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}</p>
<table><tr><th>Date</th><th>Actif</th><th>Combinaison</th><th>Edge</th><th>Profit simulé</th></tr>
{rows}</table></body></html>"""
    os.makedirs("site", exist_ok=True)
    with open("site/index.html", "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Dashboard : {len(trades)} trades simulés, profit {profit:+.2f} $")


def main():
    pairs = crypto15.discover()
    if not pairs:
        print("Aucune paire trouvée, fin.")
        return
    window_end = pairs[0]["window_end"]
    deadline = window_end - STOP_BEFORE_CLOSE_S
    if MAX_SECONDS:
        deadline = min(deadline, time.time() + MAX_SECONDS)
    print(f"Fenêtre {pairs[0]['id']} · {len(pairs)} paires · "
          f"échantillonnage toutes les {SAMPLE_EVERY_S:.0f} s")
    cap = load_capital()
    settle(cap)
    pending = {}   # (pair, combo) -> nombre de mesures consécutives rentables
    traded = set()
    samples, trades = [], []
    backoff = 30
    while time.time() < deadline:
        cycle_start = time.time()
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                results = list(ex.map(fetch_pair, pairs))
            backoff = 30
        except Exception as e:
            print(f"⚠️ {e} — pause {backoff} s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
            continue
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        for combo_rows in results:
            for r in combo_rows:
                samples.append({"ts": ts, **r})
                key = (r["pair"], r["combo"])
                if r["edge"] >= MIN_EDGE and r["depth"] >= QUANTITY:
                    pending[key] = pending.get(key, 0) + 1
                    if pending[key] >= 2 and key not in traded:
                        traded.add(key)
                        pair_obj = next(p for p in pairs if p["id"] == r["pair"])
                        # Latences simulées en parallèle sur la même occasion :
                        # 0,15 s = 2 serveurs AWS pas chers (Irlande + Ohio,
                        # ordres pré-signés) ; 1 s = 1 serveur correct en REST ;
                        # 3 s = hypothèse pessimiste actuelle (remplissage capital).
                        marks = {}
                        t_start = time.time()
                        for label, delay in (("aws", 0.15), ("rest", 1.0), ("slow", LATENCY_S)):
                            time.sleep(max(0, t_start + delay - time.time()))
                            try:
                                marks[label] = next(x for x in fetch_pair(pair_obj)
                                                    if x["combo"] == r["combo"])
                            except Exception:
                                marks[label] = None
                        fresh = marks["slow"]
                        ok = lambda m: bool(m and m["edge"] >= MIN_FILL_EDGE
                                            and m["depth"] >= QUANTITY)
                        append_csv("data/latency.csv", [{
                            "ts": ts, "asset": r["asset"], "combo": r["combo"],
                            "edge_before": r["edge"], "depth_before": r["depth"],
                            "edge_aws_0_15s": marks["aws"]["edge"] if marks["aws"] else "",
                            "filled_aws": ok(marks["aws"]),
                            "edge_rest_1s": marks["rest"]["edge"] if marks["rest"] else "",
                            "filled_rest": ok(marks["rest"]),
                            "edge_after_3s": fresh["edge"] if fresh else "",
                            "depth_after_3s": fresh["depth"] if fresh else "",
                            "result": "filled" if ok(fresh) else "missed"}])
                        if not fresh or fresh["edge"] < MIN_FILL_EDGE or fresh["depth"] < QUANTITY:
                            cap["missed_latency"] += 1
                            print(f"⏱️ Occasion perdue par la latence : {r['asset']} "
                                  f"edge {r['edge']:.4f} -> "
                                  f"{fresh['edge'] if fresh else 'inconnu'}")
                            continue
                        qty = int(min(fresh["depth"],
                                      MAX_TRADE_FRACTION * cap["polymarket"] / fresh["leg_poly"],
                                      MAX_TRADE_FRACTION * cap["kalshi"] / fresh["leg_kalshi"]))
                        if qty < QUANTITY:
                            print(f"💸 Capital insuffisant pour {r['asset']} (max {qty})")
                            continue
                        cap["polymarket"] = round(cap["polymarket"] - qty * fresh["leg_poly"], 2)
                        cap["kalshi"] = round(cap["kalshi"] - qty * fresh["leg_kalshi"], 2)
                        cap["pending"].append({
                            "asset": r["asset"], "combo": r["combo"], "quantity": qty,
                            "cost": fresh["cost"], "edge": fresh["edge"],
                            "kalshi_ticker": pair_obj["kalshi_ticker"],
                            "window_end": pair_obj["window_end"]})
                        trade = {"ts": ts, "asset": r["asset"], "pair": r["pair"],
                                 "combo": r["combo"], "cost": fresh["cost"],
                                 "edge": fresh["edge"], "quantity": qty,
                                 "simulated_profit": round(fresh["edge"] * qty, 2)}
                        trades.append(trade)
                        print(f"📄 PAPER TRADE {trade} · soldes poly "
                              f"{cap['polymarket']:.2f} $ / kalshi {cap['kalshi']:.2f} $")
                else:
                    pending[key] = 0
        best = max((r["edge"] for rows in results for r in rows), default=0)
        print(f"[{ts}] meilleur edge net : {best:+.4f}")
        time.sleep(max(0, SAMPLE_EVERY_S - (time.time() - cycle_start)))
    settle(cap)
    save_capital(cap)
    append_csv("data/samples.csv", samples)
    append_csv("data/paper_trades.csv", trades)
    build_dashboard()
    print(f"Terminé : {len(samples)} mesures, {len(trades)} trades simulés.")


if __name__ == "__main__":
    main()
