#!/usr/bin/env python3
"""
Arbitrage crypto 15 min Polymarket <-> Kalshi en mode MAKER, 100 % virtuel.
Version maker-v2 (27/12/2026), corrigée après le premier run v1. Aucun ordre réel, aucune clé API.

Principe : au lieu de prendre les prix (taker, frais quadratiques), on simule
des ordres limites posés des deux côtés (maker, frais 0 sur ces marchés).
Pour chaque combinaison (ex. Up Polymarket + NO Kalshi), on cote un bid sur
chaque jambe de façon à ce que la somme des deux bids laisse un edge net
>= 3 centimes par contrat (v1 : 1 centime, insuffisant :
coût de couverture mesuré 11,3 centimes/contrat, 27 orphelines sur 40).

Modèle de remplissage VOLONTAIREMENT pessimiste :
- un ordre maker ne se remplit que si, sur un échantillon ultérieur, le
  meilleur ask adverse descend STRICTEMENT sous notre bid (au moins 1 tick,
  soit 1 centime). Un simple contact ne suffit pas : en réel, la file
  d'attente devant nous absorberait ce volume.
- remplissage tout ou rien, pas de partiels.

Risque principal mesuré : UNE SEULE JAMBE REMPLIE (jambe orpheline).
Si la deuxième jambe ne se remplit pas dans les 30 s suivant la première
(ou avant fenêtre - 75 s), on simule une couverture en TAKER au prix du
moment, frais taker + coussin de slippage inclus, et on journalise le coût
supplémentaire de cette couverture par rapport au prix maker espéré.
Si la couverture est impossible (ask >= 0,995), la jambe reste directionnelle
jusqu'au règlement et le résultat est journalisé tel quel.

Capital virtuel séparé : 500 Polymarket / 500 Kalshi, règlement après
clôture + 120 s selon le résultat Kalshi (oracles supposés d'accord,
divergence non modélisée, comme l'observer taker).
Fichiers v2 (historique v1 préservé intact dans le dépôt) :
data/maker_trades_v2.csv, data/maker_state_v2.json, site/maker/index.html.
Capital virtuel reparti à 500/500 pour une comparaison propre v1/v2.
Ne touche ni à observer.py (taker) ni au grid.

Usage :
  python maker_observer.py          # observe la fenêtre en cours
  python maker_observer.py --demo   # tests synthétiques, aucun appel réseau
"""

import csv
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import crypto15

VERSION = "maker-v2"
MIN_EDGE = float(os.environ.get("MAKER_MIN_EDGE", "0.03"))   # v1 : 0,01 ; journal v1 : edge >= 0,03 seul sous-ensemble positif
MAX_QTY = int(os.environ.get("MAKER_MAX_QTY", "20"))        # v1 : 50, pertes proportionnelles à la taille
MIN_QTY = int(os.environ.get("MAKER_MIN_QTY", "10"))
MAX_CUT_PER_LEG = 0.03        # on ne cote pas plus de 3 centimes sous l'ask
MAX_ASK_SUM = 1.02            # v1 : 1,05 ; au-delà les bids sont trop loin du marché et se font ramasser
TICK = 0.01
ORPHAN_TIMEOUT_S = float(os.environ.get("MAKER_ORPHAN_TIMEOUT_S", "30"))  # v1 : 60, le prix dérivait pendant l'attente
STOP_BEFORE_CLOSE_S = 75
MIN_TIME_TO_QUOTE_S = 180     # pas de nouvelle cotation à moins de 3 min de la clôture
SAMPLE_EVERY_S = float(os.environ.get("SAMPLE_EVERY_S", "15"))
MAX_SECONDS = float(os.environ.get("OBSERVE_SECONDS", "0"))
CAPITAL_EACH = float(os.environ.get("CAPITAL_EACH", "500"))
MAX_TRADE_FRACTION = 0.50
COVER_BUFFER = 0.005          # coussin de slippage sur la couverture taker
# --- filtres v2, issus du journal v1 du 27/12/2026 (40 cotations, -58,22 $) ---
EXCLUDED_ASSETS = {a.strip() for a in
                   os.environ.get("MAKER_EXCLUDED_ASSETS", "DOGE,SOL").split(",") if a.strip()}
# DOGE : 0 double remplissage sur 9. SOL : -9,4 centimes/contrat, le pire.
MIN_DEPTH = float(os.environ.get("MAKER_MIN_DEPTH", "50"))   # profondeur ask minimale par jambe
MAX_SPREAD = 0.04             # écart bid-ask maximal par jambe
STABILITY_SAMPLES = 3         # échantillons stables exigés avant de coter
STABILITY_ASK_SUM_RANGE = 0.02
STABILITY_LEG_RANGE = 0.03
QUOTE_TTL_S = 90              # cotation non remplie annulée après 90 s (v1 : laissée toute la fenêtre)
CANCEL_ASK_SUM_MOVE = 0.03    # annulation si la somme des asks bouge de 3 centimes
CANCEL_LEG_MOVE = 0.04        # ou si un ask bouge de 4 centimes
MAX_QUOTES_PER_WINDOW = 3     # re-cotations autorisées après annulation, bornées
STATE_FILE = "data/maker_state_v2.json"
JOURNAL_FILE = "data/maker_trades_v2.csv"
DASHBOARD_FILE = "site/maker/index.html"
JOURNAL_FIELDS = ["ts", "asset", "pair", "combo", "outcome", "quantity",
                  "bid_poly", "bid_kalshi", "edge_quoted", "cost_total",
                  "profit_locked", "cover_cost", "orphan_seconds"]


# ---------------------------------------------------------------- état / fichiers

def default_state():
    return {"version": VERSION, "polymarket": CAPITAL_EACH, "kalshi": CAPITAL_EACH,
            "pending": [], "open_quotes": [], "quoted_keys": [], "quote_counts": {},
            "stats": {"quotes": 0, "both_filled": 0, "covered": 0, "expired": 0,
                      "orphan_uncovered": 0, "cancelled": 0, "cover_cost_total": 0.0,
                      "settled_profit": 0.0, "samples": 0}}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        base = default_state()
        base.update(st)
        base["stats"] = {**default_state()["stats"], **st.get("stats", {})}
        return base
    return default_state()


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def ensure_files(st):
    """Crée journal (avec en-tête), état et dashboard dès le premier save,
    même sans aucun trade : le workflow ne doit jamais échouer sur un
    fichier absent."""
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
    if not os.path.exists(JOURNAL_FILE):
        with open(JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=JOURNAL_FIELDS).writeheader()
    save_state(st)
    build_dashboard(st)


def append_journal(row):
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
    new = not os.path.exists(JOURNAL_FILE)
    with open(JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in JOURNAL_FIELDS})


# ---------------------------------------------------------------- prix (bids + asks)

def poly_book(token):
    book = crypto15.get_json(f"https://clob.polymarket.com/book?token_id={token}")
    asks = [(float(a["price"]), float(a["size"])) for a in book.get("asks", [])]
    bids = [(float(b["price"]), float(b["size"])) for b in book.get("bids", [])]
    best_ask = min(asks) if asks else (1.0, 0.0)
    best_bid = max(bids) if bids else (0.0, 0.0)
    return best_bid, best_ask


def kalshi_book(ticker):
    data = crypto15.get_json("https://external-api.kalshi.com/trade-api/v2/markets/"
                             f"{ticker}/orderbook")
    ob = data.get("orderbook_fp") or {}
    yes_bids = [(float(p), float(s)) for p, s in ob.get("yes_dollars", [])]
    no_bids = [(float(p), float(s)) for p, s in ob.get("no_dollars", [])]
    yb = max(yes_bids) if yes_bids else (0.0, 0.0)
    nb = max(no_bids) if no_bids else (0.0, 0.0)
    # Kalshi ne publie que des bids : ask YES = 1 - bid NO, ask NO = 1 - bid YES.
    yes = {"bid": yb[0], "bid_depth": yb[1],
           "ask": round(1 - nb[0], 4), "ask_depth": nb[1]}
    no = {"bid": nb[0], "bid_depth": nb[1],
          "ask": round(1 - yb[0], 4), "ask_depth": yb[1]}
    return yes, no


def fetch_pair(p):
    """Retourne les deux combinaisons avec bid/ask/profondeur des deux jambes."""
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_up = ex.submit(poly_book, p["polymarket_yes_token"])
        f_down = ex.submit(poly_book, p["polymarket_no_token"])
        f_kal = ex.submit(kalshi_book, p["kalshi_ticker"])
        up_bid, up_ask = f_up.result()
        down_bid, down_ask = f_down.result()
        kal_yes, kal_no = f_kal.result()
    poly = lambda bid, ask: {"bid": bid[0], "bid_depth": bid[1],
                             "ask": ask[0], "ask_depth": ask[1]}
    return [
        {"combo": "Up poly + NO kalshi", "poly": poly(up_bid, up_ask),
         "kalshi": kal_no, "poly_wins_if_yes": True},
        {"combo": "YES kalshi + Down poly", "poly": poly(down_bid, down_ask),
         "kalshi": kal_yes, "poly_wins_if_yes": False},
    ]


# ---------------------------------------------------------------- cotation maker

def floor_tick(x):
    return math.floor(x / TICK + 1e-9) * TICK


def make_quote(pair, combo_prices, st, now):
    """Construit une cotation maker deux jambes, ou None si pas rentable/réaliste.
    combo_prices : dict combo/poly/kalshi/poly_wins_if_yes de fetch_pair."""
    if pair["window_end"] - now < MIN_TIME_TO_QUOTE_S:
        return None
    if pair["asset"] in EXCLUDED_ASSETS:
        return None
    for key in ("poly", "kalshi"):
        leg = combo_prices[key]
        if leg["ask_depth"] < MIN_DEPTH:
            return None
        if leg["ask"] - leg["bid"] > MAX_SPREAD + 1e-9:
            return None
    ask_p, ask_k = combo_prices["poly"]["ask"], combo_prices["kalshi"]["ask"]
    ask_sum = ask_p + ask_k
    if ask_sum > MAX_ASK_SUM or ask_p >= 0.995 or ask_k >= 0.995:
        return None
    target_sum = 1.0 - MIN_EDGE
    needed_cut = max(ask_sum - target_sum, 2 * TICK)  # améliorer d'au moins 1 tick/jambe
    bids = {}
    for venue, ask in (("poly", ask_p), ("kalshi", ask_k)):
        cut = needed_cut * ask / ask_sum if ask_sum else needed_cut / 2
        cut = min(max(cut, TICK), MAX_CUT_PER_LEG)
        bid = round(floor_tick(ask - cut), 2)
        if bid < TICK or bid > ask - TICK + 1e-9:
            return None
        bids[venue] = bid
    edge = round(1.0 - bids["poly"] - bids["kalshi"], 4)
    if edge < MIN_EDGE:
        return None
    depth = min(combo_prices["poly"]["ask_depth"], combo_prices["kalshi"]["ask_depth"])
    # Capital déjà réservé par les cotations ouvertes non remplies.
    reserved = {"polymarket": 0.0, "kalshi": 0.0}
    for oq in st.get("open_quotes", []):
        for leg in oq["legs"].values():
            if not leg["filled"]:
                reserved[leg["venue"]] += leg["bid"] * oq["quantity"]
    qty = int(min(MAX_QTY, depth,
                  MAX_TRADE_FRACTION * max(st["polymarket"] - reserved["polymarket"], 0)
                  / bids["poly"],
                  MAX_TRADE_FRACTION * max(st["kalshi"] - reserved["kalshi"], 0)
                  / bids["kalshi"]))
    if qty < MIN_QTY:
        return None
    return {"asset": pair["asset"], "pair": pair["id"], "combo": combo_prices["combo"],
            "kalshi_ticker": pair["kalshi_ticker"], "window_end": pair["window_end"],
            "poly_wins_if_yes": combo_prices["poly_wins_if_yes"],
            "quantity": qty, "edge_quoted": edge, "quoted_at": now, "ask_sum_at_quote": round(ask_sum, 4),
            "legs": {
                "poly": {"venue": "polymarket", "bid": bids["poly"],
                         "ask_at_quote": ask_p, "filled": False,
                         "fill_price": None, "fill_ts": None, "covered": False},
                "kalshi": {"venue": "kalshi", "bid": bids["kalshi"],
                           "ask_at_quote": ask_k, "filled": False,
                           "fill_price": None, "fill_ts": None, "covered": False}}}


# ---------------------------------------------------------------- remplissage / couverture

def _debit(st, venue, amount):
    st[venue] = round(st[venue] - amount, 2)


def _close_quote(st, q, outcome, now, cover_cost=0.0, orphan_seconds=""):
    """Journalise une cotation terminée et met la position en règlement."""
    qty = q["quantity"]
    legs = q["legs"]
    cost_total = round(sum(l["fill_price"] * qty for l in legs.values()
                           if l["fill_price"] is not None), 4)
    both = all(l["fill_price"] is not None for l in legs.values())
    profit_locked = round(qty - cost_total, 4) if both else ""
    st["stats"][outcome] = st["stats"].get(outcome, 0) + 1
    st["stats"]["cover_cost_total"] = round(
        st["stats"]["cover_cost_total"] + cover_cost, 4)
    if any(l["fill_price"] is not None for l in legs.values()):
        st["pending"].append({
            "asset": q["asset"], "combo": q["combo"], "quantity": qty,
            "cost_total": cost_total, "kalshi_ticker": q["kalshi_ticker"],
            "window_end": q["window_end"],
            "poly_wins_if_yes": q["poly_wins_if_yes"],
            "filled_venues": [l["venue"] for l in legs.values()
                              if l["fill_price"] is not None],
            "outcome": outcome})
    append_journal({
        "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)),
        "asset": q["asset"], "pair": q["pair"], "combo": q["combo"],
        "outcome": outcome, "quantity": qty,
        "bid_poly": legs["poly"]["bid"], "bid_kalshi": legs["kalshi"]["bid"],
        "edge_quoted": q["edge_quoted"], "cost_total": cost_total,
        "profit_locked": profit_locked, "cover_cost": round(cover_cost, 4),
        "orphan_seconds": orphan_seconds})
    print(f"🧾 {q['asset']} {q['combo']} -> {outcome} · qté {qty} · "
          f"coût {cost_total:.2f} $ · profit verrouillé {profit_locked} · "
          f"coût couverture {cover_cost:.2f} $")


def process_quote(st, q, combo_prices, now, fee_poly_rate):
    """Avance une cotation ouverte d'un échantillon. Retourne True si terminée.
    combo_prices : prix courants de la même combinaison (fetch_pair)."""
    legs = q["legs"]
    # 1) Remplissages maker : croisement strict de l'ask sous notre bid.
    for key in ("poly", "kalshi"):
        leg = legs[key]
        if not leg["filled"] and combo_prices[key]["ask"] <= leg["bid"] - TICK + 1e-9:
            leg["filled"] = True
            leg["fill_price"] = leg["bid"]          # maker : frais 0
            leg["fill_ts"] = now
            _debit(st, leg["venue"], leg["bid"] * q["quantity"])
            print(f"✅ Jambe {key} remplie {q['asset']} à {leg['bid']:.2f} "
                  f"(ask traversé à {combo_prices[key]['ask']:.2f})")
    filled = [l for l in legs.values() if l["filled"]]
    if len(filled) == 2:
        _close_quote(st, q, "both_filled", now)
        return True
    hard_deadline = q["window_end"] - STOP_BEFORE_CLOSE_S
    if len(filled) == 1:
        orphan_since = filled[0]["fill_ts"]
        deadline = min(orphan_since + ORPHAN_TIMEOUT_S, hard_deadline)
        if now >= deadline:
            other_key = "kalshi" if filled[0] is legs["poly"] else "poly"
            other = legs[other_key]
            ask = combo_prices[other_key]["ask"]
            rate = fee_poly_rate if other_key == "poly" else crypto15.KALSHI_FEE_RATE
            if ask >= 0.995:
                _close_quote(st, q, "orphan_uncovered", now,
                             orphan_seconds=round(now - orphan_since))
                return True
            cover_price = ask + crypto15.fee(ask, rate) + COVER_BUFFER
            other["filled"] = True
            other["covered"] = True
            other["fill_price"] = round(cover_price, 4)
            other["fill_ts"] = now
            _debit(st, other["venue"], cover_price * q["quantity"])
            cover_cost = (cover_price - other["bid"]) * q["quantity"]
            _close_quote(st, q, "covered", now, cover_cost=cover_cost,
                         orphan_seconds=round(now - orphan_since))
            return True
        return False
    # 2) Aucune jambe remplie : annuler une cotation périmée ou dépassée par
    # le marché (v1 la laissait toute la fenêtre : 0 expiration sur 40,
    # toutes ramassées d'un côté). Re-cotation possible ensuite.
    ask_sum_now = combo_prices["poly"]["ask"] + combo_prices["kalshi"]["ask"]
    stale = now - q.get("quoted_at", now) >= QUOTE_TTL_S
    moved = (abs(ask_sum_now - q.get("ask_sum_at_quote", ask_sum_now))
             >= CANCEL_ASK_SUM_MOVE - 1e-9
             or any(abs(combo_prices[k]["ask"] - legs[k]["ask_at_quote"])
                    >= CANCEL_LEG_MOVE - 1e-9 for k in legs))
    if stale or moved:
        _close_quote(st, q, "cancelled", now)
        return True
    if now >= hard_deadline:
        _close_quote(st, q, "expired", now)
        return True
    return False


# ---------------------------------------------------------------- règlement

def settle(st):
    still = []
    for t in st["pending"]:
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
        poly_wins = (result == "yes") == t["poly_wins_if_yes"]
        winner = "polymarket" if poly_wins else "kalshi"
        payout = t["quantity"] if winner in t["filled_venues"] else 0.0
        if payout:
            st[winner] = round(st[winner] + payout, 2)
        profit = round(payout - t["cost_total"], 2)
        st["stats"]["settled_profit"] = round(
            st["stats"]["settled_profit"] + profit, 2)
        print(f"💰 Règlement {t['asset']} ({t['outcome']}) : résultat {result}, "
              f"payout {payout:.0f} $, profit {profit:+.2f} $")
    st["pending"] = still


# ---------------------------------------------------------------- dashboard

def build_dashboard(st):
    trades = []
    if os.path.exists(JOURNAL_FILE):
        with open(JOURNAL_FILE, encoding="utf-8") as f:
            trades = list(csv.DictReader(f))
    s = st["stats"]
    locked = sum(t["cost_total"] for t in st["pending"])
    total = st["polymarket"] + st["kalshi"] + locked
    edges = [float(t["edge_quoted"]) for t in trades if t["edge_quoted"]]
    avg_edge = sum(edges) / len(edges) if edges else 0.0
    rows = "".join(
        f"<tr><td>{t['ts']}</td><td>{t['asset']}</td><td>{t['outcome']}</td>"
        f"<td>{t['quantity']}</td><td>{t['profit_locked']}</td>"
        f"<td>{t['cover_cost']}</td></tr>" for t in trades[-30:][::-1])
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbitrage maker 15 min — virtuel</title>
<style>body{{font-family:system-ui;margin:1rem;max-width:720px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
.big{{font-size:1.6rem;font-weight:700}}</style></head><body>
<h1>Arbitrage maker 15 min — virtuel</h1>
<p>Polymarket ↔ Kalshi · ordres limites simulés · aucun ordre réel · {VERSION}</p>
<p class=big>Capital virtuel : {total:,.2f} $ ({total - 2 * CAPITAL_EACH:+.2f} $)</p>
<p>Polymarket : {st['polymarket']:,.2f} $ · Kalshi : {st['kalshi']:,.2f} $
· engagé en attente de règlement : {locked:,.2f} $</p>
<p>Cotations posées : {s['quotes']} · deux jambes remplies : {s['both_filled']}
· jambes orphelines couvertes en taker : {s['covered']}
· orphelines non couvertes : {s['orphan_uncovered']}
· expirées sans remplissage : {s['expired']} · annulées (périmées/dépassées) : {s.get('cancelled', 0)}</p>
<p>Historique v1 préservé : data/maker_trades.csv (40 cotations, -58,22 $ le 27/12/2026).</p>
<p>Coût total des couvertures : {s['cover_cost_total']:.2f} $
· edge moyen coté : {avg_edge:+.3f} / contrat
· profit réglé cumulé : {s['settled_profit']:+.2f} $
· mesures : {s['samples']}</p>
<p>Dernière mise à jour : {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}</p>
<table><tr><th>Date</th><th>Actif</th><th>Résultat</th><th>Qté</th>
<th>Profit verrouillé $</th><th>Coût couverture $</th></tr>{rows}</table>
</body></html>"""
    os.makedirs(os.path.dirname(DASHBOARD_FILE), exist_ok=True)
    with open(DASHBOARD_FILE, "w", encoding="utf-8") as f:
        f.write(html)


# ---------------------------------------------------------------- boucle principale

def main():
    st = load_state()
    ensure_files(st)
    pairs = crypto15.discover()
    if not pairs:
        print("Aucune paire trouvée, fin.")
        return
    window_end = pairs[0]["window_end"]
    deadline = window_end - STOP_BEFORE_CLOSE_S
    if MAX_SECONDS:
        deadline = min(deadline, time.time() + MAX_SECONDS)
    print(f"[{VERSION}] Fenêtre {pairs[0]['id']} · {len(pairs)} paires · "
          f"maker virtuel, échantillonnage toutes les {SAMPLE_EVERY_S:.0f} s")
    settle(st)
    # Ne garder que les clés de cotation de la fenêtre en cours.
    st["quoted_keys"] = [k for k in st["quoted_keys"]
                         if k.rsplit("-", 1)[-1] == str(pairs[0]["window_start"])]
    st["quote_counts"] = {k: v for k, v in st.get("quote_counts", {}).items()
                          if k.rsplit("-", 1)[-1] == str(pairs[0]["window_start"])}
    backoff = 30
    history = {}   # (pair_id, combo) -> derniers (ask_poly, ask_kalshi)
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
        now = time.time()
        st["stats"]["samples"] += sum(len(r) for r in results)
        prices = {}
        for pair, combos in zip(pairs, results):
            for c in combos:
                prices[(pair["id"], c["combo"])] = (pair, c)
        # Avancer les cotations ouvertes.
        still_open = []
        for q in st["open_quotes"]:
            entry = prices.get((q["pair"], q["combo"]))
            if entry is None:
                # Fenêtre passée sans prix : clore proprement.
                if now >= q["window_end"] - STOP_BEFORE_CLOSE_S:
                    outcome = ("orphan_uncovered"
                               if any(l["filled"] for l in q["legs"].values())
                               else "expired")
                    _close_quote(st, q, outcome, now)
                else:
                    still_open.append(q)
                continue
            pair, c = entry
            if not process_quote(st, q, c, now, pair["fee_poly_rate"]):
                still_open.append(q)
        st["open_quotes"] = still_open
        # Poser de nouvelles cotations : UNE seule combinaison par paire et
        # par fenêtre, celle dont la somme des asks est la plus basse (le
        # côté le moins cher de chaque plateforme). Coter les deux sens à
        # la fois doublerait le capital engagé et brouillerait la mesure.
        by_pair = {}
        for (pair_id, combo), (pair, c) in prices.items():
            by_pair.setdefault(pair_id, []).append((pair, c))
            h = history.setdefault((pair_id, combo), [])
            h.append((c["poly"]["ask"], c["kalshi"]["ask"]))
            del h[:-STABILITY_SAMPLES]
        for pair_id, options in by_pair.items():
            pair, c = min(options, key=lambda pc: pc[1]["poly"]["ask"]
                          + pc[1]["kalshi"]["ask"])
            combo = c["combo"]
            if any(oq["pair"] == pair_id for oq in st["open_quotes"]):
                continue
            if st["quote_counts"].get(pair_id, 0) >= MAX_QUOTES_PER_WINDOW:
                continue
            h = history.get((pair_id, combo), [])
            if len(h) < STABILITY_SAMPLES:
                continue
            sums = [a + b for a, b in h]
            if (max(sums) - min(sums) > STABILITY_ASK_SUM_RANGE + 1e-9
                    or max(x[0] for x in h) - min(x[0] for x in h) > STABILITY_LEG_RANGE + 1e-9
                    or max(x[1] for x in h) - min(x[1] for x in h) > STABILITY_LEG_RANGE + 1e-9):
                continue
            q = make_quote(pair, c, st, now)
            if q:
                st["quote_counts"][pair_id] = st["quote_counts"].get(pair_id, 0) + 1
                st["open_quotes"].append(q)
                st["stats"]["quotes"] += 1
                print(f"📌 Cotation {q['asset']} {combo} : bids "
                      f"{q['legs']['poly']['bid']:.2f} + {q['legs']['kalshi']['bid']:.2f} "
                      f"= edge {q['edge_quoted']:+.3f} · qté {q['quantity']}")
        save_state(st)
        time.sleep(max(0, SAMPLE_EVERY_S - (time.time() - cycle_start)))
    settle(st)
    ensure_files(st)
    s = st["stats"]
    print(f"Terminé : {s['quotes']} cotations au total, {s['both_filled']} deux jambes, "
          f"{s['covered']} couvertures, {s['expired']} expirées, "
          f"capital {st['polymarket'] + st['kalshi']:.2f} $ hors engagé.")


# ---------------------------------------------------------------- démo synthétique

def demo():
    """Trois scénarios synthétiques, aucun appel réseau. Travaille dans un
    dossier temporaire pour ne pas polluer les vrais journaux."""
    import tempfile
    os.chdir(tempfile.mkdtemp(prefix="maker-demo-"))
    pair = {"asset": "XRP", "id": "XRP-0", "kalshi_ticker": "KXXRP15M-TEST",
            "window_start": 0, "window_end": 900, "fee_poly_rate": 0.01}
    combo = {"combo": "Up poly + NO kalshi", "poly_wins_if_yes": True,
             "poly": {"bid": 0.47, "bid_depth": 100, "ask": 0.49, "ask_depth": 80},
             "kalshi": {"bid": 0.48, "bid_depth": 100, "ask": 0.50, "ask_depth": 60}}
    now = 100.0

    def fresh_quote():
        st = default_state()
        ensure_files(st)
        q = make_quote(pair, combo, st, now)
        assert q, "cotation refusée à tort"
        assert q["edge_quoted"] >= MIN_EDGE, q
        assert q["quantity"] == MAX_QTY == 20, q["quantity"]
        return st, q

    def prices(poly_ask, kal_ask):
        return {"combo": combo["combo"], "poly_wins_if_yes": True,
                "poly": {**combo["poly"], "ask": poly_ask},
                "kalshi": {**combo["kalshi"], "ask": kal_ask}}

    # 1) Les deux jambes se remplissent (asks traversent les bids).
    st, q = fresh_quote()
    bp, bk = q["legs"]["poly"]["bid"], q["legs"]["kalshi"]["bid"]
    done = process_quote(st, q, prices(bp - 0.02, bk - 0.01), now + 15, 0.01)
    assert done and st["stats"]["both_filled"] == 1, st["stats"]
    assert st["pending"] and st["pending"][0]["cost_total"] < q["quantity"]
    print(f"✔ démo 1 : deux jambes remplies, bids {bp:.2f}+{bk:.2f}, "
          f"profit verrouillé {q['quantity'] - st['pending'][0]['cost_total']:.2f} $")

    # 2) Une seule jambe, puis couverture taker après 30 s (v2).
    st, q = fresh_quote()
    bp, bk = q["legs"]["poly"]["bid"], q["legs"]["kalshi"]["bid"]
    assert not process_quote(st, q, prices(bp - 0.02, bk + 0.05), now + 15, 0.01)
    assert not process_quote(st, q, prices(bp - 0.02, bk + 0.05), now + 40, 0.01)
    done = process_quote(st, q, prices(bp - 0.02, bk + 0.05), now + 46, 0.01)
    assert done and st["stats"]["covered"] == 1, st["stats"]
    assert st["stats"]["cover_cost_total"] > 0, st["stats"]
    print(f"✔ démo 2 : jambe orpheline couverte en taker, "
          f"coût de couverture {st['stats']['cover_cost_total']:.2f} $ "
          f"(profit verrouillé {q['quantity'] - st['pending'][0]['cost_total']:+.2f} $)")

    # 3) Aucun remplissage : annulation d'une cotation périmée, capital intact.
    st, q = fresh_quote()
    before = (st["polymarket"], st["kalshi"])
    done = process_quote(st, q, prices(bp + 0.03, bk + 0.03), now + QUOTE_TTL_S + 1, 0.01)
    assert done and st["stats"]["cancelled"] == 1, st["stats"]
    assert (st["polymarket"], st["kalshi"]) == before and not st["pending"]
    print("✔ démo 3 : annulation sans remplissage, capital intact")

    # 4) État vide : fichiers créés dès le premier save.
    st = default_state()
    ensure_files(st)
    assert os.path.exists(JOURNAL_FILE) and os.path.exists(DASHBOARD_FILE)
    print("✔ démo 4 : journal + dashboard créés même sans trade")
    print("Démo OK : remplissage double, couverture d'orpheline, annulation.")


if __name__ == "__main__":
    if "--demo" in sys.argv:
        demo()
    else:
        main()
