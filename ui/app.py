"""NOC dashboard for the Alarm Storm Root-Cause Correlator.

    streamlit run ui/app.py
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import altair as alt  # noqa: E402
import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

import config  # noqa: E402
from common import audit, auth  # noqa: E402
from common.llm import describe as llm_describe, llm_available  # noqa: E402
from common.models import DISPATCH_TEAMS, INCIDENT_TYPES  # noqa: E402
from common.timeutil import parse_iso  # noqa: E402
from graph.batch_graph import build_batch_graph  # noqa: E402
from graph.incident_graph import build_incident_graph  # noqa: E402
from simulator.storm_gen import SCENARIOS  # noqa: E402
from ui import auth_ui, data, theme  # noqa: E402
from ui.theme import esc  # noqa: E402

logging.basicConfig(level=logging.WARNING)

st.set_page_config(page_title="StormLens NOC", page_icon=str(Path(__file__).resolve().parent / "assets" / "icon.svg"),
                   layout="wide",
                   initial_sidebar_state="auto")


def _version_tuple(v: str) -> tuple:
    return tuple(int("".join(ch for ch in part if ch.isdigit()) or 0) for part in v.split(".")[:3])


_MIN_PY, _MIN_ST = (3, 11), (1, 67, 0)
if sys.version_info < _MIN_PY or _version_tuple(st.__version__) < _MIN_ST:
    st.error(
        f"**This dashboard needs Python {'.'.join(map(str, _MIN_PY))}+ and Streamlit "
        f"{'.'.join(map(str, _MIN_ST))}+.**\n\nYou are running Python {sys.version.split()[0]} with Streamlit "
        f"{st.__version__}. Newer Streamlit and the Gemini package do not install on older Python, so pip "
        "installed old versions.\n\n**Fix:** install Python 3.12 from python.org, then in this folder run:\n\n"
        "```\npy -3.12 -m venv .venv\n.venv\\Scripts\\activate\npip install -r requirements.txt\n```\n\n"
        "and start the app again from that same terminal.", icon=":material/warning:")
    st.stop()
theme.inject_css()
st.markdown(auth_ui.AUTH_CSS, unsafe_allow_html=True)

USER: dict = {}  # the signed-in user; set by the gate at the bottom before any page runs


def can(permission: str) -> bool:
    return auth_ui.can(USER, permission)


def who() -> str:
    return auth_ui.actor(USER)


def record(action: str, target: str = "", details: dict | None = None, outcome: str = "success") -> None:
    audit.log_event(USER.get("username"), action, target, details, outcome)

SCENARIO_LABELS = {
    "fibre_cut": "Fibre cut",
    "power_outage": "Power outage",
    "equipment_failure": "Equipment failure",
    "single_cell": "Single cell",
    "noise_only": "Noise only",
}


# =====================================================================================
# helpers
# =====================================================================================
def hhmmss(ts: str | None) -> str:
    return parse_iso(ts).strftime("%H:%M:%S") if ts else "–"


def status_chips() -> list[str]:
    llm = llm_available()
    gap = data.inventory_gap()
    chips = [
        theme.chip(f"AI review: {llm_describe()}" if llm else "AI review off · template summaries",
                   theme.STATUS["good"] if llm else theme.MUTED),
        theme.chip(f"MCP tools over {config.MCP_TRANSPORT}", theme.SERIES[0]),
        theme.chip("Inventory complete" if gap == 0 else f"Inventory {gap:.0%} incomplete",
                   theme.STATUS["warning"] if gap > 0 else theme.STATUS["good"]),
    ]
    if data.live_status():
        chips.insert(0, theme.chip("Live feed running", theme.STATUS["critical"]))
    return chips


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def flash(msg: str, icon: str = ":material/check_circle:") -> None:
    st.session_state["_flash"] = (msg, icon)


def show_flash() -> None:
    if "_flash" in st.session_state:
        msg, icon = st.session_state.pop("_flash")
        st.toast(msg, icon=icon)


def require_data() -> bool:
    if data.has_data():
        return True
    theme.empty_state("◌", "No alarms yet",
                      "Load the demo dataset (one storm of each type) or generate a storm from the sidebar.")
    c = st.columns([1, 1, 1])[1]
    if c.button("Load demo dataset", type="primary", width="stretch", icon=":material/rocket_launch:"):
        with st.spinner("Generating topology and storms, running the correlator…"):
            data.load_demo(config.TOPOLOGY_GAP_RATE, alarm_loss=0.1)
        record("reset_demo", details={"source": "empty-state", "alarm_loss": 0.1})
        flash("Demo dataset loaded and correlated")
        st.rerun()
    return False


# =====================================================================================
# sidebar (below the navigation)
# =====================================================================================
def sidebar_controls() -> None:
    sb = st.sidebar
    quick_find()
    live_controls()
    if can("generate"):
        simulator_controls()
    with sb:
        st.markdown('<div style="height:6px"></div>', unsafe_allow_html=True)
        auth_ui.account_panel(USER)
        st.markdown(f'<div class="sb-foot">Triage below {config.CONFIDENCE_THRESHOLD:.0%} confidence · purity floor '
                    f'{config.PURITY_MIN:.0%} · {config.BATCH_WINDOW_SECONDS}s batch window</div>',
                    unsafe_allow_html=True)


def simulator_controls() -> None:
    sb = st.sidebar
    with sb.expander("Simulate a storm", icon=":material/thunderstorm:",
                     expanded=not data.has_data() or st.session_state.get("_sim_open", False)):
        scenario = st.selectbox("Scenario", SCENARIOS, format_func=lambda s: SCENARIO_LABELS[s], key="gen_scenario")
        noise = st.slider("Unrelated noise alarms", 0, 4, 2, key="gen_noise")
        loss_pct = st.slider("Missed alarms", 0, 30, 10, step=5, key="gen_loss", format="%d%%",
                             help="Chance that a device's alarm never reaches the NOC (lost trap, suppressed report). "
                                  "Real storms are incomplete, which lowers purity, evidence and confidence.")
        if st.button("Generate new storm", type="primary", width="stretch", icon=":material/bolt:"):
            st.session_state["_sim_open"] = True
            with st.status("Generating storm and correlating…", expanded=False) as s:
                truths, results = data.generate_storm(scenario, noise, loss_pct / 100)
                t = truths[0]
                inc = sum(r.get("incidents", 0) for r in results)
                merged = sum(r.get("threads_skipped", 0) for r in results)
                s.update(label=f"{plural(t['alarm_count'], 'alarm')} → {plural(inc, 'incident')}", state="complete")
            record("generate_storm", t["scenario_id"], {"scenario": scenario, "root": t["root_node"],
                                                        "alarms": t["alarm_count"], "incidents": inc,
                                                        "alarm_loss": loss_pct / 100})
            note = (f" — {merged} matched an open incident (same root & type within "
                    f"{config.TICKET_BUCKET_SECONDS // 60} min) and was merged, not duplicated") if merged else ""
            flash(f"{SCENARIO_LABELS[scenario]} at {t['root_node'] or 'random cells'}: {t['alarm_count']} alarms "
                  f"correlated into {plural(inc, 'incident')}{note}", ":material/bolt:")
            st.rerun()
        new = data.alarm_counts().get("new", 0)
        c1, c2 = st.columns(2)
        if c1.button("Process queue", width="stretch", disabled=new == 0,
                     help=f"{plural(new, 'new alarm')} waiting. Runs the batch worker once." if new else "No new alarms waiting"):
            res = data.process_new()
            record("process_queue", details={"batches": len(res)})
            flash(f"Processed {len(res)} batch(es)", ":material/check_circle:")
            st.rerun()
        with c2.popover("Reset", width="stretch", disabled=not can("reset_data"),
                        help=None if can("reset_data") else "Administrators only"):
            gap = st.select_slider("Inventory gap rate", [0.0, 0.1, 0.25, 0.4], value=0.0,
                                   format_func=lambda v: f"{v:.0%}")
            demo_loss = st.select_slider("Missed alarms", [0, 5, 10, 20], value=10, format_func=lambda v: f"{v}%")
            st.caption("Deletes all alarms, tickets and checkpoints, then loads one storm of each type. "
                       "User accounts and the audit log are kept.")
            if st.button("Reset and load demo", type="primary", width="stretch"):
                if data.live_status():
                    data.stop_live()
                with st.spinner("Rebuilding demo data…"):
                    data.load_demo(gap, alarm_loss=demo_loss / 100)
                record("reset_demo", details={"gap_rate": gap, "alarm_loss": demo_loss / 100})
                flash("Demo data reset", ":material/restart_alt:")
                st.rerun()


def live_controls() -> None:
    """Live mode: background storm feed (leads/admins) + auto-refresh for everyone."""
    sb = st.sidebar
    pid = data.live_status()
    with sb.container(border=True):
        st.markdown(f'<span class="live {"" if pid else "off"}"><i></i>{"Live feed running" if pid else "Live feed off"}'
                    f'</span>', unsafe_allow_html=True)
        if can("live_mode"):
            if pid:
                if st.button("Stop live feed", width="stretch", icon=":material/stop_circle:"):
                    data.stop_live()
                    record("live_stop", details={"pid": pid})
                    flash("Live feed stopped", ":material/stop_circle:")
                    st.rerun()
            else:
                options = [20, 30, 45, 60, 120]
                every = st.select_slider("New storm every", options,
                                         value=config.LIVE_FEED_INTERVAL_SECONDS
                                         if config.LIVE_FEED_INTERVAL_SECONDS in options else 45,
                                         format_func=lambda v: f"{v}s", key="live_every")
                if st.button("Start live feed", width="stretch", icon=":material/play_arrow:"):
                    new_pid = data.start_live(every, 0.1)
                    record("live_start", details={"pid": new_pid, "interval": every})
                    st.session_state["auto_refresh"] = True
                    flash(f"Live feed started: a new storm every {every}s", ":material/play_arrow:")
                    st.rerun()
        st.session_state.setdefault("auto_refresh", bool(pid))
        auto = st.toggle("Refresh when data changes", key="auto_refresh",
                         help="Refresh the page as soon as new alarms, incidents or tickets arrive (checks every 10 s).")
        if auto:
            _auto_refresh()


@st.fragment(run_every=10)
def _auto_refresh() -> None:
    version = data.data_version()
    previous = st.session_state.get("_data_version")
    st.session_state["_data_version"] = version
    st.caption(f"Watching for changes · last check {time.strftime('%H:%M:%S')}")
    if previous is not None and version != previous:
        st.rerun(scope="app")


# =====================================================================================
# pages
# =====================================================================================
def page_overview() -> None:
    theme.header("Network Operations Overview",
                 "Every alarm storm, collapsed into the incidents behind it.", status_chips())
    if not require_data():
        return
    counts = data.alarm_counts()
    bl = data.batches()
    incs = data.incidents()
    pend = data.pending()
    tix = data.tickets()
    raw_total = sum(counts.values())
    inc_total = len(incs)
    open_subs = sum((c.get("affected_subscribers") or 0) for _, c in pend)
    dispatched = sum(1 for t in tix if t["status"] == "dispatched")
    critical = sum(b.get("critical_count", 0) for b in bl)
    stats = data.decision_stats(incs)
    if can("manage_users"):
        onboarding_checklist(stats)
    deduped = sum((b.get("deduped") or 0) for b in bl)
    theme.funnel([
        {"label": "Raw alarms received", "value": raw_total, "kind": "storm",
          "note": f"{critical:,} critical" + (f" · {counts.get('new', 0)} not processed yet" if counts.get("new") else "")},
        {"label": "Unique alarms", "value": deduped, "note": "repeats and flapping merged"},
        {"label": "Incidents", "value": inc_total,
          "note": f"{raw_total / inc_total:.1f}× fewer items to read" if inc_total else "none yet"},
        {"label": "Waiting on a decision", "value": len(pend), "kind": "hot" if pend else "",
          "note": (f"{stats['overdue']} overdue · " if stats["overdue"] else "") + f"{open_subs:,} subscribers at stake"},
    ])
    theme.kpis([
        {"label": "Mean time to decide", "value": data.fmt_minutes(stats["mtta_min"]),
         "foot": f"{plural(stats['decided'], 'decision')} · target {config.DECISION_SLA_MINUTES} min"},
        {"label": "Tickets dispatched", "value": f"{dispatched}", "foot": f"{len(tix)} tickets in total"},
        {"label": "Batches processed", "value": f"{len(bl)}", "foot": f"{config.BATCH_WINDOW_SECONDS}s quiet closes a batch"},
        {"label": "Critical alarms hidden", "value": f"{max(critical - inc_total, 0):,}",
         "foot": "vs. a severity filter showing every critical alarm"},
    ])

    left, right = st.columns([1.55, 1], gap="large")
    with left:
        theme.section("Alarm storm compression per batch", "raw → deduplicated → incidents")
        rows = []
        for b in sorted(bl, key=lambda x: x["first_ts"]):
            label = hhmmss(b["first_ts"])
            for stage, val in (("Raw alarms", b["alarm_count"]), ("Deduplicated", b.get("deduped")),
                               ("Incidents", b.get("incidents"))):
                if val is not None:
                    rows.append({"batch": label, "stage": stage, "count": val, "batch_id": b["batch_id"]})
        if rows:
            df = pd.DataFrame(rows)
            order = ["Raw alarms", "Deduplicated", "Incidents"]
            chart = alt.Chart(df).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, width={"band": 0.9}).encode(
                x=alt.X("batch:N", title="Batch start (simulated time)", sort=None, axis=alt.Axis(labelAngle=0)),
                xOffset=alt.XOffset("stage:N", sort=order),
                y=alt.Y("count:Q", title="Count"),
                color=alt.Color("stage:N", sort=order, title=None,
                                scale=alt.Scale(domain=order, range=theme.SERIES)),
                tooltip=[alt.Tooltip("batch_id:N", title="Batch"), alt.Tooltip("stage:N", title="Stage"),
                         alt.Tooltip("count:Q", title="Count")],
            )
            st.altair_chart(theme.style_chart(chart, 290), width="stretch")
    with right:
        theme.section("Needs your decision", f"{len(pend)} pending")
        if not pend:
            theme.empty_state("✓", "Queue clear", "Nothing is waiting for a decision.")
        for _tid, c in pend[:5]:
            kind = theme.confidence_kind(c["confidence"], config.CONFIDENCE_THRESHOLD)
            conf_txt = f"{c['confidence']:.0%}"
            subs = c.get("affected_subscribers")
            st.markdown(
                f'<div class="inc-card {"triage" if c["kind"] == "triage" else "approval"}" style="padding:11px 14px;margin-bottom:8px">'
                f'<div class="inc-top"><div><div class="inc-title" style="font-size:1rem">{esc(c["type_label"])} · '
                f'<code>{esc(c["root_node"])}</code></div><div class="inc-meta">{plural(c["alarm_count"], "alarm")} · '
                f'{(f"{subs:,}" if subs is not None else "–")} subscribers · batch {hhmmss(c["batch_id"])}</div></div>'
                f'<div class="inc-badges">{theme.priority_badge(c.get("priority"))}'
                f'{theme.badge(conf_txt, kind)}'
                f'{theme.badge("Triage", "warning") if c["kind"] == "triage" else ""}</div></div></div>',
                unsafe_allow_html=True)
        if pend:
            st.page_link(PAGES["approvals"], label="Open approval queue", icon=":material/fact_check:")

    theme.section("Incident log", "every correlated incident and where it is in the workflow")
    tstat = {t["ticket_id"]: t["status"] for t in tix}
    ticket_label = {"dispatched": "Dispatched", "awaiting_bulk_approval": "Awaiting bulk approval",
                    "rejected": "Rejected (kept for audit)", "resolved": "Resolved"}

    def status_of(i: dict) -> str:
        tk = (i.get("ticket") or {}).get("ticket_id")
        if i["status"] == "ticketed" and tk in tstat:
            return ticket_label.get(tstat[tk], tstat[tk])
        return {"awaiting_approval": "Awaiting approval", "awaiting_triage": "Awaiting triage",
                "closed_no_ticket": "Closed (triage reject)"}.get(i["status"], i["status"])

    if incs:
        df = pd.DataFrame([{
            "Detected": hhmmss(i.get("window_start")),
            "Type": theme.TYPE_META.get(i.get("incident_type"), (i.get("incident_type"), ""))[0],
            "Root": i.get("root_node"),
            "Confidence": round(i.get("confidence") or 0, 2),
            "Alarms": len(i.get("alarm_ids", [])),
            "Subscribers": i.get("affected_subscribers") if i.get("affected_subscribers") is not None
            else (i.get("ticket") or {}).get("affected_subscribers"),
            "Status": status_of(i),
            "Ticket": (i.get("ticket") or {}).get("ticket_id", "–"),
            "Gaps": len(i.get("gaps") or []),
        } for i in sorted(incs, key=lambda x: x.get("window_start", ""), reverse=True)])
        st.dataframe(df, hide_index=True, width="stretch", column_config={
            "Confidence": st.column_config.ProgressColumn("Confidence", min_value=0, max_value=1, format="percent"),
            "Subscribers": st.column_config.NumberColumn("Subscribers", format="localized"),
            "Gaps": st.column_config.NumberColumn("Gaps", help="Incident nodes missing from / unlinked in the inventory"),
        })


def _fact(label: str, value: str, sub: str = "", bar: float | None = None, bar_color: str = theme.ACCENT) -> str:
    b = (f'<div class="bar"><span style="width:{max(0.0, min(1.0, bar)) * 100:.0f}%;background:{bar_color}"></span></div>'
         if bar is not None else "")
    s = f'<div class="fact-s">{esc(sub)}</div>' if sub else ""
    return f'<div class="fact"><div class="fact-l">{esc(label)}</div><div class="fact-v">{esc(value)}</div>{s}{b}</div>'


def render_card(tid: str, c: dict) -> None:
    thr = config.CONFIDENCE_THRESHOLD
    kind = theme.confidence_kind(c["confidence"], thr)
    subs = c.get("affected_subscribers")
    subs_txt = "–" if subs is None else (f"≥ {subs:,}" if c.get("impact_complete") is False else f"{subs:,}")
    badges = [sla_badge(c.get("detected_at")), theme.type_badge(c["incident_type"]), theme.priority_badge(c.get("priority"))]
    if c["kind"] == "triage":
        badges.append(theme.badge("Needs triage", "warning"))
    if c.get("llm_agrees") is True and llm_available():
        badges.append(theme.badge("Gemini agrees", "good"))
    elif c.get("llm_agrees") is False:
        badges.append(theme.badge("Gemini disagrees", "critical"))
    facts = "".join([
        _fact("Confidence", f"{c['confidence']:.0%}",
              "below threshold" if c["confidence"] < thr else f"purity {c['purity']:.0%} · evidence {c['evidence']:.1f}",
              c["confidence"], theme.STATUS[kind]),
        _fact("Subscribers", subs_txt, "lower bound" if c.get("impact_complete") is False else "estimated impact"),
        _fact("Cells down", "–" if c.get("affected_cells") is None else str(c["affected_cells"]), "below root"),
        _fact("Alarms", str(c["alarm_count"]), "on " + plural(len(c["alarm_types"]), "device")),
        _fact("Completeness", f"{c['completeness']:.0%}", plural(len(c["gaps"]), "gap node") if c["gaps"] else "inventory complete", c["completeness"],
              theme.STATUS["good"] if c["completeness"] >= 0.999 else theme.STATUS["warning"]),
    ])
    concerns = list(c.get("triage_reasons") or [])
    concerns += [x for x in c.get("concerns") or [] if x not in concerns]
    concerns_html = ""
    if concerns:
        concerns_html = ('<div class="concerns"><b>Concerns</b><ul>' +
                         "".join(f"<li>{esc(x)}</li>" for x in concerns) + "</ul></div>")
    gaps_html = ""
    if c["gaps"]:
        gaps_html = ('<div style="margin:2px 0 8px 0;color:#898781;font-size:.78rem">Topology gaps: ' +
                     "".join(f'<span class="node-chip">{esc(g)}</span>' for g in c["gaps"]) + "</div>")
    st.markdown(
        f'<div class="inc-card bare"><div class="inc-top"><div>'
        f'<div class="inc-title">{esc(c["type_label"])} at <code>{esc(c["root_node"])}</code></div>'
        f'<div class="inc-meta">{esc(c["incident_id"])} · root type {esc(c.get("root_type") or "unknown")}'
        f'{"" if c.get("root_known", True) else " (not in inventory)"} · window {hhmmss(c["window_start"])}–'
        f'{hhmmss(c["window_end"])} · proposed team <b>{esc(c["proposed_dispatch_team"])}</b></div></div>'
        f'<div class="inc-badges">{"".join(badges)}</div></div>'
        f'<div class="facts">{facts}</div>'
        f'<div class="summary">{esc(c["summary"])}</div>{concerns_html}{gaps_html}</div>',
        unsafe_allow_html=True)

    approver = who()
    allowed = can("approve")
    deny = None if allowed else "Only NOC leads and administrators can decide on incidents"
    details = {"root": c["root_node"], "type": c["incident_type"], "kind": c["kind"], "confidence": c["confidence"]}
    b1, b2, b3, b4, b5 = st.columns([1, 1, 1.25, 0.9, 2.0])
    if b1.button("Approve", key=f"ap-{tid}", type="primary", icon=":material/check_circle:", width="stretch", disabled=not allowed, help=deny):
        _act(lambda: data.resume(tid, "approve", approver), f"Approved {c['root_node']} — ticket dispatched",
             audit_action=("approve", tid, details))
    if b2.button("Reject", key=f"rj-{tid}", icon=":material/close:", width="stretch", disabled=not allowed, help=deny):
        reject_dialog(tid, c["root_node"], c["kind"], details)
    if b4.button("Details", key=f"dt-{tid}", icon=":material/search:", width="stretch"):
        open_incident(tid)
    with b3.popover("Edit & approve", icon=":material/edit:", width="stretch", disabled=not allowed, help=deny):
        with st.form(f"ed-{tid}", border=False):
            itype = st.selectbox("Incident type", INCIDENT_TYPES, index=INCIDENT_TYPES.index(c["incident_type"]),
                                 format_func=lambda t: theme.TYPE_META[t][0])
            teams = sorted(set(DISPATCH_TEAMS.values()))
            team = st.selectbox("Dispatch team", teams, index=teams.index(c["proposed_dispatch_team"]))
            note = st.text_input("Note (optional)")
            if st.form_submit_button("Apply edits and dispatch", type="primary", width="stretch"):
                _act(lambda: data.resume(tid, "edit", approver, itype, team, note),
                     f"Edited and dispatched {c['root_node']} → {team}",
                     audit_action=("edit", tid, {**details, "new_type": itype, "team": team, "note": note}))
    with b5.expander("Topology & evidence"):
        _topology_panel(c, key=f"tp-{tid}")


def _act(fn, msg: str, icon: str = ":material/check_circle:", audit_action: tuple | None = None) -> None:
    try:
        fn()
        if audit_action:
            record(*audit_action)
        flash(msg, icon)
    except ValueError as exc:
        if "not waiting for a decision" not in str(exc):
            flash(f"Action failed: {exc}", ":material/warning:")
        else:  # another lead decided first (or a double click): not an error, just stale
            if audit_action:
                record(audit_action[0], audit_action[1], audit_action[2], outcome="already_decided")
            flash("This incident was already decided by someone else. The list has been refreshed.", ":material/info:")
    except Exception as exc:  # surface, never crash the page
        if audit_action:
            record(audit_action[0], audit_action[1], {**audit_action[2], "error": str(exc)}, outcome="failed")
        flash(f"Action failed: {exc}", ":material/warning:")
    st.rerun()


@st.dialog("Reject incident")
def reject_dialog(tid: str, root: str, kind: str, details: dict) -> None:
    effect = ("It will be **closed without a ticket**." if kind == "triage"
              else "A **rejected ticket is kept for audit**; nobody is dispatched.")
    st.markdown(f"Reject the incident at **{esc(root)}**? {effect}")
    reason = st.text_area("Reason (required, recorded on the ticket and in the audit log)", max_chars=300,
                          placeholder="e.g. planned maintenance window; duplicate of TCK-1234; sensor fault")
    a, b = st.columns(2)
    if a.button("Reject incident", type="primary", icon=":material/close:", width="stretch"):
        if len(reason.strip()) < 5:
            st.error("Please give a short reason (at least 5 characters).")
            return
        msg = "closed without a ticket" if kind == "triage" else "rejected ticket kept for audit"
        _act(lambda: data.resume(tid, "reject", who(), note=reason.strip()), f"Rejected {root} — {msg}", ":material/close:",
             audit_action=("reject", tid, {**details, "reason": reason.strip()}))
    if b.button("Cancel", width="stretch"):
        st.rerun()


def sla_badge(detected_at: str | None) -> str:
    age = data.minutes_since(detected_at)
    if age is None:
        return ""
    sla = config.DECISION_SLA_MINUTES
    kind = "critical" if age > sla else "warning" if age > sla / 3 else "neutral"
    label = f"overdue · {data.fmt_minutes(age)}" if age > sla else f"waiting {data.fmt_minutes(age)}"
    return theme.badge(label, kind, "")


def onboarding_checklist(stats: dict) -> None:
    """Admin getting-started guide, shown until every step is done (or dismissed this session)."""
    if st.session_state.get("hide_onboarding"):
        return
    events = audit.read_events()
    acts = {e["action"] for e in events}
    roles = {u["role"] for u in auth.list_users()}
    steps = [
        ("Load alarm data", data.has_data(), "Load the demo or simulate a storm from the sidebar.", None),
        ("Add a NOC lead", "lead" in roles, "Leads approve incidents. Add one on Users & roles.", "users"),
        ("Make the first decision", stats["decided"] > 0 or bool(acts & {"approve", "reject", "edit"}),
         "Approve or reject an incident in the queue.", "approvals"),
        ("Try live mode", "live_start" in acts, "Start the live feed in the sidebar and watch storms arrive.", None),
        ("Measure accuracy", data.eval_outputs()[0] is not None, "Run the evaluation report.", "evaluation"),
    ]
    done = sum(ok for _, ok, _, _ in steps)
    if done == len(steps):
        return
    with st.container(key="onboarding"):
        top_l, top_r = st.columns([5, 1], vertical_alignment="center")
        top_l.markdown(f"**Set up StormLens** — {done} of {len(steps)} steps done")
        if top_r.button("Hide", key="hide_onb", type="tertiary"):
            st.session_state["hide_onboarding"] = True
            st.rerun()
        st.progress(done / len(steps))
        cols = st.columns(len(steps))
        for col, (title, ok, hint, page) in zip(cols, steps):
            with col:
                st.markdown(theme.step_html(title, ok, hint), unsafe_allow_html=True)
                if page and not ok:
                    st.page_link(PAGES[page], label="Open", icon=":material/arrow_forward:")


def _quick_find_changed() -> None:
    choice = st.session_state.get("quick_find")
    if choice:
        st.session_state["focus_incident"] = choice
        st.session_state["_goto_incident"] = True
        st.session_state["quick_find"] = None


def quick_find() -> None:
    incs = sorted(data.incidents(), key=lambda i: i.get("window_start", ""), reverse=True)
    if not incs:
        return
    labels = {i["thread_id"]: " · ".join(filter(None, [
        i["root_node"], theme.TYPE_META.get(i["incident_type"], (i["incident_type"], ""))[0], i.get("incident_id"),
        (i.get("ticket") or {}).get("ticket_id"), STATUS_LABELS.get(i["status"], i["status"])])) for i in incs}
    st.sidebar.selectbox("Quick find", list(labels), index=None, format_func=lambda x: labels[x], key="quick_find",
                         placeholder="Find an incident, node or ticket", on_change=_quick_find_changed,
                         label_visibility="collapsed")


def _record_export(name: str, rows: int | None = None) -> None:
    record("export", name, {"rows": rows} if rows is not None else {})


def open_incident(thread_id: str) -> None:
    st.session_state["focus_incident"] = thread_id
    st.switch_page(PAGES["incident"])


def _topology_panel(inc: dict, key: str) -> None:
    try:
        dot, info = data.topology_dot(inc)
    except Exception as exc:
        st.warning(f"Topology unavailable: {exc}")
        return
    st.graphviz_chart(dot)
    st.markdown(theme.legend([("Alarmed", theme.STATUS["critical"]), ("Root cause", theme.STATUS["warning"]),
                              ("Healthy", "#3d4654"), ("Not in inventory", theme.MUTED)],
                             dashed=["Not in inventory", "Root cause"]), unsafe_allow_html=True)
    rows = [{"Node": n, "Alarm types": ", ".join(t)} for n, t in (inc.get("alarm_types") or {}).items()]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", key=key)


def page_approvals() -> None:
    pend = data.pending()
    theme.header("Approval queue", "Nothing is dispatched until a NOC lead approves it (LangGraph interrupt)",
                 status_chips())
    if not require_data():
        return
    appr = [(t, c) for t, c in pend if c["kind"] == "approval"]
    tri = [(t, c) for t, c in pend if c["kind"] == "triage"]
    theme.kpis([
        {"label": "Awaiting approval", "value": str(len(appr)), "variant": "accent" if appr else ""},
        {"label": "Awaiting triage", "value": str(len(tri)), "variant": "alert" if tri else "",
         "foot": f"confidence < {config.CONFIDENCE_THRESHOLD:.0%}, unknown type, possible common cause or LLM doubt"},
        {"label": "Subscribers at stake", "value": f"{sum((c.get('affected_subscribers') or 0) for _, c in pend):,}"},
        {"label": "Raw alarms behind them", "value": f"{sum(c['alarm_count'] for _, c in pend):,}"},
    ])
    if not pend:
        theme.empty_state("✓", "Queue is clear", "Every incident has been decided. Generate a storm to see a new card.")
        return
    if not can("approve"):
        st.info(f"You are signed in as **{auth.ROLE_LABELS[USER['role']]}**: you can review incidents, but only NOC "
                "leads and administrators can approve, reject or edit them.", icon=":material/lock:")
    filt = st.segmented_control("Show", ["All", "Approval", "Triage"], default="All", key="ap_filter")
    for tid, c in pend:
        if filt == "Approval" and c["kind"] != "approval" or filt == "Triage" and c["kind"] != "triage":
            continue
        with st.container(key=f"card-{c['kind']}-{tid}"):
            render_card(tid, c)


def page_tickets() -> None:
    theme.header("Tickets", "Created idempotently through ticket-mcp (one ticket per root × type × 15-min bucket)",
                 status_chips())
    if not require_data():
        return
    all_t = data.tickets()
    by = {s: sum(1 for t in all_t if t["status"] == s) for s in ("dispatched", "awaiting_bulk_approval", "rejected", "resolved")}
    theme.kpis([
        {"label": "Dispatched", "value": str(by["dispatched"]), "variant": "accent"},
        {"label": "Awaiting bulk approval", "value": str(by["awaiting_bulk_approval"]),
         "variant": "alert" if by["awaiting_bulk_approval"] else "", "foot": "single-site faults (P3)"},
        {"label": "Rejected (audit)", "value": str(by["rejected"])},
        {"label": "Resolved", "value": str(by["resolved"])},
        {"label": "Subscribers covered", "value": f"{sum(t['affected_subscribers'] for t in all_t if t['status'] != 'rejected'):,}"},
    ])
    c1, c2 = st.columns([3, 1.2], vertical_alignment="bottom")
    status = c1.segmented_control("Status filter", ["all", "dispatched", "awaiting_bulk_approval", "rejected", "resolved"],
                                  default="all", format_func=lambda s: "All" if s == "all" else theme.TICKET_STATUS[s][1],
                                  key="tk_filter")
    bulk = [t for t in all_t if t["status"] == "awaiting_bulk_approval"]
    if c2.button(f"Bulk-approve {len(bulk)} single-site", type="primary", disabled=not bulk or not can("approve"),
                 width="stretch", icon=":material/inventory_2:", help=None if can("approve") else "NOC leads and administrators only"):
        n = data.bulk_approve([t["ticket_id"] for t in bulk], who())
        record("bulk_approve", details={"tickets": [t["ticket_id"] for t in bulk], "count": n})
        flash(f"Bulk-approved {plural(n, 'single-site ticket')} → remote_noc_l1")
        st.rerun()
    rows = data.tickets(None if status in (None, "all") else status)
    if not rows:
        theme.empty_state("—", "No tickets", "Approve an incident or generate a single-cell storm.")
        return
    df = pd.DataFrame([{
        "Ticket": t["ticket_id"], "Priority": t["priority"],
        "Status": {"dispatched": "Dispatched", "awaiting_bulk_approval": "Awaiting bulk approval",
                   "rejected": "Rejected", "resolved": "Resolved"}.get(t["status"], t["status"]),
        "Type": theme.TYPE_META.get(t["incident_type"], (t["incident_type"], ""))[0], "Root": t["root_node"],
        "Subscribers": t["affected_subscribers"], "Confidence": round(t["confidence"] or 0, 2), "Team": t["dispatch_team"],
        "Alarms": t["alarm_count"], "Approved by": t.get("approved_by") or "–", "Created": t["created_at"][:19].replace("T", " "),
    } for t in rows])
    sel = st.dataframe(df, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                       key="tk_table", column_config={
                           "Confidence": st.column_config.ProgressColumn(min_value=0, max_value=1, format="percent"),
                           "Subscribers": st.column_config.NumberColumn(format="localized")})
    picked = sel.selection.rows if sel and sel.selection else []
    if picked:
        t = rows[picked[0]]
        theme.section(f"{t['ticket_id']} — {t['title']}", f"idempotency key {t['idempotency_key']}")
        st.markdown(f'{theme.status_badge(t["status"])} {theme.priority_badge(t["priority"])} '
                    f'{theme.type_badge(t["incident_type"])}', unsafe_allow_html=True)
        st.markdown(f'<div class="summary" style="margin-top:10px">{esc(t["summary"])}</div>', unsafe_allow_html=True)
        a, b, _ = st.columns([1, 1, 3])
        if t["status"] in ("dispatched", "awaiting_bulk_approval") and a.button(
                "Mark resolved", icon=":material/task_alt:", disabled=not can("resolve_tickets")):
            data.set_ticket_status(t["ticket_id"], "resolved")
            record("ticket_status", t["ticket_id"], {"status": "resolved"})
            flash(f"{t['ticket_id']} resolved")
            st.rerun()
        if t["status"] == "awaiting_bulk_approval" and b.button("Dispatch now", type="primary", icon=":material/local_shipping:",
                                                                 disabled=not can("approve")):
            data.set_ticket_status(t["ticket_id"], "dispatched", who())
            record("ticket_status", t["ticket_id"], {"status": "dispatched"})
            flash(f"{t['ticket_id']} dispatched")
            st.rerun()
    else:
        st.caption("Select a row to see the full ticket summary and actions.")


def page_storms() -> None:
    theme.header("Storm view", "What the network shouted vs. what the engineer has to read", status_chips())
    if not require_data():
        return
    bl = data.batches()
    if not bl:
        theme.empty_state("◌", "No batches yet", "Alarms are waiting in the queue — press “Process queue”.")
        return
    labels = {b["batch_id"]: f"{hhmmss(b['first_ts'])} · {b['alarm_count']} alarms · "
                             f"{plural(b['incidents'], 'incident') if b.get('incidents') is not None else '? incidents'}" for b in bl}
    bid = st.selectbox("Batch", [b["batch_id"] for b in bl], format_func=lambda x: labels[x])
    b = next(x for x in bl if x["batch_id"] == bid)
    dedup = b.get("deduped") or 0
    n_inc = b.get("incidents") or 0
    theme.kpis([
        {"label": "Raw alarms", "value": str(b["alarm_count"]), "foot": f"{b['critical_count']} critical"},
        {"label": "Deduplicated", "value": str(dedup), "foot": "unique (node, type, peer)"},
        {"label": "Incidents", "value": str(n_inc), "variant": "accent"},
        {"label": "Compression", "value": f"{b['alarm_count'] / n_inc:.1f}×" if n_inc else "–"},
        {"label": "Window", "value": f"{(parse_iso(b['last_ts']) - parse_iso(b['first_ts'])).total_seconds():.0f}s",
         "foot": f"{hhmmss(b['first_ts'])} → {hhmmss(b['last_ts'])}"},
    ])
    df = data.batch_alarms(bid)
    left, right = st.columns([1.7, 1], gap="large")
    with left:
        theme.section("Alarm timeline", "each mark is one raw alarm · hover for details")
        order = df.sort_values(["node_id"]).node_id.unique().tolist()
        rank = {"CORE": 0, "AGG": 1, "SPAN": 2, "ACC": 3, "CELL": 4}
        order.sort(key=lambda n: (rank.get(n.split("-")[0], 9), n))
        groups = ["SERVICE", "LOCAL", "INFO"]
        chart = alt.Chart(df).mark_point(filled=True, size=70, opacity=0.9, stroke=theme.SURFACE, strokeWidth=1.5).encode(
            x=alt.X("t_plus_s:Q", title="Seconds since batch start"),
            y=alt.Y("node_id:N", sort=order, title=None),
            color=alt.Color("group:N", title="Alarm group", scale=alt.Scale(domain=groups, range=theme.SERIES)),
            shape=alt.Shape("group:N", title="Alarm group",
                            scale=alt.Scale(domain=groups, range=["circle", "diamond", "triangle-up"])),
            tooltip=["time:N", "node_id:N", "alarm_type:N", "severity:N", "peer_node:N", "raw_text:N"],
        )
        st.altair_chart(theme.style_chart(chart, 70 + 26 * len(order)), width="stretch")
    with right:
        theme.section("Incidents in this batch", "")
        for inc in b.get("incident_list", []):
            kind = theme.confidence_kind(inc["confidence"], config.CONFIDENCE_THRESHOLD)
            conf_txt = f"{inc['confidence']:.0%}"
            st.markdown(
                f'<div class="inc-card" style="padding:10px 14px;margin-bottom:8px"><div class="inc-top"><div>'
                f'<div class="inc-title" style="font-size:.98rem">{esc(theme.TYPE_META[inc["incident_type"]][0])} · '
                f'<code>{esc(inc["root_node"])}</code></div><div class="inc-meta">{plural(len(inc["alarm_ids"]), "alarm")} · '
                f'{plural(len(inc["alarm_types"]), "device")} · purity {inc["purity"]:.0%}</div></div>'
                f'<div class="inc-badges">{theme.badge(conf_txt, kind)}</div></div></div>',
                unsafe_allow_html=True)
        info_n = int((df["group"] == "INFO").sum())
        if info_n:
            st.caption(f"{plural(info_n, 'INFO alarm')} (HIGH_TEMP/HIGH_BER) were kept aside and never drive inference.")
    theme.section("Raw alarms", f"{len(df)} rows")
    g = st.pills("Filter groups", ["SERVICE", "LOCAL", "INFO"], selection_mode="multi",
                 default=["SERVICE", "LOCAL", "INFO"], key="st_groups")
    view = df[df["group"].isin(g or [])].assign(peer_node=lambda d: d["peer_node"].fillna("–"))
    st.dataframe(view[["time", "node_id", "alarm_type", "group", "severity", "peer_node", "raw_text", "alarm_id"]],
                 hide_index=True, width="stretch", height=320)


def page_topology() -> None:
    theme.header("Topology view", "Root cause in context: upstream path to core and the subtree it took down",
                 status_chips())
    if not require_data():
        return
    incs = data.incidents()
    if not incs:
        theme.empty_state("◌", "No incidents yet", "Generate a storm to see its topology.")
        return
    incs = sorted(incs, key=lambda i: (-len(i.get("alarm_ids", [])), i.get("window_start", "")))
    labels = {i["thread_id"]: f"{theme.TYPE_META.get(i['incident_type'], ('?', ''))[0]} · {i['root_node']} · "
                              f"{len(i['alarm_ids'])} alarms · {hhmmss(i['window_start'])}" for i in incs}
    tid = st.selectbox("Incident", list(labels), format_func=lambda x: labels[x])
    inc = next(i for i in incs if i["thread_id"] == tid)
    c1, c2 = st.columns([2.4, 1], gap="large")
    with c1:
        _topology_panel(inc, key="topo-main")
    with c2:
        kind = theme.confidence_kind(inc["confidence"], config.CONFIDENCE_THRESHOLD)
        conf_txt = f"{inc['confidence']:.0%} confidence"
        st.markdown(f'{theme.type_badge(inc["incident_type"])} {theme.badge(conf_txt, kind)}',
                    unsafe_allow_html=True)
        st.markdown(f'<div class="summary" style="margin-top:10px">{esc(inc.get("summary"))}</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="facts" style="grid-template-columns:1fr 1fr">'
            + _fact("Purity", f"{inc['purity']:.0%}") + _fact("Evidence", f"{inc['evidence']:.1f}")
            + _fact("Completeness", f"{inc['completeness']:.0%}") + _fact("Gaps", str(len(inc.get('gaps') or [])))
            + "</div>", unsafe_allow_html=True)
        st.caption("Confidence = purity × evidence × completeness. Nodes drawn dashed have no inventory "
                   "record; their links are inferred from the naming convention.")


def page_evaluation() -> None:
    theme.header("Evaluation", "Seeded scenarios vs. ground truth at inventory gap rates 0%, 10% and 25%", status_chips())
    summary, results, report = data.eval_outputs()
    c1, c2 = st.columns([1, 4], vertical_alignment="bottom")
    n = c1.number_input("Scenarios per gap rate", 6, 200, 30, step=6)
    if c2.button("Run evaluation", type="primary", icon=":material/science:", disabled=not can("run_eval"),
                 help=None if can("run_eval") else "NOC leads and administrators only"):
        with st.status(f"Running {n} scenarios × 3 gap rates (USE_LLM=False)…", expanded=False) as s:
            code, out, secs = data.run_eval_subprocess(int(n))
            s.update(label=f"Finished in {secs:.0f}s" if code == 0 else "Evaluation failed",
                     state="complete" if code == 0 else "error")
            if code != 0:
                st.code(out)
        record("run_eval", details={"n": int(n), "exit_code": code, "seconds": round(secs, 1)},
               outcome="success" if code == 0 else "failed")
        if code == 0:
            flash("Evaluation report updated")
            st.rerun()
    if summary is None:
        theme.empty_state("◌", "No evaluation yet", "Run the evaluation to measure accuracy, compression and idempotency.")
        return
    base = summary.iloc[0]
    worst = summary.iloc[-1]
    theme.kpis([
        {"label": "Root-cause accuracy", "value": f"{base['root_accuracy']:.0%}", "foot": f"complete inventory (n={int(base['scenarios'])})",
         "variant": "accent"},
        {"label": f"Accuracy @ {worst['gap_rate']:.0%} gaps", "value": f"{worst['root_accuracy']:.0%}",
         "foot": f"confidence {worst['conf_correct']:.2f} when correct"},
        {"label": "Compression", "value": f"{base['compression']:.1f}×", "foot": "raw alarms per incident"},
        {"label": "Noise vs. baseline", "value": f"{int(base['critical_alarms_baseline'])} → {int(base['incidents'])}",
         "foot": "critical alarms → incident cards"},
        {"label": "Duplicate tickets", "value": str(int(summary["duplicate_tickets"].sum())),
         "foot": "after replaying every batch"},
    ])
    s = summary.copy()
    s["gap"] = s["gap_rate"].map(lambda v: f"{v:.0%}")
    gaps_order = s["gap"].tolist()
    a, b, c = st.columns(3, gap="medium")
    with a:
        theme.section("Root-cause accuracy", "by inventory gap rate")
        ch = alt.Chart(s).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, color=theme.SERIES[0], width={"band": 0.55}).encode(
            x=alt.X("gap:N", sort=gaps_order, title="Gap rate", axis=alt.Axis(labelAngle=0)),
            y=alt.Y("root_accuracy:Q", title=None, scale=alt.Scale(domain=[0, 1]), axis=alt.Axis(format="%")),
            tooltip=[alt.Tooltip("gap:N", title="Gap rate"), alt.Tooltip("root_accuracy:Q", format=".1%", title="Accuracy")])
        st.altair_chart(theme.style_chart(ch, 220), width="stretch")
    with b:
        theme.section("Mean confidence", "falls as the inventory degrades")
        ch = alt.Chart(s).mark_line(point=alt.OverlayMarkDef(size=70, filled=True), strokeWidth=2, color=theme.SERIES[0]).encode(
            x=alt.X("gap:N", sort=gaps_order, title="Gap rate", axis=alt.Axis(labelAngle=0)),
            y=alt.Y("conf_correct:Q", title=None, scale=alt.Scale(domain=[0, 1])),
            tooltip=[alt.Tooltip("gap:N", title="Gap rate"), alt.Tooltip("conf_correct:Q", format=".2f", title="Confidence (correct)")])
        st.altair_chart(theme.style_chart(ch, 220), width="stretch")
    with c:
        theme.section("Subscriber estimate error", "mean absolute % error")
        ch = alt.Chart(s).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, color=theme.SERIES[0], width={"band": 0.55}).encode(
            x=alt.X("gap:N", sort=gaps_order, title="Gap rate", axis=alt.Axis(labelAngle=0)),
            y=alt.Y("subs_mape_pct:Q", title=None),
            tooltip=[alt.Tooltip("gap:N", title="Gap rate"), alt.Tooltip("subs_mape_pct:Q", format=".1f", title="MAPE %")])
        st.altair_chart(theme.style_chart(ch, 220), width="stretch")

    theme.section("Severity-filter baseline vs. correlator", "items an engineer must read")
    long = pd.concat([
        pd.DataFrame({"gap": s["gap"], "view": "Critical alarms (severity filter)", "items": s["critical_alarms_baseline"]}),
        pd.DataFrame({"gap": s["gap"], "view": "Incident cards (correlator)", "items": s["incidents"]}),
    ])
    views = ["Critical alarms (severity filter)", "Incident cards (correlator)"]
    ch = alt.Chart(long).mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4, height={"band": 0.8}).encode(
        y=alt.Y("gap:N", sort=gaps_order, title="Gap rate"), yOffset=alt.YOffset("view:N", sort=views),
        x=alt.X("items:Q", title="Items shown"),
        color=alt.Color("view:N", sort=views, title=None, scale=alt.Scale(domain=views, range=theme.SERIES[:2])),
        tooltip=["gap:N", "view:N", "items:Q"])
    st.altair_chart(theme.style_chart(ch, 250), width="stretch")

    if results is not None:
        with st.expander("Per-scenario results", expanded=False):
            st.dataframe(results, hide_index=True, width="stretch")
            st.download_button("Download results.csv", results.to_csv(index=False), "results.csv", "text/csv",
                               on_click="ignore")
    if report:
        with st.expander("Full report (report.md)"):
            st.markdown(report)


def page_architecture() -> None:
    theme.header("Architecture", "Four agents, three MCP servers, two LangGraph pipelines, one human in the loop",
                 status_chips())
    theme.section("System", "solid = data flow · dotted = MCP / LLM calls")
    st.graphviz_chart(data.system_dot())
    a, b = st.columns(2, gap="large")
    with a:
        st.graphviz_chart(data.langgraph_dot(build_batch_graph(), "Batch graph · thread_id = batch_id"))
    with b:
        st.graphviz_chart(data.langgraph_dot(build_incident_graph(), "Incident graph · thread_id = idempotency key"))
    st.caption("Dashed edges are conditional routes. approval / triage_approval pause the run with interrupt(); "
               "the SQLite checkpointer keeps it paused across restarts until a decision resumes it.")
    theme.section("Controls", "how each requirement is enforced")
    st.dataframe(pd.DataFrame([
        {"Control": "NOC lead approves dispatch", "Implementation": "interrupt() in the incident graph; Approve / Reject / Edit resume it with Command(resume=…)"},
        {"Control": "Alarm streams processed as queued batches", "Implementation": "run_worker: new → queued (session windows of BATCH_WINDOW_SECONDS) → batch graph → processed"},
        {"Control": "Ticket creation idempotent", "Implementation": "UNIQUE idempotency_key in tickets.db + incident thread_id = idempotency_key (replay-safe)"},
        {"Control": "Topology gaps lower confidence", "Implementation": "completeness factor, impact_complete lower bound, gaps on cards and in ticket summaries"},
    ]), hide_index=True, width="stretch")


# =====================================================================================
# incident detail
# =====================================================================================
STATUS_LABELS = {"awaiting_approval": "Awaiting approval", "awaiting_triage": "Awaiting triage",
                 "ticketed": "Ticketed", "closed_no_ticket": "Closed (triage reject)"}


def page_incident() -> None:
    theme.header("Incident detail", "Everything about one incident: evidence, topology, decision and audit trail",
                 status_chips())
    if not require_data():
        return
    incs = sorted(data.incidents(), key=lambda i: i.get("window_start", ""), reverse=True)
    if not incs:
        theme.empty_state("◌", "No incidents yet", "Generate a storm to see one here.")
        return
    ids = [i["thread_id"] for i in incs]
    focus = st.session_state.get("focus_incident")
    labels = {i["thread_id"]: f"{hhmmss(i.get('window_start'))} · "
                              f"{theme.TYPE_META.get(i['incident_type'], ('?', ''))[0]} · {i['root_node']} · "
                              f"{STATUS_LABELS.get(i['status'], i['status'])}" for i in incs}
    tid = st.selectbox("Incident", ids, index=ids.index(focus) if focus in ids else 0, format_func=lambda x: labels[x])
    st.session_state["focus_incident"] = tid
    inc = next(i for i in incs if i["thread_id"] == tid)
    tk = data.ticket((inc.get("ticket") or {}).get("ticket_id"))
    events = audit.events_for_target(tid)
    subs = inc.get("affected_subscribers") if inc.get("affected_subscribers") is not None else (tk or {}).get(
        "affected_subscribers")
    cells = inc.get("affected_cells")
    if cells is None and inc.get("incident_type") == "single_site":
        cells = 1  # single-site incidents skip the impact step: the root cell is the impact
    kind = theme.confidence_kind(inc["confidence"], config.CONFIDENCE_THRESHOLD)
    conf_txt = f"{inc['confidence']:.0%} confidence"
    st.markdown(
        f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 6px 0">{theme.type_badge(inc["incident_type"])}'
        f'{theme.priority_badge(inc.get("priority") or (tk or {}).get("priority"))}{theme.badge(conf_txt, kind)}'
        f'{theme.badge(STATUS_LABELS.get(inc["status"], inc["status"]), "neutral", "")}'
        f'{theme.status_badge(tk["status"]) if tk else ""}</div>', unsafe_allow_html=True)
    theme.kpis([
        {"label": "Root", "value": inc["root_node"], "foot": inc.get("root_type") or "unknown type", "variant": "accent"},
        {"label": "Subscribers", "value": "–" if subs is None else (f"≥{subs:,}" if inc.get("impact_complete") is False
                                                                   else f"{subs:,}"),
         "foot": plural(cells, "cell") + " affected" if cells else "cells not estimated"},
        {"label": "Raw alarms", "value": str(len(inc.get("alarm_ids", []))),
         "foot": "from " + plural(len(inc.get("alarm_types") or {}), "device")},
        {"label": "Confidence", "value": f"{inc['confidence']:.0%}",
         "foot": f"purity {inc['purity']:.2f} × evidence {inc['evidence']:.1f} × completeness {inc['completeness']:.2f}"},
        {"label": "Ticket", "value": tk["ticket_id"] if tk else "–", "small": True,
         "foot": f"{theme.TICKET_STATUS.get(tk['status'], ('', tk['status']))[1]} · {tk['dispatch_team']}"
         if tk else "no ticket yet"},
    ])
    report = data.incident_report(inc, tk, events)
    pending = inc["status"] in ("awaiting_approval", "awaiting_triage")
    c1, c2, c3, c4, _ = st.columns([1.25, 1.0, 1.0, 1.35, 2.4])
    c1.download_button("Download report", report, file_name=f"incident-{inc['incident_id']}.md",
                       mime="text/markdown", icon=":material/description:", on_click=_record_export,
                       args=(f"incident-{inc['incident_id']}.md",))
    if pending:
        allowed = can("approve")
        deny = None if allowed else "Only NOC leads and administrators can decide on incidents"
        details = {"root": inc["root_node"], "type": inc["incident_type"], "confidence": inc["confidence"],
                   "source": "incident-detail"}
        if c2.button("Approve", key="det-approve", type="primary", icon=":material/check_circle:", disabled=not allowed, help=deny):
            _act(lambda: data.resume(tid, "approve", who()), f"Approved {inc['root_node']} — ticket dispatched",
                 audit_action=("approve", tid, details))
        if c3.button("Reject", key="det-reject", icon=":material/close:", disabled=not allowed, help=deny):
            reject_dialog(tid, inc["root_node"], "triage" if inc["status"] == "awaiting_triage" else "approval", details)
        if c4.button("Edit in queue", key="det-queue", icon=":material/fact_check:"):
            st.switch_page(PAGES["approvals"])

    tab_sum, tab_alarms, tab_topo, tab_trail = st.tabs(["Summary & review", "Alarms", "Topology", "Decision & audit"])
    with tab_sum:
        st.markdown(f'<div class="summary" style="font-size:1rem">{esc(inc.get("summary"))}</div>',
                    unsafe_allow_html=True)
        llm = inc.get("llm_agrees")
        if llm is True and llm_available():
            st.success(f"{llm_describe()} agrees with the computed type ({inc['incident_type']}).", icon=":material/smart_toy:")
        elif llm is False:
            st.error(f"The LLM reviewer suggests '{inc.get('llm_incident_type')}' instead of "
                     f"'{inc['incident_type']}'; routed to triage.", icon=":material/smart_toy:")
        concerns = list(dict.fromkeys((inc.get("triage_flags") or []) + (inc.get("concerns") or [])))
        if concerns:
            st.markdown('<div class="concerns"><b>Concerns</b><ul>' + "".join(f"<li>{esc(c)}</li>" for c in concerns)
                        + "</ul></div>", unsafe_allow_html=True)
        if inc.get("gaps"):
            st.markdown('<div style="color:#898781;font-size:.8rem">Topology gaps: ' +
                        "".join(f'<span class="node-chip">{esc(g)}</span>' for g in inc["gaps"]) + "</div>",
                        unsafe_allow_html=True)
    with tab_alarms:
        df = data.incident_alarms(inc.get("alarm_ids", []))
        if df.empty:
            st.caption("No raw alarms found for this incident.")
        else:
            order = sorted(df.node_id.unique(), key=lambda n: ({"CORE": 0, "AGG": 1, "SPAN": 2, "ACC": 3, "CELL": 4}
                                                               .get(n.split("-")[0], 9), n))
            groups = ["SERVICE", "LOCAL", "INFO"]
            chart = alt.Chart(df).mark_point(filled=True, size=70, opacity=0.9, stroke=theme.SURFACE,
                                             strokeWidth=1.5).encode(
                x=alt.X("t_plus_s:Q", title="Seconds since first alarm"),
                y=alt.Y("node_id:N", sort=order, title=None),
                color=alt.Color("group:N", title="Alarm group", scale=alt.Scale(domain=groups, range=theme.SERIES)),
                shape=alt.Shape("group:N", title="Alarm group",
                                scale=alt.Scale(domain=groups, range=["circle", "diamond", "triangle-up"])),
                tooltip=["time:N", "node_id:N", "alarm_type:N", "severity:N", "peer_node:N", "raw_text:N"])
            st.altair_chart(theme.style_chart(chart, 70 + 26 * len(order)), width="stretch")
            st.dataframe(df[["time", "node_id", "alarm_type", "severity", "peer_node", "raw_text", "alarm_id"]]
                         .assign(peer_node=lambda d: d["peer_node"].fillna("–")), hide_index=True, width="stretch",
                         height=280)
    with tab_topo:
        _topology_panel(inc, key=f"inc-topo-{tid}")
    with tab_trail:
        d = inc.get("decision")
        if d:
            st.markdown(f"**Decision:** {d['decision']} by **{esc(d['approver'])}**"
                        + (f" · type → `{d['incident_type']}`" if d.get("incident_type") else "")
                        + (f" · team → `{d['dispatch_team']}`" if d.get("dispatch_team") else "")
                        + (f" · note: _{esc(d['note'])}_" if d.get("note") else ""))
        else:
            st.caption("No decision recorded yet." if inc["status"] != "ticketed"
                       else "Single-site incident: ticket queued for bulk approval without a per-incident decision.")
        if tk:
            st.markdown(f"**Ticket:** {tk['ticket_id']} · {tk['title']} · approved by {tk.get('approved_by') or '–'}")
        if events:
            st.dataframe(pd.DataFrame([{"Time (UTC)": e["ts"][:19].replace("T", " "), "Who": e["actor"],
                                        "Action": audit.ACTIONS.get(e["action"], e["action"]),
                                        "Outcome": e.get("outcome", "")} for e in events]),
                         hide_index=True, width="stretch")
        else:
            st.caption("No audit events for this incident yet.")


# =====================================================================================
# audit log
# =====================================================================================
def page_audit() -> None:
    theme.header("Audit log", "Append-only record of every sign-in, decision and change", status_chips())
    if not can("view_audit"):
        st.error("You do not have access to the audit log.", icon=":material/lock:")
        return
    events = audit.read_events()
    if not events:
        theme.empty_state("◌", "No events yet", "Sign-ins and decisions will appear here.")
        return
    df = pd.DataFrame([{"ts": e["ts"], "actor": e["actor"], "action": e["action"], "target": e.get("target", ""),
                        "outcome": e.get("outcome", ""), "details": e.get("details") or {}} for e in events])
    today = time.strftime("%Y-%m-%d", time.gmtime())
    theme.kpis([
        {"label": "Events", "value": f"{len(df):,}", "foot": f"{int((df.ts.str[:10] == today).sum())} today (UTC)"},
        {"label": "Decisions", "value": str(int(df.action.isin(['approve', 'reject', 'edit', 'bulk_approve']).sum())),
         "variant": "accent"},
        {"label": "Failed sign-ins", "value": str(int((df.action == "login_failed").sum())),
         "variant": "alert" if (df.action == "login_failed").any() else ""},
        {"label": "People", "value": str(df.actor.nunique())},
    ])
    c1, c2, c3 = st.columns([1.3, 1.6, 1.6])
    actors = c1.multiselect("Who", sorted(df.actor.unique()))
    actions = c2.multiselect("Action", sorted(df.action.unique()), format_func=lambda a: audit.ACTIONS.get(a, a))
    q = c3.text_input("Search target / details", placeholder="e.g. SPAN-0-0 or TCK-")
    view = df
    if actors:
        view = view[view.actor.isin(actors)]
    if actions:
        view = view[view.action.isin(actions)]
    if q:
        needle = q.lower()
        view = view[view.apply(lambda r: needle in str(r.target).lower() or needle in str(r.details).lower(), axis=1)]
    left, right = st.columns([2.4, 1], gap="large")
    with left:
        shown = view.assign(when=view.ts.str[:19].str.replace("T", " "),
                            what=view.action.map(lambda a: audit.ACTIONS.get(a, a)),
                            info=view.details.map(lambda d: ", ".join(f"{k}={v}" for k, v in d.items())[:160]))
        st.dataframe(shown[["when", "actor", "what", "target", "outcome", "info"]], hide_index=True, width="stretch",
                     height=460, column_config={"when": "Time (UTC)", "actor": "Who", "what": "Action",
                                                "target": "Target", "outcome": "Outcome", "info": "Details"})
        st.download_button("Export CSV", view.assign(details=view.details.map(str)).to_csv(index=False),
                           "audit-log.csv", "text/csv", icon=":material/download:", on_click=_record_export,
                           args=("audit-log.csv", len(view)))
    with right:
        theme.section("Activity by action", f"{len(view)} events")
        counts = (view.action.map(lambda a: audit.ACTIONS.get(a, a)).value_counts().rename_axis("action")
                  .reset_index(name="events"))
        ch = alt.Chart(counts).mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4, color=theme.SERIES[0]).encode(
            y=alt.Y("action:N", sort="-x", title=None), x=alt.X("events:Q", title="Events"),
            tooltip=["action:N", "events:Q"])
        ch = ch.encode(y=alt.Y("action:N", sort="-x", title=None, axis=alt.Axis(labelLimit=180, labelOverlap=False)))
        st.altair_chart(theme.style_chart(ch, 50 + 30 * len(counts)), width="stretch")


# =====================================================================================
# users
# =====================================================================================
def page_users() -> None:
    theme.header("Users & roles", f"Accounts are stored in {config.USERS_FILE.name} with salted scrypt hashes "
                                  "(no database)", status_chips())
    if not can("manage_users"):
        st.error("Administrators only.", icon=":material/lock:")
        return
    users = auth.list_users()
    theme.kpis([
        {"label": "Accounts", "value": str(len(users)), "variant": "accent"},
        {"label": "Administrators", "value": str(sum(u["role"] == "admin" for u in users))},
        {"label": "NOC leads", "value": str(sum(u["role"] == "lead" for u in users))},
        {"label": "Operators", "value": str(sum(u["role"] == "operator" for u in users))},
        {"label": "Disabled / locked", "value": f"{sum(not u['active'] for u in users)} / "
                                                f"{sum(bool(u.get('locked_until')) for u in users)}"},
    ])
    temp = st.session_state.pop("_temp_password", None)
    if temp:
        st.success(f"Temporary password for **{temp[0]}**: `{temp[1]}`. Share it securely; it is shown only "
                   "once and must be changed at first sign-in.", icon=":material/key:")
    st.dataframe(pd.DataFrame([{
        "Username": u["username"], "Name": u["display_name"], "Role": auth.ROLE_LABELS[u["role"]],
        "Status": ("Locked" if u.get("locked_until") else "") or ("Active" if u["active"] else "Disabled"),
        "Must change password": "yes" if u["must_change_password"] else "", "Last sign-in": u.get("last_login") or "–",
        "Created": u["created_at"][:10]} for u in users]), hide_index=True, width="stretch")
    left, right = st.columns(2, gap="large")
    with left, st.container(border=True):
        st.markdown("**Add a user**")
        with st.form("add_user", border=False, clear_on_submit=True):
            name = st.text_input("Full name")
            uname = st.text_input("Username", help="3-32 characters: letters, digits, '.', '_' or '-'")
            role = st.selectbox("Role", auth.ROLES, index=2, format_func=lambda r: auth.ROLE_LABELS[r])
            if st.form_submit_button("Create with temporary password", type="primary", width="stretch"):
                pw = auth.generate_temp_password()
                try:
                    u = auth.create_user(uname, pw, role, name or uname, must_change_password=True)
                    record("user_create", u["username"], {"role": role})
                    st.session_state["_temp_password"] = (u["username"], pw)
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))
    with right, st.container(border=True):
        st.markdown("**Manage a user**")
        target = st.selectbox("User", [u["username"] for u in users], key="mu_target")
        u = next(x for x in users if x["username"] == target)
        is_self = target == USER["username"]
        new_role = st.selectbox("Role", auth.ROLES, index=auth.ROLES.index(u["role"]),
                                format_func=lambda r: auth.ROLE_LABELS[r], key=f"mu_role_{target}")
        a, b = st.columns(2)
        if a.button("Save role", width="stretch", disabled=new_role == u["role"]):
            _user_action(lambda: auth.update_user(target, role=new_role), "user_update", target,
                         {"role": new_role}, f"{target} is now {auth.ROLE_LABELS[new_role]}")
        if b.button("Disable" if u["active"] else "Enable", width="stretch", disabled=is_self and u["active"]):
            _user_action(lambda: auth.update_user(target, active=not u["active"]), "user_update", target,
                         {"active": not u["active"]}, f"{target} {'disabled' if u['active'] else 'enabled'}")
        c, d = st.columns(2)
        if c.button("Reset password", width="stretch"):
            pw = auth.generate_temp_password()
            try:
                auth.change_password(target, None, pw)
                record("password_reset", target)
                st.session_state["_temp_password"] = (target, pw)
                st.rerun()
            except auth.AuthError as exc:
                st.error(str(exc))
        if d.button("Unlock", width="stretch", disabled=not u.get("locked_until")):
            _user_action(lambda: auth.update_user(target, unlock=True), "user_update", target, {"unlock": True},
                         f"{target} unlocked")
        confirm = st.checkbox(f"I want to delete {target}", disabled=is_self, key=f"mu_del_{target}")
        if st.button("Delete user", type="primary", disabled=not confirm or is_self, width="stretch"):
            _user_action(lambda: auth.delete_user(target), "user_delete", target, {}, f"{target} deleted")
        if is_self:
            st.caption("You cannot disable or delete your own account.")


def _user_action(fn, action: str, target: str, details: dict, msg: str) -> None:
    try:
        fn()
        record(action, target, details)
        flash(msg, ":material/person:")
        st.rerun()
    except auth.AuthError as exc:
        st.error(str(exc))


# =====================================================================================
# system status
# =====================================================================================
def page_system() -> None:
    theme.header("System status", "Health of every component, storage, versions and exports", status_chips())
    if not can("view_system"):
        st.error("NOC leads and administrators only.", icon=":material/lock:")
        return
    with st.spinner("Checking components…"):
        checks = data.health_checks()
    active = [c for c in checks if c["status"] != "off"]  # "off" = deliberately disabled, not a fault
    ok = sum(c["status"] == "ok" for c in active)
    fails = [c for c in active if c["status"] == "fail"]
    off = len(checks) - len(active)
    incs = data.incidents()
    stats = data.decision_stats(incs)
    theme.kpis([
        {"label": "Components healthy", "value": f"{ok}/{len(active)}",
         "variant": "alert" if ok < len(active) else "accent",
         "foot": ("all active checks passed" if ok == len(active) else
                  f"{len(fails)} failing · {len(active) - ok - len(fails)} warning") + (f" · {off} off" if off else "")},
        {"label": "Pending decisions", "value": str(sum(i['status'] in ('awaiting_approval', 'awaiting_triage') for i in incs)),
         "foot": f"{stats['overdue']} overdue (> {config.DECISION_SLA_MINUTES} min)"},
        {"label": "Oldest pending", "value": data.fmt_minutes(stats["oldest_pending_min"])},
        {"label": "Mean time to decide", "value": data.fmt_minutes(stats["mtta_min"]), "foot": f"{stats['decided']} decisions"},
    ])
    theme.section("Components", "live checks, refreshed on every visit")
    kinds = {"ok": ("good", "Healthy"), "warn": ("warning", "Attention"), "fail": ("critical", "Failing"),
             "off": ("neutral", "Off")}
    rows = []
    for c in checks:
        kind, label = kinds[c["status"]]
        lat = f'<span style="color:{theme.MUTED};font-size:.78rem">{c["latency_ms"]} ms</span>' \
            if c.get("latency_ms") is not None else ""
        rows.append(f'<div class="health-row"><div class="health-name">{esc(c["component"])}</div>'
                    f'<div>{theme.badge(label, kind)}</div><div class="health-detail">{esc(c["detail"])}</div>'
                    f'<div style="text-align:right">{lat}</div></div>')
    st.markdown('<div class="health">' + "".join(rows) + "</div>", unsafe_allow_html=True)

    left, right = st.columns(2, gap="large")
    with left:
        theme.section("LLM connection", llm_describe() if llm_available() else "not configured")
        st.caption("Sends one tiny request to the main model (then the fallback) and reports the answer. "
                   "Uses a little of the free-tier quota.")
        if st.button("Test Gemini connection", icon=":material/smart_toy:"):
            with st.spinner("Calling Gemini…"):
                res = data.llm_test()
            record("llm_test", res["model"], {"ok": res["ok"], "seconds": round(res["seconds"], 1)},
                   outcome="success" if res["ok"] else "failed")
            (st.success if res["ok"] else st.error)(
                f"{res['model']}: {res['detail']} ({res['seconds']:.1f}s)", icon=":material/check_circle:" if res["ok"] else ":material/warning:")
            if not res["ok"] and "429" in res["detail"]:
                st.caption("Free-tier quota used up: it resets within a minute (per-minute limit) or at midnight "
                           "Pacific (daily limit). Incidents still get template summaries meanwhile.")
        theme.section("Exports", "CSV for reports and hand-over")
        e1, e2 = st.columns(2)
        e1.download_button("Incidents CSV", data.incidents_csv(incs), "incidents.csv", "text/csv", icon=":material/download:",
                           on_click=_record_export, args=("incidents.csv", len(incs)), width="stretch")
        tix_csv = data.tickets_csv()
        e2.download_button("Tickets CSV", tix_csv, "tickets.csv", "text/csv", icon=":material/download:",
                           on_click=_record_export, args=("tickets.csv", max(0, tix_csv.count("\n") - 1)),
                           width="stretch")
    with right:
        theme.section("Storage", f"data folder: {config.DATA_DIR.name}/")
        st.dataframe(pd.DataFrame(data.storage_rows()), hide_index=True, width="stretch")
        theme.section("Versions", "")
        st.dataframe(pd.DataFrame(data.versions()), hide_index=True, width="stretch")
    with st.expander("Configuration (read-only)"):
        st.dataframe(pd.DataFrame([
            {"Setting": k, "Value": str(v)} for k, v in [
                ("LLM model / fallback", f"{config.MODEL} / {config.LLM_FALLBACK_MODEL or '-'}"),
                ("USE_LLM", config.USE_LLM), ("MCP transport", config.MCP_TRANSPORT),
                ("Batch window (s)", config.BATCH_WINDOW_SECONDS),
                ("Purity min / floor", f"{config.PURITY_MIN} / {config.PURITY_FLOOR}"),
                ("Confidence threshold", config.CONFIDENCE_THRESHOLD),
                ("Ticket bucket (s)", config.TICKET_BUCKET_SECONDS),
                ("Decision SLA (min)", config.DECISION_SLA_MINUTES),
                ("Session idle / max", f"{config.SESSION_IDLE_MINUTES} min / {config.SESSION_MAX_HOURS} h"),
                ("Lockout", f"{config.LOGIN_MAX_ATTEMPTS} attempts → {config.LOGIN_LOCK_MINUTES} min"),
                ("Data folder", config.DATA_DIR)]]), hide_index=True, width="stretch")


# =====================================================================================
# navigation (behind the sign-in gate)
# =====================================================================================
ASSETS = Path(__file__).resolve().parent / "assets"

auth_ui.cookie_ops()  # flush any queued sign-in cookie write/clear first
if not auth.has_users():
    auth_ui.setup_page()
    st.stop()
_user = auth_ui.current_user()
if _user is None:
    auth_ui.login_page()
    st.stop()
if _user.get("must_change_password"):
    auth_ui.force_password_change(_user)
    st.stop()
USER = _user
auth_ui.cookie_ops()  # a session restored/expired during current_user() may have queued cookie work

try:
    _pending_n = len(data.pending()) if data.has_data() else 0
except Exception:  # keep the shell usable even if the backend hiccups
    _pending_n = 0

PAGES = {
    "overview": st.Page(page_overview, title="Overview", icon=":material/space_dashboard:", url_path="overview", default=True),
    "approvals": st.Page(page_approvals, title=f"Pending approvals ({_pending_n})" if _pending_n else "Pending approvals",
                         icon=":material/fact_check:", url_path="approvals"),
    "tickets": st.Page(page_tickets, title="Tickets", icon=":material/confirmation_number:", url_path="tickets"),
    "incident": st.Page(page_incident, title="Incident detail", icon=":material/search:", url_path="incident"),
    "storms": st.Page(page_storms, title="Storm view", icon=":material/thunderstorm:", url_path="storms"),
    "topology": st.Page(page_topology, title="Topology view", icon=":material/account_tree:", url_path="topology"),
    "evaluation": st.Page(page_evaluation, title="Evaluation", icon=":material/science:", url_path="evaluation"),
    "audit": st.Page(page_audit, title="Audit log", icon=":material/receipt_long:", url_path="audit"),
    "architecture": st.Page(page_architecture, title="Architecture", icon=":material/schema:", url_path="architecture"),
    "users": st.Page(page_users, title="Users & roles", icon=":material/group:", url_path="users"),
    "system": st.Page(page_system, title="System status", icon=":material/monitor_heart:", url_path="system"),
}

st.logo(str(ASSETS / "logo.svg"), size="large", icon_image=str(ASSETS / "icon.svg"))
sections = {"Operate": [PAGES["overview"], PAGES["approvals"], PAGES["tickets"]],
            "Investigate": [PAGES["incident"], PAGES["storms"], PAGES["topology"]],
            "Assure": [PAGES["evaluation"]] + ([PAGES["audit"]] if can("view_audit") else []) + [PAGES["architecture"]]}
admin_pages = ([PAGES["system"]] if can("view_system") else []) + ([PAGES["users"]] if can("manage_users") else [])
if admin_pages:
    sections["Admin"] = admin_pages
nav = st.navigation(sections, position="sidebar")
sidebar_controls()
if st.session_state.pop("_goto_incident", False):
    st.switch_page(PAGES["incident"])
show_flash()
nav.run()
