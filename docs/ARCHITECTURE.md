# Architecture de Mission Control

Mission Control lit les sources locales de Codex, consolide les compteurs et expose un instantané via son API et son tableau de bord. Le suivi en direct actualise cet instantané à la demande du navigateur.

## Frontières des données

| Couche | Responsabilité | Implémentation |
| --- | --- | --- |
| Entrées brutes | Lire les trois sources autorisées et reconnaître leur structure. Les lignes SQLite et entrées JSONL restent dans la couche d’adaptation. | `state.py`, `history.py` et `rollout.py` dans `mission_control/collectors/`. |
| Télémétrie normalisée | Associer les entités par identifiants opaques, conserver les références aux sources et valider les types. | Modèles Pydantic dans `mission_control/telemetry.py` et [contrat de télémétrie](../contracts/telemetry.md). |
| API | Projeter les champs nécessaires vers des schémas publics et paginer les historiques. | FastAPI dans `mission_control/app.py` et routes `/api/v1`. |
| Interface | Afficher le graphe et les vues de télémétrie avec les mêmes identifiants et limites de couverture. | HTML, CSS et JavaScript natifs dans `mission_control/static/`. |

Le serveur et les ressources statiques partagent l’origine `http://127.0.0.1:8000`. Le premier appel de télémétrie construit un instantané en mémoire. Les rafraîchissements réutilisent le cache SQLite et les curseurs JSONL. Les appels de lecture paginent le dernier instantané publié. [Contrat API](../contracts/api.md)

## Suivi en direct

Le polling HTTP séquentiel réutilise les routes HTTP et les protections d’origine du dashboard. Il permet de reprendre après une interruption sans maintenir de connexion persistante ni de file d’événements. Un poll retourne la révision, l’heure de collecte et les diagnostics. Le navigateur recharge les vues utiles lorsque la révision change. Le remplacement des pages par identifiants stables évite d’ajouter des doublons. Les sélections sont conservées tant que les objets correspondants restent disponibles.

Un seul collecteur et un seul instantané publié sont conservés par processus. Les onglets partagent les collectes en cours. Le serveur applique l’intervalle minimal après chaque tentative, y compris après un échec. Sans onglet en suivi, les collectes restent à la demande.

## Sources et versions

| Source | Structures observées | Usage prévu |
| --- | --- | --- |
| `~/.codex/state_5.sqlite` | `threads`, `thread_spawn_edges`, `projects`, `project_roots` | Projets, sessions et relations parent-enfant. |
| `~/.codex/thread_history_1.sqlite` | `thread_turns`, `thread_items` | Tours et événements, notamment `subAgentActivity`, `collabAgentToolCall`, `commandExecution` et `agentMessage`. |
| `~/.codex/sessions/**/*.jsonl` | `token_usage_record`, `inter_agent_communication_metadata`, `event_msg`, `response_item` | Consommation, communications et événements complémentaires. |

Chaque adaptateur vérifie les structures qu’il sait interpréter. Le nom du fichier sert d’indice de version. La reconnaissance des tables, colonnes et types d’événements détermine ce qui est lu. Les sources absentes, illisibles, partielles ou incompatibles donnent lieu à des diagnostics. Les données disponibles des autres sources sont conservées.

`NativeCollector` fusionne les projets, agents et sessions, puis les tours, événements et observations de jetons. State fournit les champs prioritaires des agents et des liens. History fournit les champs prioritaires des tours. Les rollouts fournissent la consommation et peuvent compléter les enregistrements partiels. Une affiliation de session contradictoire devient inconnue. La provenance de chaque enregistrement est conservée.

## Identités, relations et compteurs

- Les agents sont des entités à identifiant opaque. Leur spécialisation est une valeur ouverte. Les arêtes parent-enfant sont indépendantes des agents. La résolution itérative tolère une source incomplète ou cyclique et ne fixe aucune limite de profondeur.
- L’état d’une relation, le cycle de vie d’un agent et le statut d’exécution d’un tour ont chacun leur champ. Plusieurs tours peuvent être associés à un même agent. Une relation ouverte ne permet aucune conclusion sur l’exécution.
- Les trois portées de jetons sont conservées séparément. La consolidation utilise une observation comparable par réponse, tour ou fil et expose la couverture par session. Les jetons de raisonnement sont compris dans la sortie.

## Exécution locale

Le démarrage HTTP n’ouvre aucune source Codex. Les adaptateurs interrogent SQLite en lecture seule dans une transaction de lecture. Une base WAL est lue avec ses fichiers auxiliaires existants. Une base sans les fichiers auxiliaires nécessaires est signalée. Le collecteur réutilise les instantanés si la signature des fichiers SQLite et de leurs auxiliaires reste stable. Les journaux JSONL sont lus dans la racine autorisée avec des descripteurs en lecture seule. Le curseur conserve les lignes complètes et reprend les ajouts au prochain appel. Un changement d’identité, une troncature ou une modification détectée des octets déjà lus invalide le curseur. Les identifiants de connexion et secrets, dont `auth.json`, sont hors périmètre.

SQLite coordonne les lecteurs WAL via le fichier auxiliaire partagé `-shm`. Des marques de lecture peuvent y changer même avec `mode=ro` et `query_only`. Les tests vérifient l’invariance de la base SQLite et de son journal WAL pendant la lecture d’un écrivain concurrent.

Les événements de session sont des données non fiables. L’API expose des champs explicitement sélectionnés. Le dashboard insère les libellés de télémétrie comme texte. La politique de sécurité du contenu limite les scripts, styles et connexions à l’origine locale et empêche l’intégration dans une page tierce. L’application ne transmet aucune donnée collectée et ne fait aucun appel à un LLM. Les tests automatisés utilisent exclusivement des données synthétiques.

## Limites du suivi

- Le serveur borne le nombre de lignes SQLite normalisées à 16 000 par table. Sur les tables natives d’historique, une lecture par identifiant de ligne décroissant s’arrête à la fenêtre. Une base changée est relue dans cette fenêtre pour capter aussi les modifications de tours existants. Les bases inchangées réutilisent leur cache.
- Le serveur conserve au plus 160 rollouts, en privilégiant les fichiers découverts sous `sessions/`, puis les noms de fichier les plus récents. Pour chaque rollout, il garde jusqu’à 512 observations par catégorie courante, 1 536 vues de jetons natives et 1 024 vues historiques. Les lignes de plus de 8 Mio sont ignorées après leur terminaison. La lecture reprend au dernier enregistrement complet.
- Les diagnostics signalent les limites rencontrées. Les historiques anciens peuvent sortir de la fenêtre et les totaux restent qualifiés par la couverture des fils connus. Les pages sont des vues de l’instantané courant et peuvent se décaler lorsque des événements arrivent. Le navigateur peut retarder les polls d’un onglet en arrière-plan.
- Les rollouts hors de `sessions/`, dont le répertoire d’archives Codex, restent exclus. Un lien symbolique sur la racine ou son parent direct est refusé. Une référence locale manquante est signalée comme périmée uniquement si un autre rollout autorisé atteste le même fil natif. Sans arbre observé, métadonnée de session ou surnom natif, les champs correspondants restent inconnus.
