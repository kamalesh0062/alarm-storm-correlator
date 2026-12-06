"""MCP client wiring (langchain-mcp-adapters). Agents reach alarms, topology and tickets
ONLY through :func:`call_tool` / :func:`call_tool_sync`.

Design
------
A naive ``MultiServerMCPClient.get_tools()`` opens a fresh session (and, over stdio, a fresh
server process) for every tool call. A storm needs hundreds of topology lookups, so this
module keeps ONE persistent session per server, owned by a background event loop thread
(the "hub"). Callers use either:

* ``await call_tool(name, args)``  - from async code (any event loop), or
* ``call_tool_sync(name, args)``   - from sync code (LangGraph nodes, Streamlit, scripts).

Transports (``config.MCP_TRANSPORT``):
* ``stdio``  (default) - each server runs as ``python -m mcp_servers.<name>``.
* ``memory`` - same servers and MCP protocol, connected in-process (fast; used by tests).

The hub restarts automatically when :func:`config.configure` changes the data dir, gap
rate or transport, so a stdio server always sees the current configuration.
"""

from __future__ import annotations

import asyncio
import atexit
import importlib
import json
import logging
import os
import sys
import threading
from contextlib import AsyncExitStack
from typing import Any, Optional

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

import config

log = logging.getLogger(__name__)

SERVER_MODULES: dict[str, str] = {
    "alarm": "mcp_servers.alarm_server",
    "topology": "mcp_servers.topology_server",
    "ticket": "mcp_servers.ticket_server",
}
CALL_TIMEOUT_SECONDS = 120.0


class MCPToolError(RuntimeError):
    """A tool returned an error or an unparseable result."""


def server_connections() -> dict[str, dict]:
    """stdio connection config for the three servers (inherits the current environment)."""
    env = {k: v for k, v in os.environ.items() if isinstance(v, str)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(config.ROOT), env.get("PYTHONPATH", "")]))
    return {
        name: {"transport": "stdio", "command": sys.executable, "args": ["-m", module],
               "cwd": str(config.ROOT), "env": env}
        for name, module in SERVER_MODULES.items()
    }


def build_client() -> MultiServerMCPClient:
    return MultiServerMCPClient(server_connections())


def parse_tool_output(out: Any) -> dict:
    """Normalise a langchain MCP tool result into the server's JSON dict."""
    if isinstance(out, tuple) and len(out) == 2:  # (content, artifact)
        out = out[0]
    if isinstance(out, dict) and "type" not in out:
        return out
    if isinstance(out, (list, tuple)):
        texts = []
        for block in out:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(block.get("text", ""))
            elif isinstance(block, str):
                texts.append(block)
            elif hasattr(block, "text"):
                texts.append(block.text)
        out = "".join(texts)
    if isinstance(out, str):
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            raise MCPToolError(out) from exc
        if not isinstance(data, dict):
            raise MCPToolError(f"expected a JSON object, got {type(data).__name__}")
        return data
    raise MCPToolError(f"unexpected tool output type {type(out).__name__}")


class _Hub:
    """Background event loop that owns persistent MCP sessions."""

    def __init__(self, transport: str) -> None:
        self.transport = transport
        self.fingerprint = config.fingerprint()
        self.tools: dict[str, BaseTool] = {}
        self._error: Optional[BaseException] = None
        self._ready = threading.Event()
        self._stop: Optional[asyncio.Event] = None
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="mcp-hub", daemon=True)
        self.thread.start()
        self._owner = asyncio.run_coroutine_threadsafe(self._own_sessions(), self.loop)
        if not self._ready.wait(timeout=90):
            self.close()
            raise MCPToolError("timed out starting MCP servers")
        if self._error is not None:
            self.close()
            raise MCPToolError(f"failed to start MCP servers: {self._error!r}") from self._error

    async def _own_sessions(self) -> None:
        # Sessions are entered and exited in this single task (anyio cancel scopes require it).
        self._stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                client = build_client() if self.transport == "stdio" else None
                for name, module in SERVER_MODULES.items():
                    if client is not None:
                        session = await stack.enter_async_context(client.session(name))
                    else:
                        from mcp.shared.memory import create_connected_server_and_client_session

                        server = importlib.import_module(module).mcp
                        session = await stack.enter_async_context(create_connected_server_and_client_session(server))
                    for tool in await load_mcp_tools(session, server_name=name, handle_tool_errors=False):
                        self.tools[tool.name] = tool
                log.info("MCP hub ready (%s): %s", self.transport, sorted(self.tools))
                self._ready.set()
                await self._stop.wait()
        except BaseException as exc:  # noqa: BLE001 - surfaced to the constructor
            self._error = exc
            self._ready.set()

    async def call(self, name: str, args: dict) -> dict:
        tool = self.tools.get(name)
        if tool is None:
            raise MCPToolError(f"unknown MCP tool {name!r}; available: {sorted(self.tools)}")
        try:
            out = await tool.ainvoke(args)
        except Exception as exc:  # ToolException etc.
            raise MCPToolError(f"{name} failed: {exc}") from exc
        return parse_tool_output(out)

    def alive(self) -> bool:
        return self.thread.is_alive() and not self._owner.done()

    def close(self) -> None:
        try:
            if self._stop is not None and self.loop.is_running():
                self.loop.call_soon_threadsafe(self._stop.set)
                self._owner.result(timeout=15)
        except Exception as exc:  # pragma: no cover - best effort shutdown
            log.debug("hub shutdown: %r", exc)
        finally:
            if self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)


_hub: Optional[_Hub] = None
_hub_lock = threading.Lock()


def get_hub() -> _Hub:
    global _hub
    with _hub_lock:
        if _hub is not None and (_hub.fingerprint != config.fingerprint() or not _hub.alive()):
            _hub.close()
            _hub = None
        if _hub is None:
            _hub = _Hub(config.MCP_TRANSPORT)
        return _hub


def reset_hub() -> None:
    """Close all MCP sessions (servers restart lazily on the next call)."""
    global _hub
    with _hub_lock:
        if _hub is not None:
            _hub.close()
            _hub = None


atexit.register(reset_hub)


async def get_tools() -> dict[str, BaseTool]:
    """All MCP tools from the three servers, cached by name."""
    hub = await asyncio.to_thread(get_hub)
    return dict(hub.tools)


async def call_tool(name: str, args: dict) -> dict:
    """Invoke an MCP tool and return its JSON result as a dict."""
    hub = await asyncio.to_thread(get_hub)
    fut = asyncio.run_coroutine_threadsafe(hub.call(name, args), hub.loop)
    return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=CALL_TIMEOUT_SECONDS)


def call_tool_sync(name: str, args: dict) -> dict:
    """Blocking variant of :func:`call_tool` for sync code. Do not call from the hub thread."""
    hub = get_hub()
    if threading.current_thread() is hub.thread:
        raise RuntimeError("call_tool_sync called from the MCP hub thread")
    return asyncio.run_coroutine_threadsafe(hub.call(name, args), hub.loop).result(timeout=CALL_TIMEOUT_SECONDS)
