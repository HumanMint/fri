import subprocess
from pathlib import Path


def test_path_selection_including_rename(tmp_path):
    script = Path(__file__).resolve().parents[2] / 'scripts/withdrawal-paths.sh'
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
    base = git('rev-parse', 'HEAD').stdout.decode().strip()
    irrelevant = tmp_path / 'unrelated.txt'
    irrelevant.write_text('synthetic\n')
    git('add', '.')
    git('commit', '-qm', 'irrelevant')
    def selected():
        return subprocess.run([str(script), base, 'HEAD'], cwd=tmp_path).returncode
    assert selected() == 1
    git('mv', str(watched.relative_to(tmp_path)), 'renamed.txt')
    git('commit', '-qm', 'rename')
    assert selected() == 0
