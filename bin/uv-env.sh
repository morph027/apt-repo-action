# shellcheck shell=bash
# sourced by bin/repo.sh and bin/import.sh: the environment of the caller's job must not change which project, interpreter,
# environment or packages uv uses for the action (e.g. UV_PYTHON exported by a setup-uv step with python-version, an
# activated venv, UV_NO_SYNC/UV_OFFLINE or other indexes). Kept: UV_CACHE_DIR (set by setup-uv for its cache),
# network settings (proxy, TLS, timeouts) and the user/system uv.toml.
unset \
    UV_PYTHON UV_PYTHON_PREFERENCE UV_PYTHON_DOWNLOADS UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON UV_PYTHON_SEARCH_PATH \
    UV_PYTHON_ARCH UV_LIBC UV_SYSTEM_PYTHON \
    UV_PROJECT UV_WORKING_DIR UV_PROJECT_ENVIRONMENT UV_NO_PROJECT UV_ISOLATED UV_CONFIG_FILE \
    UV_NO_SYNC UV_FROZEN UV_LOCKED UV_OFFLINE \
    UV_DEV UV_NO_DEV UV_NO_DEFAULT_GROUPS UV_NO_GROUP UV_NO_EDITABLE \
    UV_NO_INSTALL_PROJECT UV_NO_INSTALL_LOCAL UV_NO_INSTALL_WORKSPACE UV_NO_SOURCES UV_NO_SOURCES_PACKAGE \
    UV_NO_BINARY UV_NO_BINARY_PACKAGE UV_NO_BUILD UV_NO_BUILD_PACKAGE \
    UV_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX UV_FIND_LINKS UV_INDEX_STRATEGY \
    UV_ENV_FILE \
    VIRTUAL_ENV CONDA_PREFIX PYTHONPATH PYTHONHOME
