"""Opt-in, read-only JavaScript code mode backed by a bounded subprocess."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import select
import signal
import subprocess
import sys
import time
from typing import Any

from mcp.server.fastmcp import FastMCP

from .server import FreeCADService, ToolError, build_server

CODE_TOOLS = (
    "freecad_info",
    "open_document",
    "list_documents",
    "close_document",
    "inspect_document",
    "measure",
    "bounding_box",
    "parameters",
)
MAX_CODE_BYTES = 16_384
MAX_CALLS = 32
MAX_RESULT_BYTES = 262_144
MAX_MESSAGE_BYTES = 1_048_576
TIMEOUT_SECONDS = 2.0
MEMORY_BYTES = 96 * 1024**2
CHILD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "code_mode_child.py")


class CodeModeError(RuntimeError):
    """A code-mode policy, protocol or execution failure."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class CodeMode:
    """Schema discovery and one-shot JS execution over existing typed CAD tools."""

    def __init__(self, service: FreeCADService, *, timeout: float = TIMEOUT_SECONDS) -> None:
        service.read_only = True
        service.allow_execute = False
        backend = build_server(service)
        # FastMCP's public registry provides the advertised schemas. Function
        # metadata remains necessary for synchronous, validated direct calls.
        public_tools = {tool.name: tool for tool in asyncio.run(backend.list_tools())}
        registry = backend._tool_manager._tools
        self._tools = {name: registry[name] for name in CODE_TOOLS}
        self._public_tools = {name: public_tools[name] for name in CODE_TOOLS}
        self.timeout = timeout

    def search(self, query: str = "") -> list[dict]:
        """Return matching names, descriptions and input schemas; empty returns all."""
        needle = query.casefold()
        matches = []
        for name, tool in self._public_tools.items():
            haystack = f"{name}\n{tool.description or ''}\n{_json(tool.inputSchema)}".casefold()
            if not needle or needle in haystack:
                matches.append(
                    {
                        "name": name,
                        "description": tool.description,
                        "inputSchema": copy.deepcopy(tool.inputSchema),
                    }
                )
        return matches

    def _call(self, name: str, args: dict) -> dict:
        if name not in CODE_TOOLS:
            raise CodeModeError(f"tool {name!r} is not allowed in code mode")
        if not isinstance(args, dict):
            raise CodeModeError("cad args must be an object")
        tool = self._tools[name]
        validated = tool.fn_metadata.arg_model.model_validate(args)
        return tool.fn(**validated.model_dump())

    def execute(self, code: str) -> dict:
        """Execute a synchronous JS function body and return its value and RPC count."""
        if not isinstance(code, str) or len(code.encode("utf-8")) > MAX_CODE_BYTES:
            raise CodeModeError(f"code must be a string of at most {MAX_CODE_BYTES} UTF-8 bytes")
        deadline = time.monotonic() + self.timeout
        cpu_seconds = max(1, math.ceil(self.timeout))
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", CHILD_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                start_new_session=True,
                env={},
            )
        except OSError as exc:
            raise CodeModeError(f"cannot start code-mode subprocess: {exc}") from exc
        calls = 0
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                _json({"code": code, "memory_bytes": MEMORY_BYTES, "cpu_seconds": cpu_seconds}) + "\n"
            )
            proc.stdin.flush()
            while True:
                message = self._read(proc, deadline)
                if message.get("rpc"):
                    calls += 1
                    if calls > MAX_CALLS:
                        # Terminate instead of returning a catchable JS error.
                        raise CodeModeError(f"at most {MAX_CALLS} cad calls are allowed")
                    try:
                        call_started = time.monotonic()
                        result = self._call(message.get("name"), message.get("args"))
                        encoded = _json(result)
                        if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
                            raise CodeModeError("cad result exceeds the result size limit")
                        response = {"ok": True, "result": result}
                    except Exception as exc:
                        response = {"ok": False, "error": str(exc)}
                    finally:
                        # FreeCAD calls have their own configured worker timeout;
                        # do not charge their latency to the JavaScript budget.
                        deadline += time.monotonic() - call_started
                    proc.stdin.write(_json(response) + "\n")
                    proc.stdin.flush()
                    continue
                if not message.get("done"):
                    raise CodeModeError("invalid code-mode subprocess message")
                if "error" in message:
                    raise CodeModeError(message["error"])
                result = message.get("result")
                if len(_json(result).encode("utf-8")) > MAX_RESULT_BYTES:
                    raise CodeModeError("JavaScript result exceeds the result size limit")
                return {"result": result, "calls": calls}
        except (BrokenPipeError, OSError, json.JSONDecodeError) as exc:
            raise CodeModeError(f"code-mode subprocess failed: {exc}") from exc
        finally:
            self._close(proc)

    def _read(self, proc: subprocess.Popen, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CodeModeError(f"code execution exceeded {self.timeout:g}s")
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        if not ready:
            raise CodeModeError(f"code execution exceeded {self.timeout:g}s")
        line = proc.stdout.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            if proc.wait(timeout=1) == -signal.SIGXCPU:
                raise CodeModeError(f"code execution exceeded {self.timeout:g}s")
            raise CodeModeError("code-mode subprocess exited without a result")
        if len(line.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise CodeModeError("code-mode subprocess message is too large")
        return json.loads(line)

    @staticmethod
    def _close(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()


def build_code_mode_server(service: FreeCADService, *, name: str = "freecad-code-mode") -> FastMCP:
    """Expose exactly two MCP tools; all CAD access remains behind the eight-tool allowlist."""
    mode = CodeMode(service)
    server = FastMCP(name)

    @server.tool()
    def search(query: str = "") -> list[dict]:
        """Find read-only CAD tools and their input schemas. Empty query returns all eight."""
        return mode.search(query)

    @server.tool()
    def execute(code: str) -> dict:
        """Run a synchronous JS function body; cad(name, args={}) calls allowed read-only tools."""
        try:
            return mode.execute(code)
        except CodeModeError as exc:
            raise ToolError(f"code mode: {exc}") from exc

    return server
