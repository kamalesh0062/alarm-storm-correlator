"""Visual system for the StormLens NOC dashboard: tokens, CSS, chart styling and small HTML components.

Design notes
  * Audience: NOC engineers on long shifts in dim rooms. Calm, deep-ink surfaces; colour is
    reserved for alarm state so that red always means "something is down".
  * Type: IBM Plex Sans for the interface, IBM Plex Mono only for real identifiers (node ids,
    ticket ids, timestamps). Fonts are configured in .streamlit/config.toml.
  * One signature element: the storm-collapse motif (sign-in graphic + overview funnel strip).

Colour roles follow a validated data-viz palette (checked against the card surface):
  * categorical series 1-3: blue / orange / aqua (identity)
  * status: good / warning / serious / critical (state) - always paired with an icon + label
"""

from __future__ import annotations

import html
import random
from typing import Iterable, Optional

import altair as alt
import streamlit as st

# ---- tokens ------------------------------------------------------------------------
PAGE = "#0c1320"
SURFACE = "#141d2e"
SURFACE_2 = "#1a2539"
BORDER = "#26334a"
GRID = "#223047"
AXIS = "#34445f"
TEXT = "#e6ebf2"
TEXT_2 = "#aab5c7"
MUTED = "#7d8aa0"
ACCENT = "#5b9bff"
ACCENT_SOFT = "rgba(91,155,255,.14)"

SERIES = ["#3987e5", "#d95926", "#199e70"]  # validated adjacent + all-pairs (3 slots)
STATUS = {"good": "#0ca30c", "warning": "#fab219", "serious": "#ec835a", "critical": "#d03b3b"}
STATUS_ICON = {"good": "✓", "warning": "▲", "serious": "◆", "critical": "✕"}

GROUP_COLORS = {"SERVICE": SERIES[0], "LOCAL": SERIES[1], "INFO": SERIES[2]}

TYPE_META = {
    "fibre_cut": ("Fibre cut", "〰"),
    "power": ("Power failure", "ϟ"),
    "equipment": ("Equipment failure", "⚙"),
    "single_site": ("Single-site fault", "◉"),
    "unknown": ("Unclassified", "?"),
}
PRIORITY_STATUS = {"P1": "critical", "P2": "serious", "P3": "warning"}
TICKET_STATUS = {
    "dispatched": ("good", "Dispatched"),
    "awaiting_bulk_approval": ("warning", "Awaiting bulk approval"),
    "rejected": ("critical", "Rejected"),
    "resolved": ("good", "Resolved"),
}

MONO = '"IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, monospace'

CSS = f"""
<style>
:root {{
  --page:{PAGE}; --surface:{SURFACE}; --surface-2:{SURFACE_2}; --border:{BORDER};
  --text:{TEXT}; --text-2:{TEXT_2}; --muted:{MUTED}; --accent:{ACCENT}; --accent-soft:{ACCENT_SOFT};
  --good:{STATUS['good']}; --warning:{STATUS['warning']}; --serious:{STATUS['serious']}; --critical:{STATUS['critical']};
  --mono:{MONO};
}}
.block-container {{ padding-top: 2.2rem; padding-bottom: 3rem; max-width: 1440px; }}
h1, h2, h3, h4 {{ letter-spacing: -0.012em; }}
hr {{ border-color: var(--border) !important; }}
code {{ font-family: var(--mono); }}
:focus-visible {{ outline: 2px solid var(--accent) !important; outline-offset: 2px; }}

/* sidebar */
[data-testid="stSidebar"] .block-container {{ padding-top: .8rem; }}
[data-testid="stSidebarNavSeparator"] {{ margin: 6px 0; }}
[data-testid="stSidebarNav"] a span {{ font-size: .92rem; }}
[data-testid="stSidebarHeader"] img, [data-testid="stLogo"] {{ height: 2.4rem !important; max-width: 100%; }}
.sb-label {{ color: var(--muted); font-size: .8rem; font-weight: 500; margin: 2px 0 6px 2px; }}
.sb-foot {{ color: var(--muted); font-size: .75rem; line-height: 1.5; margin-top: 6px; }}

/* page header */
.noc-header {{ padding: 0 0 16px 0; border-bottom: 1px solid var(--border); margin-bottom: 20px; }}
.noc-title {{ font-size: 1.7rem; font-weight: 650; color: var(--text); line-height: 1.15; }}
.noc-sub {{ color: var(--text-2); font-size: .95rem; margin-top: 5px; max-width: 72ch; }}
.chips {{ display:flex; gap:8px; flex-wrap:wrap; margin-top: 12px; }}
.chip {{ display:inline-flex; align-items:center; gap:7px; padding: 3px 11px 3px 9px; border-radius: 999px;
  background: var(--surface); border: 1px solid var(--border); color: var(--text-2); font-size: .78rem; white-space:nowrap; }}
.chip .dot {{ width:7px; height:7px; border-radius:50%; display:inline-block; }}

/* KPI tiles */
.kpi-grid {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin: 4px 0 20px 0; }}
.kpi {{ background: var(--surface); border:1px solid var(--border); border-radius: 10px; padding: 13px 16px 12px 16px; }}
.kpi-label {{ color: var(--text-2); font-size: .82rem; font-weight: 500; }}
.kpi-value {{ color: var(--text); font-size: 1.75rem; font-weight: 650; margin-top: 4px; font-variant-numeric: tabular-nums; line-height:1.1; }}
.kpi-foot {{ color: var(--muted); font-size: .78rem; margin-top: 5px; line-height: 1.35; }}
.kpi-value.small {{ font-size: 1.2rem; font-family: var(--mono); padding: 6px 0 3px 0; word-break: break-all; }}
.kpi.accent {{ border-color: rgba(91,155,255,.45); }}
.kpi.alert {{ border-color: rgba(250,178,25,.5); }}

/* storm compression funnel (overview hero) */
.funnel {{ display:grid; grid-template-columns: repeat(var(--n), minmax(0, 1fr)); gap: 0; margin: 0 0 22px 0;
  background: var(--surface); border:1px solid var(--border); border-radius: 12px; overflow: hidden; }}
.stage {{ position: relative; padding: 16px 20px 14px 20px; border-right: 1px solid var(--border); }}
.stage:last-child {{ border-right: none; }}
.stage:not(:last-child)::after {{ content:""; position:absolute; right:-7px; top: 50%; width: 12px; height: 12px;
  transform: translateY(-50%) rotate(45deg); background: var(--surface); border-top: 1px solid var(--border);
  border-right: 1px solid var(--border); z-index: 1; }}
.stage-l {{ color: var(--text-2); font-size: .82rem; font-weight: 500; }}
.stage-v {{ color: var(--text); font-size: 2.1rem; font-weight: 650; line-height: 1.1; margin-top: 4px; font-variant-numeric: tabular-nums; }}
.stage-n {{ color: var(--muted); font-size: .78rem; margin-top: 3px; min-height: 1.1em; }}
.stage-bar {{ height: 4px; border-radius: 2px; background: #22304a; margin-top: 12px; overflow: hidden; }}
.stage-bar span {{ display:block; height: 100%; border-radius: 2px; background: var(--accent); }}
.stage.hot .stage-v {{ color: #ffcf66; }}
.stage.hot .stage-bar span {{ background: var(--warning); }}
.stage.storm .stage-bar span {{ background: linear-gradient(90deg, #d03b3b, #ec835a); }}
@media (max-width: 860px) {{ .funnel {{ grid-template-columns: repeat(2, minmax(0,1fr)); }}
  .stage {{ border-bottom: 1px solid var(--border); }} .stage::after {{ display:none; }} }}

/* badges */
.badge {{ display:inline-flex; align-items:center; gap:5px; padding: 2px 9px; border-radius: 6px; font-size:.76rem;
  font-weight:600; border:1px solid transparent; white-space:nowrap; }}
.badge.neutral {{ background: var(--surface-2); color: var(--text-2); border-color: var(--border); }}
.badge.good {{ background: rgba(12,163,12,.14); color: #6ad86a; border-color: rgba(12,163,12,.35); }}
.badge.warning {{ background: rgba(250,178,25,.12); color: #fbcb62; border-color: rgba(250,178,25,.35); }}
.badge.serious {{ background: rgba(236,131,90,.13); color: #f4a888; border-color: rgba(236,131,90,.35); }}
.badge.critical {{ background: rgba(208,59,59,.16); color: #f19191; border-color: rgba(208,59,59,.42); }}
.badge.accent {{ background: var(--accent-soft); color: #a9c9ff; border-color: rgba(91,155,255,.35); }}

/* incident card */
.inc-card {{ background: var(--surface); border:1px solid var(--border); border-radius: 12px; padding: 16px 18px 6px 18px; margin-bottom: 2px; }}
.inc-card.triage {{ border-left: 3px solid var(--warning); }}
.inc-card.approval {{ border-left: 3px solid var(--accent); }}
a.inc-link {{ text-decoration: none !important; display:block; }}
a.inc-link .inc-card:hover {{ border-color: #3a4a66; background: #172235; }}
.inc-top {{ display:flex; justify-content:space-between; align-items:flex-start; gap:12px; flex-wrap:wrap; }}
.inc-title {{ font-size: 1.15rem; font-weight: 650; color: var(--text); }}
.inc-title code {{ background: var(--surface-2); color: var(--text); padding: 1px 7px; border-radius: 5px; font-size: .98rem;
  border: 1px solid var(--border); }}
.inc-meta {{ color: var(--muted); font-size: .8rem; margin-top: 4px; }}
.inc-meta b {{ color: var(--text-2); font-weight: 600; }}
.inc-badges {{ display:flex; gap:6px; flex-wrap:wrap; justify-content:flex-end; }}
.facts {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); gap: 10px; margin: 14px 0 12px 0; }}
.fact {{ background: var(--surface-2); border:1px solid var(--border); border-radius: 8px; padding: 9px 12px; }}
.fact-l {{ color: var(--text-2); font-size: .76rem; font-weight: 500; }}
.fact-v {{ color: var(--text); font-size: 1.15rem; font-weight: 650; font-variant-numeric: tabular-nums; margin-top: 2px; }}
.fact-s {{ color: var(--muted); font-size: .73rem; }}
.bar {{ height: 5px; background: #22304a; border-radius: 3px; margin-top: 7px; overflow:hidden; }}
.bar > span {{ display:block; height:100%; border-radius: 3px; }}
.summary {{ color: var(--text-2); font-size: .94rem; line-height: 1.55; margin: 4px 0 10px 0; max-width: 110ch; }}
.summary b {{ color: var(--text); }}
.concerns {{ margin: 6px 0 10px 0; padding: 9px 13px; border-radius: 8px; background: rgba(250,178,25,.06);
  border: 1px solid rgba(250,178,25,.24); color: var(--text-2); font-size: .85rem; }}
.concerns b {{ color: #fbcb62; font-weight: 600; }}
.concerns ul {{ margin: 4px 0 0 18px; padding:0; }}
.node-chip {{ display:inline-block; font-family: var(--mono); font-size:.74rem;
  padding: 1px 7px; border-radius: 5px; background: var(--surface-2); border: 1px dashed {MUTED}; color: var(--text-2); margin: 2px 3px 0 0; }}

/* hide the 1px helper frame that writes the sign-in cookie */
iframe[height="1"] {{ display:block; border:0; height:1px !important; min-height:0 !important; opacity:0; }}

/* incident card containers (st.container key="card-<kind>-<thread>") */
[class*="st-key-card-"] {{ background: var(--surface); border:1px solid var(--border); border-radius: 12px;
  padding: 18px 20px 14px 20px; }}
[class*="st-key-card-approval"] {{ border-left: 3px solid var(--accent); }}
[class*="st-key-card-triage"] {{ border-left: 3px solid var(--warning); }}
.inc-card.bare {{ background: transparent; border: none; padding: 0; margin: 0; }}

/* system status */
.health {{ border:1px solid var(--border); border-radius: 10px; overflow:hidden; background: var(--surface); margin-bottom: 14px; }}
.health-row {{ display:grid; grid-template-columns: 170px 120px 1fr 80px; gap: 12px; align-items:center;
  padding: 11px 16px; border-bottom: 1px solid var(--border); }}
.health-row:last-child {{ border-bottom: none; }}
.health-name {{ color: var(--text); font-weight: 600; font-size: .9rem; }}
.health-detail {{ color: var(--text-2); font-size: .84rem; }}
@media (max-width: 760px) {{ .health-row {{ grid-template-columns: 1fr auto; }} .health-detail {{ grid-column: 1 / -1; }} }}

/* onboarding */
[class*="st-key-onboarding"] {{ background: var(--surface); border: 1px solid rgba(91,155,255,.35); border-radius: 12px;
  padding: 14px 18px 18px 18px; margin-bottom: 18px; }}
.step {{ display:flex; gap: 9px; align-items: flex-start; }}
.step .tick {{ flex:none; width: 20px; height: 20px; border-radius: 50%; display:grid; place-items:center; font-size: .72rem;
  border: 1.5px solid #3a4a66; color: transparent; margin-top: 2px; }}
.step.done .tick {{ background: var(--good); border-color: var(--good); color: #fff; }}
.step-t {{ color: var(--text); font-weight: 600; font-size: .9rem; }}
.step.done .step-t {{ color: var(--muted); text-decoration: line-through; text-decoration-color: #3a4a66; }}
.step-h {{ color: var(--muted); font-size: .8rem; line-height: 1.4; margin-top: 2px; }}

/* section heading */
.section {{ display:flex; align-items:baseline; justify-content:space-between; gap: 12px; margin: 14px 0 10px 0; flex-wrap: wrap; }}
.section h4 {{ margin:0; padding: 0; color: var(--text); font-size: 1.02rem; font-weight: 600; }}
.section span {{ color: var(--muted); font-size: .8rem; }}

/* empty state */
.empty {{ text-align:center; padding: 52px 20px 22px 20px; border: 1px dashed #33435f; border-radius: 12px; color: var(--text-2); }}
.empty .big {{ font-size: 1.6rem; color: var(--accent); }}
.empty .empty-t {{ color: var(--text); margin: 8px 0 6px 0; font-size: 1.2rem; font-weight: 650; }}
.empty div:last-child {{ max-width: 52ch; margin: 0 auto; }}

/* legend */
.legend {{ display:flex; gap:14px; flex-wrap:wrap; color: var(--text-2); font-size:.8rem; margin-top: 6px; }}
.legend i {{ display:inline-block; width:12px; height:12px; border-radius:3px; margin-right:6px; vertical-align:-2px; }}

/* live indicator */
.live {{ display:inline-flex; align-items:center; gap:7px; font-size:.8rem; color: var(--text-2); }}
.live i {{ width: 8px; height: 8px; border-radius: 50%; background: var(--critical); box-shadow: 0 0 0 0 rgba(208,59,59,.6);
  animation: livepulse 1.6s infinite; }}
.live.off i {{ background: #3a4a66; animation: none; }}
@keyframes livepulse {{ 0% {{ box-shadow: 0 0 0 0 rgba(208,59,59,.55); }} 70% {{ box-shadow: 0 0 0 7px rgba(208,59,59,0); }}
  100% {{ box-shadow: 0 0 0 0 rgba(208,59,59,0); }} }}

/* streamlit widgets polish */
div[data-testid="stMetric"] {{ background: var(--surface); border:1px solid var(--border); border-radius: 10px; padding: 10px 14px; }}
div[data-testid="stExpander"] details {{ border-radius: 10px; border-color: var(--border); background: var(--surface); }}
.stButton button, .stDownloadButton button, .stFormSubmitButton button, [data-testid="stPopover"] button {{ font-weight: 600; }}
div[data-testid="stDataFrame"] {{ border-radius: 10px; overflow: hidden; }}
[data-testid="stToast"] {{ border: 1px solid var(--border); }}
@media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ animation: none !important; transition: none !important; }} }}
</style>
"""


def inject_css() -> None:
    st.markdown(CSS, unsafe_allow_html=True)


def esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


# ---- components --------------------------------------------------------------------
def badge(text: str, kind: str = "neutral", icon: Optional[str] = None) -> str:
    icon = icon if icon is not None else STATUS_ICON.get(kind, "")
    return f'<span class="badge {kind}">{esc(icon)} {esc(text)}</span>' if icon else f'<span class="badge {kind}">{esc(text)}</span>'


def status_badge(status: str) -> str:
    kind, label = TICKET_STATUS.get(status, ("neutral", status))
    return badge(label, kind)


def priority_badge(priority: Optional[str]) -> str:
    if not priority:
        return badge("P–", "neutral", "")
    return badge(priority, PRIORITY_STATUS.get(priority, "neutral"))


def confidence_kind(conf: float, threshold: float) -> str:
    if conf < threshold:
        return "critical"
    if conf < 0.85:
        return "warning"
    return "good"


def type_badge(incident_type: str) -> str:
    label, icon = TYPE_META.get(incident_type, (incident_type, ""))
    return badge(label, "accent", icon)


def chip(text: str, color: Optional[str] = None) -> str:
    dot = f'<span class="dot" style="background:{color}"></span>' if color else ""
    return f'<span class="chip">{dot}{esc(text)}</span>'


def header(title: str, subtitle: str, chips: Iterable[str] = ()) -> None:
    chips = list(chips)
    chip_row = f'<div class="chips">{"".join(chips)}</div>' if chips else ""
    st.markdown(
        f'<div class="noc-header"><div class="noc-title">{esc(title)}</div>'
        f'<div class="noc-sub">{esc(subtitle)}</div>{chip_row}</div>',
        unsafe_allow_html=True,
    )


def kpis(items: list[dict]) -> None:
    """items: {label, value, foot?, variant?('accent'|'alert')}"""
    cells = []
    for it in items:
        cls = f"kpi {it.get('variant', '')}".strip()
        foot = f'<div class="kpi-foot">{esc(it["foot"])}</div>' if it.get("foot") else ""
        cells.append(f'<div class="{cls}"><div class="kpi-label">{esc(it["label"])}</div>'
                     f'<div class="kpi-value{" small" if it.get("small") else ""}">{esc(it["value"])}</div>{foot}</div>')
    st.markdown(f'<div class="kpi-grid">{"".join(cells)}</div>', unsafe_allow_html=True)


def funnel(stages: list[dict]) -> None:
    """The storm-compression strip: stages {label, value(int), note?, kind?('storm'|'hot')}.
    Bar widths are on a square-root scale so a 1-incident stage is still visible next to 500 alarms."""
    top = max((s["value"] for s in stages), default=0) or 1
    cells = []
    for s in stages:
        width = max(2.0, (s["value"] / top) ** 0.5 * 100) if s["value"] else 0
        cells.append(
            f'<div class="stage {s.get("kind", "")}"><div class="stage-l">{esc(s["label"])}</div>'
            f'<div class="stage-v">{s["value"]:,}</div><div class="stage-n">{esc(s.get("note", ""))}</div>'
            f'<div class="stage-bar"><span style="width:{width:.1f}%"></span></div></div>')
    st.markdown(f'<div class="funnel" style="--n:{len(stages)}">{"".join(cells)}</div>', unsafe_allow_html=True)


def section(title: str, note: str = "") -> None:
    st.markdown(f'<div class="section"><h4>{esc(title)}</h4><span>{esc(note)}</span></div>', unsafe_allow_html=True)


def empty_state(icon: str, title: str, body: str) -> None:
    st.markdown(f'<div class="empty"><div class="big">{esc(icon)}</div><div class="empty-t">{esc(title)}</div><div>{esc(body)}</div></div>',
                unsafe_allow_html=True)


def legend(items: list[tuple[str, str]], dashed: Iterable[str] = ()) -> str:
    dashed = set(dashed)
    parts = []
    for label, color in items:
        style = f"border:1.5px dashed {color};background:transparent" if label in dashed else f"background:{color}"
        parts.append(f'<span><i style="{style}"></i>{esc(label)}</span>')
    return f'<div class="legend">{"".join(parts)}</div>'


def step_html(title: str, done: bool, hint: str) -> str:
    return (f'<div class="step {"done" if done else ""}"><span class="tick">✓</span><div>'
            f'<div class="step-t">{esc(title)}</div><div class="step-h">{esc(hint)}</div></div></div>')


# ---- signature graphic: an alarm storm collapsing into one root cause ----------------
def storm_svg(seed: int = 7) -> str:
    """Static SVG (with one CSS-driven sequence) of a fibre span feeding 4 access nodes and their
    cells. Every device lights up red, then the alarms fade and a single incident ring settles on
    the span. Honours prefers-reduced-motion (final state shown, no animation)."""
    rnd = random.Random(seed)
    w, h = 560, 360
    root = (92, 180)
    accs = [(250, 60 + i * 80) for i in range(4)]
    lines, dots = [], []
    lines.append(f'<line x1="30" y1="{root[1]}" x2="{root[0] - 16}" y2="{root[1]}" class="ln core"/>')
    delay = 0.0
    for ai, (ax, ay) in enumerate(accs):
        lines.append(f'<path d="M{root[0] + 16},{root[1]} C{root[0] + 80},{root[1]} {ax - 80},{ay} {ax - 9},{ay}" class="ln"/>')
        dots.append((ax, ay, 8.5, delay))
        for ci in range(5):
            cx = 430 + rnd.uniform(-10, 10) + (ci % 2) * 46
            cy = ay - 30 + ci * 15
            lines.append(f'<path d="M{ax + 9},{ay} C{ax + 70},{ay} {cx - 70},{cy} {cx - 5},{cy}" class="ln thin"/>')
            dots.append((cx, cy, 5, delay + 0.05 * (ci + 1)))
        delay += 0.12
    dot_svg = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" class="al" style="animation-delay:{d:.2f}s,{2.4 + d / 3:.2f}s"/>'
        for x, y, r, d in dots)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" class="storm" viewBox="0 0 {w} {h}" role="img"
 aria-label="A fibre span feeding four access nodes and twenty cells. Every device raises alarms; StormLens collapses them into one incident on the span.">
<style>
.storm .ln {{ fill:none; stroke:#2c3a55; stroke-width:1.6; }}
.storm .ln.thin {{ stroke-width:1.1; }}
.storm .ln.core {{ stroke:#3a4c6d; stroke-dasharray: 4 4; }}
.storm .al {{ fill:#d03b3b; opacity:0; animation: alOn .5s ease-out forwards, alOff 1.2s ease-in forwards; }}
.storm .root-node {{ fill:#1a2539; stroke:#5b9bff; stroke-width:2; }}
.storm .ring {{ fill:none; stroke:#fab219; stroke-width:2.2; opacity:0; transform-origin:{root[0]}px {root[1]}px;
  animation: ringIn .9s 2.9s cubic-bezier(.2,.8,.2,1) forwards; }}
.storm .cut {{ stroke:#fab219; stroke-width:2.4; stroke-linecap:round; opacity:0; animation: show .3s .05s forwards; }}
.storm text {{ font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 11px; fill:#7d8aa0; }}
.storm text.rl {{ fill:#e6ebf2; font-size: 12px; opacity:0; animation: show .5s 3.2s forwards; }}
@keyframes alOn {{ from {{ opacity:0; }} to {{ opacity:1; }} }}
@keyframes alOff {{ from {{ opacity:1; }} to {{ opacity:.18; fill:#7d8aa0; }} }}
@keyframes ringIn {{ from {{ opacity:0; transform: scale(2.6); }} to {{ opacity:1; transform: scale(1); }} }}
@keyframes show {{ to {{ opacity:1; }} }}
@media (prefers-reduced-motion: reduce) {{
  .storm .al {{ animation:none; opacity:.18; fill:#7d8aa0; }}
  .storm .ring, .storm .cut, .storm text.rl {{ animation:none; opacity:1; }} }}
</style>
{''.join(lines)}
<circle cx="{root[0]}" cy="{root[1]}" r="15" class="root-node"/>
<line x1="{root[0] - 6}" y1="{root[1] - 9}" x2="{root[0] + 6}" y2="{root[1] + 9}" class="cut"/>
<circle cx="{root[0]}" cy="{root[1]}" r="24" class="ring"/>
{dot_svg}
<text x="30" y="{root[1] - 14}">AGG-2</text>
<text x="{root[0] - 30}" y="{root[1] + 44}" class="rl">SPAN-2-1</text>
<text x="{root[0] - 38}" y="{root[1] + 60}" class="rl" style="fill:#fbcb62">1 incident</text>
<text x="232" y="{h - 12}">ACC × 4</text>
<text x="440" y="{h - 12}">CELL × 20</text>
</svg>"""


# ---- charts ------------------------------------------------------------------------
def style_chart(chart: alt.Chart, height: int = 260) -> alt.Chart:
    font = "IBM Plex Sans, system-ui, sans-serif"
    return (
        chart.properties(height=height, background="transparent")
        .configure_view(strokeWidth=0)
        .configure_axis(labelColor=MUTED, titleColor=TEXT_2, gridColor=GRID, domainColor=AXIS, tickColor=AXIS,
                        labelFontSize=11, titleFontSize=11, titleFontWeight="normal", labelFont=font,
                        titleFont=font)
        .configure_legend(labelColor=TEXT_2, titleColor=TEXT_2, orient="top", direction="horizontal",
                          labelFontSize=11, titleFontSize=11, symbolSize=110, labelFont=font,
                          titleFont=font)
        .configure_title(color=TEXT, fontSize=13, anchor="start", font=font)
    )
