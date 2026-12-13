# Mission Control V1

Mission Control affiche les projets, sessions, agents et activités de Codex dans un tableau de bord local. Le serveur lit les sources en lecture seule et fonctionne sans appel à un LLM.

## Installer et lancer

Utiliser Python 3.10 ou supérieur sur macOS ou Linux. Les commandes utilisent Python 3.12. Exécuter ces commandes à la racine du dépôt. L’application découvre les données locales de Codex et signale les sources indisponibles dans le tableau de bord.

```sh
python3.12 -m venv .venv
./.venv/bin/python -m pip install .
./.venv/bin/mission-control
```

Ouvrir le tableau de bord dans le navigateur à l’adresse [http://127.0.0.1:8000/](http://127.0.0.1:8000/). **Suivi en direct** est actif au chargement. L’indicateur affiche l’état de connexion et le dashboard indique l’heure de la dernière actualisation réussie. **Rafraîchir** reste disponible lorsque le suivi est en pause.

L’intervalle de collecte est de deux secondes par défaut. Le régler au démarrage avec `MISSION_CONTROL_LIVE_INTERVAL_SECONDS` entre 0,1 et 3 600 secondes. La valeur utilise un point pour les décimales.

```sh
MISSION_CONTROL_LIVE_INTERVAL_SECONDS=5 ./.venv/bin/mission-control
```

Le serveur réutilise l’instantané entre les collectes et affiche les diagnostics de couverture. [Limites du suivi](docs/ARCHITECTURE.md#limites-du-suivi)

Le sélecteur affiche le titre natif, puis le nom du répertoire de travail ou l’identifiant abrégé en l’absence de titre. Le rattachement au projet est signalé comme **Projet déduit** lorsqu’il repose sur le répertoire. Le filtre **Sessions sans projet** regroupe les sessions dont le rattachement reste inconnu. Le nom d’un agent racine reste inconnu si Codex ne fournit pas de surnom.

Dans un autre terminal, vérifier que le serveur répond.

```sh
curl --fail http://127.0.0.1:8000/health
```

La réponse attendue est `{"status":"ok"}`.

## Tester

```sh
./.venv/bin/python -m pip install -e '.[test]'
./.venv/bin/python -m pytest -q
```

Les tests utilisent des données synthétiques. Avec Node.js installé, Pytest lance également les tests JavaScript du graphe et du rendu de texte.

```sh
node --test tests/frontend.test.mjs tests/live_frontend.test.mjs tests/v1_session.test.mjs
```

## Lire la télémétrie locale

```python
from mission_control.collectors.collection import NativeCollector

collector = NativeCollector()
snapshot = collector.collect()
print(len(snapshot.telemetry.agents), len(snapshot.telemetry.turns))
print([(issue.source, issue.code, issue.count) for issue in snapshot.telemetry.issues])
print(len(snapshot.usage.responses), len(snapshot.usage.sessions))
```

Le collecteur lit les bases State et History et les fichiers rollout sous `~/.codex/sessions/`. Réutiliser la même instance pour suivre les ajouts JSONL et réutiliser les instantanés SQLite inchangés. Pour une vérification locale limitée aux derniers fichiers indexés, appeler `collector.collect(rollout_limit=8)`. Les compteurs et diagnostics imprimés par l’exemple sont agrégés.

Les données normalisées contiennent des identifiants et des répertoires locaux. Le contrat décrit les champs conservés, les conditions de lecture et la couverture des compteurs. [Contrat de télémétrie](contracts/telemetry.md)

## Documents

- [Architecture](docs/ARCHITECTURE.md)
- [Contrat de télémétrie](contracts/telemetry.md)
- [Contrat API](contracts/api.md)
