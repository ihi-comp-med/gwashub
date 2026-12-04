"""resources/build/_common.sh: the helpers the reference build scripts share."""
import os
import subprocess
from pathlib import Path

COMMON = Path(__file__).resolve().parents[2] / "resources" / "build" / "_common.sh"


def run_fetch(tmp_path: Path, curl_exit: int) -> subprocess.CompletedProcess:
    """Source _common.sh and call fetch the way the build scripts do (src=$(fetch URL FILE)), with a curl that exits
    with curl_exit and downloads nothing."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(f"#!/bin/sh\nexit {curl_exit}\n")
    (bin_dir / "curl").chmod(0o755)
    script = f'source "{COMMON}"\nsrc=$(fetch https://example.invalid/f.gz f.gz)\necho "went on with $src"\n'
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "GWASHUB_RESOURCES_OUT": str(tmp_path / "out")}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)


def test_fetch_stops_the_build_when_the_download_fails(tmp_path):
    """Inside $(...) bash ignores set -e, so a failed curl must stop fetch itself, and leave no .ok marker: the next
    run downloads the file again instead of building from a partial one."""
    r = run_fetch(tmp_path, 7)  # 7: curl couldn't connect
    assert r.returncode != 0
    assert "went on" not in r.stdout
    assert not (tmp_path / "out" / "_downloads" / "f.gz.ok").exists()
    assert "https://example.invalid/f.gz" in r.stderr


def test_fetch_marks_a_finished_download(tmp_path):
    r = run_fetch(tmp_path, 0)
    assert r.returncode == 0, r.stderr
    downloads = (tmp_path / "out" / "_downloads").resolve()
    assert (downloads / "f.gz.ok").exists()
    assert r.stdout.strip() == f"went on with {downloads / 'f.gz'}"
