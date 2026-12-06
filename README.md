# StormLens NOC — Telecom Alarm Storm Root-Cause Correlator (CAT2-048)

One fibre cut can trigger hundreds of alarms across cells and bury a NOC engineer. Severity filters
don't help: every one of those alarms is "critical". **StormLens** uses the network topology to collapse an
alarm storm into **one incident**, estimates how many subscribers are affected, opens **one ticket**, and
dispatches a field team **only after a NOC lead approves it**.

![Sign in](docs/screenshots/01_sign_in.png)

> **New here?** [`docs/PROJECT_GUIDE.md`](docs/PROJECT_GUIDE.md) explains the whole workflow, the algorithm with a
> worked example, and what every file does.

| | Complete inventory | 25% of inventory missing |
|---|---|---|
| Root-cause top-1 accuracy | **100%** | **100%** (n=30) · 86.7% (n=150 stress test) |
| Raw alarms → incident cards | 1,153 → 51 (**22.6×**) | 22.6× |
| Severity-filter baseline (critical alarms shown) | 928 → 51 cards (**−94.5%**) | −94.5% |
| Duplicate tickets after replaying every batch | **0** | **0** |
| Wrong root causes that skipped human triage | **0** | **0** |

---

## Architecture

```mermaid
flowchart LR
  storm[(Alarm stream<br/>simulator)] --> worker[Batch worker<br/>new → queued → processed]
  subgraph BG[Batch graph · thread = batch_id]
    load[load_batch] --> dedup[Deduplicator] --> reason[Topology Reasoner<br/>set cover + Gemini review] --> spawn[spawn_incidents]
  end
  subgraph IG[Incident graph · thread = idempotency key]
    route{route} --> impact[Impact Estimator] --> approve[[NOC lead approval<br/>interrupt]] --> ticket[Ticket Agent]
    route -- single_site --> ticket
  end
  worker --> load
  spawn -- one thread per incident --> route
  load -.- amcp([alarm-mcp])
  reason -.- tmcp([topology-mcp])
  impact -.- tmcp
  ticket -.- kmcp([ticket-mcp])
  reason -.- llm{{Gemini Flash}}
  ui[Streamlit dashboard] -- "Command(resume)" --> approve
```

### Batch graph (`graph/batch_graph.py`, `thread_id = batch_id`)

```mermaid
graph TD;
  __start__([start]) --> load_batch --> deduplicate --> reason --> spawn_incidents --> __end__([end])
```

### Incident graph (`graph/incident_graph.py`, `thread_id = idempotency_key`)

```mermaid
graph TD;
  __start__([start]) --> route;
  route -.single_site.-> ticket;
  route -.fibre_cut / power / equipment / triage.-> impact;
  impact -.-> approval["approval · interrupt()"];
  impact -.unknown · needs_triage · confidence < 0.6.-> triage_approval["triage_approval · interrupt()"];
  approval --> ticket;
  triage_approval -.approve / edit.-> ticket;
  triage_approval -.reject.-> triage_closed;
  ticket --> __end__([end]);
  triage_closed --> __end__;
```

`python -m scripts.draw_graphs` writes both diagrams to `data/graphs/` (`.mmd` always, `.png` when
mermaid.ink is reachable). The dashboard's **Architecture** page draws them live with Graphviz.

## Tech stack

| Part | Tool |
|---|---|
| Language | Python 3.11+ |
| LLM | Google Gemini Flash (free tier) via `langchain-google-genai` (`config.MODEL`, default `gemini-3.5-flash`, fallback `gemini-3.5-flash-lite`), JSON-schema structured output. Created only in `common/llm.py:get_llm()` |
| Orchestration | LangGraph: conditional routing, `interrupt()` for approval, `SqliteSaver` checkpoints |
| Tools | `mcp` FastMCP servers over stdio: alarm-mcp, topology-mcp, ticket-mcp |
| MCP client | `langchain-mcp-adapters` (`MultiServerMCPClient`) with persistent sessions |
| Topology | `networkx` over JSON |
| Storage | SQLite (alarm queue, tickets, checkpoints) |
| UI | Streamlit (+ Altair and Graphviz, both bundled with Streamlit) |
| Tests | pytest (112 tests incl. scenario evaluation and Streamlit `AppTest`) + a 32-check Playwright browser walkthrough (`tests/e2e/`) |

## The four agents

| Agent | File | What it does |
|---|---|---|
| **Alarm Deduplicator** | `agents/deduplicator.py` | Collapses repeats by `(node, type, peer)`, flags flapping (≥3), keeps INFO alarms out of inference. A fibre-cut storm goes from ~45–60 raw alarms to ~14 keys. |
| **Topology Reasoner** | `agents/topology_reasoner.py` | Greedy set cover over the alarmed nodes. Candidates are the nodes and their known ancestors; a candidate is kept if `purity = hit / alarm-capable nodes in its subtree ≥ 0.8`; tie-break: most alarms → own LOCAL alarm → closest to core. Peer absorption pulls the upstream `LINK_DOWN` into a fibre-cut incident. Rules classify the type; `confidence = purity × evidence × completeness`. Gemini then reviews the facts (never the numbers): a disagreement forces human triage. |
| **Impact Estimator** | `agents/impact_estimator.py` | Subscribers below the root via topology-mcp; flags lower bounds when the inventory is incomplete; priority P1 (≥10k or equipment at an AGG) / P2 (≥2k) / P3. |
| **Ticket Agent** | `agents/ticket_agent.py` | `idempotency_key = sha256(root|type|15-min bucket)[:16]`, dispatch-team mapping, `create_ticket` via ticket-mcp after approval. |

Agents reach alarms, topology and tickets **only** through MCP (`common/mcp_client.py`).

## MCP tools

| Server | Tool | Returns |
|---|---|---|
| alarm-mcp | `get_alarms(since, until, state?, limit=5000)` | `{alarms, count}` |
| topology-mcp | `get_upstream_nodes(node_id)` | `{node_id, known, path, complete, gap_at, type, inferred_path, missing}` |
| topology-mcp | `get_downstream_nodes(node_id)` | `{node_id, known, type, nodes:[{id,type,parent}]}` |
| topology-mcp | `get_subscribers_on_node(node_id)` | `{node_id, known, subscribers, cells, complete, missing_children}` |
| ticket-mcp | `create_ticket(idempotency_key, …, approved_by?)` | `{ticket_id, created}` (repeat key → same id, `created=false`) |
| ticket-mcp | `get_ticket`, `list_tickets(status?)`, `update_ticket_status(ticket_id, status, approved_by?)` | ticket dicts |

The client keeps **one persistent session per server** on a background event loop. The naive
`get_tools()` path would open a new session, and over stdio spawn a new server process, for every call.
`MCP_TRANSPORT=memory` runs the same servers and protocol in-process (used by the tests).

## Controls (Modules 4–7)

| Control | How it is enforced |
|---|---|
| **NOC lead approves dispatch** | `approval` / `triage_approval` nodes call `interrupt()` with an incident card; the dashboard's Approve / Reject / Edit resumes them with `Command(resume={decision, approver, …})`. Reject keeps a `rejected` ticket for audit; triage reject closes without a ticket. Paused runs survive restarts (SQLite checkpointer). |
| **Alarm streams processed as queued batches** | `run_worker` moves alarms `new → queued → processed`. Batches are *session windows*: a batch opens at the first new alarm and closes after `BATCH_WINDOW_SECONDS` of silence (5× cap), so a 90 s storm is not cut in half by a clock boundary. Batches left `queued` by a crash are recovered. |
| **Ticket creation idempotent** | UNIQUE `idempotency_key` in `tickets.db` **and** incident `thread_id = idempotency_key`: an existing thread is never started again. Replaying every batch creates 0 tickets (tested and measured). |
| **Topology gaps lower confidence** | `completeness` factor in the confidence, `impact_complete` lower-bound flag, gap nodes on every card, dashed nodes in the topology view, and gaps written into the ticket summary. |

## Setup

Requires **Python 3.11+** (3.12 recommended): current Streamlit and the Gemini package do not install on 3.10.

```bash
py -3.12 -m venv .venv
```

```bash
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
```

```bash
pip install -r requirements.txt
```

Optional, for LLM-written explanations: copy `.env.example` to `.env` and set `GOOGLE_API_KEY` (a free key from Google AI Studio).
Check the setup with `python -m scripts.check_llm`: it shows which `.env` was found, whether the key was read
(masked), and makes one tiny live call. The loader also accepts `.env.txt` and UTF-16/BOM files written by Windows editors.
Without a key, or with `USE_LLM=false`, the system uses template summaries and makes no API calls.

## Run the demo

One command: it resets data, generates one fibre-cut storm with 2 noise alarms, correlates it, and opens the dashboard.

```bash
./scripts/demo.sh
```

On Windows, run `scripts\demo.ps1` instead. Then open **Pending approvals**, click **Approve**, and the dispatched
ticket appears under **Tickets**.

Step by step:

```bash
python -m scripts.generate_data --seed 42 --scenarios 5
```

```bash
python -m scripts.run_worker --once
```

```bash
python -m scripts.run_worker --replay 2026-01-15T08:20:00.058Z
```

```bash
streamlit run ui/app.py
```

```bash
python -m scripts.run_eval --n 30
```

```bash
pytest -q
```

Other useful commands: `python -m scripts.smoke_mcp` (MCP wiring over stdio), `python -m scripts.run_worker --loop`
(poll every 10 s), `python -m scripts.draw_graphs`, and `--gap-rate 0.25` on `generate_data` to simulate an incomplete inventory.

## The dashboard

| Page | What you get |
|---|---|
| **Overview** | KPIs (raw alarms, incidents, compression, decisions pending, dispatched), per-batch compression chart, decision queue, full incident log with live ticket state. |
| **Pending approvals** | One card per paused incident: type, priority, confidence (warning colour below 0.6), subscribers (≥ when a lower bound), cells, alarms, completeness, Gemini summary and concerns, gap nodes, inline topology. Approve / Reject / Edit (type + team + note). |
| **Tickets** | Status filter, bulk-approve for `awaiting_bulk_approval` single-site tickets, ticket detail with Resolve / Dispatch actions. Approver is recorded. |
| **Storm view** | Per batch: raw vs deduplicated vs incidents, an alarm timeline (every raw alarm, by device and group), and the filterable raw alarm list. |
| **Topology view** | Graphviz view of the root's path to core and the subtree it took down. Alarmed nodes are red, the root is outlined, and nodes missing from the inventory are dashed. |
| **Evaluation** | Accuracy, confidence and subscriber error by gap rate, the severity-filter baseline, per-scenario results; re-run from the page. |
| **Architecture** | Live system and LangGraph diagrams plus the controls table. |

The sidebar's **storm simulator** generates any scenario on demand and runs the worker, so a full demo
needs no terminal after start-up.

| Overview | Approval queue |
|---|---|
| ![Overview](docs/screenshots/02_overview.png) | ![Approval queue](docs/screenshots/03_approval_queue.png) |
| **Incident detail** | **Topology view** |
| ![Incident detail](docs/screenshots/04_incident_detail.png) | ![Topology](docs/screenshots/05_topology.png) |
| **System status** | |
| ![System status](docs/screenshots/06_system_status.png) | |

## Sign-in, roles and audit

The dashboard opens with a sign-in page. On the very first start it asks you to **create the administrator**;
that person then adds NOC leads and operators on the **Users & roles** page (each gets a one-time temporary
password they must change at first sign-in).

| Role | Can |
|---|---|
| **Administrator** | everything, plus user management and data reset |
| **NOC lead** | approve / reject / edit incidents, bulk-approve, resolve tickets, run the evaluation, read the audit log, start live mode |
| **Operator** | view everything, generate storms, process the queue (approval buttons are disabled) |

* **No database for accounts.** `data/users.json` holds salted **scrypt** hashes (Python standard library, no extra
  package). Remembered sign-ins keep only a SHA-256 of a random cookie token in `data/sessions.json`.
* **Hardening:** generic error messages, equal-time checks for unknown users, 5 failed attempts lock an account
  for 5 minutes, 60-minute idle timeout, 12-hour maximum session, `SameSite=Strict` cookie, sessions revoked on
  sign-out / disable / password reset, the last administrator cannot be removed.
* **Accountability:** every approval and ticket is signed by the signed-in person, and every sign-in, decision,
  bulk action, user change and export is appended to `data/audit.jsonl` (Audit log page, CSV export).
* **CLI:** `python -m scripts.manage_users list | add | passwd | role | disable | enable | unlock | delete`.

**Operations features:** decision SLA timers on every pending card (amber, then red "overdue" after 15 min),
mean time to decide on the Overview, **reject requires a reason** (confirmation dialog), **quick find** in the
sidebar (type a node, incident or ticket id), a **System status** page (live health checks of the MCP servers,
Gemini test button, storage, versions, CSV exports) and a getting-started checklist for administrators.

New pages: **Incident detail** (evidence, alarm timeline, topology, decision history, approve/reject in place,
downloadable Markdown report), **Audit log**, **Users & roles**, and **Live mode** in the sidebar (a background feed
injects a storm every 20-120 s and the page refreshes itself when new data arrives).

## Evaluation results

`python -m scripts.run_eval --n 30` — 30 seeded scenarios (6 of each type) per gap rate, `USE_LLM=False`,
fresh databases per gap rate, every approval auto-approved, every batch replayed once.

| gap_rate | scenarios | root_accuracy | type_accuracy | compression | subs_mape_pct | duplicate_tickets | conf_correct | conf_wrong | wrong_not_triaged |
|---|---|---|---|---|---|---|---|---|---|
| 0.00 | 30 | 100.0% | 100.0% | 22.6× | 0.0% | 0 | 1.00 | – | 0 |
| 0.10 | 30 | 100.0% | 100.0% | 22.6× | 6.1% | 0 | 0.89 | – | 0 |
| 0.25 | 30 | 100.0% | 100.0% | 22.6× | 31.3% | 0 | 0.63 | – | 0 |

| gap_rate | critical alarms shown (baseline) | incidents created (correlator) | reduction |
|---|---|---|---|
| 0.00 | 928 | 51 | 94.5% |
| 0.10 | 928 | 51 | 94.5% |
| 0.25 | 928 | 51 | 94.5% |

**Reading it.** With a complete inventory every root cause and type is right, and the engineer reads 51 cards
instead of 928 critical alarms. As the inventory degrades, confidence falls (1.00 → 0.89 → 0.63) and the
subscriber count becomes a lower bound (missing cell records carry no subscriber data). Doubtful incidents
therefore drift towards human triage rather than auto-dispatch.

**Stress test (n=150 per gap rate, seed 7).** Accuracy is 100% / 86.7% / 86.0% at gap rates 0 / 0.25 / 0.40.
The misses happen when the inventory hides the true root (for example a missing passive span). They carry low
confidence (mean 0.47–0.49), and **all of them were routed to human triage**: `wrong_not_triaged = 0`. The full
report is in `data/eval/report.md` after a run.

**Why confidence is often 100%.** `confidence = purity × evidence × completeness`. A storm where every device
reports and the inventory is complete scores 1 × 1 × 1. Real storms lose alarms, so the dashboard simulator and
the demo default to **10% missed alarms** (`--alarm-loss 0.1`). The reasoner tolerates lost alarms: a candidate that
explains at least 3 devices is accepted down to 60% purity when it explains at least twice as much as any fully-pure
candidate, so a storm with silent devices stays one incident instead of splitting into many single-cell tickets.
Simultaneous incidents under one upstream node are flagged for triage as a possible common cause.
Measured on 60 storms per setting (seed 11):

| missed alarms | inventory gaps | root accuracy | median confidence | incidents < 100% | wrong answers that skipped triage |
|---|---|---|---|---|---|
| 0% | 0% | 100% | 1.00 | 0% | 0 |
| 10% | 0% | 100% | 1.00 | 42% | 0 |
| 10% | 10% | 96% | 0.71 | 79% | 0 |
| 20% | 0% | 100% | 0.83 | 65% | 0 |
| 20% | 25% | 92% | 0.50 | 96% | 0 |
| 30% | 0% | 92% | 0.82 | 67% | 1 |

## Design notes and deliberate choices

* **Session windows instead of fixed clock windows.** Storms spread alarms over 0–90 s. A fixed 60 s boundary
  would split a storm into two partial batches and produce wrong partial roots. Session windows give exactly one
  batch per storm.
* **Gap bridging via the naming convention.** topology-mcp keeps `path` inventory-only (contract), and adds
  `inferred_path`/`missing` from the device naming convention. The reasoner uses them to link orphaned devices to
  their known ancestors, but never treats a missing node as an ancestor candidate. An unknown node with its own
  LOCAL alarm (e.g. `MAINS_FAIL`) can explain the orphans below it.
* **`children_expected` in the inventory.** Lets topology-mcp say *"this subtree is missing records"*, which is
  what makes `complete=false` and the lower-bound subscriber flag possible.
* **The LLM is advisory.** To change provider, edit `get_llm()` in `common/llm.py`; nothing else imports a provider package. It confirms the type and writes the explanation via structured output; it cannot change
  numbers. A disagreement forces triage. No key means template summaries, and the pipeline still works.

All contract extensions are recorded in [`CLAUDE.md`](CLAUDE.md).

## Project layout

```
config.py                 settings + configure() for tests/eval
simulator/                topology_gen.py, storm_gen.py
common/                   models.py, alarm_store.py, ticket_store.py, mcp_client.py, timeutil.py
mcp_servers/              alarm_server.py, topology_server.py, ticket_server.py
agents/                   deduplicator.py, topology_reasoner.py, impact_estimator.py, ticket_agent.py
graph/                    state.py, batch_graph.py, incident_graph.py
scripts/                  generate_data, run_worker, run_eval, smoke_mcp, draw_graphs, demo.sh, demo.ps1
ui/                       app.py (pages), data.py (reads/actions/diagrams), theme.py (design system), assets/
tests/                    112 tests + e2e/: stores, simulator, MCP servers, agents, graphs, worker, evaluation, UI
```
