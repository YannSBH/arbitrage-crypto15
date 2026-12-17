# Arbitrage crypto 15 min — observateur virtuel gratuit

Polymarket ↔ Kalshi, marchés crypto de 15 minutes (BTC, ETH, SOL, XRP, DOGE).
**Aucun ordre réel, aucune clé API, aucun serveur à payer** : GitHub Actions
lance l'observation à chaque fenêtre de 15 minutes et enregistre les résultats
dans le dépôt.

## Installation (5 minutes, depuis le téléphone)

1. Sur GitHub, créer un **nouveau dépôt public** (par exemple
   `arbitrage-crypto15`). Public = minutes GitHub Actions illimitées et
   gratuites ; en privé, le quota gratuit mensuel serait vite épuisé.
2. Décompresser le zip, puis **Add file → Upload files** : déposer tout le
   contenu en gardant les dossiers (`.github/workflows/observer.yml` compris).
3. **Commit changes**.
4. Onglet **Actions** → accepter d'activer les workflows si GitHub le demande.
5. **Arbitrage crypto 15 min (virtuel) → Run workflow** pour un premier test
   immédiat. Ensuite, ça tourne tout seul toutes les 15 minutes.

## Résultats

- `data/paper_trades.csv` : trades simulés (écart net ≥ 2 centimes, confirmé
  sur deux mesures consécutives, profondeur suffisante).
- `data/samples.csv` : toutes les mesures d'écart, pour l'analyse.
- `site/index.html` : tableau de bord. Pour le voir sur le téléphone :
  **Settings → Pages → Deploy from a branch → main / site** (si l'option
  `/site` n'apparaît pas, choisir `/ (root)` et ouvrir `.../site/`).

## Réglages

Dans `.github/workflows/observer.yml`, ajouter des variables d'environnement
à l'étape d'observation si besoin : `MIN_EDGE` (défaut 0.02),
`SLIPPAGE_BUFFER` (0.005), `QUANTITY` (10), `SAMPLE_EVERY_S` (15).

## Limites honnêtes

- Échantillonnage toutes les ~15 s : les écarts éclair de quelques centaines
  de millisecondes sont invisibles ici. Les résultats sont un plancher, pas
  une promesse.
- Les deux plateformes résolvent sur des oracles différents (Chainlink TWAP
  60 s contre CF Benchmarks 60 s) : près du prix de départ, les deux jambes
  peuvent perdre.
- Frais taker intégrés : Polymarket 0,05 × p × (1−p) pour BTC, 0,01 pour les
  autres cryptos ; Kalshi 0,07 × p × (1−p).
- GitHub peut retarder ou sauter des lancements programmés, surtout sur les
  dépôts peu actifs. C'est normal pour de l'observation gratuite.

Si après une à deux semaines les écarts nets confirmés sont réguliers, l'étape
suivante est l'architecture à deux serveurs rapides (Irlande + Ohio).
