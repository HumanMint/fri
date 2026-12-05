"""Where the kernel's types may be built or called (D-004 item 2): AST rules, each with a listed
allowlist and a self-test that it catches what it should."""

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "fri"
KERNEL = "src/fri/kernel/"

# Files that may create a MEMBER_TO_OWNER audience. Only the request, report and support intake
# paths may, as a fact about the row; model output alone never does. Add a path here on purpose,
# in review, when an intake path joins the kernel.
MEMBER_TO_OWNER_SITES: frozenset[str] = frozenset()

# Files outside the kernel that call `derive(...)`: the escape hatch for a new `Readable` that is
# neither `.map`, `map_n` nor `join`. Each one is reviewed.
DERIVE_SITES: frozenset[str] = frozenset()

# Files that may call `from_message(...)`: only the kernel's Discord module, E-4a's file.
FROM_MESSAGE_SITES: frozenset[str] = frozenset()


def fixed_sites() -> frozenset[str]:
    lines = (SRC / "kernel" / "FIXED_SITES").read_text().splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


def called(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        return getattr(node.func, "attr", getattr(node.func, "id", None))
    return None


def authorized(tree: ast.AST):
    return [n for n in ast.walk(tree) if called(n) == "Authorized"]


def readable(tree: ast.AST):
    return [n for n in ast.walk(tree) if called(n) == "Readable"]


def fixed_non_literal(tree: ast.AST):
    out = []
    for n in ast.walk(tree):
        if called(n) == "Fixed":
            arg = n.args[0] if n.args else next((k.value for k in n.keywords), None)
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, (str, bytes))):
                out.append(n)
    return out


def calls_of(name: str):
    return lambda tree: [n for n in ast.walk(tree) if called(n) == name]


MTO = {"MEMBER_TO_OWNER", "member_to_owner"}


def member_to_owner(tree: ast.AST):
    """Construction, not inspection: a comparison with the kind is neither."""
    compared = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare):
            for operand in (n.left, *n.comparators):
                compared.add(id(operand))
                if isinstance(operand, (ast.Tuple, ast.List, ast.Set)):
                    compared |= {id(e) for e in operand.elts}
    out = []
    for n in ast.walk(tree):
        if called(n) == "member_to_owner":
            out.append(n)
        elif id(n) in compared:
            continue
        elif (
            (isinstance(n, ast.Attribute) and n.attr in MTO)
            or (isinstance(n, ast.Name) and n.id in MTO)
            or (isinstance(n, ast.alias) and n.name in MTO)
            or (isinstance(n, ast.Constant) and n.value in MTO)
        ):
            out.append(n)
    return out


# rule name -> (finder, is this relative path allowed to have a hit?)
RULES = {
    "Authorized( only in kernel/policy.py": (authorized, lambda r: r == KERNEL + "policy.py"),
    "Readable( only in state and kernel": (
        readable,
        lambda r: r.startswith(("src/fri/state/", KERNEL)),
    ),
    "Fixed( with a non-literal only at listed sites": (
        fixed_non_literal,
        lambda r: r.startswith(KERNEL) or r in fixed_sites(),
    ),
    "MEMBER_TO_OWNER only at listed sites": (
        member_to_owner,
        lambda r: r == KERNEL + "audience.py" or r in MEMBER_TO_OWNER_SITES,
    ),
    "derive( only at listed sites": (
        calls_of("derive"),
        lambda r: r.startswith(KERNEL) or r in DERIVE_SITES,
    ),
    "from_message( only in the kernel": (
        calls_of("from_message"),
        lambda r: r.startswith(KERNEL) or r in FROM_MESSAGE_SITES,
    ),
    "synthetic( only in evals": (
        calls_of("synthetic"),
        lambda r: r.startswith(("src/fri/evals/", KERNEL)),
    ),
}


def hits(rule: str, source: str, rel: str) -> int:
    finder, allowed = RULES[rule]
    return 0 if allowed(rel) else len(finder(ast.parse(source)))


def test_the_rules_hold_over_the_source():
    bad = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text())
        for rule, (finder, allowed) in RULES.items():
            if not allowed(rel) and finder(tree):
                bad.append(f"{rel}: {rule}")
    assert bad == []


def test_the_allowlists_start_empty():
    assert MEMBER_TO_OWNER_SITES == DERIVE_SITES == FROM_MESSAGE_SITES == frozenset()
    assert fixed_sites() == frozenset()


OUT = "src/fri/surface/x.py"


def test_authorized_and_readable_rules_catch():
    assert hits("Authorized( only in kernel/policy.py", "a = Authorized(1)", OUT) == 1
    assert hits("Authorized( only in kernel/policy.py", "m.Authorized(1)", OUT) == 1
    assert hits("Authorized( only in kernel/policy.py", "Authorized(1)", KERNEL + "policy.py") == 0
    assert hits("Authorized( only in kernel/policy.py", "Authorized(1)", KERNEL + "sinks.py") == 1
    assert hits("Readable( only in state and kernel", "Readable(1)", OUT) == 1
    assert hits("Readable( only in state and kernel", "Readable(1)", "src/fri/state/x.py") == 0
    assert hits("Readable( only in state and kernel", "Readable(1)", KERNEL + "evidence.py") == 0
    assert hits("Readable( only in state and kernel", "x = Readable", OUT) == 0  # a mention


def test_fixed_rule_catches():
    rule = "Fixed( with a non-literal only at listed sites"
    for fine in ('Fixed("a")', 'Fixed(b"a")', 'Fixed(text="a")'):
        assert hits(rule, fine, OUT) == 0
    for bad in ("Fixed(name)", 'Fixed(f"a{x}")', "Fixed(text=name)", 'Fixed("a" + b)', "Fixed()"):
        assert hits(rule, bad, OUT) == 1, bad
    assert hits(rule, "Fixed(name)", KERNEL + "evidence.py") == 0


def test_member_to_owner_rule_catches_construction_not_inspection():
    rule = "MEMBER_TO_OWNER only at listed sites"
    for bad in (
        "Audience.member_to_owner(a, b)",
        "member_to_owner(a, b)",
        "Audience(Kind.MEMBER_TO_OWNER, member=a)",
        'Kind["MEMBER_TO_OWNER"]',
        'getattr(Kind, "MEMBER_TO_OWNER")',
        'Kind("member_to_owner")',
        "from fri.kernel.audience import MEMBER_TO_OWNER",
        "kinds = [Kind.MEMBER_TO_OWNER]",
        'import_module("fri.kernel.audience").Audience.member_to_owner(a, b)',
    ):
        assert hits(rule, bad, OUT) >= 1, bad
    for fine in (
        "if a.kind == Kind.MEMBER_TO_OWNER: pass",
        "if a.kind is not Kind.MEMBER_TO_OWNER: pass",
        "if a.kind in (Kind.MEMBER_TO_OWNER, Kind.OWN): pass",
        "x = 1",
    ):
        assert hits(rule, fine, OUT) == 0, fine
    assert hits(rule, "member_to_owner(a, b)", KERNEL + "audience.py") == 0
    assert hits(rule, "member_to_owner(a, b)", KERNEL + "sinks.py") >= 1


def test_call_rules_catch():
    for rule, name, ok in (
        ("derive( only at listed sites", "derive", KERNEL + "policy.py"),
        ("from_message( only in the kernel", "from_message", KERNEL + "discord_transport.py"),
        ("synthetic( only in evals", "synthetic", "src/fri/evals/x.py"),
    ):
        assert hits(rule, f"{name}(a, b)", OUT) == 1
        assert hits(rule, f"kernel.{name}(a, b)", OUT) == 1
        assert hits(rule, f"{name}(a, b)", ok) == 0
        assert hits(rule, f"x = {name}", OUT) == 0
