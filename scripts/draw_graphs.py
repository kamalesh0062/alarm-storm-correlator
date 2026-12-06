"""Save both LangGraph diagrams to data/graphs/ (mermaid text always; PNG when rendering works).

    python -m scripts.draw_graphs
"""

from __future__ import annotations

import logging
from pathlib import Path

import config
from graph.batch_graph import build_batch_graph
from graph.incident_graph import build_incident_graph

log = logging.getLogger(__name__)


def save_graph_images(out_dir: Path | None = None, try_png: bool = True) -> dict[str, list[Path]]:
    out = Path(out_dir or config.GRAPHS_DIR)
    out.mkdir(parents=True, exist_ok=True)
    written: dict[str, list[Path]] = {}
    for name, graph in (("batch_graph", build_batch_graph()), ("incident_graph", build_incident_graph())):
        g = graph.get_graph()
        files = []
        mmd = out / f"{name}.mmd"
        mmd.write_text(g.draw_mermaid(), encoding="utf-8")
        files.append(mmd)
        if try_png:
            try:
                png = g.draw_mermaid_png(max_retries=1, retry_delay=0.5)
                (out / f"{name}.png").write_bytes(png)
                files.append(out / f"{name}.png")
            except Exception as exc:  # rendering needs mermaid.ink (network); text is enough
                log.warning("PNG render for %s unavailable (%s); mermaid text saved", name, type(exc).__name__)
        written[name] = files
    return written


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for name, files in save_graph_images().items():
        print(name, "->", ", ".join(str(f) for f in files))


if __name__ == "__main__":
    main()
