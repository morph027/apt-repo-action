#!/bin/bash

set -e

# everything goes into fresh temp dirs created here, nothing is reused or deleted:
# - the import dir is handed to repo.sh via the dir output (IMPORT_DIR there), kept apart from scan-dir
# - apt-mirror state and logs, unless APT_MIRROR_BASE_PATH is given explicitly
work_root="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
import_dir="$(mktemp -d "${work_root}/apt-repo-action-import.XXXXXX")"
work_dir="$(mktemp -d "${work_root}/apt-repo-action-mirror.XXXXXX")"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    echo "dir=${import_dir}" >>"${GITHUB_OUTPUT}"
fi

if [[ -z "${IMPORT_FROM_REPO}" ]]; then
    echo "::notice title=Skipping::Skipping import"
    exit 0
fi

base_path="${APT_MIRROR_BASE_PATH:-${work_dir}/apt-mirror}"

{
    echo "set base_path ${base_path}"
    echo "set run_postmirror 0"
    echo -e "${IMPORT_FROM_REPO}"
} >"${work_dir}/mirror.list"
apt-mirror "${work_dir}/mirror.list" |& tee "${work_dir}/mirror.log"
if grep -E -q -i 'failed|0 bytes will be downloaded' "${work_dir}/mirror.log"; then
    cat "${work_dir}/mirror.log"
    if [[ -z "${IMPORT_FROM_REPO_FAILURE_ALLOW}" ]]; then
        exit 1
    fi
fi
mapfile -t packages < <(find "${base_path}/mirror" -type f -regex "${IMPORT_FROM_REPO_REGEX:-^.*\.deb}")
if [[ "${#packages[@]}" -gt 0 ]]; then
    cp -v "${packages[@]}" "${import_dir}"/
fi
