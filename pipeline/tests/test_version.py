"""The source commit recorded with every run."""
import subprocess

from pipeline.runner import version


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_source_commit(tmp_path, monkeypatch):
    monkeypatch.delenv("GWASHUB_COMMIT", raising=False)
    monkeypatch.setattr(version, "REPO_ROOT", str(tmp_path))
    assert version.source_commit() is None  # no git history, as in an image built without the build argument
    (tmp_path / "pipeline").mkdir()
    (tmp_path / "pipeline" / "a.py").write_text("1")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "x")
    commit = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "notes.txt").write_text("outside pipeline/")
    assert version.source_commit() == commit
    (tmp_path / "pipeline" / "new_step.py").write_text("2")
    assert version.source_commit() == commit + "-modified"
    monkeypatch.setenv("GWASHUB_COMMIT", "abc")  # what the images carry
    assert version.source_commit() == "abc"
