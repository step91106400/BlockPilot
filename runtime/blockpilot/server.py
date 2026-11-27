"""Entry points.

  python -m blockpilot serve            daemon: owns jobs, serves MCP at http://127.0.0.1:8765/mcp and REST at /api/<tool>
  python -m blockpilot stdio            MCP over stdio for clients that only spawn processes (forwards to the daemon)
  python -m blockpilot call TOOL [JSON] one tool call from the shell, prints JSON (for non-MCP agents)
  python -m blockpilot tools            list tools with their descriptions

  --profile NAME (before or after the command) runs/targets the daemon of another game account: its own
  port, state database and player name, from blockpilot-settings.NAME.json (created on first use). Several
  accounts can then play at once, each driven by its own daemon/MCP server.
"""
import functools
import inspect
import json
import socket
import sys
import urllib.error
import urllib.request

import anyio

from . import service
from .settings import load

INSTRUCTIONS = """You control the user's Minecraft player on a survival server through these tools.
Workflow: get_briefing first. To build: list_schematics -> place_schematic (check min/max) -> verify_build
(needed_items vs get_inventory) -> start_build -> wait_job (repeat until the job ends; do not poll job_status in a loop). If a job is 'blocked',
read its error and hint, fix the cause, then control_job(action='resume'). A paused, blocked or interrupted
job is resumed, never cancelled and started over (finished parts are kept).
Several copies of one schematic in a row (road/wall segments): ONE start_extend job, not place_schematic +
start_build per segment (that stores leftover materials after every segment and fetches them again).
If job_status or get_briefing shows 'alerts' (possible anti-cheat message), answer it at once with
resolve_alert; the job is held until you do. Never change printer settings yourself.
Never try to bypass a user pause (error PAUSED). Do not send chat unless the user asked.
Save durable facts with remember(); they reappear in get_briefing after a context reset."""


def _async_tool(fn):
    @functools.wraps(fn)
    async def wrapper(**kwargs):
        return await anyio.to_thread.run_sync(lambda: fn(**kwargs))
    return wrapper


def _build_mcp(tool_impls: dict):
    from mcp.server.mcpserver import MCPServer
    mcp = MCPServer("blockpilot", instructions=INSTRUCTIONS)
    for name, fn in tool_impls.items():
        mcp.tool(name=name, description=inspect.getdoc(fn))(_async_tool(fn))
    return mcp


PROFILE: str | None = None


def serve():
    import uvicorn
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    settings = load(PROFILE)
    mcp = _build_mcp(service.TOOLS)
    app = mcp.streamable_http_app(host=settings.server_host)

    async def rest(request: Request):
        name = request.path_params["tool"]
        fn = service.TOOLS.get(name)
        if fn is None:
            return JSONResponse({"ok": False, "error": "UNKNOWN_TOOL", "message": name}, status_code=404)
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            return JSONResponse({"ok": False, "error": "BAD_JSON"}, status_code=400)
        try:
            result = await anyio.to_thread.run_sync(lambda: fn(**body))
        except TypeError as e:
            return JSONResponse({"ok": False, "error": "BAD_PARAMS", "message": str(e)}, status_code=400)
        return JSONResponse(result)

    async def tool_list(request: Request):
        return JSONResponse({n: inspect.getdoc(f).split("\n")[0] for n, f in service.TOOLS.items()})

    async def reload(request: Request):
        # operator endpoint (not an agent tool): new skill code without dropping MCP sessions
        try:
            return JSONResponse(await anyio.to_thread.run_sync(service.reload_skills))
        except Exception as e:  # noqa: BLE001 - report a broken module instead of killing the daemon
            return JSONResponse({"ok": False, "error": "RELOAD_FAILED", "message": f"{type(e).__name__}: {e}"},
                                status_code=500)

    app.router.routes.append(Route("/admin/reload", reload, methods=["POST"]))
    app.router.routes.append(Route("/api/{tool}", rest, methods=["POST"]))
    app.router.routes.append(Route("/api", tool_list, methods=["GET"]))
    address = (settings.server_host, settings.server_port)
    family = socket.AF_INET6 if ":" in settings.server_host else socket.AF_INET
    try:
        listener = socket.create_server(address, family=family)
    except OSError as exc:
        raise SystemExit(f"Cannot listen on {address[0]}:{address[1]}: {exc}. "
                         "Check whether a runtime is already running or select another server_port.") from None
    with listener:
        # Job recovery writes to the database. Only the daemon that owns the port may run it.
        service.init(settings)
        print(f"BlockPilot runtime: MCP http://{settings.server_host}:{settings.server_port}/mcp  "
              f"REST http://{settings.server_host}:{settings.server_port}/api/<tool>", file=sys.stderr)
        config = uvicorn.Config(app, host=settings.server_host, port=settings.server_port, log_level="warning")
        uvicorn.Server(config).run(sockets=[listener])


def _rest_call(name: str, params: dict) -> dict:
    s = load(PROFILE)
    req = urllib.request.Request(f"http://{s.server_host}:{s.server_port}/api/{name}",
                                 data=json.dumps(params).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())
    except (urllib.error.URLError, ConnectionError) as e:
        return {"ok": False, "error": "RUNTIME_NOT_RUNNING", "message": str(e),
                "hint": "Start the daemon: python -m blockpilot serve"}


def stdio():
    """Same tools, same signatures, but every call is forwarded to the daemon so all agents share one job queue."""
    proxies = {}
    for name, fn in service.TOOLS.items():
        def make(name=name, fn=fn):
            @functools.wraps(fn)
            def proxy(**kwargs):
                return _rest_call(name, kwargs)
            return proxy
        proxies[name] = make()
    _build_mcp(proxies).run("stdio")


def main(argv=None):
    global PROFILE
    argv = list(argv if argv is not None else sys.argv[1:])
    if "--profile" in argv:
        i = argv.index("--profile")
        PROFILE = argv[i + 1] if i + 1 < len(argv) else None
        del argv[i:i + 2]
    cmd = argv[0] if argv else "help"
    if cmd == "serve":
        serve()
    elif cmd == "stdio":
        stdio()
    elif cmd == "call" and len(argv) >= 2:
        params = json.loads(argv[2]) if len(argv) > 2 else {}
        print(json.dumps(_rest_call(argv[1], params), ensure_ascii=False, indent=2))
    elif cmd == "tools":
        for n, f in service.TOOLS.items():
            print(f"{n}{inspect.signature(f)}\n    {inspect.getdoc(f).splitlines()[0]}")
    else:
        print(__doc__)
