#!/usr/bin/env python3
"""
Observateur virtuel d'arbitrage crypto 15 min Polymarket <-> Kalshi.
Conçu pour GitHub Actions (gratuit) : aucun ordre réel, aucune clé API.

À chaque fenêtre de 15 minutes, il échantillonne les prix des deux
plateformes toutes les ~15 secondes, calcule l'écart net (frais taker et
coussin de slippage compris) et ne journalise un trade simulé que si
l'écart est présent sur DEUX mesures consécutives (anti faux écart).
Résultats : data/paper_trades.csv, data/samples.csv, site/index.html.

Version taker-v2 (27/12/2026), améliorée depuis les journaux réels v1
(196 532 mesures, 21 trades, +26,07 $ au 27/12 au soir) :
- échantillonnage adaptatif : 15 s, puis 5 s après 9 min de fenêtre
  (83 % des edges exécutables >= 2 centimes arrivent après 540 s, et
  101 épisodes sur 146 mouraient avant la 2e mesure à 15 s) ;
  confirmation 2 mesures inchangée, mais atteinte en 5 s en fin de fenêtre.
- jusqu'à 2 trades par fenêtre/combinaison (9 confirmations sur 33 étaient
  ignorées par la règle v1), 2e seulement après 60 s et edge >= 3 centimes,
  quantité cumulée plafonnée à 100 contrats par fenêtre/combinaison.
- taille plafonnée à 100 contrats (max v1 : 73 ; profondeur vue jusqu'à
  1 018, risque de divergence d'oracles en fin de fenêtre).
- seuil d'edge 2 centimes et latence simulée 3 s INCHANGÉS : le journal
  latence ne justifie pas de les relâcher (3 s : 18/21 remplis, contre
  16/21 à 0,15 s et 15/21 à 1 s, bruit d'échantillon).
- rééquilibrage virtuel si un solde tombe sous 150 $ (v1 : 462,67 /
  562,25 $, jamais bloquant, profondeur médiane 21 contrats).
Fichiers v2 séparés, historique v1 intact ; soldes v1 repris au premier
lancement pour garder la continuité du capital.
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
VERSION = "taker-v2"
CAPITAL_FILE = "data/capital_v2.json"
LEGACY_CAPITAL_FILE = "data/capital.json"
TRADES_FILE = "data/paper_trades_v2.csv"
SAMPLES_FILE = "data/samples_v2.csv"
LATENCY_FILE = "data/latency_v2.csv"
FAST_AFTER_S = 540          # 83 % des edges exécutables après 9 min
FAST_SAMPLE_EVERY_S = float(os.environ.get("FAST_SAMPLE_EVERY_S", "5"))
MAX_TRADES_PER_KEY = 2      # v1 : 1, 9 confirmations ignorées sur 33
REPEAT_COOLDOWN_S = 60
REPEAT_MIN_EDGE = 0.03
MAX_QTY = int(os.environ.get("MAX_QTY", "100"))
REBALANCE_BELOW = 150.0


def sample_interval(elapsed_s):
    return FAST_SAMPLE_EVERY_S if elapsed_s >= FAST_AFTER_S else SAMPLE_EVERY_S


def can_trade(count, last_ts, now, edge):
    if count == 0:
        return True
    return (count < MAX_TRADES_PER_KEY and now - last_ts >= REPEAT_COOLDOWN_S
            and edge >= REPEAT_MIN_EDGE)


def trade_quantity(depth, cap, leg_poly, leg_kalshi, already=0):
    return int(min(depth, MAX_QTY - already,
                   MAX_TRADE_FRACTION * cap["polymarket"] / leg_poly,
                   MAX_TRADE_FRACTION * cap["kalshi"] / leg_kalshi))


def rebalance(cap):
    """Rééquilibre virtuel seulement si un solde devient bloquant."""
    lo, hi = min(cap["polymarket"], cap["kalshi"]), max(cap["polymarket"], cap["kalshi"])
    if lo >= REBALANCE_BELOW or hi - lo < 50:
        return 0.0
    move = round((hi - lo) / 2, 2)
    if cap["polymarket"] < cap["kalshi"]:
        cap["polymarket"] = round(cap["polymarket"] + move, 2)
        cap["kalshi"] = round(cap["kalshi"] - move, 2)
    else:
        cap["kalshi"] = round(cap["kalshi"] + move, 2)
        cap["polymarket"] = round(cap["polymarket"] - move, 2)
    cap["rebalances"] = cap.get("rebalances", 0) + 1
    return move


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
    if os.path.exists(LEGACY_CAPITAL_FILE):
        # Reprise des soldes v1 : continuité du capital, baseline notée
        # pour comparer le profit v2 séparément.
        with open(LEGACY_CAPITAL_FILE, encoding="utf-8") as f:
            cap = json.load(f)
        cap["baseline_settled_profit"] = cap.get("settled_profit", 0.0)
        cap["rebalances"] = 0
        return cap
    return {"polymarket": CAPITAL_EACH, "kalshi": CAPITAL_EACH,
            "pending": [], "settled_profit": 0.0, "missed_latency": 0,
            "baseline_settled_profit": 0.0, "rebalances": 0}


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
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, encoding="utf-8") as f:
            trades = list(csv.DictReader(f))
    best = {}
    best_exec = {}
    samples = 0
    if os.path.exists(SAMPLES_FILE):
        with open(SAMPLES_FILE, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                samples += 1
                a = row["asset"]
                best[a] = max(best.get(a, -9), float(row["edge"]))
                if float(row["depth"]) >= QUANTITY:
                    best_exec[a] = max(best_exec.get(a, -9), float(row["edge"]))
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
    best_exec_txt = " · ".join(f"{a} {v:+.3f}" for a, v in sorted(best_exec.items())) or "—"
    v2_profit = cap.get("settled_profit", 0) - cap.get("baseline_settled_profit", 0)
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbitrage crypto 15 min — virtuel</title>
<style>body{{font-family:system-ui;margin:1rem;max-width:720px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
.big{{font-size:1.6rem;font-weight:700}}</style></head><body>
<h1>Arbitrage crypto 15 min — virtuel</h1>
<p>Polymarket ↔ Kalshi · BTC ETH SOL XRP DOGE · aucun ordre réel · taker-v2</p>
{cap_txt}
<p>{len(trades)} trades simulés v2 · profit verrouillé v2 {profit:+.2f} $ · profit réglé v2 {v2_profit:+.2f} $ (soldes repris de la v1)</p>
<p>Historique v1 préservé : data/paper_trades.csv (21 trades, +26,07 $ au 27/12/2026).</p>
<p>Mesures v2 : {samples} · meilleur edge net vu par actif : {best_txt} · meilleur edge exécutable (profondeur >= 10) : {best_exec_txt}</p>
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
    moved = rebalance(cap)
    if moved:
        print(f"⚖️ Rééquilibrage virtuel : {moved:.2f} $ déplacés")
    pending = {}   # (pair, combo) -> nombre de mesures consécutives rentables
    traded = {}    # (pair, combo) -> [nb trades, dernier ts, quantité cumulée]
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
                    count, last_ts, qty_done = traded.get(key, (0, 0, 0))
                    if pending[key] >= 2 and can_trade(count, last_ts, time.time(), r["edge"]):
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
                        append_csv(LATENCY_FILE, [{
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
                            traded[key] = (count + 1, time.time(), qty_done)
                            print(f"⏱️ Occasion perdue par la latence : {r['asset']} "
                                  f"edge {r['edge']:.4f} -> "
                                  f"{fresh['edge'] if fresh else 'inconnu'}")
                            continue
                        qty = trade_quantity(fresh["depth"], cap, fresh["leg_poly"],
                                             fresh["leg_kalshi"], already=qty_done)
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
                        traded[key] = (count + 1, time.time(), qty_done + qty)
                        trade = {"ts": ts, "version": VERSION, "asset": r["asset"], "pair": r["pair"],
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
        elapsed = time.time() - (window_end - 900)
        time.sleep(max(0, sample_interval(elapsed) - (time.time() - cycle_start)))
    settle(cap)
    save_capital(cap)
    for path, header in ((TRADES_FILE, ["ts", "version", "asset", "pair", "combo", "cost", "edge", "quantity", "simulated_profit"]),
                         (SAMPLES_FILE, ["ts", "asset", "pair", "combo", "cost", "edge", "leg_poly", "leg_kalshi", "depth", "fetch_ms"]),
                         (LATENCY_FILE, ["ts", "asset", "combo", "edge_before", "depth_before", "edge_aws_0_15s", "filled_aws", "edge_rest_1s", "filled_rest", "edge_after_3s", "depth_after_3s", "result"])):
        if not os.path.exists(path):
            append_csv(path, [dict.fromkeys(header, "")])
            # retirer la ligne vide : ne garder que l'en-tête
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[:1])
    append_csv(SAMPLES_FILE, samples)
    append_csv(TRADES_FILE, trades)
    build_dashboard()
    print(f"Terminé : {len(samples)} mesures, {len(trades)} trades simulés.")


def demo():
    assert sample_interval(100) == SAMPLE_EVERY_S
    assert sample_interval(600) == FAST_SAMPLE_EVERY_S
    assert can_trade(0, 0, 1000, 0.02)
    assert not can_trade(1, 1000, 1030, 0.05)      # cooldown
    assert not can_trade(1, 1000, 1100, 0.025)     # 2e trade : edge >= 3c
    assert can_trade(1, 1000, 1100, 0.04)
    assert not can_trade(2, 1000, 2000, 0.09)      # max 2
    cap = {"polymarket": 500.0, "kalshi": 500.0}
    assert trade_quantity(1000, cap, 0.5, 0.47) == MAX_QTY
    assert trade_quantity(1000, cap, 0.5, 0.47, already=80) == 20
    assert trade_quantity(21, cap, 0.5, 0.47) == 21
    cap2 = {"polymarket": 100.0, "kalshi": 900.0}
    assert rebalance(cap2) == 400.0 and cap2["polymarket"] == 500.0
    cap3 = {"polymarket": 462.67, "kalshi": 562.25}
    assert rebalance(cap3) == 0.0
    print("demo OK : échantillonnage adaptatif, répétition bornée, plafond 100, rééquilibrage")


if __name__ == "__main__":
    import sys
    if "--demo" in sys.argv:
        demo()
    else:
        main()
