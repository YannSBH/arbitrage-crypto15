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


def fetch_pair(p):
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_up = ex.submit(crypto15.poly_best, p["polymarket_yes_token"])
        f_down = ex.submit(crypto15.poly_best, p["polymarket_no_token"])
        f_kal = ex.submit(crypto15.kalshi_best, p["kalshi_ticker"])
        poly_up, poly_down = f_up.result(), f_down.result()
        kal_yes, kal_no = f_kal.result()
    skew_ms = (time.time() - t0) * 1000
    combos = [
        ("Up poly + NO kalshi",
         poly_up[0] + crypto15.fee(poly_up[0], p["fee_poly_rate"])
         + kal_no[0] + crypto15.fee(kal_no[0], crypto15.KALSHI_FEE_RATE) + 2 * BUFFER,
         min(poly_up[1], kal_no[1])),
        ("YES kalshi + Down poly",
         kal_yes[0] + crypto15.fee(kal_yes[0], crypto15.KALSHI_FEE_RATE)
         + poly_down[0] + crypto15.fee(poly_down[0], p["fee_poly_rate"]) + 2 * BUFFER,
         min(kal_yes[1], poly_down[1])),
    ]
    return [{"asset": p["asset"], "pair": p["id"], "combo": label,
             "cost": round(cost, 4), "edge": round(1 - cost, 4),
             "depth": round(depth, 1), "fetch_ms": round(skew_ms)}
            for label, cost, depth in combos]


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
<p class="big">{len(trades)} trades simulés · {profit:+.2f} $</p>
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
                        trade = {"ts": ts, "asset": r["asset"], "pair": r["pair"],
                                 "combo": r["combo"], "cost": r["cost"],
                                 "edge": r["edge"], "quantity": QUANTITY,
                                 "simulated_profit": round(r["edge"] * QUANTITY, 2)}
                        trades.append(trade)
                        print(f"📄 PAPER TRADE {trade}")
                else:
                    pending[key] = 0
        best = max((r["edge"] for rows in results for r in rows), default=0)
        print(f"[{ts}] meilleur edge net : {best:+.4f}")
        time.sleep(max(0, SAMPLE_EVERY_S - (time.time() - cycle_start)))
    append_csv("data/samples.csv", samples)
    append_csv("data/paper_trades.csv", trades)
    build_dashboard()
    print(f"Terminé : {len(samples)} mesures, {len(trades)} trades simulés.")


if __name__ == "__main__":
    main()
