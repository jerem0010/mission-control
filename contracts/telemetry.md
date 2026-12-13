# Contrat de télémétrie

Ce contrat décrit la représentation normalisée utilisée par les collecteurs. Les modèles Python se trouvent dans [`mission_control/telemetry.py`](../mission_control/telemetry.py). Le [contrat HTTP](api.md) définit les données accessibles aux clients.

## Sources brutes et versions

| Source locale | Observations exploitées |
| --- | --- |
| `~/.codex/state_5.sqlite` | `threads` pour les fils, `thread_spawn_edges` pour les liens parent-enfant, `projects` et `project_roots` pour les projets et leurs racines. |
| `~/.codex/thread_history_1.sqlite` | `thread_turns` pour les tours, leurs statuts et durées. `thread_items` pour les activités, dont `subAgentActivity`, `collabAgentToolCall`, `commandExecution` et `agentMessage`. |
| `~/.codex/sessions/**/*.jsonl` | `token_usage_record` pour les compteurs, `inter_agent_communication_metadata` pour les communications et certains `event_msg` et `response_item` pour les activités reconnues. |

Les adaptateurs reconnaissent les tables et colonnes SQLite ou l’enveloppe et la structure des événements JSONL avant de projeter les valeurs. Les diagnostics utilisent uniquement une source, un code et un nombre d’occurrences. Une structure incompatible est signalée et les parties compatibles restent disponibles. Une ligne JSONL incomplète en fin de fichier est reprise lors du prochain ajout.

Les fixtures sous `tests/fixtures/` définissent un schéma synthétique pour illustrer le contrat. Leur structure ne décrit aucune version complète des schémas internes de Codex.

## Règles communes

- `id` est une chaîne opaque, non vide et stable dans son type de modèle. Les adaptateurs devront contextualiser les identifiants source lorsqu’ils ne sont uniques que dans un fil ou un espace de nommage.
- `sources` est une liste non vide de références locales. Chaque référence contient `source` (`state_sqlite`, `history_sqlite` ou `session_jsonl`) et `record_type`. `schema_version` identifie la variante reconnue et `record_key` identifie l’observation locale quand ces valeurs sont disponibles. Les clés de provenance n’embarquent ni chemin absolu ni contenu brut.
- `null` représente une valeur inconnue, indisponible ou inapplicable. Une liste vide représente une absence établie pour une collection connue. Un compteur à `0` représente une valeur établie.
- Les horodatages normalisés sont en UTC et leur représentation JSON utilise ISO 8601 avec fuseau. `duration_ms` est un entier non négatif. Les références associent des observations uniquement si l’identité est établie. Une référence peut pointer vers une observation identifiable dont la ligne manque dans le chargement courant.
- Le modèle Python refuse les champs supplémentaires. Les futurs adaptateurs traiteront les variantes, absences et incohérences avant d’instancier ces modèles et conserveront les diagnostics hors des données exposées.

## Modèles

Les champs indiqués comme requis s’ajoutent à `id` et `sources`. Tous les autres champs listés sont facultatifs et valent `null` par défaut.

| Modèle | Champs spécifiques requis | Champs facultatifs |
| --- | --- | --- |
| `Project` | | `name`, `roots` (liste des racines locales observées) |
| `Session` | | `project_id`, `inferred_project_id`, `title`, `cwd`, `root_agent_id`, `started_at`, `ended_at` |
| `Agent` | | `session_id`, `thread_id`, `instance_name`, `specialization`, `lifecycle_status` (`created`, `closed`), `cwd`, `model`, `reasoning_effort`, `reported_tokens_used` |
| `AgentEdge` | `parent_agent_id`, `child_agent_id` (distincts) | `relationship_status` (`open`, `closed`) |
| `Turn` | `agent_id` | `native_id`, `status` (`running`, `completed`, `failed`, `cancelled`, `interrupted`), `started_at`, `ended_at`, `duration_ms` |
| `ActivityEvent` | `kind` | `native_id`, `agent_id`, `turn_id`, `occurred_at`, `related_agent_ids`, `operation`, `status`, `model`, `reasoning_effort` |
| `CommunicationEvent` | | `sender_agent_id`, `recipient_agent_id`, `turn_id`, `kind`, `occurred_at`, `trigger_turn` |
| `TokenUsage` | `scope` (`usage`, `turn`, `thread`) | `agent_id`, `thread_id`, `turn_id`, `response_id`, `observed_at`, `stream_id`, `source_ordinal` et les compteurs décrits ci-dessous |

`Session` regroupe les agents quand une affiliation commune est attestée. Un agent conserve l’identifiant natif complet de son fil. Une session racine conserve l’identifiant natif du fil racine. Un tour conserve son identifiant natif dans `native_id` et son identifiant normalisé associe le fil au tour pour éviter les collisions. Une filiation attestée produit une arête même si la session commune est inconnue. La reconstruction itérative signale les cycles et les filiations ambiguës. Les agents dont l’affiliation est inconnue restent accessibles.

Le titre de session utilise le champ natif `threads.name` lorsqu’il est renseigné, puis `threads.title`. `cwd` vient du fil racine ou de ses métadonnées de rollout observées. Si `project_id` est absent, `inferred_project_id` peut désigner un projet dont une racine absolue contient le répertoire de travail. Seul le projet unique à la racine la plus spécifique est retenu. La comparaison lexicale ignore la racine du système de fichiers, les chemins relatifs et les chemins avec traversée, sans résolution de liens symboliques. L’égalité entre plusieurs projets laisse le rattachement inconnu.

`instance_name` provient du surnom natif `agent_nickname`. `specialization` provient du rôle natif ou d’une spécialisation observée. Le nom d’instance et le profil restent indépendants et valent `null` lorsqu’ils sont inconnus.

`AgentEdge.relationship_status` décrit l’état du lien. `Agent.lifecycle_status` décrit le cycle de vie attesté de l’agent. `Turn.status` décrit l’exécution d’un tour. Un agent peut avoir plusieurs tours et une arête `open` peut relier un agent dont le dernier tour est terminé. Les états inconnus ou non mappés restent `null`. Un futur état d’exécution courant devra provenir d’observations de tours dont la fraîcheur et le statut permettent cette conclusion.

`ActivityEvent.kind` est un libellé extensible, par exemple `sub_agent_activity`, `collab_agent_tool_call`, `command_execution` ou `agent_message`. Les opérations de collaboration fournissent leurs métadonnées structurées. Les communications proviennent d'une opération d'envoi ou d'une métadonnée explicite. Les opérations d’attente et la filiation ne constituent pas des observations de communication. Une émission peut produire une observation par destinataire attesté. Les métadonnées JSONL peuvent attester un événement avec des parties inconnues. Les commandes et textes de conversation restent dans les sources.

## Jetons

| Champ dans `token_usage_record` | `scope` | Interprétation |
| --- | --- | --- |
| `usage` | `usage` | Usage ponctuel d’une observation selon la version source reconnue. |
| `turn_token_usage` | `turn` | Instantané cumulatif du tour. |
| `thread_token_usage` | `thread` | Instantané cumulatif du fil. |

Chaque portée fournit un `TokenUsage` distinct. `turn_id` désigne le tour associé à l’émission quand il est connu, y compris pour un instantané couvrant tout le fil. `response_id` est conservé lorsqu’il est attesté. Les compteurs sont `input_tokens`, `cached_input_tokens`, `uncached_input_tokens`, `cache_write_input_tokens`, `output_tokens`, `reasoning_output_tokens` et `total_tokens`. Ils sont exprimés en nombres entiers non négatifs. L’entrée non mise en cache peut être obtenue par différence entre l’entrée totale et sa partie lue du cache. L’écriture dans le cache est une mesure distincte. Les jetons de raisonnement sont compris dans la sortie. `total_tokens` représente le total rapporté pour cette portée. Le compteur SQLite `reported_tokens_used` a une sémantique source et reste à part.

Règles d’agrégation

1. Dédupliquer les événements ponctuels sur une clé d’observation stable établie par l’adaptateur. Limiter les clés locales à leur source et au fil ou espace concerné. La provenance et la portée permettent de différencier les vues d’une même observation. Deux enregistrements aux valeurs identiques peuvent correspondre à des usages distincts.
2. Choisir une seule portée pour un même périmètre de calcul. Quand une série cumulative a un ordre source fiable, retenir le dernier instantané cohérent pour le tour ou le fil concerné. Utiliser la somme des usages ponctuels dédupliqués uniquement si cette série couvre le périmètre attendu. Une agrégation par tours doit s’appuyer sur des tours distincts et sur une couverture établie.
3. Garder le résultat inconnu lorsqu’une valeur, la couverture ou l’ordre nécessaire manque, ou lorsque plusieurs observations incompatibles ne peuvent être résolues. Un instantané partiel reste une observation valide. Les données attendues d’une source indisponible ne deviennent pas des zéros.

Dans les fixtures, le tour A émet deux usages et deux instantanés cumulatifs. Le dernier instantané du tour contient déjà les deux usages. Un instantané du fil inclut ensuite le tour B. Additionner les valeurs de ces trois portées compterait plusieurs fois les mêmes jetons.

`NativeCollector.collect().usage` fournit une vue par réponse attestée, par tour, par fil et par session. En session, chaque champ est la somme d’au plus un instantané cumulatif par fil affilié connu. Il reste inconnu si l’un des fils connus n’a pas d’instantané utilisable ou si un compteur requis manque. Les nombres de fils connus et de fils couverts qualifient le résultat. La couverture des fils connus ne garantit pas l’exhaustivité de la source. Les observations JSONL antérieures à la borne d’historique d’un sous-agent sont exclues lorsqu’une borne native est disponible.

Les rollouts historiques sans observation native exploitable sur le fil peuvent produire un instantané de fil à partir de `event_msg.token_count`. En présence des deux formats sur un fil, les observations natives ont priorité. Une éventuelle portion historique couverte uniquement par le format ancien n’est alors pas comptée. Les mesures de télémétrie ne calculent ni coût financier ni quota.
