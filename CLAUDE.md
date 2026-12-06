# CAT2-048 — Telecom Alarm Storm Root-Cause Correlator

This file is the single source of truth for the project. Read it fully before every task.
If a task would change a contract defined here (schemas, MCP tool signatures, state fields),
update this file in the same change and say so.

## 1. Problem

One fibre cut can trigger hundreds of alarms across cells and overwhelm NOC engineers.
Existing tools filter alarms by severity, but they do not understand network topology.

**Goal:** collapse an alarm storm into ONE incident, using topology-based root-cause inference.
Each incident carries an estimated affected-subscriber count, opens a single ticket,
and is dispatched only after a NOC lead approves it.

**Expected outcome:** faster fault isolation and less alert fatigue.

## 2. Tech stack

| Part | Tool | Role |
|---|---|---|
| Language | Python 3.11+ | Everything |
| LLM | Google Gemini Flash (free tier) via `langchain-google-genai` (model in `config.MODEL`), created only in `common/llm.py:get_llm()` | Confirms incident type, writes the explanation |
| Orchestration | LangGraph | Pipelines, conditional routing, `interrupt()` for approval, SQLite checkpointer |
| Tools | `mcp` Python SDK (FastMCP), stdio transport | alarm-mcp, topology-mcp, ticket-mcp |
| MCP client | `langchain-mcp-adapters` (`MultiServerMCPClient`) | Agents call MCP tools |
| Topology | `networkx` over JSON files | Upstream paths, downstream sets |
| Storage | SQLite (stdlib `sqlite3`) | Alarm queue, tickets, checkpoints |
| UI | Streamlit | NOC dashboard |
| Tests | pytest | Unit tests + scenario evaluation |

Extra packages allowed: `langgraph-checkpoint-sqlite`, `pydantic`, `pandas`.
To change LLM provider, edit `get_llm()` in `common/llm.py` only (plus the key name in `config.py`); nothing else
imports a provider package.
Do not add any other dependency without asking.

## 3. Folder structure

```
alarm-storm-correlator/
├── CLAUDE.md
├── README.md
├── requirements.txt
├── .env                      # GOOGLE_API_KEY (never commit)
├── config.py
├── data/                     # generated files; git-ignored except .gitkeep
│   ├── topology_true.json    # real network (simulator + ground truth)
│   ├── topology.json         # inventory view served by topology-mcp (may have gaps)
│   ├── scenarios/            # ground-truth JSON per generated storm
│   ├── alarms.db
│   ├── tickets.db
│   ├── checkpoints.db
│   ├── users.json            # accounts (salted scrypt hashes) - not a database
│   ├── sessions.json         # remembered sign-ins (SHA-256 of tokens only)
│   ├── audit.jsonl           # append-only audit trail
│   └── eval/                 # evaluation outputs
├── simulator/
│   ├── topology_gen.py       # builds topology_true.json + topology.json
│   └── storm_gen.py          # generates alarm storms + ground truth
├── common/
│   ├── models.py             # pydantic models: Alarm, DedupAlarm, Incident, TicketRequest
│   ├── alarm_store.py        # SQLite access for alarms.db
│   ├── ticket_store.py       # SQLite access for tickets.db
│   ├── mcp_client.py         # MultiServerMCPClient setup + call_tool() helper
│   ├── llm.py                # get_llm(): the one place the chat model is created
│   ├── auth.py               # accounts, scrypt hashes, roles, remembered sessions (section 15)
│   ├── proc.py               # cross-platform pid check + inter-process FileLock
│   └── audit.py              # append-only audit trail (section 15)
├── mcp_servers/
│   ├── alarm_server.py
│   ├── topology_server.py
│   └── ticket_server.py
├── agents/
│   ├── deduplicator.py
│   ├── topology_reasoner.py
│   ├── impact_estimator.py
│   └── ticket_agent.py
├── graph/
│   ├── state.py
│   ├── batch_graph.py        # dedup -> reason -> spawn incidents
│   └── incident_graph.py     # route -> impact -> approval -> ticket
├── scripts/
│   ├── generate_data.py
│   ├── run_worker.py
│   ├── run_eval.py
│   ├── manage_users.py       # account CLI (add / passwd / role / disable / unlock / delete)
│   └── live_feed.py          # live mode: a new storm every N seconds
├── ui/
│   ├── app.py                # pages + sign-in gate
│   ├── auth_ui.py            # sign-in, first-run setup, password change, session cookie
│   ├── data.py, theme.py     # data access / design system
└── tests/
```

## 4. Configuration (`config.py`)

| Name | Default | Meaning |
|---|---|---|
| `MODEL` | `"gemini-3.5-flash"`; env `ACS_MODEL` | Gemini Flash model |
| `LLM_FALLBACK_MODEL` | `"gemini-3.5-flash-lite"`; env `ACS_FALLBACK_MODEL` | Used when `MODEL` fails (free-tier 503 overloads); `""` disables |
| `GOOGLE_API_KEY` | `""`; read from env or `.env` | Gemini API key (never hard-coded or committed) |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` / `LLM_MAX_CONCURRENCY` | 30 / 2 / 2 | Per-call timeout, retries, parallel reviews (free-tier rate limits). After a 503/429 from `MODEL`, `common/llm.py` skips it for `PRIMARY_COOLDOWN_SECONDS` (300) and calls the fallback directly |
| `USE_LLM` | `True`; read from env `USE_LLM` | `False` = template explanations, no API calls (tests use `False`) |
| `BATCH_WINDOW_SECONDS` | 60 | Alarm batch window |
| `PURITY_MIN` | 0.8 | Min purity for a root candidate |
| `PURITY_FLOOR` / `RELAXED_MIN_HITS` / `RELAXED_DOMINANCE` | 0.6 / 3 / 2.0 | Relaxed acceptance for storms with lost alarms (see 9.2) |
| `CONFIDENCE_THRESHOLD` | 0.6 | Below this, route to human triage |
| `TOPOLOGY_GAP_RATE` | 0.0; read from env | Fraction of nodes removed from `topology.json` |
| `TICKET_BUCKET_SECONDS` | 900 | Time bucket used in the idempotency key |
| `DECISION_SLA_MINUTES` | 15 | Pending incidents older than this (since `detected_at`) are shown as overdue |
| `MCP_TRANSPORT` | `"stdio"`; read from env | `"stdio"` = one subprocess per server; `"memory"` = same MCP protocol in-process (tests) |
| `configure(...)` | – | Repoints data dir / gap rate / LLM / transport at runtime (tests, eval); read settings as `config.NAME` |
| Paths | see folder structure | `TOPOLOGY_TRUE_FILE`, `TOPOLOGY_FILE`, `ALARMS_DB`, `TICKETS_DB`, `CHECKPOINT_DB`, `SCENARIO_DIR`, `EVAL_DIR` |

## 5. Network model

Directed tree, edges point **downstream** (parent → child):

```
CORE-0 ── AGG-a ── SPAN-a-x ── ACC-a-x ── CELL-a-x-c
```

| Type | Count (default) | ID pattern | Can raise alarms |
|---|---|---|---|
| core | 1 | `CORE-0` | yes |
| agg | 6 | `AGG-{a}` | yes |
| fibre_span | 4 per agg (24) | `SPAN-{a}-{x}` | **no** (passive fibre) |
| access | 1 per span (24) | `ACC-{a}-{x}` | yes |
| cell | 5 per access (120) | `CELL-{a}-{x}-{c}` | yes |

Node attributes: `id`, `type`, `site` (string), `subscribers` (int; cells only, random 500–3000, seeded),
`children_expected` (int; provisioned child count in the true network — the inventory keeps this record even
when a child record is missing, which is how an incomplete subtree is detected).

JSON format for both topology files:
```json
{"nodes": [{"id": "CELL-0-0-0", "type": "cell", "site": "S-0-0", "subscribers": 1840, "children_expected": 0}],
 "edges": [{"from": "ACC-0-0", "to": "CELL-0-0-0"}]}
```

**Topology gaps:** `topology.json` = the true network with `TOPOLOGY_GAP_RATE` of the non-core nodes
removed, together with their edges. This simulates an incomplete inventory. Generation is seeded and deterministic.

## 6. Alarm model

| Field | Type | Notes |
|---|---|---|
| `alarm_id` | str | `ALM-{uuid8}` |
| `ts` | str | ISO-8601 UTC |
| `node_id` | str | Reporting device |
| `alarm_type` | str | See below |
| `severity` | str | critical / major / minor / warning |
| `peer_node` | str or null | Far-end node for port/link alarms |
| `raw_text` | str | Vendor-style message |
| `state` | str | new / queued / processed |
| `batch_id` | str or null | Set when queued |

Alarm type groups:
- **SERVICE** (loss of service): `LOS`, `LINK_DOWN`, `CELL_DOWN`, `S1_LINK_FAIL`
- **LOCAL** (cause sits on the reporting node): `MAINS_FAIL`, `BATTERY_LOW`, `EQUIPMENT_FAIL`, `RADIO_FAIL`
- **INFO** (never used for inference): `HIGH_TEMP`, `HIGH_BER`

## 7. Storm scenarios (`simulator/storm_gen.py`)

| Scenario | Root | Alarms produced (true topology) |
|---|---|---|
| `fibre_cut` | a SPAN | parent AGG: `LINK_DOWN` with `peer_node` = the ACC; ACC: `LOS`; every CELL below: `CELL_DOWN` + `S1_LINK_FAIL` |
| `power_outage` | an ACC | ACC: `MAINS_FAIL`, then `BATTERY_LOW`, then `LINK_DOWN`; parent AGG: `LINK_DOWN` with `peer_node` = the ACC; cells: `CELL_DOWN` |
| `equipment_failure` | an AGG | AGG: `EQUIPMENT_FAIL`; every ACC below: `LOS`; every CELL below: `CELL_DOWN` |
| `single_cell` | a CELL | CELL: `RADIO_FAIL` + `CELL_DOWN` |
| `noise_only` | none | a few random `HIGH_TEMP`/`HIGH_BER` and isolated `CELL_DOWN` |

Every storm:
- Spreads alarm times over 0–90 s.
- Repeats each alarm 1–6 times, and makes about 10% of keys flap (≥3 repeats).
- Adds 0–4 unrelated noise alarms.
- Is seeded.
- Optional `alarm_loss` (0–1, default 0; CLI `--alarm-loss`): each alarm key (all its repeats) is lost with that
  probability, simulating dropped traps / suppressed reports. Drawn from a separate seeded stream, so 0 reproduces
  the original storms exactly. Ground truth adds `alarm_loss` and `lost_alarm_keys`. The dashboard simulator and
  demo scripts default to 10%; the evaluation defaults to 0 (`run_eval --alarm-loss` to change it).

Ground truth goes to `data/scenarios/{scenario_id}.json`:
`scenario_id, scenario, root_node, incident_type, true_affected_subscribers, alarm_count, start_ts`.

## 8. MCP tool contracts

All tools return JSON-serialisable dicts. Servers run over stdio: `python -m mcp_servers.<name>`.

**alarm-mcp** (`alarm_server.py`)
- `get_alarms(since: str, until: str, state: str | None = None, limit: int = 5000) -> {"alarms": [Alarm...], "count": int}`

**topology-mcp** (`topology_server.py`, reads `topology.json` only; reloads when the file changes)
- `get_upstream_nodes(node_id: str) -> {"node_id", "known": bool, "path": [ids from parent up to core], "complete": bool, "gap_at": str | None, "type", "inferred_path", "missing"}`
  - `known=false` if the node is not in the inventory. `complete=false` if the path does not reach `CORE-0`.
  - `path` holds inventory ancestors only and stops at the first gap. `gap_at` = the first id where the inventory chain breaks (the node itself when unknown, otherwise the missing/unlinked parent).
  - Extensions: `type` (inventory type, or inferred from the id prefix when unknown); `inferred_path` = the full chain to core, bridged past gaps with the device naming convention (`CELL-a-x-c → ACC-a-x → SPAN-a-x → AGG-a → CORE-0`); `missing` = ids in `inferred_path` with no inventory record.
- `get_subscribers_on_node(node_id: str) -> {"node_id", "known": bool, "subscribers": int, "cells": int, "complete": bool, "missing_children"}`
  - Sums `subscribers` of all cells downstream. `complete=false` if the node is unknown or its subtree is missing nodes the inventory should have (a node with fewer child records than `children_expected`; listed in `missing_children`).
- `get_downstream_nodes(node_id: str) -> {"node_id", "known": bool, "type", "nodes": [{"id","type","parent"}...]}` (helper for the reasoner and the UI)

**ticket-mcp** (`ticket_server.py`)
- `create_ticket(idempotency_key: str, title: str, root_node: str, incident_type: str, priority: str, affected_subscribers: int, confidence: float, dispatch_team: str, dispatch_status: str, alarm_ids: list[str], summary: str, approved_by: str | None = None) -> {"ticket_id": str, "created": bool}`
  - `idempotency_key` is UNIQUE in `tickets.db`. A repeated key returns the existing `ticket_id` with `created=false` and changes nothing.
  - `approved_by` (optional extension) records the approver for the audit trail.
- `get_ticket(ticket_id: str) -> {"found", "ticket"}`, `list_tickets(status: str | None = None) -> {"tickets", "count"}`, `update_ticket_status(ticket_id: str, status: str, approved_by: str | None = None)`
  - Ticket `status` starts equal to `dispatch_status`; lifecycle values: `awaiting_bulk_approval`, `dispatched`, `rejected`, `resolved`.

## 9. Agents

### 9.1 Alarm Deduplicator (pure Python, no LLM)
- Dedup key = `(node_id, alarm_type, peer_node)`.
- Output `DedupAlarm`: key fields, `first_ts`, `last_ts`, `count`, `flapping` (count ≥ 3), `alarm_ids` (all raw ids).
- INFO alarms are kept separately (`info_alarms`) and never feed root-cause inference.

### 9.2 Topology Reasoner (algorithm + LLM)
Input: deduped SERVICE + LOCAL alarms. Topology comes ONLY from topology-mcp.

1. `affected` = set of node_ids with SERVICE or LOCAL alarms; `local` = node_ids with LOCAL alarms.
2. For each affected node, call `get_upstream_nodes`. Record unknown nodes and incomplete paths.
3. Greedy set cover over the `remaining` affected nodes, repeated until none are left:
   - Candidates = every remaining node plus all its known ancestors.
   - For a candidate `c`: `hit = remaining ∩ subtree(c)` and `capable` = alarm-capable nodes in `subtree(c)` (excludes fibre_span).
     `purity = |hit| / |capable|`. Discard candidates with `purity < PURITY_MIN`, except (lost-alarm tolerance):
     a candidate with `PURITY_FLOOR ≤ purity < PURITY_MIN` and `|hit| ≥ RELAXED_MIN_HITS` is kept as *relaxed*, and
     wins only if it explains at least `RELAXED_DOMINANCE ×` the hits of the best strict candidate. Its lower purity
     carries into the confidence, and a concern names how many devices stayed silent.
   - Pick the best candidate using the sort key `(|hit|, c in local, -depth(c))`:
     most alarms explained first, then a node with its own LOCAL alarm, then the one **closest to core**.
   - The incident root is that candidate. Remove `hit` from `remaining`.
   - **Peer absorption:** a remaining alarm whose `peer_node` lies in `subtree(root)` joins this incident as upstream-side evidence.
   - An unknown node (not in the inventory) becomes its own candidate with purity 1. Refinement: if that unknown
     node carries its own LOCAL alarm (it is plausibly the cause) its hit also covers the alarmed devices linked
     below it via `inferred_path`; otherwise its hit is just itself.
   - Gap bridging: ancestors past an inventory gap are read from `inferred_path`, but ids in `missing` are never
     ancestor candidates. `subtree(c)` = inventory descendants of `c` + alarmed orphans linked below `c` by inference.
   - If no candidate reaches `PURITY_MIN`, the most upstream remaining node becomes a root on its own with its
     honest (low) purity, so it goes to human triage.
   - **Common-upstream check:** if ≥2 non-`single_site` incidents in one batch sit under the same branch (the
     ancestor directly below core), or ≥2 `single_site` incidents share the same parent, set `needs_triage=True` on
     each, add `"possible common upstream cause at <node>"` to `triage_flags` and explain in `concerns`. (Typical
     cause: an upstream fault whose own alarm was lost, which looks like several smaller faults.)
4. Incident type (rules):
   - root type `fibre_span` → `fibre_cut`
   - root has `MAINS_FAIL`/`BATTERY_LOW` → `power`
   - root has `EQUIPMENT_FAIL` and is agg/access/core → `equipment`
   - root type `cell` → `single_site`
   - anything else → `unknown`
5. Confidence = `purity × evidence × completeness`, clipped to [0, 1]:
   - `evidence` = 1.0 if the type has its confirming signal, else 0.8. The signals are: fibre_cut = an absorbed peer alarm; power = MAINS_FAIL; equipment = EQUIPMENT_FAIL; single_site = RADIO_FAIL or exactly one affected node.
   - `completeness` = `1 − 0.5 × (share of the incident's nodes that are unknown or have complete=false)`.
6. LLM step (only when `USE_LLM`): send the computed facts (root, type, hit nodes, alarm types, confidence, gaps) and get structured output `{agrees: bool, incident_type, summary (≤ 3 sentences), concerns: [str]}`.
   - If `agrees=false`: set `needs_triage=True`, add a `triage_flags` entry and put the reason in `concerns`.
   - The LLM never changes the numbers.
   - When `USE_LLM` is False: a template summary, `agrees=True`.

Output: list of `Incident` objects:
`incident_id, batch_id, root_node, incident_type, alarm_ids, nodes, purity, confidence, gaps, summary, concerns, needs_triage, window_start, window_end`.
Explanatory extras (optional fields): `root_type, root_known, hit_nodes, absorbed_alarm_ids, alarm_types, evidence, completeness, llm_agrees, llm_incident_type, triage_flags` (why `needs_triage` was set), `detected_at` (wall-clock UTC time the reasoner produced the incident; starts the decision SLA timer), and the impact fields `affected_subscribers, affected_cells, impact_complete, priority`.
The LLM step uses `get_structured_llm(LLMReview)` from `common/llm.py` (JSON-schema structured output, with the fallback model). Without `GOOGLE_API_KEY` the template path is used and a warning is logged; an API failure keeps the computed result and adds a concern.

### 9.3 Impact Estimator (pure Python)
- Calls `get_subscribers_on_node(root)` and sets `affected_subscribers`, `affected_cells` and `impact_complete`.
- If incomplete, also adds subscribers of alarmed devices that were linked to the incident by inference (orphans
  not reachable under the root in the inventory), and marks the figure as a lower bound in the summary.
- Priority: P1 if subscribers ≥ 10000 or type is `equipment` at an agg; P2 if ≥ 2000; else P3.

### 9.4 Ticket Agent (pure Python)
- `idempotency_key = sha256(f"{root_node}|{incident_type}|{bucket}")[:16]`, where `bucket = int(window_start_epoch // TICKET_BUCKET_SECONDS)`.
- Dispatch team: fibre_cut → `fibre_field_crew`, power → `power_field_tech`, equipment → `equipment_vendor_support`, single_site → `remote_noc_l1`, unknown → `noc_triage`.
- Calls `create_ticket` after approval (see 10.2).

## 10. Orchestration

### 10.1 Batch graph (`graph/batch_graph.py`): one run per batch, `thread_id = batch_id`
`load_batch → deduplicate → reason → spawn_incidents → END`
- `spawn_incidents` starts one incident-graph run per incident, with `thread_id = idempotency_key`.
- If a thread with that id already exists, it is not started again. This is what makes batch replay safe.

- `spawn_incidents` runs child invocations on a separate worker thread so LangGraph does not nest them as subgraphs.
- State (`graph/state.py`): `BatchState{batch_id, window_start, window_end, alarms, dedup, info_alarms, incidents, spawned, stats}`.

### 10.2 Incident graph (`graph/incident_graph.py`): conditional routing by incident type
```
route ─┬─ single_site ───────────────────────────────► ticket (dispatch_status="awaiting_bulk_approval", priority P3)
       ├─ fibre_cut|power|equipment ─► impact ─► approval ─► ticket
       └─ unknown OR needs_triage OR confidence < CONFIDENCE_THRESHOLD ─► impact ─► triage_approval ─► ticket | triage_closed ─► END
```
- Triage is checked first. The triage path also runs `impact`, so the triage card shows subscribers; a triage reject
  goes through `triage_closed` (sets `outcome="closed_no_ticket"`) to END with no ticket.
- State: `IncidentState{incident, idempotency_key, route, impact, decision, ticket, outcome}`.
- Helpers: `list_pending_approvals()`, `resume_incident(thread_id, decision)`, `start_incident(inc)`, `list_incidents()`.
- `approval` and `triage_approval` call `interrupt()` with the incident card payload.
- Resume value: `{"decision": "approve"|"reject"|"edit", "incident_type"?, "dispatch_team"?, "approver": str, "note"?: str}`.
  - **approve** → ticket with `dispatch_status="dispatched"`.
  - **edit** → apply the edits, then ticket with `dispatch_status="dispatched"`.
  - **reject** → ticket with `dispatch_status="rejected"` (kept for audit).
  - **triage reject** → END with no ticket.
- Checkpointer: `SqliteSaver` on `CHECKPOINT_DB`, so a paused run survives a restart.

## 11. Controls (Modules 4–7)

| Control | Where implemented |
|---|---|
| NOC lead approves dispatch | `interrupt()` in incident graph + Approve/Reject/Edit in UI |
| Alarm streams processed as queued batches | `run_worker.py` holds an inter-process lock (`data/worker.lock`, `common/proc.FileLock`) so only one worker (CLI, dashboard or live feed) processes at a time; it groups `new` alarms into session windows (a batch opens at the first new alarm and closes after `BATCH_WINDOW_SECONDS` of silence, capped at 5× that span, so a 90 s storm is not split), marks them `queued`, runs the batch graph, then marks them `processed`; batches left `queued` by a crash are recovered |
| Ticket creation idempotent | UNIQUE `idempotency_key` in tickets.db + `thread_id = idempotency_key` |
| Topology gaps lower confidence | `completeness` factor in 9.2 + `impact_complete` flag + gaps shown in UI and ticket summary |

## 12. Evaluation (`scripts/run_eval.py`)

Runs N seeded scenarios (default 30, mixed types) at gap rates 0.0, 0.1 and 0.25 with `USE_LLM=False`. Then:
- Writes `data/eval/results.csv` (one row per scenario) and `data/eval/report.md`.
- Metrics: root-cause top-1 accuracy, incident-type accuracy, compression ratio (raw alarms / incidents), subscriber estimate mean abs % error, duplicate tickets after replaying every batch (must be 0), mean confidence when correct vs wrong.
- Baseline (severity filter): count critical alarms shown to the engineer, and compare that with incidents created.
- Safety metric `wrong_not_triaged`: wrong root causes that did NOT go to human triage (should be 0).

## 13. Conventions

- Type hints everywhere. Pydantic models in `common/models.py` for anything that crosses a boundary.
- All randomness takes a `seed` argument.
- No network calls in tests: tests set `USE_LLM=False` and `ACS_NO_DOTENV=1` (the developer's `.env` and its keys are never read).
- Never use `os.kill(pid, 0)` to test a process: on Windows it terminates it. Use `common.proc.pid_alive()`.
- Agents get topology/alarms/tickets ONLY through MCP tools (via `common/mcp_client.py`). The simulator and stores may use files directly.
- Logging with `logging`, not print (except CLI scripts).
- After each task: run `pytest -q` and report the result.

## 14. Commands

```bash
python -m scripts.generate_data --seed 42 --scenarios 5     # topology + storms into alarms.db
python -m scripts.run_worker --once                          # process all queued windows
python -m scripts.run_worker --replay <batch_id>             # replay one batch (idempotency check)
python -m scripts.smoke_mcp                                  # MCP wiring smoke test (stdio)
python -m scripts.draw_graphs                                # graph diagrams into data/graphs/
streamlit run ui/app.py                                      # NOC dashboard
python -m scripts.run_eval --n 30                            # evaluation report
python -m scripts.manage_users add alice --role admin        # accounts (or first-run setup in the UI)
python -m scripts.live_feed --interval 45                    # live storm feed (also startable from the UI)
pytest -q
node tests/e2e/dashboard.e2e.js <dir>                        # browser walkthrough (empty users.json, app on :8501)
```

## 15. Authentication, roles and audit

| Item | Contract |
|---|---|
| Accounts | `data/users.json` (not a database), written atomically, mode 0600 on POSIX. Passwords stored only as `scrypt$N$r$p$salt$hash` (stdlib `hashlib.scrypt`, N=2^14, r=8, p=1, 16-byte salt). |
| First run | No accounts → the UI shows "Create the administrator"; or `python -m scripts.manage_users add <u> --role admin`. |
| Password policy | ≥ `PASSWORD_MIN_LENGTH` (8), a letter and a digit, must not contain the username. Admin-created accounts get a one-time temporary password and `must_change_password=True`. |
| Sign-in | Generic failure message; unknown users cost the same hash time; `LOGIN_MAX_ATTEMPTS` (5) failures lock the account for `LOGIN_LOCK_MINUTES` (5). Disabled accounts cannot sign in; the last active admin cannot be demoted, disabled or deleted. |
| Sessions | Survive refresh / new tab: a random token in cookie `stormlens_session` (SameSite=Strict, Secure on HTTPS); `data/sessions.json` stores only its SHA-256. Expire after `SESSION_IDLE_MINUTES` (60) idle or `SESSION_MAX_HOURS` (12); revoked on sign-out, account disable/delete and admin password reset. |
| Roles | `admin` (everything + Users page + reset), `lead` (approve / reject / edit, bulk-approve, resolve, run eval, audit, live mode), `operator` (view, generate storms, process queue). `common.auth.PERMISSIONS` is the single source; the UI disables actions the role lacks. |
| Identity | Decisions and tickets are signed by the signed-in user as `"<display name> (<username>)"` (no free-text approver). A **reject requires a reason** (≥ 5 characters), stored as the decision note, on the ticket and in the audit details. A decision on an incident someone else already decided is reported as `already_decided`, not an error. |
| System status | Page for `view_system` (admin, lead): live checks of the three MCP servers, LLM, live feed and worker queue (deliberately disabled parts show "Off", not a fault), an LLM test button (audited `llm_test`), storage, versions, read-only config and CSV exports (audited `export`). |
| SLA | Pending cards show time since `detected_at`; overview shows mean time to decide (detection → first decision in the audit log) and overdue count. |
| Audit | `data/audit.jsonl`, one JSON object per line `{ts, actor, action, target, outcome, details}`, append-only; actions listed in `common.audit.ACTIONS` (sign-ins incl. failures, decisions, bulk approvals, ticket changes, storms, resets, evaluation, live feed, user management, exports). Viewable/exportable by leads and admins. |
| Live mode | `scripts/live_feed.py` writes `data/live_feed.pid`, injects a weighted-random storm every `LIVE_FEED_INTERVAL_SECONDS` and runs the worker; the UI auto-refreshes when the data files change. |
