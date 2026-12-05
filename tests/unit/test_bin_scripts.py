"""bin/*.sh run the action's project with uv, whatever the caller's job exported (bin/uv-env.sh)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# exported by the caller's job (e.g. setup-uv with python-version, an activated venv), unset by bin/uv-env.sh
POLLUTED = {
    "UV_PYTHON": "3.10",
    "UV_NO_SYNC": "1",
    "UV_OFFLINE": "1",
    "UV_INDEX_URL": "https://index.example.invalid/simple",
    "VIRTUAL_ENV": "/elsewhere/.venv",
    "PYTHONPATH": "/elsewhere",
}


def contains(args: list[str], part: list[str]) -> bool:
    return any(args[i : i + len(part)] == part for i in range(len(args) - len(part) + 1))


@pytest.mark.parametrize(("script", "command"), [("repo.sh", "repo"), ("import.sh", "import")])
def test_script_runs_the_action_project_with_a_clean_uv_environment(tmp_path: Path, script: str, command: str) -> None:
    record = tmp_path / "uv.json"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    # records how it was run instead of running the action
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(record)!r}, 'w') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ)}, f)\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    cache = tmp_path / "uv-cache"
    env = {**os.environ, **POLLUTED, "UV_CACHE_DIR": str(cache), "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    subprocess.run([ROOT / "bin" / script], env=env, cwd=tmp_path, check=True, timeout=60)

    seen = json.loads(record.read_text(encoding="utf-8"))
    assert {name for name in POLLUTED if name in seen["env"]} == {"PYTHONPATH"}
    # the action's package, not the caller's
    assert seen["env"]["PYTHONPATH"] == str(ROOT / "src")
    # kept: setup-uv's cache
    assert seen["env"]["UV_CACHE_DIR"] == str(cache)
    argv = seen["argv"]
    assert argv[0] == "run"
    assert contains(argv, ["run", "--frozen", "--no-dev"])
    assert contains(argv, ["--project", str(ROOT)])
    assert argv[-5:] == ["python", "-P", "-m", "apt_repo_action", command]
