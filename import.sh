#!/bin/bash

set -e

# imported packages are kept apart from scan-dir (no clobbering of fresh builds, no leftovers for later steps),
# repo.sh reads them from the same dir and prefers them over rebuilt packages with the same name/version/arch
import_dir="${IMPORT_DIR:-${RUNNER_TEMP:-/tmp}/apt-repo-action-import}"
if [[ "${import_dir}" == "/" ]]; then
    echo "::error title=Invalid IMPORT_DIR::refusing to use / as import dir"
    exit 1
fi
# always start empty, a previous run must not leak packages into this one
rm -rf "${import_dir}"

if [[ -z "${IMPORT_FROM_REPO}" ]]; then
    echo "::notice title=Skipping::Skipping import"
    exit 0
fi

base_path="${APT_MIRROR_BASE_PATH:-/tmp/apt-mirror}"

{
    echo "set base_path ${base_path}"
    echo "set run_postmirror 0"
    echo -e "${IMPORT_FROM_REPO}"
} >/tmp/mirror.list
apt-mirror /tmp/mirror.list |& tee /tmp/mirror.log
if grep -E -q -i 'failed|0 bytes will be downloaded' /tmp/mirror.log; then
    cat /tmp/mirror.log
    if [[ -z "${IMPORT_FROM_REPO_FAILURE_ALLOW}" ]]; then
        exit 1
    fi
fi
mapfile -t packages < <(find "${base_path}/mirror" -type f -regex "${IMPORT_FROM_REPO_REGEX:-^.*\.deb}")
if [[ "${#packages[@]}" -gt 0 ]]; then
    mkdir -p "${import_dir}"
    cp -v "${packages[@]}" "${import_dir}"/
fi
