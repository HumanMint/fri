import ast
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
FORGE = SRC / "fri_forge"
# What the forge may take from `fri`: the kernel (D-012), never its sinks or transport modules, and
# nothing that reads member data (`fri.state` included).
REFUSED = ("fri.kernel.sinks", "fri.state")
SINK_CALLS = {"send", "dispatch", "commit"}


def imports(source: str, package: list[str]) -> list[str]:
    """Every module a file imports, as an absolute dotted name; a dynamic import is flagged."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            found += [module, *(f"{module}.{a.name}" for a in node.names)]
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in ("__import__", "importlib.import_module", "importlib.__import__"):
                found.append("<dynamic import>")
    return found


def allowed(module: str) -> bool:
    top = module.split(".")[0]
    if top == "fri":
        return (module == "fri.kernel" or module.startswith("fri.kernel.")) and not (
            module.startswith(REFUSED) or "transport" in module)
    return top in sys.stdlib_module_names | {"aiohttp", "httpx", "fri_forge", "pytest"} and not module.startswith("<")


def problems(source: str, package: list[str]) -> list[str]:
    bad = [m for m in imports(source, package) if not allowed(m)]
    calls = [ast.unparse(n.func) for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)]
    return bad + [c for c in calls if c.split(".")[-1] in SINK_CALLS]


def test_the_forge_imports_only_the_kernel_from_fri_and_calls_no_sink():
    files = sorted(FORGE.rglob("*.py"))
    assert files
    for path in files:
        assert problems(path.read_text(), ["fri_forge"]) == [], path.name


def test_the_checker_catches_each_kind_of_violation():
    cases = ["import fri.state.store", "from fri.state import store", "from fri import state",
             "from fri.kernel import sinks", "from fri.kernel.sinks import dispatch", "import fri.fri_chat",
             "from fri.kernel.discord_transport import x", "from fri.kernel.epochs_transport import x",
             "from .. import fri", "import discord", "import importlib\nimportlib.import_module('fri.state')",
             "x = __import__('fri')", "await sinks.dispatch(r)", "channel.send(x)", "writer.commit(m)"]
    for source in cases:
        assert problems(source, ["fri_forge"]), source
    for source in ["from fri.kernel import evidence", "import fri.kernel.budget", "import aiohttp, httpx, json",
                   "from . import gate", "from .gate import matches", "subprocess.run(['git', 'commit'])"]:
        assert problems(source, ["fri_forge"]) == [], source


def test_the_forge_has_no_http_server_or_client_outside_aiohttp_and_httpx():
    for path in FORGE.rglob("*.py"):
        assert not {m for m in imports(path.read_text(), ["fri_forge"])
                    if m.split(".")[0] in ("requests", "urllib3", "socket", "ssl")}, path.name
