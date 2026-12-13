export function flattenAgents(agents, edges, rootId) {
  const byId = new Map(agents.map((agent) => [agent.id, agent]));
  const outgoing = new Map();
  const incoming = new Map();
  const hasParent = new Set();
  for (const edge of edges) {
    const parent = edge.parent_agent_id;
    const child = edge.child_agent_id;
    if (!byId.has(child)) continue;
    if (!incoming.has(child)) incoming.set(child, []);
    incoming.get(child).push(edge);
    if (!byId.has(parent)) continue;
    if (!outgoing.has(parent)) outgoing.set(parent, []);
    outgoing.get(parent).push(child);
    hasParent.add(child);
  }

  const roots = agents.filter((agent) => !hasParent.has(agent.id)).map((agent) => agent.id);
  const starts = [rootId, ...roots, ...byId.keys()];
  const visited = new Set();
  const ordered = [];
  for (const start of starts) {
    if (!byId.has(start) || visited.has(start)) continue;
    const pending = [{id: start, depth: 0}];
    while (pending.length) {
      const {id, depth} = pending.pop();
      if (visited.has(id)) continue;
      visited.add(id);
      ordered.push({agent: byId.get(id), depth, incoming: incoming.get(id) || []});
      const children = outgoing.get(id) || [];
      for (let index = children.length - 1; index >= 0; index -= 1) {
        if (!visited.has(children[index])) pending.push({id: children[index], depth: depth + 1});
      }
    }
  }
  return ordered;
}

export function createTextElement(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

const UNKNOWN = "Inconnu";
const PAGE_SIZE = 40;
const numberFormat = new Intl.NumberFormat("fr-FR");
const dateFormat = new Intl.DateTimeFormat("fr-FR", {dateStyle: "medium", timeStyle: "short"});
const statuses = new Map([
  ["running", "En cours"], ["completed", "Terminé"], ["failed", "Échoué"],
  ["cancelled", "Annulé"], ["interrupted", "Interrompu"]
]);
const edgeStatuses = new Map([["open", "Ouverte"], ["closed", "Fermée"]]);
const lifecycleStatuses = new Map([["created", "Créé"], ["closed", "Clos"]]);
const eventLabels = new Map([
  ["sub_agent_activity", "Activité de sous-agent"],
  ["collab_agent_tool_call", "Appel de collaboration"],
  ["command_execution", "Exécution de commande"],
  ["agent_message", "Message d’agent"],
  ["send_input", "Envoi à un agent"],
  ["message", "Message"],
  ["event_msg", "Événement"],
  ["response_item", "Élément de réponse"],
  ["turn_started", "Début de tour"],
  ["turn_completed", "Fin de tour"],
  ["turn_interrupted", "Interruption de tour"]
]);
const sourceLabels = new Map([
  ["state_sqlite", "État SQLite"], ["history_sqlite", "Historique SQLite"], ["session_jsonl", "Rollouts JSONL"]
]);
const issueLabels = new Map([
  ["missing_file", "Fichier absent"], ["missing_source", "Source absente"],
  ["stale_rollout_reference", "Référence périmée, rollout retrouvé"],
  ["unreadable_file", "Fichier illisible"], ["source_unreadable", "Source illisible"],
  ["incomplete_line", "Ligne en cours d’écriture"], ["unknown_root", "Agent sans racine attestée"],
  ["unsupported_schema", "Structure non prise en charge"], ["unsafe_path", "Chemin refusé"],
  ["missing_parent", "Parent manquant"], ["missing_child", "Enfant manquant"],
  ["ambiguous_parent", "Plusieurs parents observés"], ["graph_cycle", "Cycle dans la hiérarchie"],
  ["conflicting_session_affiliation", "Affiliation à la session contradictoire"],
  ["conflicting_observation", "Observations contradictoires"],
  ["rollout_files_limited", "Fenêtre de fichiers atteinte"],
  ["rollout_records_limited", "Fenêtre d’observations atteinte"],
  ["oversized_line", "Enregistrement trop volumineux"],
  ["wal_sidecars_unavailable", "Fichiers auxiliaires SQLite indisponibles"]
]);
const counters = [
  ["total_tokens", "Total"],
  ["input_tokens", "Entrée"],
  ["cached_input_tokens", "Entrée lue du cache"],
  ["uncached_input_tokens", "Entrée hors cache"],
  ["cache_write_input_tokens", "Écriture dans le cache"],
  ["output_tokens", "Sortie"],
  ["reasoning_output_tokens", "Dont raisonnement"]
];

const valueOrUnknown = (value) => value ?? UNKNOWN;
const formatCount = (value) => value == null ? UNKNOWN : numberFormat.format(value);

function dateLabel(value) {
  if (value == null) return "Date inconnue";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Date inconnue" : dateFormat.format(date);
}

function durationLabel(value) {
  if (value == null) return UNKNOWN;
  return value < 1000 ? formatCount(value) + " ms" : formatCount(value / 1000) + " s";
}

function shortId(id) {
  if (id == null) return UNKNOWN;
  return id.length > 15 ? id.slice(0, 9) + "…" + id.slice(-5) : id;
}

export function sessionLabel(session) {
  const directory = session.cwd?.split("/").filter(Boolean).at(-1);
  const title = session.title?.replace(/\s+/g, " ").trim();
  const label = title || directory || shortId(session.id);
  const name = label.length > 100 ? label.slice(0, 97) + "…" : label;
  const inferred = session.project_id == null && session.inferred_project_id != null;
  return name + " · " + dateLabel(session.started_at) + (inferred ? " · Projet déduit" : "");
}

function dataPair(list, label, value, {wide = false, mono = false} = {}) {
  const item = createTextElement("div", null, wide ? "detail-wide" : "");
  item.append(createTextElement("dt", label), createTextElement("dd", valueOrUnknown(value), mono ? "mono" : ""));
  list.append(item);
}

function addCounters(target, totals) {
  const list = createTextElement("dl", null, "counter-grid");
  for (const [field, label] of counters) dataPair(list, label, formatCount(totals?.[field]));
  target.append(list);
}

function statusLabel(node, status, {compact = false} = {}) {
  const label = statuses.get(status) || UNKNOWN;
  node.className = "pill" + (compact ? " tree-status" : "") + (statuses.has(status) ? " status-" + status : "");
  const dot = createTextElement("span", null, "status-dot");
  dot.setAttribute("aria-hidden", "true");
  node.replaceChildren(dot, document.createTextNode(label));
}

async function request(route, params, method = "GET") {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value != null) query.set(key, String(value));
  }
  const encoded = query.toString();
  const suffix = encoded ? "?" + encoded : "";
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch("/api/v1/" + route + suffix, {
      method, mode: "same-origin", credentials: "same-origin", cache: "no-store", signal: controller.signal
    });
    if (!response.ok) throw new Error("HTTP " + response.status);
    return await response.json();
  } finally {
    clearTimeout(timeout);
  }
}

function setNotice(node, message, error = false) {
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle("is-error", error);
}

function setOptions(select, choices, index = 0) {
  select.replaceChildren(...choices.map((label, position) => {
    const option = createTextElement("option", label);
    option.value = String(position);
    return option;
  }));
  select.selectedIndex = index;
}

async function sessionsForSelection(filter, wanted) {
  const {items} = await request("sessions", filter);
  const filtered = filter?.project_id != null || filter?.unassigned === true;
  if (wanted == null || !filtered || items.some((session) => session.id === wanted)) {
    return {items, allProjects: false};
  }
  const all = await request("sessions");
  return all.items.some((session) => session.id === wanted)
    ? {items: all.items, allProjects: true}
    : {items, allProjects: false};
}

export function init() {
  const byId = (id) => document.getElementById(id);
  const ui = {
    project: byId("project-select"), session: byId("session-select"), refresh: byId("refresh"),
    snapshotTime: byId("snapshot-time"), catalogStatus: byId("catalog-status"),
    liveToggle: byId("live-toggle"), liveStatus: byId("live-status"),
    diagnostics: byId("diagnostics"), diagnosticTitle: byId("diagnostic-title"), diagnosticList: byId("diagnostic-list"),
    tree: byId("agent-tree"), treeStatus: byId("tree-status"), agentCount: byId("agent-count"),
    agentStatus: byId("agent-status"), agentDetails: byId("agent-details"),
    viewTabs: [...document.querySelectorAll("[data-view]")],
    historyScope: byId("history-scope"), historyStatus: byId("history-status"), historyList: byId("history-list"),
    tokenSummary: byId("token-summary"), tokenScope: byId("token-scope"), tokenScopeField: byId("token-scope-field"),
    pagination: byId("pagination"), historyCount: byId("history-count"),
    previous: byId("prev-page"), next: byId("next-page"), pageInfo: byId("page-info")
  };
  const state = {
    filters: [], sessions: [], agents: new Map(), relations: new Map(), buttons: new Map(),
    sessionId: null, agentId: null, view: "activities", scope: "session",
    offset: 0, nextOffset: null, contextVersion: 0, agentVersion: 0, historyVersion: 0
  };
  let timer;
  let pending = null;
  let manual = false;
  let revision = null;
  let interval = 2000;
  let retry = interval;
  let navigating = 0;
  const updateFormat = new Intl.DateTimeFormat("fr-FR", {dateStyle: "short", timeStyle: "medium"});

  function showUpdateTime(value) {
    if (value == null) return;
    const date = new Date(value);
    if (!Number.isNaN(date.getTime())) {
      ui.snapshotTime.textContent = "Dernière actualisation · " + updateFormat.format(date);
    }
  }

  function liveStatus(label, connected = false) {
    if (ui.liveStatus.textContent !== label) ui.liveStatus.textContent = label;
    ui.liveStatus.classList.toggle("is-connected", connected);
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (ui.liveToggle.checked && !pending && !manual) {
      timer = setTimeout(() => {
        pending = poll().finally(() => {
          pending = null;
          schedule(retry);
        });
      }, delay);
    }
  }

  async function poll() {
    try {
      const fresh = await request("live", null, "POST");
      if (!ui.liveToggle.checked || manual) return;
      interval = fresh.interval_seconds * 1000;
      retry = interval;
      if (revision !== fresh.revision && !await applyLive(fresh)) return;
      showUpdateTime(fresh.collected_at);
      liveStatus("Connecté", true);
    } catch {
      if (!ui.liveToggle.checked || manual) return;
      retry = Math.min(Math.max(retry * 2, interval), Math.max(interval, 30000));
      liveStatus("Reconnexion…");
      if (!state.filters.length) setNotice(ui.catalogStatus, "Connexion interrompue. Nouvelle tentative en cours.", true);
    }
  }

  async function applyLive(fresh) {
    if (navigating) return false;
    const version = state.contextVersion;
    const active = () => ui.liveToggle.checked && !manual && !navigating && version === state.contextVersion;
    const filter = state.filters[ui.project.selectedIndex] || {};
    const projects = await request("projects");
    if (!active()) return false;
    const filters = [{}, {unassigned: true}, ...projects.items.map((project) => ({project_id: project.id}))];
    let index = Math.max(filters.findIndex((entry) =>
      entry.project_id === filter.project_id && entry.unassigned === filter.unassigned), 0);
    const {items: sessions, allProjects} = await sessionsForSelection(filters[index], state.sessionId);
    if (!active()) return false;
    if (allProjects) index = 0;
    const sessionIndex = Math.max(sessions.findIndex((session) => session.id === state.sessionId), 0);
    const session = sessions[sessionIndex];
    const topology = session ? await request("topology", {session_id: session.id}) : null;
    if (!active()) return false;

    const sameSession = session?.id === state.sessionId;
    const wanted = sameSession ? state.agentId : null;
    state.filters = filters;
    state.sessions = sessions;
    setOptions(ui.project, [
      "Tous les projets", "Sessions sans projet",
      ...projects.items.map((project) => project.name ?? "Projet · " + shortId(project.id))
    ], index);
    setOptions(ui.session, sessions.length ? sessions.map(sessionLabel) : ["Aucune session"], sessionIndex);
    ui.project.disabled = false;
    ui.session.disabled = !sessions.length;
    setNotice(ui.catalogStatus, "");
    showDiagnostics(fresh);
    if (topology) {
      const focused = [...state.buttons].find(([, button]) => button === document.activeElement)?.[0];
      state.sessionId = session.id;
      state.relations.clear();
      state.buttons.clear();
      const first = renderGraph(topology);
      const selected = [wanted, session.root_agent_id, first].find((id) => state.agents.has(id));
      state.agentVersion += 1;
      state.agentId = selected ?? null;
      if (selected != null) {
        state.buttons.get(selected).setAttribute("aria-pressed", "true");
        renderAgent(state.agents.get(selected));
      } else {
        ui.agentStatus.hidden = true;
        ui.agentDetails.replaceChildren(createTextElement("p", "Aucun agent à afficher.", "empty"));
      }
      updateHistoryScope();
      if (focused != null) state.buttons.get(focused)?.focus({preventScroll: true});
    } else {
      resetTopology("Aucune session dans cette sélection.", false);
    }
    if (!await loadHistory(sameSession ? state.offset : 0, {quiet: sameSession, active})) {
      if (active()) throw new Error("Observations indisponibles");
      return false;
    }
    if (!active()) return false;
    revision = fresh.revision;
    return true;
  }

  function agentName(id) {
    if (id == null) return "Participant inconnu";
    return state.agents.get(id)?.instance_name || id;
  }

  function showDiagnostics(snapshot) {
    ui.diagnosticTitle.textContent = "Couverture des sources · " + formatCount(snapshot.issues.length) + " types de diagnostic";
    ui.diagnosticList.replaceChildren(...snapshot.issues.map((issue) => {
      const source = sourceLabels.get(issue.source) || issue.source;
      const label = issueLabels.get(issue.code) ||
        (issue.code.endsWith("_window_limited") ? "Fenêtre de collecte atteinte" : issue.code);
      return createTextElement("li", source + " · " + label + " (" + formatCount(issue.count) + ")");
    }));
    ui.diagnostics.hidden = snapshot.issues.length === 0;
  }

  function updateHistoryScope() {
    const options = [{value: "session", label: "Session entière"}];
    if (state.agentId != null) options.push({value: "agent", label: "Agent sélectionné"});
    if (state.view === "communications") options.push({value: "unassigned", label: "Sans session attribuable"});
    if (!options.some((option) => option.value === state.scope)) state.scope = "session";
    ui.historyScope.replaceChildren(...options.map(({value, label}) => {
      const option = createTextElement("option", label);
      option.value = value;
      return option;
    }));
    ui.historyScope.value = state.scope;
    ui.historyScope.disabled = options.length === 1;
  }

  function resetTopology(message, updateHistory = true) {
    state.sessionId = null;
    state.agentId = null;
    state.agents.clear();
    state.relations.clear();
    state.buttons.clear();
    state.agentVersion += 1;
    ui.tree.replaceChildren();
    ui.agentCount.hidden = true;
    ui.agentStatus.hidden = true;
    ui.agentDetails.replaceChildren(createTextElement("p", "Sélectionnez un agent pour consulter ses détails.", "empty"));
    setNotice(ui.treeStatus, message);
    updateHistoryScope();
    if (updateHistory) void loadHistory(0);
  }

  function renderGraph(topology) {
    const {agents, edges, session} = topology;
    state.agents = new Map(agents.map((agent) => [agent.id, agent]));
    const ordered = flattenAgents(agents, edges, session.root_agent_id);
    for (const edge of edges) {
      for (const id of [edge.parent_agent_id, edge.child_agent_id]) {
        if (!state.relations.has(id)) state.relations.set(id, []);
        state.relations.get(id).push(edge);
      }
    }

    const fragment = document.createDocumentFragment();
    for (const {agent, depth, incoming} of ordered) {
      const item = document.createElement("li");
      const button = createTextElement("button", null, "agent-row");
      button.type = "button";
      button.setAttribute("aria-pressed", "false");
      button.title = agent.thread_id || agent.id;
      const capped = Math.min(depth, 6);
      const branch = createTextElement("span", depth === 0 ? "•" : "└", "tree-branch indent-" + capped);
      branch.setAttribute("aria-hidden", "true");
      const caption = document.createElement("span");
      const profile = agent.specialization || "Profil inconnu";
      const role = agent.id === session.root_agent_id ? "Agent racine · " : "";
      let meta = role + profile + " · " + shortId(agent.thread_id);
      if (depth > capped) meta += " · Niveau " + formatCount(depth);
      if (incoming.length && depth === 0 && agent.id !== session.root_agent_id) meta += " · Lien hors branche";
      caption.append(
        createTextElement("span", agent.instance_name ?? "Nom inconnu", "tree-name"),
        createTextElement("span", meta, "tree-meta")
      );
      const status = document.createElement("span");
      statusLabel(status, agent.latest_turn?.status, {compact: true});
      button.append(branch, caption, status);
      button.addEventListener("click", () => {
        if (state.agentId !== agent.id) void selectAgent(agent.id);
      });
      state.buttons.set(agent.id, button);
      item.append(button);
      fragment.append(item);
    }
    ui.tree.replaceChildren(fragment);
    setNotice(ui.treeStatus, ordered.length ? "" : "Aucun agent observé dans cette session.");
    ui.agentCount.textContent = formatCount(ordered.length);
    ui.agentCount.hidden = false;
    return ordered[0]?.agent.id ?? null;
  }

  function renderAgent(agent, note = "") {
    statusLabel(ui.agentStatus, agent.latest_turn?.status);
    ui.agentStatus.hidden = false;
    const grid = createTextElement("dl", null, "detail-grid");
    dataPair(grid, "Nom d’instance", agent.instance_name);
    dataPair(grid, "Profil", agent.specialization);
    dataPair(grid, "Modèle", agent.model, {mono: true});
    dataPair(grid, "Niveau de raisonnement", agent.reasoning_effort);
    dataPair(grid, "Identifiant natif", agent.thread_id, {wide: true, mono: true});
    dataPair(grid, "Répertoire de travail", agent.cwd, {wide: true, mono: true});
    dataPair(grid, "Cycle de vie", lifecycleStatuses.get(agent.lifecycle_status));
    dataPair(grid, "Dernier tour observé", agent.latest_turn ? dateLabel(agent.latest_turn.started_at ?? agent.latest_turn.ended_at) : UNKNOWN);
    dataPair(grid, "Durée du dernier tour", durationLabel(agent.latest_turn?.duration_ms));

    ui.agentDetails.replaceChildren(grid);
    if (note) ui.agentDetails.append(createTextElement("p", note, "detail-note"));

    const relations = state.relations.get(agent.id) || [];
    if (!relations.length) return;
    const details = createTextElement("details", null, "relations");
    const list = document.createElement("ul");
    for (const edge of relations) {
      const isParent = edge.child_agent_id === agent.id;
      const related = isParent ? edge.parent_agent_id : edge.child_agent_id;
      const relation = isParent ? "Parent" : "Enfant";
      const label = relation + " · " + agentName(related) + " · Relation " +
        (edgeStatuses.get(edge.relationship_status)?.toLowerCase() ?? "d’état inconnu");
      list.append(createTextElement("li", label));
    }
    details.append(createTextElement("summary", "Relations parent-enfant (" + formatCount(relations.length) + ")"), list);
    ui.agentDetails.append(details);
  }

  async function selectAgent(id) {
    const base = state.agents.get(id);
    if (!base) return;
    const version = ++state.agentVersion;
    state.agentId = id;
    for (const [agentId, button] of state.buttons) button.setAttribute("aria-pressed", String(agentId === id));
    updateHistoryScope();
    renderAgent(base, "Chargement des détails…");
    if (state.scope === "agent" || state.view === "tokens") void loadHistory(0);
    try {
      const agent = await request("agent", {agent_id: id});
      if (version === state.agentVersion) renderAgent(agent);
    } catch {
      if (version === state.agentVersion) renderAgent(base, "Impossible de charger les détails complémentaires.");
    }
  }

  async function selectSession(requestedId, wantedAgent = null, wantedScope = "session") {
    const version = ++state.contextVersion;
    resetTopology(requestedId == null ? "Aucune session dans cette sélection." : "Chargement des agents…");
    if (requestedId == null) return;
    navigating += 1;
    try {
      const topology = await request("topology", {session_id: requestedId});
      if (version !== state.contextVersion) return;
      state.sessionId = requestedId;
      const first = renderGraph(topology);
      const selected = [wantedAgent, topology.session.root_agent_id, first].find((id) => state.agents.has(id));
      if (selected != null && selected === wantedAgent && wantedScope === "agent") state.scope = "agent";
      if (selected != null) void selectAgent(selected);
      if (selected == null || (state.view !== "tokens" && state.scope !== "agent")) void loadHistory(0);
    } catch {
      if (version === state.contextVersion) setNotice(ui.treeStatus, "Impossible de charger la session.", true);
    } finally {
      navigating -= 1;
    }
  }

  async function selectProject(filter, wantedSession = null, wantedAgent = null, wantedScope = "session") {
    navigating += 1;
    const version = ++state.contextVersion;
    ui.session.disabled = true;
    setOptions(ui.session, ["Chargement…"]);
    resetTopology("Chargement des sessions…");
    try {
      const result = await sessionsForSelection(filter, wantedSession);
      if (version !== state.contextVersion) return;
      if (result.allProjects) ui.project.selectedIndex = 0;
      state.sessions = result.items;
      const retained = result.items.findIndex((session) => session.id === wantedSession);
      const selected = retained >= 0 ? retained : 0;
      if (result.items.length) {
        setOptions(ui.session, result.items.map(sessionLabel), selected);
        ui.session.disabled = false;
        await selectSession(result.items[selected].id, retained >= 0 ? wantedAgent : null, wantedScope);
      } else {
        setOptions(ui.session, ["Aucune session"]);
        await selectSession(null);
        if (filter?.project_id != null) {
          setNotice(ui.treeStatus, "Aucune session pour ce projet. Le filtre Sessions sans projet affiche les sessions sans rattachement connu.");
        }
      }
    } catch {
      if (version !== state.contextVersion) return;
      setOptions(ui.session, ["Sessions indisponibles"]);
      setNotice(ui.treeStatus, "Impossible de charger les sessions.", true);
    } finally {
      navigating -= 1;
    }
  }

  async function loadCatalog(refresh = false) {
    if (ui.refresh.disabled) return;
    const filter = state.filters[ui.project.selectedIndex] || {};
    const wantedSession = state.sessionId;
    const wantedAgent = state.agentId;
    const wantedScope = state.scope;
    ui.refresh.disabled = true;
    ui.project.disabled = true;
    ui.session.disabled = true;
    setNotice(ui.catalogStatus, refresh ? "Rafraîchissement des sources…" : "Chargement de la télémétrie locale…");
    try {
      const snapshot = await request(refresh ? "refresh" : "snapshot", null, refresh ? "POST" : "GET");
      const projects = await request("projects");
      showDiagnostics(snapshot);
      showUpdateTime(snapshot.collected_at);
      state.filters = [{}, {unassigned: true}, ...projects.items.map((project) => ({project_id: project.id}))];
      const selection = state.filters.findIndex((entry) => entry.project_id === filter.project_id && entry.unassigned === filter.unassigned);
      const index = Math.max(selection, 0);
      setOptions(ui.project, [
        "Tous les projets", "Sessions sans projet",
        ...projects.items.map((project) => project.name ?? "Projet · " + shortId(project.id))
      ], index);
      setNotice(ui.catalogStatus, "");
      await selectProject(state.filters[index], wantedSession, wantedAgent, wantedScope);
    } catch {
      setNotice(ui.catalogStatus, "Impossible de charger la télémétrie. Utilisez Rafraîchir pour réessayer.", true);
      if (state.sessions.length) ui.session.disabled = false;
      if (!state.sessionId) {
        setNotice(ui.treeStatus, "Agents indisponibles.");
        setNotice(ui.historyStatus, "Observations indisponibles.");
      }
    } finally {
      ui.refresh.disabled = false;
      ui.project.disabled = state.filters.length === 0;
    }
  }

  function tokenCard(title, totals, notice) {
    const card = createTextElement("section", null, "token-card");
    card.append(createTextElement("h3", title), createTextElement("p", notice));
    addCounters(card, totals);
    return card;
  }

  function renderTokens(result) {
    const coverage = result.session;
    const sessionNotice = coverage
      ? formatCount(coverage.threads_with_snapshot) + " sur " + formatCount(coverage.known_threads) +
        " fils connus avec un instantané. La couverture se limite aux fils connus."
      : "Couverture de la session inconnue.";
    const summary = tokenCard("Jetons de la session", coverage?.totals, sessionNotice);
    summary.append(createTextElement("p", "Unités de télémétrie Codex, distinctes du quota ChatGPT."));
    ui.tokenSummary.replaceChildren(summary);
    if (result.agent) {
      const title = "Jetons du fil sélectionné";
      const notice = result.agent.thread ? "Instantané du " + dateLabel(result.agent.thread.observed_at) : "Aucun instantané disponible pour ce fil.";
      const agent = tokenCard(title, result.agent.thread, notice);
      agent.append(createTextElement("p", "Compteur total rapporté par SQLite · " + formatCount(result.agent.reported_tokens_used)));
      ui.tokenSummary.append(agent);
    }
  }

  function renderEvent(item, view) {
    const row = document.createElement("li");
    const when = view === "turns" ? item.ended_at ?? item.started_at : view === "tokens" ? item.observed_at : item.occurred_at;
    row.append(createTextElement("span", dateLabel(when), "history-time"));
    const description = createTextElement("div", null, "history-description");
    if (view === "turns") {
      const heading = document.createElement("h3");
      statusLabel(heading, item.status);
      description.append(heading);
      description.append(createTextElement("p", agentName(item.agent_id) + " · " + durationLabel(item.duration_ms)));
      if (item.native_id != null) description.append(createTextElement("p", "Tour " + item.native_id, "mono"));
    } else if (view === "communications") {
      description.append(createTextElement("h3", agentName(item.sender_agent_id) + " → " + agentName(item.recipient_agent_id)));
      const label = item.kind == null ? "Type inconnu" : eventLabels.get(item.kind) || item.kind;
      const trigger = item.trigger_turn == null ? "" : item.trigger_turn ? " · Déclenchement de tour" : " · Sans déclenchement de tour";
      description.append(createTextElement("p", label + trigger));
    } else if (view === "tokens") {
      const labels = new Map([["usage", "Réponse"], ["turn", "Tour"], ["thread", "Fil"]]);
      const id = item.scope === "usage" ? item.response_id : item.scope === "turn" ? item.turn_id : item.thread_id;
      description.append(createTextElement("h3", (labels.get(item.scope) || "Observation") + " · " + formatCount(item.total_tokens) +
        (item.total_tokens == null ? "" : " jetons")));
      if (id != null) description.append(createTextElement("p", id, "mono"));
      const details = document.createElement("details");
      details.append(createTextElement("summary", "Voir les compteurs"));
      addCounters(details, item);
      description.append(details);
    } else {
      description.append(createTextElement("h3", eventLabels.get(item.kind) || item.kind));
      const parts = [item.agent_id == null ? "Agent inconnu" : agentName(item.agent_id)];
      if (item.operation != null) parts.push(eventLabels.get(item.operation) || item.operation);
      if (item.status != null) parts.push(statuses.get(item.status) || item.status);
      if (item.model != null) parts.push(item.model);
      if (item.reasoning_effort != null) parts.push(item.reasoning_effort);
      description.append(createTextElement("p", parts.join(" · ")));
    }
    row.append(description);
    return row;
  }

  async function loadHistory(offset, {quiet = false, active = () => true} = {}) {
    const version = ++state.historyVersion;
    const view = state.view;
    const tokens = view === "tokens";
    const unassigned = view === "communications" && state.scope === "unassigned";
    const params = unassigned ? {unassigned: true} : {session_id: state.sessionId};
    if (!unassigned && state.scope === "agent") params.agent_id = state.agentId;

    ui.tokenScopeField.hidden = !tokens || !state.sessionId;
    ui.tokenSummary.hidden = !tokens || !state.sessionId;
    if (!quiet) {
      ui.historyCount.hidden = true;
      ui.historyList.replaceChildren();
      ui.pagination.hidden = true;
      state.offset = offset;
      state.nextOffset = null;
    }
    if (!state.sessionId && !unassigned) {
      setNotice(ui.historyStatus, "Sélectionnez une session pour consulter les observations.");
      return true;
    }

    if (!quiet) setNotice(ui.historyStatus, "Chargement des observations…");
    if (tokens && !quiet && offset === 0) {
      ui.tokenSummary.replaceChildren(createTextElement("p", "Chargement des compteurs…", "detail-note"));
    }
    try {
      const route = tokens ? "token-observations" : view;
      const pageRequest = request(route, {
        ...params, offset, limit: PAGE_SIZE, scope: tokens ? ui.tokenScope.value : null
      });
      const summaryRequest = tokens
        ? request("tokens", {session_id: state.sessionId, agent_id: state.agentId}).catch(() => null)
        : null;
      const [page, summary] = await Promise.all([pageRequest, summaryRequest]);
      if (!active()) return false;
      if (version !== state.historyVersion) return true;
      if (quiet && tokens && !summary) throw new Error("Compteurs indisponibles");
      if (quiet && offset > 0 && offset >= page.total) {
        return loadHistory(Math.max(0, Math.floor((page.total - 1) / PAGE_SIZE) * PAGE_SIZE), {quiet, active});
      }
      if (tokens) {
        if (summary) renderTokens(summary);
        else ui.tokenSummary.replaceChildren(createTextElement("p", "Compteurs indisponibles.", "empty is-error"));
      }
      ui.historyList.replaceChildren(...page.items.map((entry) => renderEvent(entry, view)));
      const emptyMessage = view === "communications" ? "Aucune communication observée pour ce périmètre." : "Aucune observation pour ce périmètre.";
      setNotice(ui.historyStatus, page.items.length ? "" : emptyMessage);
      ui.historyCount.textContent = formatCount(page.total);
      ui.historyCount.hidden = false;
      state.offset = offset;
      state.nextOffset = page.next_offset;
      ui.pagination.hidden = offset === 0 && page.next_offset == null;
      ui.previous.disabled = offset === 0;
      ui.next.disabled = page.next_offset == null;
      ui.pageInfo.textContent = page.items.length
        ? formatCount(offset + 1) + "–" + formatCount(offset + page.items.length) + " sur " + formatCount(page.total)
        : formatCount(page.total) + " observations";
      return !tokens || summary !== null;
    } catch {
      if (!active()) return false;
      if (quiet && version === state.historyVersion) throw new Error("Observations indisponibles");
      if (version === state.historyVersion) {
        setNotice(ui.historyStatus, "Impossible de charger les observations.", true);
        if (offset > 0) {
          ui.pagination.hidden = false;
          ui.previous.disabled = false;
          ui.next.disabled = true;
          ui.pageInfo.textContent = "";
        }
      }
      return false;
    }
  }

  ui.project.addEventListener("change", () => void selectProject(state.filters[ui.project.selectedIndex]));
  ui.session.addEventListener("change", () => void selectSession(state.sessions[ui.session.selectedIndex]?.id));
  ui.refresh.addEventListener("click", async () => {
    if (manual) return;
    manual = true;
    clearTimeout(timer);
    try {
      await pending;
      await loadCatalog(true);
      revision = null;
    } finally {
      manual = false;
      schedule(retry);
    }
  });
  ui.liveToggle.addEventListener("change", () => {
    liveStatus(ui.liveToggle.checked ? "Connexion…" : "En pause");
    schedule(0);
  });
  for (const button of ui.viewTabs) {
    button.addEventListener("click", () => {
      if (state.view === button.dataset.view) return;
      state.view = button.dataset.view;
      for (const tab of ui.viewTabs) tab.setAttribute("aria-pressed", String(tab === button));
      updateHistoryScope();
      void loadHistory(0);
    });
  }
  ui.historyScope.addEventListener("change", () => {
    state.scope = ui.historyScope.value;
    void loadHistory(0);
  });
  ui.tokenScope.addEventListener("change", () => void loadHistory(0));
  ui.previous.addEventListener("click", () => void loadHistory(Math.max(0, state.offset - PAGE_SIZE)));
  ui.next.addEventListener("click", () => {
    if (state.nextOffset != null) void loadHistory(state.nextOffset);
  });
  updateHistoryScope();
  if (ui.liveToggle.checked) schedule(0);
  else {
    liveStatus("En pause");
    void loadCatalog();
  }
}

if (typeof document !== "undefined") init();
