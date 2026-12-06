# StormLens NOC — Complete Project Guide

**CAT2-048 · Telecom Alarm Storm Root-Cause Correlator**

This guide explains what the project does, how data flows through it from the first alarm to the dispatched
ticket, how the root-cause algorithm decides, and what every file in the repository is for. It is written for
someone presenting, maintaining or extending the project.

| | |
|---|---|
| **Language** | Python 3.11+ (3.12 recommended) |
| **Size** | ~10,000 lines across 72 files; 112 automated tests + a 32-check browser walkthrough |
| **Contract** | `CLAUDE.md` is the single source of truth for schemas, tool signatures and rules |
| **Quick start** | `README.md` → *Setup* and *Run the demo* |

---

## Contents

1. [The problem and the idea](#1-the-problem-and-the-idea)
2. [What the system does, in one picture](#2-what-the-system-does-in-one-picture)
3. [The simulated network](#3-the-simulated-network)
4. [End-to-end workflow: the life of an alarm storm](#4-end-to-end-workflow-the-life-of-an-alarm-storm)
5. [Worked example with real numbers](#5-worked-example-with-real-numbers)
6. [How the root-cause algorithm decides](#6-how-the-root-cause-algorithm-decides)
7. [The four agents](#7-the-four-agents)
8. [MCP: how agents reach data](#8-mcp-how-agents-reach-data)
9. [LangGraph: the two pipelines](#9-langgraph-the-two-pipelines)
10. [The dashboard, sign-in and roles](#10-the-dashboard-sign-in-and-roles)
11. [Where data lives](#11-where-data-lives)
12. [File-by-file reference](#12-file-by-file-reference)
13. [Configuration reference](#13-configuration-reference)
14. [Testing and evaluation](#14-testing-and-evaluation)
15. [Commands cheat sheet](#15-commands-cheat-sheet)
16. [Glossary](#16-glossary)
17. [Troubleshooting](#17-troubleshooting)

---

## 1. The problem and the idea

When a single fibre cable is cut, every device behind it loses service at once. The access node reports loss
of signal, every radio cell reports "cell down" and "S1 link failure", the aggregation router reports a link
down, and many of those alarms repeat or flap. **One physical fault becomes dozens to hundreds of alarms**,
almost all marked *critical*. A severity filter does not help: it simply shows the engineer every critical
alarm.

**The idea:** use the network **topology** (which device hangs below which) to find the *single* upstream
point that best explains all the alarms, and present the engineer with **one incident** instead:

* the **root cause** (e.g. fibre span `SPAN-3-1`),
* the **incident type** (fibre cut, power, equipment, single site, unknown),
* the **estimated subscribers affected**,
* a **confidence** score with its reasons,
* a plain-English **explanation** written by an LLM (Google Gemini),
* and **one ticket**, created only after a **NOC lead approves** it.

**Measured outcome** (30 seeded storms, complete inventory): 100% root-cause accuracy, 1,153 raw alarms
collapsed into 51 incident cards (**22.6× compression**), 928 critical alarms a severity filter would show
versus 51 cards (**−94.5%**), and **0 duplicate tickets** when every batch is replayed.

---

## 2. What the system does, in one picture

```
 ┌──────────────────┐   new alarms    ┌──────────────────┐
 │ Storm simulator  │ ──────────────▶ │   alarms.db      │  (SQLite queue: new → queued → processed)
 │ (or live feed)   │                 └────────┬─────────┘
 └──────────────────┘                          │ run_worker groups alarms into batches
                                               ▼
 ┌──────────────────────── BATCH GRAPH (one run per batch) ─────────────────────────┐
 │  load_batch ──▶ deduplicate ──▶ reason ──────────────────▶ spawn_incidents      │
 │  (alarm-mcp)    (Deduplicator)  (Topology Reasoner +           (one incident    │
 │                                  topology-mcp + Gemini)         thread each)    │
 └──────────────────────────────────────────────────────────────────┬───────────────┘
                                                                    ▼
 ┌──────────────────────── INCIDENT GRAPH (one run per incident) ───────────────────┐
 │  route ──┬─ single_site ─────────────────────────────────────────▶ ticket       │
 │          ├─ fibre_cut / power / equipment ─▶ impact ─▶ approval ─▶ ticket       │
 │          └─ unknown / low confidence / LLM disagrees ─▶ impact ─▶ triage ─▶      │
 │                                                     ticket  or  closed (no ticket)│
 │  approval and triage PAUSE here (LangGraph interrupt) until a NOC lead decides   │
 └──────────────────────────────────────────────────────────────────┬───────────────┘
                                                                    ▼
                         ┌──────────────────────────┐      ┌──────────────────┐
  NOC lead in the ──────▶│ Streamlit dashboard      │─────▶│ tickets.db       │
  dashboard              │ Approve / Reject / Edit  │      │ (via ticket-mcp) │
                         └──────────────────────────┘      └──────────────────┘
                                     │ every action
                                     ▼
                               audit.jsonl (append-only)
```

Three small **MCP servers** sit between the agents and the data: **alarm-mcp** (read alarms),
**topology-mcp** (read the network inventory) and **ticket-mcp** (create and update tickets). Agents never
open files or databases themselves; they call these tools.

---

## 3. The simulated network

The network is a tree. Edges point **downstream** (parent → child):

```
CORE-0 ── AGG-a ── SPAN-a-x ── ACC-a-x ── CELL-a-x-c
 core     aggregation  fibre span   access node   radio cell
          router       (passive)
```

| Type | Count | ID pattern | Raises alarms? | Notes |
|---|---|---|---|---|
| core | 1 | `CORE-0` | yes | top of the tree |
| agg | 6 | `AGG-{a}` | yes | aggregation routers |
| fibre_span | 24 (4 per AGG) | `SPAN-{a}-{x}` | **no** | passive glass, cannot report anything |
| access | 24 (1 per span) | `ACC-{a}-{x}` | yes | access nodes |
| cell | 120 (5 per ACC) | `CELL-{a}-{x}-{c}` | yes | each has 500–3,000 subscribers |

Total: **175 nodes**. Two files describe it:

* `data/topology_true.json` — the **real** network (used only by the simulator and for ground truth).
* `data/topology.json` — the **inventory** the operator *believes* exists. With `TOPOLOGY_GAP_RATE > 0` a
  share of records is deliberately missing, just like a real, out-of-date inventory. **The agents only ever see
  this file** (through topology-mcp).

Each node in the inventory also keeps `children_expected` (how many children were provisioned). That is how the
system can tell "this subtree is missing records" even though the missing records themselves are gone.

### Storm scenarios

| Scenario | Root | Alarms produced |
|---|---|---|
| `fibre_cut` | a SPAN | parent AGG: `LINK_DOWN` (peer = the ACC) · ACC: `LOS` · every cell: `CELL_DOWN` + `S1_LINK_FAIL` |
| `power_outage` | an ACC | ACC: `MAINS_FAIL`, `BATTERY_LOW`, `LINK_DOWN` · parent AGG: `LINK_DOWN` · cells: `CELL_DOWN` |
| `equipment_failure` | an AGG | AGG: `EQUIPMENT_FAIL` · every ACC below: `LOS` · every cell below: `CELL_DOWN` |
| `single_cell` | a CELL | `RADIO_FAIL` + `CELL_DOWN` |
| `noise_only` | none | a few `HIGH_TEMP` / `HIGH_BER` and isolated `CELL_DOWN` |

Every storm is realistic and reproducible: alarm times spread over 0–90 s; each alarm repeats 1–6 times;
about 10% of alarm keys "flap" (≥3 repeats); 0–4 unrelated noise alarms are added; an optional **missed-alarm
rate** drops some alarms entirely (real networks lose SNMP traps); everything is driven by a `seed`. A
ground-truth JSON is written for each storm so the evaluation can score the answers.

### Alarm groups

| Group | Types | Used for root cause? |
|---|---|---|
| **SERVICE** (loss of service) | `LOS`, `LINK_DOWN`, `CELL_DOWN`, `S1_LINK_FAIL` | yes |
| **LOCAL** (cause is on this device) | `MAINS_FAIL`, `BATTERY_LOW`, `EQUIPMENT_FAIL`, `RADIO_FAIL` | yes, and they are strong evidence |
| **INFO** | `HIGH_TEMP`, `HIGH_BER` | **never** — kept aside |

---

## 4. End-to-end workflow: the life of an alarm storm

### Step 1 — Alarms arrive
`scripts/generate_data.py` (or the dashboard's **Generate new storm**, or the **live feed**) builds the topology
if needed, generates a storm with `simulator/storm_gen.py`, and inserts every alarm into `alarms.db` with
`state = "new"`.

### Step 2 — The worker forms batches
`scripts/run_worker.py` reads all `new` alarms in time order and groups them into **session windows**: a batch
opens at the first alarm and closes after `BATCH_WINDOW_SECONDS` (60 s) of silence, capped at 5× that span. A
storm that trickles in over 90 seconds therefore stays in **one** batch instead of being cut in half by a clock
boundary. Each batch gets `batch_id` = the timestamp of its first alarm; its alarms are marked `queued`.

### Step 3 — The batch graph runs (`graph/batch_graph.py`, thread id = batch id)
1. **load_batch** — fetches the batch's alarms through **alarm-mcp** `get_alarms`.
2. **deduplicate** — the **Deduplicator** collapses repeats by `(device, alarm type, peer)` and puts INFO alarms
   aside. 34 raw alarms typically become ~12 unique keys.
3. **reason** — the **Topology Reasoner** asks **topology-mcp** for each alarmed device's path to the core and
   subtree, runs the set-cover algorithm (section 6), classifies each incident, computes confidence, and (if
   enabled) asks **Gemini** to review the facts and write the explanation.
4. **spawn_incidents** — for every incident computes its **idempotency key**
   (`sha256(root | type | 15-minute bucket)`) and starts one **incident graph** run with that key as its thread
   id — **unless a thread with that key already exists**. That single rule is what makes replays and repeated
   storms safe: the same fault in the same 15 minutes can never open a second ticket.

The worker then marks the batch's alarms `processed`.

### Step 4 — The incident graph routes each incident (`graph/incident_graph.py`)
* **route** decides the path. Triage wins first: type `unknown`, LLM disagreement, a "possible common upstream
  cause" flag, or confidence below 0.6 → **triage**. Otherwise `single_site` → straight to **ticket** (P3,
  `awaiting_bulk_approval`). Everything else → **approval**.
* **impact** — the **Impact Estimator** asks topology-mcp for the subscribers below the root, marks the figure as
  a *lower bound* if the inventory is incomplete, and sets the priority (P1 / P2 / P3).
* **approval** / **triage_approval** — call LangGraph `interrupt()` with an **incident card**. The run **pauses**
  and is saved in `checkpoints.db`; it survives restarts.

### Step 5 — A NOC lead decides in the dashboard
The **Pending approvals** page lists every paused card. A lead (or admin) clicks:

| Decision | Result |
|---|---|
| **Approve** | ticket created with `dispatch_status = dispatched` |
| **Edit & approve** | type and/or team changed, then dispatched |
| **Reject** | approval path: ticket kept with `rejected` (audit); triage path: closed, **no** ticket |

The dashboard resumes the paused run with `Command(resume={decision, approver, ...})`. The approver is the
**signed-in user** (e.g. `Leo Lead (leo)`), not a free-text field.

### Step 6 — The ticket is created
The **Ticket Agent** builds the ticket (title, priority, team, subscribers, summary with gaps and concerns,
approver) and calls **ticket-mcp** `create_ticket`. The database's UNIQUE `idempotency_key` guarantees one
ticket per incident even if something is retried.

### Step 7 — Everything is recorded
Sign-ins, failed sign-ins, decisions, bulk approvals, ticket status changes, storms, resets, live-feed
start/stop, user changes and exports are appended to `data/audit.jsonl`.

---

## 5. Worked example with real numbers

This is exactly what `scripts/demo.sh` produces (seed 42, one fibre cut, 2 noise alarms, 10% missed alarms).

**Ground truth:** fibre cut at `SPAN-3-1`, 8,088 subscribers. Two alarm keys were "lost" by the simulator:
`ACC-3-1:LOS` and `CELL-3-1-1:S1_LINK_FAIL`.

| Stage | Result |
|---|---|
| Raw alarms in the batch | **34** (23 critical) |
| After de-duplication | **12** unique keys (11 SERVICE/LOCAL + 1 INFO kept aside) |
| Incidents | **2** |

**Incident 1 — the fibre cut**

* Alarmed devices: `AGG-3` (`LINK_DOWN`, peer `ACC-3-1`) and cells `CELL-3-1-0 … -4`. The access node
  `ACC-3-1` is **silent** (its `LOS` was lost).
* Candidates include `SPAN-3-1` and `ACC-3-1`. Both have the same subtree of alarm-capable devices
  (1 ACC + 5 cells = 6) and explain the same 5 cells, so **purity = 5/6 = 0.83** (≥ 0.80, accepted).
* Tie-break: neither has its own LOCAL alarm, so the one **closest to the core** wins → **`SPAN-3-1`**.
* **Peer absorption:** `AGG-3`'s `LINK_DOWN` points at `ACC-3-1`, which is inside `SPAN-3-1`'s subtree, so it
  joins the incident as upstream evidence (6 raw repeats).
* Type: root is a fibre span → **`fibre_cut`**. Evidence: an absorbed peer alarm exists → **1.0**. Inventory
  complete → completeness **1.0**.
* **Confidence = 0.83 × 1.0 × 1.0 = 83%** — above 0.6, so it goes to **approval**. The silent access node is
  what pulls confidence below 100%. (A purity of 0.83 still meets the strict 0.80 bar, so no "devices stayed
  silent" concern is added; that concern appears only for relaxed candidates between 0.60 and 0.80.)
* Impact: 8,088 subscribers on 5 cells → **P2** (≥ 2,000). Team: `fibre_field_crew`.
* 32 raw alarms collapsed into this one card.

**Incident 2 — a noise cell** (`CELL-5-1-3`, one `CELL_DOWN`): single site, confidence 100%, ticket created
immediately as **P3 awaiting bulk approval** for `remote_noc_l1`.

---

## 6. How the root-cause algorithm decides

Implemented in `agents/topology_reasoner.py` → `infer_incidents()`. It is deterministic and testable; topology
comes only from topology-mcp.

**1. Collect.** `affected` = devices with SERVICE or LOCAL alarms; `local` = devices with LOCAL alarms.

**2. Look up.** For each affected device: `get_upstream_nodes` (path to core). If the inventory chain is broken,
`inferred_path` bridges the gap using the naming convention (`CELL-a-x-c → ACC-a-x → SPAN-a-x → AGG-a`).

**3. Greedy set cover** — repeat until every alarmed device is explained:

* **Candidates** = each remaining device plus its *known* ancestors (devices missing from the inventory are never
  ancestor candidates).
* For a candidate `c`: `hit` = remaining alarmed devices in `subtree(c)`; `capable` = alarm-capable devices in
  `subtree(c)` (fibre spans excluded); **`purity = |hit| / |capable|`**.
* Keep candidates with purity ≥ **0.80**. *Lost-alarm tolerance:* a candidate with purity 0.60–0.80 that explains
  ≥ 3 devices is kept as "relaxed" and wins only if it explains at least **2×** as many devices as the best fully
  pure candidate (so a storm with a few silent devices stays one incident instead of fragmenting).
* Choose by **(most devices explained, has its own LOCAL alarm, closest to core)**.
* **Peer absorption:** remaining alarms whose `peer_node` lies inside the chosen root's subtree join the incident.
* Unknown devices (not in the inventory) are their own candidates with purity 1; if they carry a LOCAL alarm they
  also cover the orphaned devices linked below them.
* If nothing qualifies, the most upstream device becomes a root on its own with its honest (low) purity →
  triage.

**4. Classify.**

| Rule (first match) | Type |
|---|---|
| root is a fibre span | `fibre_cut` |
| root has `MAINS_FAIL` or `BATTERY_LOW` | `power` |
| root has `EQUIPMENT_FAIL` and is agg/access/core | `equipment` |
| root is a cell | `single_site` |
| otherwise | `unknown` |

**5. Confidence = purity × evidence × completeness** (clipped to 0–1).

* **evidence** = 1.0 if the type's confirming signal is present, else 0.8 (fibre cut: an absorbed peer alarm;
  power: `MAINS_FAIL`; equipment: `EQUIPMENT_FAIL`; single site: `RADIO_FAIL` or exactly one affected device).
* **completeness** = 1 − 0.5 × (share of the incident's devices that are missing from, or not fully linked in,
  the inventory).

**6. Common-upstream check.** Several simultaneous multi-device incidents under the same aggregation branch, or
several "single-site" cells under the same parent, rarely have independent causes — more likely one upstream fault
whose own alarm was lost. They are flagged `needs_triage` with the suspected node named.

**7. LLM review** (only when enabled). Gemini receives the computed facts and returns structured output
`{agrees, incident_type, summary (≤ 3 sentences), concerns}`. It **never changes numbers**; if it disagrees, the
incident goes to triage. Without a key, or if the API fails, a template summary is used and a concern is added.

---

## 7. The four agents

| Agent | File | Input → output | Uses |
|---|---|---|---|
| **Alarm Deduplicator** | `agents/deduplicator.py` | raw alarms → `DedupAlarm`s (count, first/last time, flapping) + INFO alarms | pure Python |
| **Topology Reasoner** | `agents/topology_reasoner.py` | deduplicated alarms → `Incident`s (root, type, purity, confidence, gaps, summary, concerns) | topology-mcp, Gemini |
| **Impact Estimator** | `agents/impact_estimator.py` | incident → subscribers, cells, completeness, priority | topology-mcp |
| **Ticket Agent** | `agents/ticket_agent.py` | incident + decision → ticket (idempotency key, team, priority, summary) | ticket-mcp |

---

## 8. MCP: how agents reach data

MCP (Model Context Protocol) is a standard way to expose "tools" to agents. Each server is a small Python program
(`python -m mcp_servers.<name>`) that talks over **stdio**.

| Server | Tool | What it returns |
|---|---|---|
| alarm-mcp | `get_alarms(since, until, state?, limit)` | alarms in a time range |
| topology-mcp | `get_upstream_nodes(node_id)` | `known`, `type`, inventory `path`, `complete`, `gap_at`, `inferred_path`, `missing` |
| topology-mcp | `get_downstream_nodes(node_id)` | every inventory device below, with type and parent |
| topology-mcp | `get_subscribers_on_node(node_id)` | subscribers and cells below, `complete`, `missing_children` |
| ticket-mcp | `create_ticket(idempotency_key, ...)` | `{ticket_id, created}` — a repeated key returns the existing ticket |
| ticket-mcp | `get_ticket`, `list_tickets`, `update_ticket_status` | ticket records |

`common/mcp_client.py` keeps **one persistent session per server** on a background thread (a naive client would
start a new server process for every call — hundreds per storm). Tests use `MCP_TRANSPORT=memory`: the same
servers and protocol, in-process.

---

## 9. LangGraph: the two pipelines

LangGraph runs each pipeline as a graph of nodes with saved state (**checkpoints** in `checkpoints.db`).

* **Batch graph** — `load_batch → deduplicate → reason → spawn_incidents`. Thread id = batch id, so a batch can be
  replayed (`run_worker --replay`).
* **Incident graph** — `route → (impact) → approval | triage_approval → ticket | triage_closed`. Thread id =
  idempotency key. The approval nodes call `interrupt()`, which saves the run and stops; the dashboard later
  continues it with `Command(resume=...)`. Because state is checkpointed in SQLite, a paused approval survives a
  server restart.

`python -m scripts.draw_graphs` writes both diagrams to `data/graphs/`; the dashboard's **Architecture** page
draws them live.

---

## 10. The dashboard, sign-in and roles

Run with `streamlit run ui/app.py` (or the demo script) → http://localhost:8501.

### Sign-in and security
* **First start:** "Create the administrator" page. Afterwards the admin adds users on **Users & roles**; each new
  user gets a one-time temporary password and must choose their own at first sign-in.
* **Passwords** are never stored — only salted **scrypt** hashes in `data/users.json` (no database).
* **Protection:** generic error messages, equal-time checks for unknown usernames, 5 failed attempts lock an
  account for 5 minutes, 60-minute idle timeout, 12-hour maximum session.
* **Staying signed in:** a random token in a `SameSite=Strict` cookie; the server keeps only its SHA-256 in
  `data/sessions.json`. Sign-out, disabling an account or an admin password reset revokes it.

### Roles

| Permission | Admin | NOC lead | Operator |
|---|:-:|:-:|:-:|
| View all pages, generate storms, process queue | ✔ | ✔ | ✔ |
| Approve / reject / edit, bulk-approve, resolve tickets | ✔ | ✔ | – |
| Run evaluation, read audit log, start live mode | ✔ | ✔ | – |
| Reset demo data, manage users | ✔ | – | – |

### Pages

| Section | Page | What it shows / does |
|---|---|---|
| Operate | **Overview** | KPIs, compression chart per batch, decision queue, incident log |
| Operate | **Pending approvals** | one card per paused incident; Approve / Reject / Edit / Details; topology inline |
| Operate | **Tickets** | filter by status, bulk-approve single-site tickets, resolve / dispatch |
| Investigate | **Incident detail** | evidence, alarm timeline, topology, decision history, approve/reject, Markdown report |
| Investigate | **Storm view** | per batch: raw vs deduplicated vs incidents, alarm timeline, raw alarm table |
| Investigate | **Topology view** | path to core and subtree; alarmed devices red, root outlined, missing records dashed |
| Assure | **Evaluation** | accuracy, confidence and subscriber error by gap rate; severity-filter baseline; re-run |
| Assure | **Audit log** | every recorded action, filters, CSV export (leads/admins) |
| Assure | **Architecture** | system diagram, both LangGraph diagrams, controls table |
| Admin | **System status** | live health of the 3 MCP servers, Gemini (test button), live feed and worker queue; storage, versions, config, CSV exports (leads/admins) |
| Admin | **Users & roles** | add users, change roles, disable/enable, unlock, reset passwords, delete (admins) |

**Working faster:** every pending card shows how long it has waited (amber after 5 min, red "overdue" after the
15-minute SLA); the Overview shows mean time to decide; **Reject** opens a dialog that requires a reason; the
sidebar's **quick find** jumps to any incident by node, incident id or ticket id; administrators get a
getting-started checklist until the system is fully set up.

**Sidebar:** account card (change password, sign out), quick find, storm simulator (scenario, noise, missed-alarm %),
process queue, reset (admins), **live mode** (start/stop a background storm feed) and auto-refresh.

---

## 11. Where data lives

All generated data is in `data/` (git-ignored; delete the folder to start fresh):

| File | Written by | Contents |
|---|---|---|
| `topology_true.json` | simulator | the real network |
| `topology.json` | simulator | the inventory view (may have gaps) — read by topology-mcp |
| `scenarios/*.json` | simulator | ground truth per storm |
| `alarms.db` | stores / worker | alarm queue (SQLite) |
| `tickets.db` | ticket-mcp | tickets, UNIQUE idempotency key (SQLite) |
| `checkpoints.db` | LangGraph | paused and finished pipeline runs (SQLite) |
| `users.json` | auth | accounts, scrypt hashes, roles, lockout state |
| `sessions.json` | auth | SHA-256 of remembered sign-in tokens |
| `audit.jsonl` | audit | one JSON line per action, append-only |
| `eval/` | run_eval | `results.csv`, `summary.csv`, `report.md` |
| `graphs/` | draw_graphs | `.mmd` (and `.png` with internet) diagrams |
| `live_feed.pid`, `live_feed.log` | live feed | process id and log while live mode runs |

`.env` (project root, git-ignored) holds `GOOGLE_API_KEY`.

---

## 12. File-by-file reference

### Root

| File | Purpose |
|---|---|
| `CLAUDE.md` | The project contract: problem, stack, folder layout, config, network and alarm models, MCP tool signatures, agent rules, orchestration, controls, evaluation, conventions, auth (section 15). Every contract change is recorded here. |
| `README.md` | Overview, architecture diagrams, setup, demo commands, dashboard tour, evaluation results, design notes. |
| `config.py` | All settings (section 13). Loads `.env` (handles `.env.txt`, UTF-16 and BOM files from Windows editors). Derives every data path from `DATA_DIR`. `configure()` repoints the whole system at runtime (used by tests and evaluation); `fingerprint()` tells the MCP client when to restart servers. |
| `requirements.txt` | Tested minimum versions; requires Python 3.11+. |
| `.env.example` | Template for `.env` (`GOOGLE_API_KEY=`). |
| `.gitignore` | Keeps `.env`, virtual environments, caches and `data/*` out of git. |
| `.streamlit/config.toml` | Dashboard theme (dark NOC palette) and server settings. |

### `common/` — shared building blocks

| File | Purpose | Key functions |
|---|---|---|
| `models.py` | Pydantic models for everything that crosses a boundary, plus vocabularies (alarm groups, incident types, dispatch teams, ticket statuses). | `Alarm`, `DedupAlarm`, `Incident`, `LLMReview`, `ImpactResult`, `TicketRequest`, `ResumeDecision`, `alarm_group()` |
| `alarm_store.py` | SQLite access to `alarms.db` (the queue). | `insert_alarms`, `get_alarms`, `get_batch_alarms`, `get_alarms_by_ids`, `mark_queued`, `mark_processed`, `list_batches`, `counts_by_state`, `latest_ts` |
| `ticket_store.py` | SQLite access to `tickets.db`; UNIQUE idempotency key, `INSERT … ON CONFLICT DO NOTHING`. | `create_ticket` → `(ticket_id, created)`, `get_ticket`, `get_ticket_by_key`, `list_tickets`, `update_status` |
| `mcp_client.py` | The MCP "hub": persistent sessions to the three servers on a background event loop; restarts automatically when the config changes. | `get_tools()`, `call_tool()` (async), `call_tool_sync()`, `reset_hub()`, `server_connections()` |
| `llm.py` | **The one place the chat model is created** (Gemini via `langchain-google-genai`). Swap providers here only. | `get_llm()`, `get_structured_llm(schema)` (with fallback model), `llm_available()`, `describe()` |
| `auth.py` | Accounts, scrypt hashing, password policy, lockout, roles/permissions, remembered sessions. | `create_user`, `authenticate`, `change_password`, `update_user`, `delete_user`, `has_permission`, `create_session`, `resolve_session`, `revoke_session` |
| `audit.py` | Append-only audit trail (`audit.jsonl`). | `log_event`, `read_events`, `events_for_target`, `ACTIONS` |
| `proc.py` | Cross-platform helpers: `pid_alive()` (a safe process check; `os.kill(pid, 0)` would *terminate* the process on Windows) and `FileLock` (exclusive inter-process lock, takes over locks left by crashed processes). Used by the worker and live feed. | `pid_alive`, `FileLock`, `LockBusy` |
| `timeutil.py` | One canonical ISO-8601 UTC format so timestamps sort correctly as text. | `to_iso`, `parse_iso`, `normalize`, `epoch`, `utcnow_iso` |

### `simulator/` — the fake network and storms

| File | Purpose | Key functions |
|---|---|---|
| `topology_gen.py` | Builds the 175-node tree with seeded subscribers; writes `topology_true.json` and the gap-injected `topology.json`. | `build_true_topology`, `apply_gaps`, `generate`, `load_topology`, `save_topology` |
| `storm_gen.py` | Generates each scenario's alarms (timing, repeats, flapping, noise, missed alarms, vendor-style text) and its ground truth. | `generate_storm`, `pick_root`, `write_ground_truth`, `load_ground_truths` |

### `mcp_servers/` — the tools agents call

| File | Purpose |
|---|---|
| `alarm_server.py` | **alarm-mcp**: `get_alarms(since, until, state, limit)`. |
| `topology_server.py` | **topology-mcp**: reads only `topology.json` (reloads when it changes). `get_upstream_nodes`, `get_downstream_nodes`, `get_subscribers_on_node`; naming-convention helpers `expected_parent()` and `type_from_id()` bridge inventory gaps. |
| `ticket_server.py` | **ticket-mcp**: `create_ticket` (idempotent), `get_ticket`, `list_tickets`, `update_ticket_status` (with optional `approved_by`). |

Each runs over stdio with `python -m mcp_servers.<name>`.

### `agents/` — the four agents

| File | Purpose | Key functions |
|---|---|---|
| `deduplicator.py` | Collapses repeats by `(node, type, peer)`; flags flapping; separates INFO. | `deduplicate`, `compression` |
| `topology_reasoner.py` | The root-cause engine (section 6) plus the LLM review step. `McpTopoLookup` caches topology calls; `_Topology` builds the working view with gap bridging. | `infer_incidents`, `classify`, `evidence_factor`, `_flag_common_upstream`, `llm_review`, `apply_review`, `review_incidents`, `reason`, `reason_async` |
| `impact_estimator.py` | Subscribers below the root (adds orphaned devices when the inventory is incomplete) and priority. | `estimate_impact`, `priority_for`, `apply_impact` |
| `ticket_agent.py` | Idempotency key, dispatch team, ticket title/summary, and the `create_ticket` call. | `idempotency_key`, `incident_key`, `dispatch_team_for`, `build_ticket_request`, `open_ticket` |

### `graph/` — the LangGraph pipelines

| File | Purpose | Key functions |
|---|---|---|
| `state.py` | Typed state for both graphs. | `BatchState`, `IncidentState` |
| `batch_graph.py` | `load_batch → deduplicate → reason → spawn_incidents`; child incident runs start on a separate thread so they are independent runs, not subgraphs. | `build_batch_graph`, `run_batch`, `get_batch_result` |
| `incident_graph.py` | Routing, impact, approval interrupts, ticket; the shared SQLite checkpointer (reconnects if the file is replaced); helpers used by the worker and dashboard. | `build_incident_graph`, `choose_route`, `triage_reasons`, `incident_card`, `start_incident`, `list_pending_approvals`, `list_incidents`, `resume_incident`, `thread_status` |

### `scripts/` — command-line entry points

| File | Purpose |
|---|---|
| `generate_data.py` | Builds topology and a mix of storms into `alarms.db`. Flags: `--seed --scenarios --gap-rate --types --noise --alarm-loss --append`. |
| `run_worker.py` | Holds the worker lock so only one process correlates at a time, batches `new` alarms (session windows), runs the batch graph, marks alarms processed. `--once`, `--replay <batch_id>`, `--loop`. Recovers batches left `queued` by a crash. |
| `run_eval.py` | Seeded evaluation at gap rates 0 / 0.1 / 0.25 on fresh temporary databases; auto-approves, replays every batch, writes `results.csv` and `report.md`. Flags `--n --seed --gaps --alarm-loss`. |
| `live_feed.py` | Live mode: a weighted-random storm every N seconds, correlated immediately; writes a PID file the dashboard reads. |
| `manage_users.py` | Account CLI: `list`, `add`, `passwd`, `role`, `disable`, `enable`, `unlock`, `delete`. |
| `check_llm.py` | Diagnoses the Gemini setup: which `.env` was found, whether the key was read (masked), placeholder detection, a live test call, and quota (429) handling with an automatic fallback test. |
| `smoke_mcp.py` | Starts the three MCP servers over stdio and calls one tool of each. |
| `draw_graphs.py` | Writes both LangGraph diagrams to `data/graphs/`. |
| `demo.sh` / `demo.ps1` | One-command demo (Linux/macOS / Windows): fresh data, one fibre cut with 2 noise alarms and 10% missed alarms, worker, dashboard. |

### `ui/` — the Streamlit dashboard

| File | Purpose |
|---|---|
| `app.py` | Version guard (Python 3.11+, Streamlit 1.67+), the **sign-in gate**, role-aware sidebar (account, storm simulator, reset, live mode, auto-refresh) and all ten pages. Every action is permission-checked and audited. |
| `auth_ui.py` | Sign-in page, first-run admin setup, forced password change, account panel, idle timeout, and the session cookie (written by a tiny same-origin script). |
| `data.py` | Everything the pages read or do: incidents, approvals, tickets (via ticket-mcp), batches, decisions, demo reset, storm generation, evaluation subprocess, topology and architecture Graphviz diagrams (topology via topology-mcp), incident Markdown report, live-feed start/stop, change detection for auto-refresh. |
| `theme.py` | The design system: colour tokens (palette validated for colour-blind safety), CSS, badges, KPI tiles, cards, legends, chart styling. |
| `assets/logo.svg`, `assets/icon.svg` | Brand logo and favicon. |

### `tests/`

| File | What it proves |
|---|---|
| `conftest.py` | Every test gets a fresh temporary data dir, no network, `USE_LLM=false`, in-memory MCP. |
| `helpers.py` | Small topology, direct topology lookup, alarm builders. |
| `test_stores.py` | Queue lifecycle; creating a ticket twice with one key returns the same id. |
| `test_topology_gen.py` | 175 nodes, subscriber ranges, seeding, gap rates. |
| `test_storm_gen.py` | Scenario shapes, timing, repeats, ground truth, missed-alarm determinism. |
| `test_mcp_servers.py` | Unknown nodes, broken paths, subscriber sums, idempotent tickets. |
| `test_deduplicator.py` | Repeats, flapping, peer/type separation, INFO separation, compression. |
| `test_topology_reasoner.py` | Each scenario's root and type, gaps, lost alarms, common-upstream flags, LLM disagreement, provider isolation. |
| `test_impact_ticket.py` | Idempotency keys and buckets, priorities, lower bounds, decisions → tickets. |
| `test_graphs.py` | Approval pause/resume, bulk path, triage, reject, replay safety, restart survival, diagrams. |
| `test_worker.py` | Session windows, one incident per storm, replay creates nothing, crash recovery. |
| `test_eval.py` | Evaluation n=6: accuracy ≥ 90%, 0 duplicate tickets, 0 unsafe wrong answers. |
| `test_auth.py` | Hashing, lockout, policy, roles, last-admin protection, sessions, audit log. |
| `test_config.py` | `.env` files written by Windows editors (CRLF, UTF-16, BOM, `.env.txt`); tests never read the developer's `.env`. |
| `test_proc.py` | Safe process check, lock exclusivity and stale-lock takeover, two concurrent workers never double-process (fails without the lock). |
| `test_product.py` | Detection time, mean time to decide, overdue count, health checks, LLM test without a key, exports. |
| `test_ui.py` | Dashboard: first-run setup, bad/good sign-in, lockout, idle timeout, disabled account, forced password change, storm generation. |
| `e2e/dashboard.e2e.js` | Playwright browser walkthrough as admin, lead and operator (32 checks incl. refresh persistence, role restrictions, reject reasons, quick find, System status and audited exports). |

### `docs/`

| File | Purpose |
|---|---|
| `PROJECT_GUIDE.md` | This guide. |
| `PROMPTS.md` | The original step-by-step build plan (Steps 0–13). |
| `screenshots/` | Dashboard screenshots used in the README. |

---

## 13. Configuration reference

All in `config.py`; values marked *env* can be set in the environment or `.env`.

| Setting | Default | Meaning |
|---|---|---|
| `MODEL` (env `ACS_MODEL`) | `gemini-3.5-flash` | main LLM |
| `LLM_FALLBACK_MODEL` (env `ACS_FALLBACK_MODEL`) | `gemini-3.5-flash-lite` | used when the main model is overloaded or out of quota |
| `GOOGLE_API_KEY` (env) | – | Gemini key |
| `USE_LLM` (env) | `True` | `false` = template summaries, no API calls |
| `BATCH_WINDOW_SECONDS` | 60 | silence that closes a batch |
| `PURITY_MIN` / `PURITY_FLOOR` | 0.8 / 0.6 | strict / relaxed purity |
| `RELAXED_MIN_HITS` / `RELAXED_DOMINANCE` | 3 / 2.0 | rules for relaxed candidates |
| `CONFIDENCE_THRESHOLD` | 0.6 | below this → triage |
| `TOPOLOGY_GAP_RATE` (env) | 0.0 | share of inventory records removed |
| `TICKET_BUCKET_SECONDS` | 900 | 15-minute bucket in the idempotency key |
| `MCP_TRANSPORT` (env) | `stdio` | `memory` for tests |
| `SESSION_IDLE_MINUTES` / `SESSION_MAX_HOURS` | 60 / 12 | sign-in lifetime |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_LOCK_MINUTES` | 5 / 5 | lockout |
| `PASSWORD_MIN_LENGTH` | 8 | password policy |
| `LIVE_FEED_INTERVAL_SECONDS` | 45 | live mode cadence |
| `DECISION_SLA_MINUTES` | 15 | pending incidents older than this are "overdue" |
| `ACS_DATA_DIR` (env) | `./data` | where all generated data goes |

---

## 14. Testing and evaluation

* **`pytest -q`** — 112 tests, no network, ~15 seconds.
* **Browser walkthrough** — start the app with an empty `data/users.json`, then
  `node tests/e2e/dashboard.e2e.js <screenshot-dir>` (needs Node + Playwright).
* **`python -m scripts.run_eval --n 30`** — writes `data/eval/report.md`:

| Inventory gaps | Root accuracy | Type accuracy | Compression | Subscriber error | Duplicate tickets | Confidence (correct) |
|---|---|---|---|---|---|---|
| 0% | 100% | 100% | 22.6× | 0.0% | 0 | 1.00 |
| 10% | 100% | 100% | 22.6× | 6.1% | 0 | 0.89 |
| 25% | 100% | 100% | 22.6× | 31.3% | 0 | 0.63 |

Stress test (150 storms per gap rate): 100% / 86.7% / 86.0% accuracy at gaps 0 / 0.25 / 0.40, and **every wrong
answer was routed to human triage**. With missed alarms: 100% accuracy up to 20% loss, 92% at 30%.

---

## 15. Commands cheat sheet

| Task | Command |
|---|---|
| Install (Python 3.11+) | `python -m pip install -r requirements.txt` |
| Check the Gemini key | `python -m scripts.check_llm` |
| One-command demo (Windows) | `powershell -ExecutionPolicy Bypass -File scripts\demo.ps1` |
| One-command demo (Linux/macOS) | `./scripts/demo.sh` |
| Generate data | `python -m scripts.generate_data --seed 42 --scenarios 5 --alarm-loss 0.1` |
| Correlate | `python -m scripts.run_worker --once` |
| Replay a batch | `python -m scripts.run_worker --replay <batch_id>` |
| Dashboard | `streamlit run ui/app.py` |
| Live feed | `python -m scripts.live_feed --interval 45` |
| Evaluation | `python -m scripts.run_eval --n 30` |
| Accounts | `python -m scripts.manage_users list` · `add <user> --role admin` · `passwd <user>` |
| MCP smoke test | `python -m scripts.smoke_mcp` |
| Diagrams | `python -m scripts.draw_graphs` |
| Tests | `pytest -q` |
| Start completely fresh | delete the `data` folder |

---

## 16. Glossary

| Term | Meaning |
|---|---|
| **NOC** | Network Operations Centre — the team that watches and fixes the network |
| **Alarm storm** | a burst of alarms caused by one fault |
| **Root cause** | the single device (or fibre) whose failure explains the alarms |
| **LOS** | Loss Of Signal on an optical port |
| **S1 link** | the link between a radio cell and the mobile core |
| **Peer node** | the far end of a link reported in a link alarm |
| **Purity** | share of a candidate's alarm-capable devices that are actually alarmed |
| **Inventory gap** | a device that exists in the real network but is missing from the records |
| **Triage** | human review for doubtful incidents (unknown type, low confidence, disagreement) |
| **Idempotency key** | a fingerprint (root + type + 15-minute bucket) that guarantees one ticket per incident |
| **MCP** | Model Context Protocol — a standard way to give agents tools |
| **LangGraph** | library that runs agent pipelines as graphs with saved state and human-in-the-loop pauses |
| **interrupt()** | LangGraph call that pauses a run until someone resumes it |
| **Checkpoint** | saved state of a pipeline run (in `checkpoints.db`) |
| **scrypt** | a deliberately slow password-hashing function |

---

## 17. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Could not open requirements file` | You are in the outer folder Windows created when unzipping; `cd` into the inner `alarm-storm-correlator` folder. |
| `module 'streamlit' has no attribute 'iframe'`, or pip says "requires a different Python" | Python is older than 3.11. Install 3.12, then `py -3.12 -m venv .venv` and use `.venv\Scripts\python.exe -m pip install -r requirements.txt`. |
| `No module named 'langchain_core'` inside a venv | Packages went to another Python. Use `python -m pip …` (or the full `.venv\Scripts\python.exe` path), and do not press Ctrl+C while pip runs. |
| `GOOGLE_API_KEY is not set` warning | Run `python -m scripts.check_llm` — it says which `.env` it found and what is wrong. |
| `429 RESOURCE_EXHAUSTED` | Free-tier quota used up. The app falls back to Flash-Lite, then templates; or add `ACS_MODEL=gemini-3.5-flash-lite` to `.env`. |
| `Copy-Item is not recognized` | You are in Command Prompt; use `copy` instead. |
| Port 8501 in use | Stop the old app with Ctrl+C in its terminal. |
| Forgot the admin password | `python -m scripts.manage_users passwd <user>` |
| Want a clean start | Delete the `data` folder (accounts and audit log go too). |
| `503 UNAVAILABLE` from Gemini | The free model is busy; the app falls back to Flash-Lite automatically. `check_llm` tests the fallback for you. |
