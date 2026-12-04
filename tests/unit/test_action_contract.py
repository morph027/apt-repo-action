"""action.yml <-> Python code <-> README contract.

Every env var of the import/repo steps is read, the dir output of the import step feeds IMPORT_DIR of the repo step,
and README, action.yml and the outputs written by repo.py agree.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from apt_repo_action import config

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "apt_repo_action"
ACTION = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
README = (ROOT / "README.md").read_text(encoding="utf-8")


def step(script: str) -> dict:
    """The step running bin/<script>."""
    steps = [s for s in ACTION["runs"]["steps"] if re.search(rf'/bin/{re.escape(script)}"?$', s.get("run", ""))]
    assert len(steps) == 1, f"one step runs {script}"
    return steps[0]


def source(module: str) -> str:
    return (SRC / module).read_text(encoding="utf-8")


def written_outputs(module: str) -> set[str]:
    """Output names of the gha.set_outputs calls (keyword ``_`` is ``-``)."""
    calls = re.findall(r"set_outputs\((.*?)\)\n", source(module), re.DOTALL)
    return {name.replace("_", "-") for call in calls for name in re.findall(r"\b([a-z_]+)=(?!=)", call)}


def readme_table_names(section: str) -> list[str]:
    """Names of a markdown table section (like table_names of tests/action.bats)."""
    match = re.search(rf"^## {re.escape(section)}.*?(?=^## |\Z)", README, re.MULTILINE | re.DOTALL)
    assert match, f"README has no {section} section"
    return sorted(re.findall(r"^\| `([a-z0-9-]*)`", match.group(0), re.MULTILINE))


class RecordingEnv(dict):
    """Environment mapping that records which names are read."""

    read: set[str]

    def __getitem__(self, key: str) -> str:
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key: str, default: str | None = None) -> str | None:  # type: ignore[override]
        self.read.add(key)
        return super().get(key, default)


@pytest.mark.parametrize(("script", "module"), [("import.sh", "mirror.py"), ("repo.sh", "config.py")])
def test_every_env_var_passed_to_a_step_is_named_in_its_module(script: str, module: str) -> None:
    passed = set(step(script).get("env") or {})
    assert passed
    # the name as a string literal ("NAME" or 'NAME'), like the environment is read
    missing = {name for name in passed if not re.search(rf"[\"']{name}[\"']", source(module))}
    assert missing == set(), f"passed to {script} but not read by {module}"


def test_config_load_reads_every_env_var_of_the_repo_step() -> None:
    passed = set(step("repo.sh")["env"])
    env = RecordingEnv({name: "x" for name in passed})
    env.read = set()
    config.load(env)
    assert passed - env.read == set()


def test_import_dir_output_is_wired_to_the_repo_step() -> None:
    import_step = step("import.sh")
    assert import_step["id"] == "import-from-apt-repo"
    assert step("repo.sh")["env"]["IMPORT_DIR"] == f"${{{{ steps.{import_step['id']}.outputs.dir }}}}"
    # mirror.py writes the dir output (the import dir it created), config.py takes IMPORT_DIR as import dir
    assert "gha.set_outputs(dir=str(import_dir))" in source("mirror.py")
    assert config.load({"REPO_NAME": "r", "IMPORT_DIR": "/the/import/dir"}).import_dir == Path("/the/import/dir")
    assert config.load({"REPO_NAME": "r", "IMPORT_DIR": ""}).import_dir is None


def test_readme_documents_exactly_the_outputs_which_repo_writes() -> None:
    outputs = sorted(ACTION["outputs"])
    assert outputs == readme_table_names("Outputs")
    repo_step = step("repo.sh")
    for name in outputs:
        assert ACTION["outputs"][name]["value"] == f"${{{{ steps.{repo_step['id']}.outputs.{name} }}}}"
    assert sorted(written_outputs("repo.py")) == outputs
