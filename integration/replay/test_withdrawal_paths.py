import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/withdrawal-paths.sh'


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)
    git('init', '-q')
    git('config', 'user.email', 'synthetic@example.invalid')
    git('config', 'user.name', 'Synthetic')
    watched = tmp_path / 'src/fri/fri_image_share.py'
    watched.parent.mkdir(parents=True)
    watched.write_text('synthetic\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    return git, git('rev-parse', 'HEAD').stdout.decode().strip()


def selection(tmp_path, base):
    return subprocess.run([str(SCRIPT), base, 'HEAD'], cwd=tmp_path, capture_output=True).returncode


def test_invalid_base_is_an_error(repo, tmp_path):
    assert selection(tmp_path, '0000000000000000000000000000000000000001') > 1


def test_missing_diff_output_is_an_error(repo, tmp_path, monkeypatch):
    _, base = repo
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    fake_git = scratch / 'git'
    fake_git.write_text('#!/bin/sh\nrm -f -- "$TMPDIR"/withdrawal-paths.*\n')
    fake_git.chmod(0o755)
    monkeypatch.setenv('TMPDIR', str(scratch))
    monkeypatch.setenv('PATH', str(scratch), prepend=os.pathsep)
    assert selection(tmp_path, base) > 1


@pytest.mark.parametrize(('path', 'expected'), [
    ('unrelated.txt', 1),
    ('unrelated\nsrc/fri/discord_out.py', 1),
    ('integration/replay/strange\nname.py', 0),
    ('src/fri/discord_out.py', 0),
    ('src/fri/fri_conversation.py', 0),
])
def test_changed_paths(repo, tmp_path, path, expected):
    git, base = repo
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('synthetic\n')
    git('add', '.')
    git('commit', '-qm', 'change')
    assert selection(tmp_path, base) == expected


def test_rename_away_from_relevant_path(repo, tmp_path):
    git, base = repo
    git('mv', 'src/fri/fri_image_share.py', 'renamed.txt')
    git('commit', '-qm', 'rename')
    assert selection(tmp_path, base) == 0
