import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "src" / "fri"


def offending(package: str, allowed: tuple[str, ...]) -> list[str]:
    bad = []
    for path in sorted((ROOT / package).rglob("*.py")):
        depth = len(path.relative_to(ROOT).parts) - 1  # package levels below `fri`
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    names = [node.module or ""]
                elif node.level > depth:  # relative import that climbs out of the package
                    names = ["fri." + (node.module or "")]
            for name in names:
                if name == "fri" or name.startswith("fri."):
                    if not any(name == a or name.startswith(a + ".") for a in allowed):
                        bad.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {name}")
    return bad


def test_kernel_imports_nothing_from_fri():
    assert offending("kernel", ("fri.kernel",)) == []


def test_state_imports_only_kernel_and_state():
    assert offending("state", ("fri.kernel", "fri.state")) == []


def test_the_rule_catches_violations(tmp_path, monkeypatch):
    pkg = tmp_path / "kernel"
    pkg.mkdir()
    (pkg / "a.py").write_text(
        "import fri.fri\nfrom fri import x\nfrom .. import y\nfrom . import ok\n"
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    assert len(offending("kernel", ("fri.kernel",))) == 3
