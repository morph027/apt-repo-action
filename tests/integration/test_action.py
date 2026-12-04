"""Linters of action.yml and the workflows (the consistency checks of action.yml, mise.toml and README need no
tools and are in tests/unit/test_action_contract.py)."""

from __future__ import annotations

from .helpers import ROOT, require, run


def test_yamllint() -> None:
    require("yamllint")
    run("yamllint", "--strict", "action.yml", ".pre-commit-config.yaml", ".github/workflows", cwd=ROOT, expect=0)


def test_jactionlint() -> None:
    require("jactionlint")
    workflows = sorted(str(p.relative_to(ROOT)) for p in (ROOT / ".github/workflows").glob("*.yml"))
    run("jactionlint", "--profile", "correctness", *workflows, cwd=ROOT, expect=0)
