"""Which version of the source code is running, recorded with every QC run and meta-analysis (result.json source_commit)."""
import os
import subprocess

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def source_commit():
    """The full git commit, with "-modified" added when files in pipeline/ differ from it; None when it can't be told.
    The images have no git history: their build puts it in GWASHUB_COMMIT (devtools/build_images.sh, pipeline_images.sh)."""
    if os.environ.get("GWASHUB_COMMIT"):
        return os.environ["GWASHUB_COMMIT"]
    if not os.path.exists(os.path.join(REPO_ROOT, ".git")):  # not some other repository this folder happens to be in
        return None
    try:
        commit, changes = (subprocess.run(["git", "-C", REPO_ROOT, *args], capture_output=True, text=True, check=True, timeout=30).stdout.strip()
                           for args in (["rev-parse", "HEAD"], ["status", "--porcelain", "--", "pipeline"]))
    except (OSError, subprocess.SubprocessError):
        return None
    return commit + ("-modified" if changes else "")


if __name__ == "__main__":  # for the build scripts
    print(source_commit() or "")
