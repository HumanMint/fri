"""Where the kernel's types may be built or called (D-004 item 2): AST rules, each with a listed
allowlist and a self-test that it catches what it should."""

import ast
from pathlib import Path

from kernel_astutil import import_map, package_of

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


def leaf(func: ast.AST, imap: dict[str, str]) -> str | None:
    """The name a call really calls, through an import alias (`Fixed as F`)."""
    if isinstance(func, ast.Name):
        return imap.get(func.id, func.id).rsplit(".", 1)[-1]
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def qualified(node: ast.AST, imap: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return imap.get(node.id)
    if isinstance(node, ast.Attribute):
        base = qualified(node.value, imap)
        return f"{base}.{node.attr}" if base else None
    return None


def calls(name: str):
    def find(tree, imap):
        return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and leaf(n.func, imap) == name]

    return find


def kernel_derive(tree, imap):
    """Only `fri.kernel`'s derive, resolved through imports: another object's `.derive()` isn't."""
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (q := qualified(n.func, imap))
        and q.startswith("fri.kernel")
        and q.endswith(".derive")
    ]


def fixed_not_a_string_literal(tree, imap):
    """A str literal is fine anywhere; bytes (literal or not) and anything computed are listed."""
    out = []
    for n in calls("Fixed")(tree, imap):
        arg = n.args[0] if n.args else next((k.value for k in n.keywords), None)
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            out.append(n)
    return out


MTO = {"MEMBER_TO_OWNER", "member_to_owner"}


def member_to_owner(tree, imap):
    """Construction, not inspection: a comparison or a `case` pattern with the kind is neither."""
    inspected = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare):
            for operand in (n.left, *n.comparators):
                inspected.add(id(operand))
                if isinstance(operand, (ast.Tuple, ast.List, ast.Set)):
                    inspected |= {id(e) for e in operand.elts}
        elif isinstance(n, ast.MatchValue):
            inspected.add(id(n.value))
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and leaf(n.func, imap) == "member_to_owner":
            out.append(n)
        elif id(n) in inspected:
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
    "Authorized( only in kernel/policy.py": (
        calls("Authorized"),
        lambda r: r == KERNEL + "policy.py",
    ),
    "Readable( only in state and kernel": (
        calls("Readable"),
        lambda r: r.startswith(("src/fri/state/", KERNEL)),
    ),
    "Fixed( with bytes or a non-literal only at listed sites": (
        fixed_not_a_string_literal,
        lambda r: r.startswith(KERNEL) or r in fixed_sites(),
    ),
    "MEMBER_TO_OWNER only at listed sites": (
        member_to_owner,
        lambda r: r == KERNEL + "audience.py" or r in MEMBER_TO_OWNER_SITES,
    ),
    "derive( only at listed sites": (
        kernel_derive,
        lambda r: r.startswith(KERNEL) or r in DERIVE_SITES,
    ),
    "from_message( only in the kernel": (
        calls("from_message"),
        lambda r: r.startswith(KERNEL) or r in FROM_MESSAGE_SITES,
    ),
    "synthetic( only in evals": (
        calls("synthetic"),
        lambda r: r.startswith(("src/fri/evals/", KERNEL)),
    ),
}


def find(rule: str, source: str, rel: str) -> list[ast.AST]:
    finder, allowed = RULES[rule]
    if allowed(rel):
        return []
    tree = ast.parse(source)
    return finder(tree, import_map(tree, package_of(rel)))


def test_the_rules_hold_over_the_source():
    bad = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        text = path.read_text()
        bad += [f"{rel}: {rule}" for rule in RULES if find(rule, text, rel)]
    assert bad == []


def test_the_allowlists_start_empty():
    assert MEMBER_TO_OWNER_SITES == DERIVE_SITES == FROM_MESSAGE_SITES == frozenset()
    assert fixed_sites() == frozenset()


OUT = "src/fri/surface/x.py"


def hits(rule, source, rel=OUT):
    return len(find(rule, source, rel))


def test_authorized_and_readable_rules_catch():
    rule = "Authorized( only in kernel/policy.py"
    assert hits(rule, "a = Authorized(1)") == 1
    assert hits(rule, "m.Authorized(1)") == 1
    assert hits(rule, "from fri.kernel.evidence import Authorized as A\nA(1)") == 1
    assert hits(rule, "import fri.kernel.evidence as ev\nev.Authorized(1)") == 1
    assert hits(rule, "Authorized(1)", KERNEL + "policy.py") == 0
    assert hits(rule, "Authorized(1)", KERNEL + "sinks.py") == 1
    rule = "Readable( only in state and kernel"
    assert hits(rule, "Readable(1)") == 1
    assert hits(rule, "from fri.kernel.evidence import Readable as R\nR(1)") == 1
    assert hits(rule, "Readable(1)", "src/fri/state/x.py") == 0
    assert hits(rule, "Readable(1)", KERNEL + "evidence.py") == 0
    assert hits(rule, "x = Readable") == 0  # a mention


def test_fixed_rule_catches():
    rule = "Fixed( with bytes or a non-literal only at listed sites"
    for fine in ('Fixed("a")', 'Fixed(text="a")'):
        assert hits(rule, fine) == 0
    for bad in (
        "Fixed(name)",
        'Fixed(f"a{x}")',
        "Fixed(text=name)",
        'Fixed("a" + b)',
        "Fixed()",
        'Fixed(b"png")',  # bytes only at listed sites, literal or not
        "from fri.kernel.evidence import Fixed as F\nF(name)",
        "from fri.kernel import evidence\nevidence.Fixed(name)",
        "import fri.kernel.evidence as ev\nev.Fixed(b'x')",
    ):
        assert hits(rule, bad) == 1, bad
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
        assert hits(rule, bad) >= 1, bad
    for fine in (
        "if a.kind == Kind.MEMBER_TO_OWNER: pass",
        "if a.kind is not Kind.MEMBER_TO_OWNER: pass",
        "if a.kind in (Kind.MEMBER_TO_OWNER, Kind.OWN): pass",
        "match a.kind:\n    case Kind.MEMBER_TO_OWNER:\n        pass\n    case _:\n        pass",
        "x = 1",
    ):
        assert hits(rule, fine) == 0, fine
    assert hits(rule, "member_to_owner(a, b)", KERNEL + "audience.py") == 0
    assert hits(rule, "member_to_owner(a, b)", KERNEL + "sinks.py") >= 1


def test_derive_rule_resolves_the_kernels_derive_only():
    rule = "derive( only at listed sites"
    for bad in (
        "from fri.kernel import derive\nderive(a, b, c)",
        "from fri.kernel import derive as d\nd(a, b, c)",
        "from fri.kernel.policy import derive\nderive(a, b, c)",
        "from fri import kernel\nkernel.derive(a, b, c)",
        "import fri.kernel as k\nk.derive(a, b, c)",
        "import fri.kernel\nfri.kernel.derive(a, b, c)",
        "from fri.kernel import policy\npolicy.derive(a, b, c)",
        "from ..kernel import derive\nderive(a, b, c)",
    ):
        assert hits(rule, bad) == 1, bad
    for fine in (  # another object's derive is not the kernel's
        "key.derive(a)",
        "def derive(x): return x\nderive(1)",
        "from cryptography import derive\nderive(1)",
        "import hashlib\nhashlib.derive(1)",
        "x = derive",
    ):
        assert hits(rule, fine) == 0, fine
    assert hits(rule, "from fri.kernel import derive\nderive(1)", KERNEL + "policy.py") == 0


def test_call_rules_catch():
    for rule, name, ok in (
        ("from_message( only in the kernel", "from_message", KERNEL + "discord_transport.py"),
        ("synthetic( only in evals", "synthetic", "src/fri/evals/x.py"),
    ):
        assert hits(rule, f"{name}(a, b)") == 1
        assert hits(rule, f"kernel.{name}(a, b)") == 1
        assert hits(rule, f"from fri.kernel.evidence import {name} as f\nf(a)") == 1
        assert hits(rule, f"{name}(a, b)", ok) == 0
        assert hits(rule, f"x = {name}") == 0
