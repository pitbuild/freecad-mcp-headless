"""Reproducible stdio comparison. Requires freecadcmd, code-mode extra and tiktoken."""
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

import tiktoken
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from freecad_mcp.bridge import FreeCADWorker

ENC = tiktoken.get_encoding("o200k_base")


def size(obj):
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return {"bytes": len(s.encode()), "tokens": len(ENC.encode_ordinary(s))}


def fixture(path, count):
    worker = FreeCADWorker()
    try:
        # Trusted, fixed setup only. Neither measured MCP server exposes Python.
        worker.call("execute", {"code": f"""
doc = App.newDocument("Sample")
for i in range({count}):
    obj = doc.addObject("Part::Box", "Block")
    obj.Length, obj.Width, obj.Height = 10, 20, 30
    obj.Placement = App.Placement(App.Vector(i*15, 0, 0), App.Rotation())
doc.recompute()
doc.saveAs({str(path)!r})
"""})
    finally:
        worker.close()


async def run(path, count, mode):
    args = ["-m", "freecad_mcp", "--allow-path", str(path.parent), "--read-only"]
    if mode:
        args.append("--code-mode")
    server = StdioServerParameters(command=sys.executable, args=args)
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        if mode:
            assert {t.name for t in tools} == {"search", "execute"}
        catalog = size([{"name": t.name, "description": t.description,
                         "inputSchema": t.inputSchema} for t in tools])
        exchange = []

        async def call(name, **kwargs):
            reply = await session.call_tool(name, kwargs)
            if reply.isError:
                raise RuntimeError(reply.content[0].text)
            data = reply.structuredContent
            if data is None:
                data = json.loads(reply.content[0].text)
            exchange.append([name, kwargs, data])
            return data

        discovery = None
        if mode:
            await call("search", query="")
            assert "measure" in str(exchange)
            discovery = size(exchange)
        times = []
        for iteration in range(8):
            exchange.clear()
            start = time.perf_counter()
            if mode:
                code = """
const document = cad("open_document", {path: PATH}).name;
try {
  const m = cad("measure", {document});
  return [m.objects.length, m.total.volume_mm3, m.bbox.size_mm];
} finally { cad("close_document", {document}); }
""".replace("PATH", json.dumps(str(path)))
                response = await call("execute", code=code)
                assert response["calls"] == 3
                result = response["result"]
            else:
                doc = (await call("open_document", path=str(path)))["name"]
                try:
                    m = await call("measure", document=doc)
                    result = [len(m["objects"]), m["total"]["volume_mm3"], m["bbox"]["size_mm"]]
                finally:
                    await call("close_document", document=doc)
            elapsed = (time.perf_counter() - start) * 1000
            assert result == [count, 6000 * count, [15 * count - 5, 20, 30]], result
            if iteration:
                times.append(elapsed)
        print(json.dumps(dict(mode="code" if mode else "classic", result=result,
                              tools=len(tools), catalog=catalog, discovery=discovery,
                              calls=len(exchange), exchange=size(exchange),
                              warm_median_ms=round(statistics.median(times), 2))), flush=True)


async def main():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "sample.FCStd"
        for count in (1, 24):
            fixture(path, count)
            for mode in (False, True):
                if mode and "--classic-only" in sys.argv:
                    continue
                await run(path, count, mode)


if __name__ == "__main__":
    asyncio.run(main())
