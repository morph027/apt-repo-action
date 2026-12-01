#!/bin/bash

set -e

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
    # into scan-dir, otherwise repo.sh does not pick them up
    target_dir="${SCAN_DIR:-${PWD}}"
    mkdir -p "${target_dir}"
    cp -v "${packages[@]}" "${target_dir}"/
fi
