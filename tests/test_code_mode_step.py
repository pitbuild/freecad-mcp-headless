"""Integration: exercise a conditional JS workflow over real MCP stdio and STEP."""

import asyncio
import json
import math
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from freecad_mcp.bridge import FreeCADWorker


@pytest.mark.integration
def test_step_summary(tmp_path):
    pytest.importorskip("quickjs")
    path = tmp_path / "plate.step"
    worker = FreeCADWorker()
    try:
        worker.call("execute", {"code": f"""
import Part
plate = Part.makeBox(100, 60, 10)
hole = Part.makeCylinder(5, 12, App.Vector(50, 30, -1))
plate.cut(hole).exportStep({str(path)!r})
"""})
    finally:
        worker.close()
    assert path.stat().st_size > 1000

    async def verify():
        params = StdioServerParameters(
            command=sys.executable,
            env={"FREECADCMD": os.environ["FREECADCMD"]} if "FREECADCMD" in os.environ else None,
            args=["-m", "freecad_mcp", "--code-mode", "--allow-path", str(tmp_path)],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == {"search", "execute"}
            code = """
const document = cad("open_document", {path: PATH}).name;
try {
  const part = cad("inspect_document", {document}).objects.find(o => o.shape?.solids === 1);
  if (!part) throw new Error("Missing solid");
  const m = cad("measure", {document, objects: [part.name]});
  return {volume: m.total.volume_mm3, dimensions: m.bbox.size_mm};
} finally { cad("close_document", {document}); }
""".replace("PATH", json.dumps(str(path)))
            reply = await session.call_tool("execute", {"code": code})
            assert not reply.isError, reply.content
            data = reply.structuredContent or json.loads(reply.content[0].text)
            assert data["calls"] == 4
            assert data["result"]["dimensions"] == pytest.approx([100, 60, 10])
            assert data["result"]["volume"] == pytest.approx(60000 - 250 * math.pi, abs=0.001)

    asyncio.run(verify())
