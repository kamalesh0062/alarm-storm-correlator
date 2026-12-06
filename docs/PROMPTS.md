# Claude Code Build Prompts — CAT2-048 Alarm Storm Correlator

## How to use

1. Put `CLAUDE.md` in the project root. Claude Code reads it automatically at the start of every session.
2. Open a terminal in the project folder and run `claude`.
3. Paste ONE prompt at a time, in order.
4. After each prompt, run the **Check** yourself. Move on only when it passes.
5. If something fails, paste the error back with: `This failed: <error>. Fix it without changing the contracts in CLAUDE.md.`
6. Commit after each passing step: `git add -A && git commit -m "Step N"`.

Tip: start each prompt in plan mode (Shift+Tab) for the bigger steps (6, 7, 9, 10, 11). Review the plan, then let it build.

---

## Step 0: Project skeleton

```
Read CLAUDE.md fully. Then set up the project skeleton exactly as section 3 describes:
create every folder with __init__.py where it is a Python package, data/.gitkeep, .gitignore
(ignore .env, .venv, data/* except .gitkeep, __pycache__), and requirements.txt with the
packages from section 2 (including langgraph-checkpoint-sqlite and pydantic).
Rewrite config.py so it defines every setting in section 4, reads USE_LLM and
TOPOLOGY_GAP_RATE from the environment, and creates the data subfolders on import.
Do not write any feature code yet. Show me the final tree.
```
**Check:** `pip install -r requirements.txt` and then `python -c "import config; print(config.MODEL, config.ALARMS_DB)"` both work.

---

## Step 1: Shared models and stores

```
Implement common/models.py with pydantic models Alarm, DedupAlarm, Incident and
TicketRequest, matching sections 6, 9.1, 9.2 and 8 of CLAUDE.md.
Implement common/alarm_store.py (create table, insert_alarms, get_alarms(since, until, state),
mark_queued(ids, batch_id), mark_processed(batch_id), list_batches) and
common/ticket_store.py (create table with UNIQUE idempotency_key, create_ticket that returns
(ticket_id, created) and never duplicates, get_ticket, list_tickets, update_status).
Write tests in tests/test_stores.py, including a test that calling create_ticket twice
with the same key returns the same ticket_id and created=False the second time.
```
**Check:** `pytest -q tests/test_stores.py` passes.

---

## Step 2: Network topology generator

```
Implement simulator/topology_gen.py per CLAUDE.md section 5: build the true network with
networkx (CORE-0, 6 AGG, 4 SPAN+ACC per AGG, 5 CELL per ACC, seeded subscribers 500-3000),
save data/topology_true.json, and save data/topology.json with TOPOLOGY_GAP_RATE of non-core
nodes removed (seeded). Add a load_topology(path) -> nx.DiGraph helper.
Write tests: node counts per type, every cell has subscribers, gap rate 0 gives identical
files, gap rate 0.25 removes about 25% of non-core nodes.
```
**Check:** `pytest -q tests/test_topology_gen.py` passes, and `data/topology_true.json` has 175 nodes.

---

## Step 3: Alarm storm generator

```
Implement simulator/storm_gen.py per CLAUDE.md section 7: one function per scenario
(fibre_cut, power_outage, equipment_failure, single_cell, noise_only), the timing jitter,
repeats, flapping, noise alarms, realistic raw_text, and the ground-truth JSON in
data/scenarios/. Root nodes are chosen from the TRUE topology. Everything is seeded.
Then implement scripts/generate_data.py (args: --seed, --scenarios, --gap-rate) that builds
the topology, generates a mix of scenarios spaced 5 minutes apart in simulated time, and
inserts all alarms into alarms.db with state "new". Print a summary table.
Write tests: a fibre_cut storm only alarms nodes under the cut span plus its parent AGG
(excluding noise), and every scenario writes a ground-truth file.
```
**Check:** `python -m scripts.generate_data --seed 42 --scenarios 5` prints a summary with hundreds of alarms, and the tests pass.

---

## Step 4: MCP servers

```
Implement the three FastMCP servers in mcp_servers/ exactly as CLAUDE.md section 8 defines
the tools (names, arguments, return shapes). The topology server reads ONLY data/topology.json
(the inventory view) and must report known/complete/gap_at correctly. The ticket server uses
common/ticket_store.py. Each server runs with `python -m mcp_servers.<name>` over stdio.
Write tests that call the tool functions directly (not over stdio), including: an unknown
node returns known=false, a node whose parent was removed returns complete=false, and
subscribers for an ACC equals the sum of its 5 cells.
```
**Check:** `pytest -q tests/test_mcp_servers.py` passes. Optional: `mcp dev mcp_servers/topology_server.py` opens the MCP inspector so you can call the tools by hand.

---

## Step 5: MCP client wiring

```
Implement common/mcp_client.py: a MultiServerMCPClient (langchain-mcp-adapters) configured
for the three stdio servers, an async get_tools() that caches tools by name, and an async
call_tool(name, args) -> dict that invokes the tool and parses the JSON result.
Add scripts/smoke_mcp.py that starts the client, calls get_alarms for the whole data range,
get_upstream_nodes on one cell, and get_subscribers_on_node on one ACC, and prints the results.
```
**Check:** `python -m scripts.smoke_mcp` prints real alarms, an upstream path ending in CORE-0, and a subscriber count.

---

## Step 6: Alarm Deduplicator agent

```
Implement agents/deduplicator.py per CLAUDE.md section 9.1 as a pure function
deduplicate(alarms: list[Alarm]) -> (list[DedupAlarm], list[Alarm] info_alarms).
Write tests: 5 repeats of one alarm become 1 DedupAlarm with count 5 and flapping True;
same node but different alarm_type stay separate; same node and type but different
peer_node stay separate; INFO alarms are separated out.
Print the compression for one generated storm (raw count -> deduped count).
```
**Check:** tests pass, and a fibre-cut storm shrinks from roughly 40–60 raw alarms to about 12–16 deduped.

---

## Step 7: Topology Reasoner agent

```
Implement agents/topology_reasoner.py per CLAUDE.md section 9.2 exactly: the greedy set-cover
root-cause algorithm with purity, the tie-break key (hits, has LOCAL alarm, closest to core),
peer absorption, unknown-node handling, the incident-type rules, and the confidence formula.
All topology access goes through call_tool (get_upstream_nodes, get_downstream_nodes).
Keep the algorithm in a pure, testable function infer_incidents(dedup_alarms, topo_lookup)
where topo_lookup is injected, and a thin async wrapper that uses MCP.
Then add the Claude step with langchain-anthropic structured output
({agrees, incident_type, summary, concerns}), skipped when USE_LLM is False.
Write tests using a small in-memory topology:
- fibre cut -> root is the SPAN, type fibre_cut, confidence 1.0
- power outage -> root is the ACC, type power
- equipment failure -> root is the AGG, type equipment
- single cell -> root is the cell, type single_site
- fibre cut + 3 random noise cells -> 1 fibre_cut incident + 3 single_site incidents
- same fibre cut with the ACC missing from the inventory -> confidence below 1.0
```
**Check:** all six reasoner tests pass with `USE_LLM=False`. Then run once with `USE_LLM=True` on a generated fibre cut and read Claude's summary.

---

## Step 8: Impact Estimator and Ticket Agent

```
Implement agents/impact_estimator.py (section 9.3) and agents/ticket_agent.py (section 9.4):
the idempotency key, the dispatch team map, priority rules, and a function that turns an
Incident plus approval decision into a create_ticket call via MCP.
Write tests: the same incident and window always gives the same idempotency key; an incident
5 minutes later in the same 15-minute bucket gives the same key; P1 when subscribers >= 10000;
an incomplete impact is marked as a lower bound.
```
**Check:** `pytest -q tests/test_impact_ticket.py` passes.

---

## Step 9: LangGraph pipelines with routing and approval

```
Implement graph/state.py, graph/incident_graph.py and graph/batch_graph.py exactly per
CLAUDE.md section 10. Use a SqliteSaver checkpointer on CHECKPOINT_DB.
The incident graph routes by incident type with a conditional edge; approval and
triage_approval nodes use interrupt() with the incident card payload, and resume with
Command(resume={...}) using the decision schema in 10.2.
The batch graph's spawn_incidents starts one incident thread per incident with
thread_id = idempotency_key and skips threads that already exist.
Add helper functions: list_pending_approvals() -> list of (thread_id, payload) and
resume_incident(thread_id, decision).
Write tests with USE_LLM=False:
- a fibre cut pauses at approval; resuming with approve creates exactly one dispatched ticket
- a single cell goes straight to a ticket with dispatch_status awaiting_bulk_approval
- a low-confidence incident goes to triage_approval
- running the same batch twice creates no extra tickets
Save a PNG of both graphs to data/graphs/ using get_graph().draw_mermaid_png() if available,
otherwise save the mermaid text.
```
**Check:** tests pass, and the graph images in `data/graphs/` show the branches from CLAUDE.md 10.2.

---

## Step 10: Batch worker

```
Implement scripts/run_worker.py per CLAUDE.md section 11: --once processes all "new" alarms
by grouping them into BATCH_WINDOW_SECONDS windows in simulated time (batch_id = window start
ISO), marking them queued, running the batch graph, and marking them processed.
--replay <batch_id> re-runs one batch from its stored alarms. --loop polls every 10 seconds.
Log per batch: raw alarms, deduped, incidents, tickets created, approvals pending.
```
**Check:** `python -m scripts.run_worker --once` logs about 1 incident per generated storm. Running `--replay` on a batch logs `tickets created: 0`.

---

## Step 11: NOC dashboard

```
Build ui/app.py in Streamlit with four sections in the sidebar:
1. Pending approvals: one card per paused incident (root node, type, confidence with a
   warning colour below CONFIDENCE_THRESHOLD, affected subscribers and cells, alarm count,
   topology gaps, Claude summary and concerns) with Approve, Reject and Edit (choose type and
   dispatch team) buttons that call resume_incident with approver "NOC lead".
2. Tickets: table from list_tickets with a status filter, plus a bulk-approve button for
   awaiting_bulk_approval tickets.
3. Storm view: for each batch, raw alarms vs deduped vs incidents as metrics, and the alarm
   list for the selected batch.
4. Topology view: for a selected incident, a graphviz chart (st.graphviz_chart, DOT text)
   of the root's upstream path and downstream subtree, with alarmed nodes red, the root
   highlighted, and missing inventory nodes dashed.
Add a "Generate new storm" button that runs one storm scenario and the worker once.
```
**Check:** `streamlit run ui/app.py`. Generate a fibre cut, see one card, click Approve, and a dispatched ticket appears in the Tickets section.

---

## Step 12: Evaluation

```
Implement scripts/run_eval.py per CLAUDE.md section 12. Use fresh temporary databases per gap
rate so runs don't mix. For each scenario compare the main incident to the ground truth.
Auto-approve all approvals during eval. Write data/eval/results.csv and data/eval/report.md
with one table per gap rate plus the severity-filter baseline, and a short plain-English
interpretation. Add a pytest that runs n=6 at gap 0.0 and asserts root-cause accuracy >= 0.9
and duplicate tickets == 0.
```
**Check:** `python -m scripts.run_eval --n 30` writes the report. Accuracy should be near 100% at gap 0 and drop as gaps grow, with confidence dropping too.

---

## Step 13: README and demo script

```
Write README.md: the problem, the architecture (include the mermaid of both graphs), the
tech stack, the 4 agents, the MCP tools, how each control from section 11 is implemented,
setup steps, the demo commands, and the evaluation results table copied from
data/eval/report.md. Add scripts/demo.sh (and demo.ps1 for Windows) that resets data,
generates one fibre-cut storm with 2 noise alarms, runs the worker, and starts Streamlit.
Finally run the full test suite and report the results.
```
**Check:** a fresh clone, plus following the README, gives a working demo in under 5 minutes.

---

## Useful follow-up prompts

- `Explain how the Topology Reasoner picked this root for batch <id>, step by step, using the logs.`
- `Add a test scenario where two fibre cuts happen in the same batch on different AGGs and make sure we get 2 incidents.`
- `Review the whole codebase against CLAUDE.md and list any place that breaks a contract.`
