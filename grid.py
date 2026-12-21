#!/usr/bin/env python3
"""Grid trading VIRTUEL sur BTC/EUR (prix publics Kraken). Aucun argent reel,
aucune cle API, aucun ordre reel. Etat dans grid_state.json, journal grid_journal.csv,
rapport grid_rapport.md.

Reglages anti-perte :
- capital virtuel 1000 EUR, jamais plus de 60 % engage dans le grid
- zone automatique : -12 % / +12 % autour du prix de demarrage, 12 paliers
- frais modelises 0,26 % par operation (tarif taker Kraken)
- coupe-circuit : si le prix casse le bas de zone de plus de 5 %, on vend tout,
  on met en pause 24 h, puis on recentre la zone sur le nouveau prix
- on n'achete qu'en descendant d'un palier, on revend un palier plus haut
"""
import csv, json, os, time, urllib.request
from datetime import datetime, timezone

PAIR = "XBTEUR"
CAPITAL = 1000.0
MAX_ENGAGE = 0.60          # 60 % du capital maximum dans le grid
NIVEAUX = 12
ZONE = 0.12                # +/- 12 %
FRAIS = 0.0026             # 0,26 %
COUPE_CIRCUIT = 0.05       # -5 % sous le bas de zone
PAUSE_H = 24
ETAT = "grid_state.json"
JOURNAL = "grid_journal.csv"
RAPPORT = "grid_rapport.md"
DASHBOARD = "site/grid/index.html"

def prix_btc():
    req = urllib.request.Request(
        f"https://api.kraken.com/0/public/Ticker?pair={PAIR}",
        headers={"User-Agent": "grid-virtuel/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    res = data["result"]
    cle = next(iter(res))
    return float(res[cle]["c"][0])

def nouvel_etat(prix):
    bas, haut = prix * (1 - ZONE), prix * (1 + ZONE)
    pas = (haut - bas) / NIVEAUX
    return {
        "cree_le": datetime.now(timezone.utc).isoformat(),
        "prix_depart": prix, "bas": bas, "haut": haut, "pas": pas,
        "cash": CAPITAL, "btc": 0.0, "lots": [],  # lots: {prix_achat, quantite, niveau}
        "dernier_prix": prix, "pause_jusqu_a": None,
        "gains_realises": 0.0, "operations": 0, "recentrages": 0,
    }

def niveau_de(etat, prix):
    return max(0, min(NIVEAUX - 1, int((prix - etat["bas"]) / etat["pas"])))

def journaliser(action, prix, quantite, gain):
    nouveau = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="") as f:
        w = csv.writer(f)
        if nouveau:
            w.writerow(["date_utc", "action", "prix_eur", "quantite_btc", "gain_eur"])
        w.writerow([datetime.now(timezone.utc).isoformat(), action,
                    round(prix, 2), round(quantite, 8), round(gain, 4)])

def etape(etat, prix):
    """Une verification de prix. Retourne la liste des actions faites."""
    actions = []
    maintenant = time.time()
    if etat["pause_jusqu_a"] and maintenant < etat["pause_jusqu_a"]:
        etat["dernier_prix"] = prix
        return ["pause (coupe-circuit)"]
    if etat["pause_jusqu_a"] and maintenant >= etat["pause_jusqu_a"]:
        frais = nouvel_etat(prix)
        frais.update(cash=etat["cash"], gains_realises=etat["gains_realises"],
                     operations=etat["operations"], recentrages=etat["recentrages"] + 1)
        etat.clear(); etat.update(frais)
        actions.append("recentrage apres pause")

    # Coupe-circuit : chute franche sous la zone
    if prix < etat["bas"] * (1 - COUPE_CIRCUIT) and etat["btc"] > 0:
        produit = etat["btc"] * prix * (1 - FRAIS)
        cout = sum(l["prix_achat"] * l["quantite"] for l in etat["lots"])
        gain = produit - cout
        etat["cash"] += produit; etat["gains_realises"] += gain
        journaliser("VENTE_COUPE_CIRCUIT", prix, etat["btc"], gain)
        etat["btc"] = 0.0; etat["lots"] = []; etat["operations"] += 1
        etat["pause_jusqu_a"] = maintenant + PAUSE_H * 3600
        actions.append(f"coupe-circuit, vente totale, gain {gain:+.2f} EUR, pause 24 h")
        etat["dernier_prix"] = prix
        return actions

    niv = niveau_de(etat, prix)
    niv_avant = niveau_de(etat, etat["dernier_prix"])
    taille = (CAPITAL * MAX_ENGAGE) / NIVEAUX  # EUR par palier

    # Remontee : vendre les lots dont le niveau de vente est atteint (achat + 1 palier)
    restants = []
    for lot in etat["lots"]:
        prix_vente = etat["bas"] + (lot["niveau"] + 1) * etat["pas"]
        if prix >= prix_vente:
            produit = lot["quantite"] * prix * (1 - FRAIS)
            gain = produit - lot["prix_achat"] * lot["quantite"]
            etat["cash"] += produit; etat["btc"] -= lot["quantite"]
            etat["gains_realises"] += gain; etat["operations"] += 1
            journaliser("VENTE", prix, lot["quantite"], gain)
            actions.append(f"vente palier {lot['niveau']} a {prix:,.0f} EUR, gain {gain:+.2f} EUR")
        else:
            restants.append(lot)
    etat["lots"] = restants
    # Descente d'au moins un palier : acheter un lot (si pas deja un lot a ce niveau)
    if niv < niv_avant and prix >= etat["bas"]:
        if etat["cash"] >= taille and all(l["niveau"] != niv for l in etat["lots"]):
            qte = taille * (1 - FRAIS) / prix
            etat["cash"] -= taille; etat["btc"] += qte
            etat["lots"].append({"prix_achat": prix, "quantite": qte, "niveau": niv})
            etat["operations"] += 1
            journaliser("ACHAT", prix, qte, 0)
            actions.append(f"achat palier {niv} a {prix:,.0f} EUR")

    etat["dernier_prix"] = prix
    return actions

def rapport(etat, prix):
    valeur = etat["cash"] + etat["btc"] * prix
    perf = (valeur / CAPITAL - 1) * 100
    lignes = [
        "# Grid trading virtuel BTC/EUR",
        "",
        f"Mis a jour le {datetime.now(timezone.utc).strftime('%d/%m/%Y a %H:%M')} UTC · aucun argent reel",
        "",
        f"- Prix BTC : **{prix:,.0f} EUR**",
        f"- Zone du grid : {etat['bas']:,.0f} a {etat['haut']:,.0f} EUR, {NIVEAUX} paliers de {etat['pas']:,.0f} EUR",
        f"- Valeur du portefeuille : **{valeur:,.2f} EUR ({perf:+.2f} %)**",
        f"- Cash : {etat['cash']:,.2f} EUR · BTC detenu : {etat['btc']:.6f} ({etat['btc']*prix:,.2f} EUR)",
        f"- Lots ouverts : {len(etat['lots'])} · Operations : {etat['operations']}",
        f"- Gains realises (ventes terminees) : {etat['gains_realises']:+.2f} EUR",
        f"- Recentrages apres coupe-circuit : {etat['recentrages']}",
        "",
        "Reglages : capital 1 000 EUR virtuels, 60 % maximum engages, frais modelises 0,26 %,",
        "coupe-circuit a -5 % sous la zone avec pause de 24 h puis recentrage.",
    ]
    with open(RAPPORT, "w") as f:
        f.write("\n".join(lignes) + "\n")
    if not os.path.exists(JOURNAL):
        with open(JOURNAL, "w", newline="") as f:
            csv.writer(f).writerow(["date_utc", "action", "prix_eur", "montant_eur", "detail"])
    os.makedirs(os.path.dirname(DASHBOARD), exist_ok=True)
    lots_html = "".join(
        f"<tr><td>{l['niveau']}</td><td>{l['prix_achat']:,.0f} EUR</td>"
        f"<td>{l['quantite']:.6f}</td></tr>" for l in etat["lots"]) or \
        "<tr><td colspan=3>Aucun lot ouvert</td></tr>"
    couleur = "#1a7f37" if perf >= 0 else "#cf222e"
    html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grid trading virtuel BTC</title>
<style>body{{font-family:system-ui,sans-serif;margin:1rem;max-width:640px}}
h1{{font-size:1.4rem}} .gros{{font-size:1.8rem;font-weight:700;color:{couleur}}}
table{{border-collapse:collapse;width:100%}} td,th{{border-bottom:1px solid #ccc;padding:.4rem;text-align:left}}
.gris{{color:#666}}</style></head><body>
<h1>Grid trading virtuel BTC/EUR</h1>
<p class="gris">Aucun argent reel · mis a jour le {datetime.now(timezone.utc).strftime('%d/%m/%Y a %H:%M')} UTC</p>
<p class="gros">{valeur:,.2f} EUR ({perf:+.2f} %)</p>
<p>Prix BTC : <b>{prix:,.0f} EUR</b><br>
Zone du grid : {etat['bas']:,.0f} a {etat['haut']:,.0f} EUR · {NIVEAUX} paliers de {etat['pas']:,.0f} EUR<br>
Cash : {etat['cash']:,.2f} EUR · BTC : {etat['btc']:.6f} ({etat['btc']*prix:,.2f} EUR)<br>
Gains realises : {etat['gains_realises']:+.2f} EUR · Operations : {etat['operations']} ·
Recentrages : {etat['recentrages']}</p>
<h2>Lots ouverts ({len(etat['lots'])})</h2>
<table><tr><th>Palier</th><th>Prix d'achat</th><th>Quantite BTC</th></tr>{lots_html}</table>
<p class="gris">Capital virtuel 1 000 EUR, 60 % maximum engages, frais modelises 0,26 %,
coupe-circuit a -5 % sous la zone avec pause de 24 h.</p>
</body></html>"""
    with open(DASHBOARD, "w") as f:
        f.write(html)
    return valeur, perf

def main():
    prix = prix_btc()
    if os.path.exists(ETAT):
        etat = json.load(open(ETAT))
    else:
        etat = nouvel_etat(prix)
        print(f"Grid cree : zone {etat['bas']:,.0f} - {etat['haut']:,.0f} EUR")
    actions = etape(etat, prix)
    json.dump(etat, open(ETAT, "w"), indent=1)
    valeur, perf = rapport(etat, prix)
    print(f"BTC {prix:,.0f} EUR · portefeuille {valeur:,.2f} EUR ({perf:+.2f} %) · "
          f"lots {len(etat['lots'])} · " + ("; ".join(actions) if actions else "rien a faire"))

if __name__ == "__main__":
    main()
