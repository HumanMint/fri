import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "fri"
OWN_MODULE = SRC / "kernel" / "audience.py"
NAMES = {"member_to_owner", "MEMBER_TO_OWNER"}

# Files that may create a MEMBER_TO_OWNER audience. Only the request, report and support intake
# paths may, as a fact about the row; model output alone never does. Add a path here on purpose,
# in review, when an intake path joins the kernel.
ALLOWED: frozenset[str] = frozenset()


def sites() -> set[str]:
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        if path == OWN_MODULE:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                (isinstance(node, ast.Attribute) and node.attr in NAMES)
                or (isinstance(node, ast.Name) and node.id in NAMES)
                or (isinstance(node, ast.alias) and node.name in NAMES)
                or (isinstance(node, ast.Constant) and node.value == "member_to_owner")
            ):
                found.add(str(path.relative_to(SRC.parent.parent)))
    return found


def test_only_allowed_files_create_member_to_owner():
    assert sites() == set(ALLOWED)
