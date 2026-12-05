#!/bin/bash
# runs `python -m apt_repo_action import` (environment variables as set by action.yml)
project="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source-path=SCRIPTDIR source=uv-env.sh
source "${project}/bin/uv-env.sh"
# the package is run from src, it is not built or installed (tool.uv.package = false in pyproject.toml)
export PYTHONPATH="${project}/src"
# --frozen: exactly uv.lock, --no-dev: no test/lint tools at runtime, the interpreter comes from .python-version;
# python -P: no cwd (the caller's workspace) on sys.path, so its files cannot shadow modules
exec uv run --frozen --no-dev --quiet --project "${project}" python -P -m apt_repo_action import "$@"
