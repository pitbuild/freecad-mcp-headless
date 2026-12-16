"""Code-mode allowlist, sandbox and recovery tests (no real FreeCAD needed)."""

import importlib.util
import time

import pytest

from freecad_mcp.__main__ import main
from freecad_mcp.code_mode import (
    CODE_TOOLS,
    MAX_CODE_BYTES,
    MAX_RESULT_BYTES,
    CodeMode,
    CodeModeError,
    build_code_mode_server,
)
from freecad_mcp.safety import PathGuard
from freecad_mcp.server import FreeCADService

pytest.importorskip("quickjs")


class Worker:
    def __init__(self):
        self.calls = []

    def call(self, method, params, *, timeout=None):
        self.calls.append((method, params))
        return {"method": method, "params": params}


def mode(tmp_path, timeout=2.0):
    worker = Worker()
    service = FreeCADService(PathGuard([str(tmp_path)]), worker)
    return CodeMode(service, timeout=timeout), worker


def test_search_and_mcp_surface_are_limited(tmp_path):
    runtime, _ = mode(tmp_path)
    assert {item["name"] for item in runtime.search("")} == set(CODE_TOOLS)
    assert [item["name"] for item in runtime.search("bounding_box")] == ["bounding_box"]
    assert runtime.search("bounding_box")[0]["inputSchema"]["type"] == "object"

    server = build_code_mode_server(FreeCADService(PathGuard([str(tmp_path)]), Worker()))
    assert set(server._tool_manager._tools) == {"search", "execute"}


def test_success_and_typed_calls(tmp_path):
    runtime, worker = mode(tmp_path)
    result = runtime.execute(
        "const info = cad('freecad_info');"
        "const box = cad('bounding_box', {document: 'part'});"
        "return {info: info.method, document: box.params.document};"
    )
    assert result == {"result": {"info": "info", "document": "part"}, "calls": 2}
    assert worker.calls == [("info", {}), ("bounding_box", {"document": "part"})]


def test_path_guard_still_applies(tmp_path):
    runtime, worker = mode(tmp_path)
    with pytest.raises(CodeModeError, match="allowed"):
        runtime.execute("return cad('open_document', {path: '/etc/passwd'})")
    assert worker.calls == []


@pytest.mark.parametrize("name", ["worker_status", "restart_worker", "export_document", "execute_python"])
def test_forbidden_tools_never_reach_worker(tmp_path, name):
    runtime, worker = mode(tmp_path)
    with pytest.raises(CodeModeError, match="not allowed"):
        runtime.execute(f"return cad('{name}', {{}})")
    assert worker.calls == []
    assert runtime.execute("return [typeof process, typeof require, typeof __cad_rpc]") == {
        "result": ["undefined", "undefined", "undefined"],
        "calls": 0,
    }


def test_infinite_loop_times_out_and_next_run_recovers(tmp_path):
    runtime, worker = mode(tmp_path, timeout=1.0)
    with pytest.raises(CodeModeError, match="exceeded"):
        runtime.execute("while (true) {}")
    assert runtime.execute("return 42") == {"result": 42, "calls": 0}
    assert worker.calls == []


def test_33rd_call_is_fatal_even_when_javascript_catches_errors(tmp_path):
    runtime, worker = mode(tmp_path)
    code = """
    for (let i = 0; i < 33; i++) {
        try { cad('freecad_info'); } catch (error) {}
    }
    return 'must not complete';
    """
    with pytest.raises(CodeModeError, match="at most 32 cad calls"):
        runtime.execute(code)
    assert len(worker.calls) == 32


def test_cad_latency_is_not_charged_to_javascript_timeout(tmp_path, monkeypatch):
    runtime, worker = mode(tmp_path, timeout=0.2)
    call = runtime._call

    def slow_call(name, args):
        time.sleep(0.3)
        return call(name, args)

    monkeypatch.setattr(runtime, "_call", slow_call)
    assert runtime.execute("cad('freecad_info'); cad('freecad_info'); return 42") == {
        "result": 42,
        "calls": 2,
    }
    assert len(worker.calls) == 2


def test_code_and_result_size_limits(tmp_path):
    runtime, worker = mode(tmp_path)
    with pytest.raises(CodeModeError, match="at most"):
        runtime.execute(" " * (MAX_CODE_BYTES + 1))
    with pytest.raises(CodeModeError, match="result size limit"):
        runtime.execute(f"return 'x'.repeat({MAX_RESULT_BYTES})")
    assert worker.calls == []


def test_code_mode_startup_reports_missing_quickjs(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(SystemExit) as exc:
        main(["--code-mode"])
    assert "freecad-mcp-headless[code-mode]" in str(exc.value)
