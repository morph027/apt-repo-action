"""action.yml <-> Python code <-> README <-> mise.toml contract.

Every env var of the import/repo steps is read, the dir output of the import step feeds IMPORT_DIR of the repo step,
README, action.yml and the outputs written by repo.py agree, every input is used, declared and documented with its
default, and the action installs the nfpm and uv versions of mise.toml (the tests use them, the README names the uv
version).
"""

import re
import tomllib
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
    """Names of a markdown table section."""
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


def yaml_scalar(value: object) -> str:
    """A YAML scalar as written in the README (booleans lowercase)."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def test_every_input_is_used() -> None:
    inputs = sorted(ACTION["inputs"])
    assert inputs
    values = [
        yaml_scalar(value)
        for s in ACTION["runs"]["steps"]
        for mapping in (s.get("with") or {}, s.get("env") or {})
        for value in mapping.values()
    ]
    unused = [name for name in inputs if not any(f"inputs.{name} }}}}" in value for value in values)]
    assert unused == [], "inputs not used"


def test_every_referenced_input_is_declared() -> None:
    refs = set(re.findall(r"inputs\.([a-z0-9-]*)", (ROOT / "action.yml").read_text(encoding="utf-8")))
    assert refs - set(ACTION["inputs"]) == set(), "inputs referenced but not declared"


def test_readme_documents_exactly_the_inputs() -> None:
    assert sorted(ACTION["inputs"]) == readme_table_names("Inputs")


def test_action_installs_the_nfpm_version_the_tests_use() -> None:
    mise_version = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))["tools"]["nfpm"]
    assert mise_version
    tags = [
        s["with"]["tag"]
        for s in ACTION["runs"]["steps"]
        if (s.get("with") or {}).get("repository") == "goreleaser/nfpm"
    ]
    assert tags == [f"v{mise_version}"]


def test_action_installs_the_uv_version_the_tests_use() -> None:
    mise_version = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))["tools"]["uv"]
    assert mise_version
    versions = [
        s["with"]["version"] for s in ACTION["runs"]["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert versions == [mise_version]
    # the setup-uv bullet of the breaking changes names the version put on PATH
    assert re.findall(r"\buv (\d+\.\d+\.\d+)", README) == [mise_version]


def test_readme_default_values_match_action_yml_defaults() -> None:
    defaults = {name: spec["default"] for name, spec in ACTION["inputs"].items() if spec.get("default") is not None}
    assert defaults
    for name, default in defaults.items():
        assert f"| `{name}` | `false` | `{yaml_scalar(default)}` |" in README, (
            f"README default of {name} does not match {default}"
        )


def test_reprepro_apt_cache_is_keyed_on_the_runner_distribution() -> None:
    """reprepro is built per distribution: a cache restored on another one misses its libraries."""
    ids = [s.get("id") for s in ACTION["runs"]["steps"]]
    codename_step = ACTION["runs"]["steps"][ids.index("runner-codename")]
    assert "lsb_release -sc" in codename_step["run"]
    cache_steps = [
        s for s in ACTION["runs"]["steps"] if s.get("uses", "").startswith("awalsh128/cache-apt-pkgs-action@")
    ]
    assert len(cache_steps) == 1
    # the codename is detected before the cache step uses it
    assert ids.index("runner-codename") < ACTION["runs"]["steps"].index(cache_steps[0])
    assert cache_steps[0]["with"]["version"] == "${{ steps.runner-codename.outputs.codename }}"


def test_python_is_only_cached_when_the_runner_lacks_it() -> None:
    """cache-python only where uv downloads a managed CPython, else setup-uv warns about a missing cache path."""
    steps = ACTION["runs"]["steps"]
    ids = [s.get("id") for s in steps]
    detect = steps[ids.index("runner-python")]
    # the version the action's uv runs use, not a copy of it
    assert '"${GITHUB_ACTION_PATH}/.python-version"' in detect["run"]
    setup_uv = [s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert len(setup_uv) == 1
    assert ids.index("runner-python") < steps.index(setup_uv[0])
    assert setup_uv[0]["with"]["cache-python"] == "${{ steps.runner-python.outputs.missing }}"
