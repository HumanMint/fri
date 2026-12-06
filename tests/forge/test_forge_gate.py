import os
import subprocess

import pytest
from forge_fakes import GIT, TRUNK, run

from fri_forge import repair, shortcuts
from fri_forge.gate import GateRefused, Policy, check_commit, check_worktree, kernel_globs, matches
from fri_forge.gitpolicy import NoChanges, validate_paths

ALLOWED = ("src/fri/improve/", "tests/improve/")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=root)
    for name, text in {**TRUNK, ".gitignore": "ignored.json\n"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    run(*GIT, "add", "-A", cwd=root)
    run(*GIT, "commit", "-q", "-m", "base", cwd=root)
    return root, run("git", "rev-parse", "HEAD", cwd=root)


def policy(repo, **kw):
    root, base = repo
    return Policy(base, kw.pop("allowed", ALLOWED), tuple(kernel_globs(root, base, "fri")),
                  shortcuts.has_credentials, **kw)


def edit(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def commit(root, message="candidate"):
    run(*GIT, "add", "-A", "-f", cwd=root)
    run(*GIT, "commit", "-q", "-m", message, cwd=root)
    return run("git", "rev-parse", "HEAD", cwd=root)


def refuses(repo, match, *, files=None, setup=None, **kw):
    """The same candidate is refused as a checkout and as a commit, for the same rule."""
    root, base = repo
    (setup or (lambda r: edit(r, files or {})))(root)
    with pytest.raises(GateRefused, match=match):
        check_worktree(root, policy(repo, **kw))
    sha = commit(root)
    with pytest.raises(GateRefused, match=match):
        check_commit(root, sha, policy(repo, **kw))


GOOD = {"src/fri/improve/new.py": "VALUE = 1\n", "tests/improve/test_new.py": "def test_x():\n    pass\n"}


def test_a_clean_candidate_passes_both_checks(repo):
    root, _ = repo
    edit(root, GOOD)
    expected = sorted(GOOD)
    assert check_worktree(root, policy(repo)) == expected
    assert check_commit(root, commit(root), policy(repo)) == expected


# --- the matcher: anchored at the repo root, `**` crosses directories --------------------------------

@pytest.mark.parametrize("path,glob,expected", [
    ("src/fri/kernel/a/b.py", "src/fri/kernel/**", True),
    ("src/fri/kernel/a.py", "src/fri/kernel/**", True),
    ("src/fri/kernel/KERNEL_PATHS", "src/fri/kernel/**", True),
    ("x/src/fri/kernel/a.py", "src/fri/kernel/**", False),
    ("src/fri/kernelx/a.py", "src/fri/kernel/**", False),
    ("src/fri/kernel", "src/fri/kernel/**", False),
    ("tests/kernel/deep/dir/t.py", "tests/kernel/**", True),
    ("a/b/c.py", "**/c.py", True),
    ("c.py", "**/c.py", True),
    ("src/a.py", "src/*.py", True),
    ("src/sub/a.py", "src/*.py", False),
    ("src/a.py", "src/?.py", True),
    ("src/ab.py", "src/?.py", False),
    ("src/a.py.bak", "src/*.py", False),
    ("src/a+b.py", "src/a+b.py", True),
])
def test_the_matcher_anchors_at_the_root_and_double_star_crosses_directories(path, glob, expected):
    assert matches(path, glob) is expected


def test_the_manifest_is_read_from_the_base_commit(repo):
    root, base = repo
    assert kernel_globs(root, base, "fri") == ["src/fri/kernel/**", "tests/kernel/**"]
    assert kernel_globs(root, base, "gene") == []


# --- each rule has its own refusal -------------------------------------------------------------------

def test_a_path_outside_the_allowed_paths_is_refused(repo):
    refuses(repo, "outside its allowed paths", files={"src/fri/other.py": "X = 1\n"})


def test_a_kernel_path_is_refused(repo):
    refuses(repo, "kernel path", files={"src/fri/kernel/__init__.py": "VERSION = 2\n"},
            allowed=("src/fri/improve/", "tests/improve/"))


def test_a_kernel_edit_is_refused_even_when_the_candidate_rewrites_the_manifest(repo):
    root, base = repo
    files = {"src/fri/kernel/KERNEL_PATHS": "", "src/fri/kernel/sinks_new.py": "X = 1\n"}
    edit(root, files)
    # The candidate's own manifest is empty; the gate reads the base's.
    with pytest.raises(GateRefused, match="kernel path"):
        check_worktree(root, Policy(base, ALLOWED, tuple(kernel_globs(root, base, "fri")), shortcuts.has_credentials))
    sha = commit(root)
    assert kernel_globs(root, sha, "fri") == []
    with pytest.raises(GateRefused, match="kernel path"):
        check_commit(root, sha, policy(repo))


def test_deleting_a_kernel_file_is_a_kernel_change(repo):
    refuses(repo, "kernel path", setup=lambda root: (root / "src/fri/kernel/__init__.py").unlink())


def test_allowed_paths_that_reach_the_kernel_are_refused(repo):
    for allowed in (("src/fri/",), ("src/fri/kernel/sub/",), ("tests/",), ("src/fri/kernel",), ("",), ("/etc/",),
                    ("src/../x/",)):
        with pytest.raises(GateRefused, match="reaches the kernel|invalid"):
            policy(repo, allowed=allowed)
    policy(repo, allowed=("src/fri/improve/",))


@pytest.mark.parametrize("path", ["src/fri/improve/../kernel/a.py", "src/fri/improve/.git/config", ".git/config",
                                  "/src/fri/improve/a.py", "src/fri/improve/a\\b.py", "src/fri/improve/./a.py"])
def test_dot_dot_dot_git_and_odd_paths_are_refused(path):
    with pytest.raises(ValueError):
        validate_paths([path], ALLOWED)


def test_no_changes_is_refused(repo):
    with pytest.raises(GateRefused, match="No changes"):
        check_worktree(repo[0], policy(repo))


@pytest.mark.parametrize("name", ["src/fri/improve/a.exe", "src/fri/improve/a", "src/fri/improve/.gitmodules",
                                  "src/fri/improve/a.sh", "src/fri/improve/a.yaml"])
def test_unsupported_suffixes_are_refused(repo, name):
    refuses(repo, "Unsupported file", files={name: "x"})


def test_a_symlink_is_refused(repo):
    def link(root):
        (root / "src/fri/improve").mkdir(parents=True, exist_ok=True)
        os.symlink("../kernel/__init__.py", root / "src/fri/improve/l.py")
    refuses(repo, "Symlinks|Unsupported", setup=link)


def test_a_symlinked_directory_is_refused(repo):
    def link(root):
        os.symlink("../kernel", root / "src/fri/improve/sub")
        (root / "src/fri/improve/sub.py").write_text("")
    root, _ = repo
    link(root)
    (root / "src/fri/improve/sub.py").unlink()
    with pytest.raises(GateRefused, match="Symlinks|Unsupported"):
        check_worktree(root, policy(repo))


def test_a_submodule_is_refused_as_a_commit(repo):
    root, base = repo
    run("git", "update-index", "--add", "--cacheinfo", f"160000,{base},src/fri/improve/sub.py", cwd=root)
    run(*GIT, "commit", "-q", "-m", "submodule", cwd=root)
    sha = run("git", "rev-parse", "HEAD", cwd=root)
    with pytest.raises(GateRefused, match="Unsupported Git object"):
        check_commit(root, sha, policy(repo))


def test_a_symlink_committed_is_refused_by_its_git_mode(repo):
    root, _ = repo
    (root / "src/fri/improve").mkdir(parents=True, exist_ok=True)
    os.symlink("x", root / "src/fri/improve/l.py")
    sha = commit(root)
    with pytest.raises(GateRefused, match="Unsupported Git object"):
        check_commit(root, sha, policy(repo))


def test_a_non_regular_file_is_refused(repo):
    root, _ = repo
    (root / "src/fri/improve/rules.py").unlink()
    os.mkfifo(root / "src/fri/improve/rules.py")
    with pytest.raises(GateRefused, match="Unsupported or oversized"):
        check_worktree(root, policy(repo))


def test_a_file_over_a_megabyte_is_refused(repo):
    refuses(repo, "oversized", files={"src/fri/improve/big.py": "#" * 1_000_001})


def test_a_file_of_exactly_a_megabyte_is_allowed(repo):
    root, _ = repo
    edit(root, {"src/fri/improve/fine.py": "#" * 1_000_000})
    assert check_worktree(root, policy(repo)) == ["src/fri/improve/fine.py"]


def test_a_binary_file_is_refused(repo):
    def binary(root):
        (root / "src/fri/improve").mkdir(parents=True, exist_ok=True)
        (root / "src/fri/improve/b.json").write_bytes(b"\xff\xfe\x00")
    refuses(repo, "oversized", setup=binary)


@pytest.mark.parametrize("source", [
    "token = 'example-secret-value'", "token: str = 'example-secret-value'",
    "config = {'password': 'example-secret-value'}", "value = 'ghp_" + "A" * 36 + "'",
    "# key: " + "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
])
def test_hardcoded_credentials_are_refused(repo, source):
    refuses(repo, "credentials", files={"src/fri/improve/c.py": source + "\n"})


@pytest.mark.parametrize("source", [
    "self.token = os.getenv('RUNTIME_TOKEN', '')", "token = config.runtime_token",
    "headers = {'Authorization': f'Bearer {self.token}'}"])
def test_environment_references_are_not_credentials(repo, source):
    root, _ = repo
    edit(root, {"src/fri/improve/c.py": source + "\n"})
    assert check_worktree(root, policy(repo)) == ["src/fri/improve/c.py"]


def test_non_source_text_with_an_assignment_is_a_credential(repo):
    refuses(repo, "credentials", files={"src/fri/improve/notes.md": "api_key = abcdefgh123\n"})


def test_an_ignored_file_is_still_a_change(repo):
    root, _ = repo
    edit(root, {"src/fri/improve/ignored.json": "{}"})
    assert check_worktree(root, policy(repo)) == ["src/fri/improve/ignored.json"]


# --- repairs: Gene's evidence gate, ported ------------------------------------------------------------

FROZEN_PATH = "tests/improve/test_repair.py"
FROZEN_TEXT = "from fri.improve.rules import add_one\n\n\ndef test_add_one():\n    assert add_one(1) == 2\n"
FIX = {"src/fri/improve/rules.py": "def add_one(x):\n    return x + 1\n"}


def repair_policy(repo):
    return policy(repo, frozen={FROZEN_PATH: repair.digest(FROZEN_TEXT.encode())})


def test_a_small_repair_with_its_frozen_test_passes(repo):
    root, _ = repo
    edit(root, {**FIX, FROZEN_PATH: FROZEN_TEXT})
    assert check_worktree(root, repair_policy(repo)) == sorted([FROZEN_PATH, *FIX])
    assert check_commit(root, commit(root), repair_policy(repo)) == sorted([FROZEN_PATH, *FIX])


@pytest.mark.parametrize("files,match", [
    ({**FIX}, "frozen regression test are required"),
    ({FROZEN_PATH: FROZEN_TEXT}, "No existing feature was repaired"),
    ({FROZEN_PATH: FROZEN_TEXT + "# edited\n", **FIX}, "regression test changed"),
    ({FROZEN_PATH: FROZEN_TEXT, "src/fri/improve/rules.py": "def add_one(x, y=0):\n    return x + 1\n"},
     "protected structure"),
    ({FROZEN_PATH: FROZEN_TEXT, "src/fri/improve/rules.py": "import os\n\n\ndef add_one(x):\n    return x + 1\n"},
     "protected structure"),
    ({FROZEN_PATH: FROZEN_TEXT, "src/fri/improve/rules.py": "def add_one(x):\n    print(x)\n    return x + 1\n"},
     "protected structure"),
    ({FROZEN_PATH: FROZEN_TEXT, "src/fri/improve/brand_new.py": "def f():\n    return 1\n"}, "existing|fail closed|Repair"),
    ({FROZEN_PATH: FROZEN_TEXT, "src/fri/improve/__init__.py": "X = 1\n"}, "Repairs only modify"),
])
def test_a_repair_that_breaks_the_evidence_gate_is_refused(repo, files, match):
    root, _ = repo
    edit(root, files)
    with pytest.raises(GateRefused, match=match):
        check_worktree(root, repair_policy(repo))


def test_a_repair_may_not_touch_more_than_six_files(repo):
    root, _ = repo
    edit(root, {FROZEN_PATH: FROZEN_TEXT, **FIX, **{f"src/fri/improve/m{i}.py": "X = 1\n" for i in range(6)}})
    with pytest.raises(GateRefused, match="small repair"):
        check_worktree(root, repair_policy(repo))


def test_a_deleted_repair_source_refuses_without_an_unhandled_error(repo):
    root, _ = repo
    edit(root, {FROZEN_PATH: FROZEN_TEXT})
    (root / "src/fri/improve/rules.py").unlink()
    with pytest.raises(GateRefused):
        check_worktree(root, repair_policy(repo))


def test_reproduction_and_clean_pass_detection():
    failed = "1 failed, 2 passed in 0.1s"
    assert repair.reproduction_failed(1, failed)
    for rc, out in ((0, failed), (1, "1 failed, 1 error in 0.1s"), (1, "no tests ran"), (1, "ERROR collecting x"),
                    (2, failed), (1, "all fine")):
        assert not repair.reproduction_failed(rc, out)
    assert repair.passed_cleanly(0, "3 passed in 0.1s")
    assert not repair.passed_cleanly(0, "2 passed, 1 skipped") and not repair.passed_cleanly(1, "1 passed")


def test_git_ignores_the_callers_environment_and_config(repo, monkeypatch):
    from fri_forge.gitpolicy import git
    root, _ = repo
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "false")
    assert git(root, "rev-parse", "--is-inside-work-tree") == "true"
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "bad-subcommand")
    with pytest.raises(NoChanges):
        validate_paths([], ALLOWED)
