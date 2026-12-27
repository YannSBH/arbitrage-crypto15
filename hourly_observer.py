#!/usr/bin/env python3
"""
Arbitrage crypto 1 HEURE Polymarket <-> Kalshi, taker, 100 % virtuel.
Version hourly-v1 (27/12/2026). Aucun ordre réel, aucune clé API.

Marchés appariés (vérifiés le 27/12/2026 sur les APIs publiques) :
  Polymarket : événements horaires à seuils
    "bitcoin-above-on-<date>-<heure>-et" / "ethereum-above-on-..."
    résolution : prix "Close" de la bougie 1 h Binance BTC/USDT (ETH/USDT)
    à l'heure de clôture. Frais taker 0,01 x p x (1-p) (feeSchedule lu
    sur le marché, repli 0,01).
  Kalshi : séries horaires KXBTCD / KXETHD, échelle de seuils,
    résolution : moyenne simple des 60 dernières secondes de l'indice
    CF Benchmarks (BRTI / ERTI) avant la clôture.
    Frais taker 0,07 x p x (1-p).
  Seuls les seuils COMMUNS aux deux échelles sont appariés
  (BTC : pas de 200 $ Poly / 100 $ Kalshi ; ETH : 10 $ / 5 $).

⚠️ Oracles différents : clôture Binance (un prix) contre moyenne 60 s
CF Benchmarks. Près du seuil, les deux jambes peuvent perdre. Ce n'est
pas un arbitrage sans risque, et la simulation suppose les oracles
d'accord au règlement.

SOL / XRP / DOGE : pas d'événement horaire à seuils sur Polymarket
(seulement quotidien pour SOL/XRP, rien pour DOGE) -> exclus.

Même modèle que l'observer 15 min : échantillonnage ~30 s, edge net
après frais taker + coussin 0,5 centime/jambe, confirmation sur
2 échantillons consécutifs, profondeur >= 10, capital virtuel séparé
500/500, taille limitée par la profondeur et 50 % du solde, latence
simulée 3 s avec re-vérification, règlement après clôture + 120 s
selon le résultat Kalshi.

Fichiers : data/hourly_trades.csv, data/hourly_samples.csv,
data/hourly_state.json, site/hourly/index.html.
Ne touche ni à observer.py, ni à grid.py, ni à maker_observer.py.

Usage :
  python hourly_observer.py           # observe jusqu'à la clôture horaire
  python hourly_observer.py --demo    # tests synthétiques, aucun réseau
"""

import csv
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import crypto15

VERSION = "hourly-v1"
ASSETS = {
    # actif: (préfixe slug Polymarket, série Kalshi)
    "BTC": ("bitcoin", "KXBTCD"),
    "ETH": ("ethereum", "KXETHD"),
}
MIN_EDGE = float(os.environ.get("HOURLY_MIN_EDGE", "0.02"))
BUFFER = float(os.environ.get("SLIPPAGE_BUFFER", "0.005"))
MIN_QTY = float(os.environ.get("HOURLY_MIN_QTY", "10"))
SAMPLE_EVERY_S = float(os.environ.get("HOURLY_SAMPLE_EVERY_S", "30"))
STOP_BEFORE_CLOSE_S = 75
MAX_SECONDS = float(os.environ.get("OBSERVE_SECONDS", "0"))
CAPITAL_EACH = float(os.environ.get("CAPITAL_EACH", "500"))
MAX_TRADE_FRACTION = 0.50
LATENCY_S = float(os.environ.get("LATENCY_S", "3"))
MIN_FILL_EDGE = 0.005
MAX_STRIKES_PER_ASSET = int(os.environ.get("HOURLY_MAX_STRIKES", "4"))
STATE_FILE = "data/hourly_state.json"
TRADES_FILE = "data/hourly_trades.csv"
SAMPLES_FILE = "data/hourly_samples.csv"
DASHBOARD_FILE = "site/hourly/index.html"
TRADE_FIELDS = ["ts", "asset", "pair", "strike", "combo", "cost", "edge",
                "quantity", "simulated_profit"]
SAMPLE_FIELDS = ["ts", "asset", "pair", "strike", "combo", "cost", "edge",
                 "leg_poly", "leg_kalshi", "depth", "fetch_ms"]


# ---------------------------------------------------------------- découverte

def next_close(now=None):
    """Prochaine clôture horaire (unix), en sautant si < 5 min restantes."""
    now = int(now or time.time())
    close = now - now % 3600 + 3600
    if close - now < 300:
        close += 3600
    return close


def poly_slug(asset_prefix, close_ts):
    """Slug de l'événement Polymarket pour la clôture donnée (heure ET)."""
    dt = datetime.fromtimestamp(close_ts, tz=timezone.utc).astimezone(
        ZoneInfo("America/New_York"))
    hour12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    month = dt.strftime("%B").lower()
    return (f"{asset_prefix}-above-on-{month}-{dt.day}-{dt.year}"
            f"-{hour12}{ampm}-et")


def parse_strike(market):
    title = (market.get("groupItemTitle") or "").replace(",", "").strip()
    try:
        return float(title)
    except ValueError:
        return None


def discover(close_ts=None):
    """Paires seuil commun Poly/Kalshi pour la clôture horaire visée."""
    close = close_ts or next_close()
    close_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(close))
    pairs = []
    for asset, (prefix, series) in ASSETS.items():
        slug = poly_slug(prefix, close)
        try:
            events = crypto15.get_json(
                f"https://gamma-api.polymarket.com/events?slug={slug}")
            kal = crypto15.get_json(
                "https://external-api.kalshi.com/trade-api/v2/markets"
                f"?series_ticker={series}&status=open&limit=1000")
        except Exception as e:
            print(f"⚠️ {asset} découverte : {e}")
            continue
        if not events:
            print(f"⚠️ {asset} : événement Polymarket introuvable ({slug})")
            continue
        # Kalshi : seuil = floor_strike + 0,01 (ex. 48499.99 -> 48500)
        kal_by_strike = {}
        for m in kal.get("markets", []):
            if m.get("close_time") != close_iso or m.get("floor_strike") is None:
                continue
            kal_by_strike[round(float(m["floor_strike"]) + 0.01, 2)] = m
        candidates = []
        for m in events[0].get("markets", []):
            strike = parse_strike(m)
            if strike is None or round(strike, 2) not in kal_by_strike:
                continue
            try:
                yes_price = float(json.loads(m.get("outcomePrices") or "[0.5]")[0])
            except Exception:
                yes_price = 0.5
            # Le prix Gamma peut être périmé sur ces marchés peu liquides :
            # on croise avec le meilleur bid YES Kalshi, plus frais.
            kal_m = kal_by_strike[round(strike, 2)]
            try:
                kal_yes = float(kal_m.get("yes_bid_dollars") or 0)
            except (TypeError, ValueError):
                kal_yes = 0.0
            score = abs(yes_price - 0.5) + abs(kal_yes - 0.5)
            candidates.append((score, strike, m, yes_price))
        # Seuils les plus proches de la monnaie (prix ~0,50) : là où la
        # profondeur et les écarts ont une chance d'exister.
        candidates.sort(key=lambda c: c[0])
        for _, strike, m, yes_price in candidates[:MAX_STRIKES_PER_ASSET]:
            tokens = json.loads(m["clobTokenIds"])
            fee_rate = (m.get("feeSchedule") or {}).get("rate", 0.01)
            pairs.append({
                "id": f"{asset}-{int(strike)}-{close}",
                "asset": asset,
                "strike": strike,
                "window_start": close - 3600,
                "window_end": close,
                "polymarket_slug": m.get("slug"),
                "polymarket_yes_token": tokens[0],
                "polymarket_no_token": tokens[1],
                "kalshi_ticker": kal_by_strike[round(strike, 2)]["ticker"],
                "fee_poly_rate": float(fee_rate),
                "fee_kalshi_rate": crypto15.KALSHI_FEE_RATE,
            })
        print(f"{asset} : {len(candidates)} seuils communs, "
              f"{min(len(candidates), MAX_STRIKES_PER_ASSET)} retenus "
              f"(clôture {close_iso})")
    return pairs


# ---------------------------------------------------------------- prix / combos

def combos_from_prices(p, poly_yes, poly_no, kal_yes, kal_no):
    """poly_*/kal_* : (prix ask, profondeur). Retourne les 2 combinaisons."""
    leg = lambda price, rate: price + crypto15.fee(price, rate) + BUFFER
    raw = [
        ("Yes poly + NO kalshi", leg(poly_yes[0], p["fee_poly_rate"]),
         leg(kal_no[0], crypto15.KALSHI_FEE_RATE),
         min(poly_yes[1], kal_no[1])),
        ("YES kalshi + No poly", leg(poly_no[0], p["fee_poly_rate"]),
         leg(kal_yes[0], crypto15.KALSHI_FEE_RATE),
         min(kal_yes[1], poly_no[1])),
    ]
    return [{"asset": p["asset"], "pair": p["id"], "strike": p["strike"],
             "combo": label, "cost": round(lp + lk, 4),
             "edge": round(1 - lp - lk, 4), "leg_poly": round(lp, 4),
             "leg_kalshi": round(lk, 4), "depth": round(depth, 1)}
            for label, lp, lk, depth in raw]


def fetch_pair(p):
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_yes = ex.submit(crypto15.poly_best, p["polymarket_yes_token"])
        f_no = ex.submit(crypto15.poly_best, p["polymarket_no_token"])
        f_kal = ex.submit(crypto15.kalshi_best, p["kalshi_ticker"])
        poly_yes, poly_no = f_yes.result(), f_no.result()
        kal_yes, kal_no = f_kal.result()
    rows = combos_from_prices(p, poly_yes, poly_no, kal_yes, kal_no)
    for r in rows:
        r["fetch_ms"] = round((time.time() - t0) * 1000)
    return rows


# ---------------------------------------------------------------- état / fichiers

def default_state():
    return {"version": VERSION, "polymarket": CAPITAL_EACH,
            "kalshi": CAPITAL_EACH, "pending": [], "settled_profit": 0.0,
            "missed_latency": 0, "samples": 0, "best_edge": {},
            "best_executable_edge": {}, "updated": None}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        base = default_state()
        base.update(st)
        return base
    return default_state()


def save_state(st):
    st["updated"] = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def append_csv(path, rows, fields):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def ensure_files(st):
    """Crée journal, échantillons, état et dashboard dès le premier save,
    même sans aucun trade."""
    for path, fields in ((TRADES_FILE, TRADE_FIELDS),
                         (SAMPLES_FILE, SAMPLE_FIELDS)):
        if not os.path.exists(path):
            append_csv(path, [], fields)
    save_state(st)
    build_dashboard(st)


def settle(st):
    """Crédite les trades clos selon le résultat Kalshi (oracles supposés
    d'accord ; divergence Binance/CF non modélisée)."""
    still = []
    for t in st["pending"]:
        if time.time() < t["window_end"] + 120:
            still.append(t)
            continue
        try:
            m = crypto15.get_json(
                "https://external-api.kalshi.com/trade-api/v2/markets/"
                + t["kalshi_ticker"])["market"]
            result = m.get("result")
        except Exception:
            result = None
        if result not in ("yes", "no"):
            still.append(t)
            continue
        kalshi_wins = (result == "no") == t["combo"].endswith("NO kalshi")
        st["kalshi" if kalshi_wins else "polymarket"] = round(
            st["kalshi" if kalshi_wins else "polymarket"] + t["quantity"], 2)
        st["settled_profit"] = round(
            st["settled_profit"] + t["edge"] * t["quantity"], 2)
        print(f"💰 Règlement {t['asset']} seuil {t['strike']:.0f} : "
              f"résultat {result}, +{t['quantity']:.0f} $ sur "
              f"{'Kalshi' if kalshi_wins else 'Polymarket'}")
    st["pending"] = still


def build_dashboard(st):
    trades = []
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, encoding="utf-8") as f:
            trades = list(csv.DictReader(f))
    profit = sum(float(t["simulated_profit"]) for t in trades)
    locked = sum(t["quantity"] * t["cost"] for t in st["pending"])
    total = st["polymarket"] + st["kalshi"] + locked
    rows = "".join(
        f"<tr><td>{t['ts']}</td><td>{t['asset']}</td><td>{t['strike']}</td>"
        f"<td>{t['combo']}</td><td>{t['edge']}</td>"
        f"<td>{t['simulated_profit']} $</td></tr>"
        for t in trades[-30:][::-1])
    best = " · ".join(f"{a} {v:+.3f}" for a, v in
                      sorted(st.get("best_edge", {}).items())) or "—"
    best_ex = " · ".join(f"{a} {v:+.3f}" for a, v in
                         sorted(st.get("best_executable_edge", {}).items())) or "—"
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbitrage crypto 1 heure — virtuel</title>
<style>body{{font-family:system-ui;margin:1rem;max-width:720px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
.big{{font-size:1.6rem;font-weight:700}}</style></head><body>
<h1>Arbitrage crypto 1 heure — virtuel</h1>
<p>Polymarket ↔ Kalshi · seuils horaires BTC et ETH · taker · aucun ordre réel · {VERSION}</p>
<p class=big>Capital virtuel : {total:,.2f} $ ({total - 2 * CAPITAL_EACH:+.2f} $)</p>
<p>Polymarket : {st['polymarket']:,.2f} $ · Kalshi : {st['kalshi']:,.2f} $
· engagé en attente de règlement : {locked:,.2f} $
· occasions perdues par la latence : {st['missed_latency']}</p>
<p>{len(trades)} trades simulés · profit verrouillé cumulé {profit:+.2f} $</p>
<p>Mesures : {st['samples']} · meilleur edge net vu : {best}
· meilleur edge exécutable (profondeur ≥ {MIN_QTY:.0f}, confirmé) : {best_ex}</p>
<p>Dernière mise à jour : {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}</p>
<table><tr><th>Date</th><th>Actif</th><th>Seuil</th><th>Combinaison</th><th>Edge</th><th>Profit simulé</th></tr>
{rows}</table></body></html>"""
    os.makedirs(os.path.dirname(DASHBOARD_FILE), exist_ok=True)
    with open(DASHBOARD_FILE, "w", encoding="utf-8") as f:
        f.write(html)


# ---------------------------------------------------------------- boucle principale

def main():
    st = load_state()
    ensure_files(st)
    settle(st)
    pairs = discover()
    if not pairs:
        save_state(st)
        build_dashboard(st)
        print("Aucune paire horaire trouvée, fin.")
        return
    deadline = pairs[0]["window_end"] - STOP_BEFORE_CLOSE_S
    if MAX_SECONDS:
        deadline = min(deadline, time.time() + MAX_SECONDS)
    print(f"Clôture {time.strftime('%H:%M UTC', time.gmtime(pairs[0]['window_end']))}"
          f" · {len(pairs)} paires · échantillonnage toutes les "
          f"{SAMPLE_EVERY_S:.0f} s")
    pending = {}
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
                st["samples"] += 1
                a = r["asset"]
                if r["depth"] > 0:  # un carnet vide donne un edge fictif
                    st["best_edge"][a] = max(st["best_edge"].get(a, -9),
                                             r["edge"])
                key = (r["pair"], r["combo"])
                if r["edge"] >= MIN_EDGE and r["depth"] >= MIN_QTY:
                    pending[key] = pending.get(key, 0) + 1
                    if pending[key] >= 2 and key not in traded:
                        traded.add(key)
                        pair_obj = next(p for p in pairs if p["id"] == r["pair"])
                        time.sleep(LATENCY_S)
                        try:
                            fresh = next(x for x in fetch_pair(pair_obj)
                                         if x["combo"] == r["combo"])
                        except Exception:
                            fresh = None
                        if (not fresh or fresh["edge"] < MIN_FILL_EDGE
                                or fresh["depth"] < MIN_QTY):
                            st["missed_latency"] += 1
                            print(f"⏱️ Occasion perdue par la latence : "
                                  f"{r['asset']} edge {r['edge']:.4f} -> "
                                  f"{fresh['edge'] if fresh else 'inconnu'}")
                            continue
                        st["best_executable_edge"][a] = max(
                            st["best_executable_edge"].get(a, -9), fresh["edge"])
                        qty = int(min(
                            fresh["depth"],
                            MAX_TRADE_FRACTION * st["polymarket"] / fresh["leg_poly"],
                            MAX_TRADE_FRACTION * st["kalshi"] / fresh["leg_kalshi"]))
                        if qty < MIN_QTY:
                            print(f"💸 Capital insuffisant pour {r['asset']} "
                                  f"(max {qty})")
                            continue
                        st["polymarket"] = round(
                            st["polymarket"] - qty * fresh["leg_poly"], 2)
                        st["kalshi"] = round(
                            st["kalshi"] - qty * fresh["leg_kalshi"], 2)
                        st["pending"].append({
                            "asset": r["asset"], "strike": r["strike"],
                            "combo": r["combo"], "quantity": qty,
                            "cost": fresh["cost"], "edge": fresh["edge"],
                            "kalshi_ticker": pair_obj["kalshi_ticker"],
                            "window_end": pair_obj["window_end"]})
                        trade = {"ts": ts, "asset": r["asset"],
                                 "pair": r["pair"], "strike": r["strike"],
                                 "combo": r["combo"], "cost": fresh["cost"],
                                 "edge": fresh["edge"], "quantity": qty,
                                 "simulated_profit": round(fresh["edge"] * qty, 2)}
                        trades.append(trade)
                        print(f"📄 PAPER TRADE {trade} · soldes poly "
                              f"{st['polymarket']:.2f} $ / kalshi "
                              f"{st['kalshi']:.2f} $")
                else:
                    pending[key] = 0
        best = max((r["edge"] for rows in results for r in rows), default=0)
        print(f"[{ts}] meilleur edge net : {best:+.4f}")
        # Sauvegarde périodique : le workflow committe toutes les 15 min.
        append_csv(SAMPLES_FILE, samples, SAMPLE_FIELDS)
        append_csv(TRADES_FILE, trades, TRADE_FIELDS)
        samples, trades = [], []
        save_state(st)
        build_dashboard(st)
        time.sleep(max(0, SAMPLE_EVERY_S - (time.time() - cycle_start)))
    settle(st)
    save_state(st)
    build_dashboard(st)
    print("Terminé pour cette clôture horaire.")


def demo():
    # Slug ET : clôture 2026-12-27 21:00 UTC = 16:00 ET
    close = int(datetime(2026, 12, 27, 21, tzinfo=timezone.utc).timestamp())
    assert poly_slug("bitcoin", close) == \
        "bitcoin-above-on-december-27-2026-4pm-et", poly_slug("bitcoin", close)
    # Combo rentable synthétique : Yes poly 0,48 + NO kalshi 0,48
    p = {"id": "BTC-50000-1", "asset": "BTC", "strike": 50000,
         "fee_poly_rate": 0.01}
    rows = combos_from_prices(p, (0.47, 100), (0.54, 100),
                              (0.54, 100), (0.47, 100))
    r = rows[0]
    assert r["edge"] > 0.02 and r["depth"] == 100, r
    # Combo non rentable : asks alignés à 0,51/0,51
    rows = combos_from_prices(p, (0.51, 100), (0.51, 100),
                              (0.51, 100), (0.51, 100))
    assert all(x["edge"] < 0 for x in rows), rows
    # Profondeur faible journalisée telle quelle
    rows = combos_from_prices(p, (0.40, 5), (0.61, 100),
                              (0.61, 100), (0.40, 100))
    assert rows[0]["depth"] == 5, rows[0]
    print("Démo OK : slug ET, edge net après frais, profondeur.")


if __name__ == "__main__":
    if "--demo" in sys.argv:
        demo()
    else:
        main()
