"""Test configuration: no network, in-memory MCP transport, a fresh data dir per test."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Must happen before `config` is imported anywhere.
os.environ["USE_LLM"] = "false"
os.environ["MCP_TRANSPORT"] = os.environ.get("TEST_MCP_TRANSPORT", "memory")
os.environ["TOPOLOGY_GAP_RATE"] = "0.0"
os.environ["ACS_DATA_DIR"] = tempfile.mkdtemp(prefix="acs-test-")
os.environ["ACS_NO_DOTENV"] = "1"  # never read the developer's .env (no real keys, no network in tests)
os.environ.pop("GOOGLE_API_KEY", None)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

import config  # noqa: E402


def reset_runtime() -> None:
    """Drop cached MCP sessions and compiled graphs bound to the previous data dir."""
    if "common.mcp_client" in sys.modules:
        sys.modules["common.mcp_client"].reset_hub()
    if "graph.incident_graph" in sys.modules:
        sys.modules["graph.incident_graph"].reset_graph_cache()
    if "graph.batch_graph" in sys.modules:
        sys.modules["graph.batch_graph"].reset_graph_cache()


@pytest.fixture(autouse=True)
def fresh_data_dir(tmp_path: Path):
    config.configure(data_dir=tmp_path / "data", gap_rate=0.0, use_llm=False,
                     mcp_transport=os.environ["MCP_TRANSPORT"])
    reset_runtime()
    yield tmp_path / "data"
    reset_runtime()
