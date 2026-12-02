#!/bin/bash

set -e

# everything goes into fresh temp dirs created here, nothing that existed before is reused or deleted:
# - the import dir is handed to repo.sh via the dir output (IMPORT_DIR there), kept apart from scan-dir
# - apt-mirror state and logs live in a work dir, removed when done (mirror kept if APT_MIRROR_BASE_PATH is given)
work_root="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
import_dir="$(mktemp -d "${work_root}/apt-repo-action-import.XXXXXX")"
work_dir="$(mktemp -d "${work_root}/apt-repo-action-mirror.XXXXXX")"
trap 'rm -rf "${work_dir}"' EXIT
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    echo "dir=${import_dir}" >>"${GITHUB_OUTPUT}"
fi

if [[ -z "${IMPORT_FROM_REPO}" ]]; then
    echo "::notice title=Skipping::Skipping import"
    exit 0
fi

base_path="${APT_MIRROR_BASE_PATH:-${work_dir}/apt-mirror}"
echo "Mirroring into ${base_path}"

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
    if [[ -n "${APT_MIRROR_BASE_PATH:-}" ]]; then
        # keep the given mirror intact
        cp -v "${packages[@]}" "${import_dir}"/
    else
        # the mirror is removed afterwards, no need for a second copy
        mv -v "${packages[@]}" "${import_dir}"/
    fi
fi
