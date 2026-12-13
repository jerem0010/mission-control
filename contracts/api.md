# Contrat API

`mission-control` sert le dashboard à `http://127.0.0.1:8000/`. Les ressources locales sont `/assets/styles.css` et `/assets/app.js`. `GET /health` renvoie toujours HTTP 200 et `{"status":"ok"}` sans lecture de télémétrie.

## Routes JSON

Les routes ci-dessous ont le préfixe `/api/v1`. Les identifiants natifs sont opaques et s’envoient dans les paramètres de requête. Les dates connues sont en ISO 8601 UTC et les scalaires inconnus valent `null`.

| Méthode et route | Paramètres | Réponse |
| --- | --- | --- |
| GET `/snapshot` | | `{collected_at, issues}`. Chaque diagnostic contient `source, code, count`. |
| POST `/refresh` | | Reconstruit l’instantané et renvoie la même forme que `/snapshot`. |
| GET `/projects` | | `{items}` de projets. |
| GET `/sessions` | `project_id` facultatif ou `unassigned=true` | `{items}` de sessions. Le filtre projet utilise le rattachement natif en priorité, puis le rattachement déduit. `unassigned=true` conserve les sessions sans aucun rattachement. |
| GET `/topology` | `session_id` | `{session, agents, edges}` avec agents et arêtes plates. |
| GET `/agent` | `agent_id` | Objet agent avec dernier tour observé et données détaillées. |
| GET `/turns` | `session_id`, `agent_id` facultatif, pagination | Page de tours. |
| GET `/activities` | `session_id`, `agent_id` facultatif, pagination | Page d’activités. |
| GET `/communications` | `session_id`, `agent_id` facultatif, pagination | Page des communications associables à la session. Avec `unassigned=true` à la place de la session et de l’agent, page des observations sans session attribuable. |
| GET `/tokens` | `session_id`, `agent_id` facultatif | `{session, agent}`. `session` vaut `{known_threads, threads_with_snapshot, totals}` ou `null`. `agent` vaut `{thread, reported_tokens_used}` si un agent est sélectionné, sinon `null`. `thread` est un instantané de jetons ou `null`. |
| GET `/token-observations` | `session_id`, `agent_id` facultatif, `scope` parmi `response, turn, thread`, pagination | Page des observations consolidées pour cette portée. |

Les routes paginées reçoivent `offset` (par défaut 0) et `limit` (par défaut 40, de 1 à 200). Elles renvoient `{items, total, next_offset}`, avec `next_offset: null` en fin de liste. Le tri est du plus récent au plus ancien, avec les dates inconnues en dernier et un départage stable par identifiant. Pour un tour, la date de tri est sa fin ou, à défaut, son début. Les offsets se rapportent à l’instantané actuellement en mémoire. Un rafraîchissement demande de revenir à la première page.

Les identifiants inconnus et les agents hors de la session demandée renvoient 404. Des paramètres invalides renvoient 422. Une collecte qui ne peut pas aboutir renvoie 503 sans détails internes. Une collecte partielle reste consultable avec ses diagnostics. Le premier appel de télémétrie charge un instantané en mémoire. Les GET suivants réutilisent le dernier instantané publié. Les mises à jour manuelles et automatiques sont sérialisées.

## Objets publics

| Objet | Champs |
| --- | --- |
| Projet | `id, name, roots` |
| Session | `id, project_id, inferred_project_id, title, cwd, root_agent_id, started_at, ended_at` |
| Agent | `id, session_id, thread_id, instance_name, specialization, model, reasoning_effort, lifecycle_status, cwd, reported_tokens_used, latest_turn`. `latest_turn` est un objet tour ou `null`. |
| Arête | `id, parent_agent_id, child_agent_id, relationship_status` |
| Tour | `id, agent_id, native_id, status, started_at, ended_at, duration_ms` |
| Activité | `id, agent_id, turn_id, native_id, kind, occurred_at, related_agent_ids, operation, status, model, reasoning_effort` |
| Communication | `id, sender_agent_id, recipient_agent_id, turn_id, kind, occurred_at, trigger_turn` |
| Observation de jetons | `id, agent_id, thread_id, turn_id, response_id, scope, observed_at` et les compteurs de `totals` |
| `totals` | `input_tokens, cached_input_tokens, uncached_input_tokens, cache_write_input_tokens, output_tokens, reasoning_output_tokens, total_tokens` |

Le dernier tour est déterminé par son début connu, ou sa fin si le début manque. Sans date exploitable, le dernier tour reste inconnu. Son état est celui du tour observé. Le cycle de vie de l’agent et l’état de l’arête sont indépendants. La topologie conserve les arêtes entre agents de la session et les arêtes d’un agent de la session vers une référence dont la session est inconnue, pour signaler les liens orphelins. Les arêtes vers une autre session connue sont exclues.

`project_id` conserve la valeur native. `inferred_project_id` expose séparément une correspondance unique avec la racine de projet la plus spécifique. `title` et `cwd` proviennent de métadonnées locales. Le dashboard rend ces valeurs comme texte.

Une communication est associée à une session si un participant connu ou le propriétaire du tour appartient à cette session. Les valeurs inconnues restent nulles et la filiation ne fournit aucun participant. Les communications sans session attribuable utilisent leur vue dédiée.

Les compteurs suivent le [contrat de télémétrie](telemetry.md). La couverture porte sur les fils affiliés connus. Le total SQLite rapporté reste un champ distinct. Le dashboard et l’API utilisent la même origine. Les réponses de télémétrie excluent la provenance interne et les contenus bruts. Elles sont servies avec `Cache-Control: no-store`. Le serveur vérifie le nom d’hôte sur la boucle locale et refuse les rafraîchissements d’origine tierce. La page applique une politique de contenu limitée aux ressources locales.

## Suivi en direct

`POST /api/v1/live` demande l’instantané courant et lance une collecte si le délai depuis la fin de la tentative précédente est écoulé. Sa réponse est `{collected_at, issues, revision, interval_seconds}`. Le contrôle d’origine est celui de `POST /refresh`. Un appel rapproché réutilise la réponse disponible, y compris un HTTP 503 récent. Les demandes en direct partagent le résultat d’une collecte en cours. Un rafraîchissement manuel peut également rejoindre une collecte en direct. Les rafraîchissements manuels concurrents restent sérialisés. Le dernier instantané réussi reste accessible par les GET après un échec.

`revision` est un identifiant opaque d’instantané qui change lorsque les données normalisées ou leurs diagnostics changent. `collected_at` indique la dernière collecte réussie, y compris quand la révision reste stable. `interval_seconds` donne le délai de collecte configuré, par défaut 2 secondes. Le client relit les vues utiles uniquement quand la révision change ou qu’une mise à jour a été interrompue. Les listes sont remplacées à partir des pages du nouvel instantané. Une interruption temporaire conserve la dernière vue, et le client retente avec un délai progressif. Le serveur n’exécute aucune collecte périodique sans client.

Le client reprend la pagination à la première page après un rafraîchissement manuel. Pendant le suivi automatique, il conserve la sélection courante et remet à jour la page consultée si elle existe encore.
