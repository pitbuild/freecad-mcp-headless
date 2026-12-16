"""Isolated code-mode child; keep imports limited to the stdlib and quickjs."""

import json
import resource
import signal
import sys


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def main():
    request = json.loads(sys.stdin.readline())
    memory_bytes = request["memory_bytes"]
    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    cpu_seconds = request["cpu_seconds"]
    # Deliver a distinguishable timeout signal before the final SIGKILL fallback.
    signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

    import quickjs

    context = quickjs.Context()
    context.set_memory_limit(memory_bytes)
    context.set_max_stack_size(256 * 1024)

    def rpc(name, args_json):
        args = json.loads(args_json)
        sys.stdout.write(_json({"rpc": True, "name": name, "args": args}) + "\n")
        sys.stdout.flush()
        return sys.stdin.readline().strip()

    context.add_callable("__cad_rpc", rpc)
    context.eval(
        """
        globalThis.cad = (() => {
            const invoke = globalThis.__cad_rpc;
            delete globalThis.__cad_rpc;
            return (name, args = {}) => {
                const response = JSON.parse(invoke(name, JSON.stringify(args)));
                if (!response.ok) throw new Error(response.error);
                return response.result;
            };
        })();
        """
    )
    try:
        # JSON is the only value channel; undefined becomes null.
        raw_result = context.eval(
            "JSON.stringify((function(){\n" + request["code"] + "\n})() ?? null)"
        )
        result = json.loads(raw_result)
        sys.stdout.write(_json({"done": True, "result": result}) + "\n")
    except Exception as exc:
        sys.stdout.write(_json({"done": True, "error": str(exc)}) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
