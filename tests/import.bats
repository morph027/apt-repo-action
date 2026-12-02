#!/usr/bin/env bats
# Tests for import.sh and the import -> rebuild round trip.
# every @test runs in its own subshell, exports are meant to be test-local
# shellcheck disable=SC2030,SC2031

setup_file() {
    load test_helper
    require gpg gpgconf
    gen_key plain
}

setup() {
    load test_helper
    common_setup
    export IMPORT_FROM_REPO="" IMPORT_FROM_REPO_REGEX="" IMPORT_FROM_REPO_FAILURE_ALLOW=""
    export APT_MIRROR_BASE_PATH="${BATS_TEST_TMPDIR}/apt-mirror"
}

teardown() {
    stop_server
    common_teardown
}

# build a repo with repo.sh in its own dirs and serve it, sets SOURCE_REPO and HTTP_PORT
serve_source_repo() {
    local scan="${BATS_TEST_TMPDIR}/source-scan"
    mkdir -p "${scan}"
    (
        cd "${scan}"
        export SCAN_DIR="${scan}" GITHUB_OUTPUT="${BATS_TEST_TMPDIR}/source-output" ARCHITECTURES="amd64 arm64"
        make_deb hello 1.0 amd64 "${scan}"
        make_deb hello 1.0 arm64 "${scan}"
        make_deb noarch 1.0 all "${scan}"
        "${ROOT}/repo.sh" >"${BATS_TEST_TMPDIR}/source-repo.log" 2>&1
    ) || {
        cat "${BATS_TEST_TMPDIR}/source-repo.log"
        return 1
    }
    SOURCE_REPO="$(grep '^dir=' "${BATS_TEST_TMPDIR}/source-output" | cut -d= -f2-)"
    serve_dir "${SOURCE_REPO}"
    # apt-mirror strips the port from URLs while wget stores files below "host:port/",
    # link both locations (real repos like GitHub Pages use default ports and are not affected)
    local dir
    for dir in skel mirror; do
        mkdir -p "${APT_MIRROR_BASE_PATH}/${dir}/127.0.0.1"
        ln -s 127.0.0.1 "${APT_MIRROR_BASE_PATH}/${dir}/127.0.0.1:${HTTP_PORT}"
    done
}

@test "skips import without import-from-repo-url" {
    run -0 "${ROOT}/import.sh"
    [[ "${output}" == *"::notice title=Skipping::Skipping import"* ]]
}

@test "imports packages from an existing repo into the import dir" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/import.sh"
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ -f "${IMPORT_DIR}/noarch_1.0_all.deb" ]]
    [[ ! -e "${IMPORT_DIR}/hello_1.0_arm64.deb" ]]
    # scan-dir and working directory stay untouched
    [[ -z "$(find "${SCAN_DIR}" -name '*.deb')" ]]
}

@test "imports multiple architectures" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main
deb-arm64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/import.sh"
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ -f "${IMPORT_DIR}/hello_1.0_arm64.deb" ]]
}

@test "filters imported packages with import-from-repo-regex" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main" IMPORT_FROM_REPO_REGEX='^.*/hello_.*\.deb'
    run -0 "${ROOT}/import.sh"
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ ! -e "${IMPORT_DIR}/noarch_1.0_all.deb" ]]
}

@test "fails on an unreachable repo" {
    require apt-mirror python3
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${port}/ testrepo main"
    run -1 "${ROOT}/import.sh"
}

@test "ignores an unreachable repo with import-from-repo-failure-allow" {
    require apt-mirror python3
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${port}/ testrepo main" IMPORT_FROM_REPO_FAILURE_ALLOW="true"
    run -0 "${ROOT}/import.sh"
    [[ -z "$(find "${IMPORT_DIR}" "${SCAN_DIR}" -name '*.deb' 2>/dev/null)" ]]
}

@test "clears packages of a previous import, also when skipping" {
    mkdir -p "${IMPORT_DIR}"
    touch "${IMPORT_DIR}/stale_1.0_amd64.deb"
    run -0 "${ROOT}/import.sh"
    [[ ! -e "${IMPORT_DIR}" ]]
}

@test "rebuilds a signed repo from an imported one and adds new packages" {
    require apt-mirror
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    # signed source repo must not leak its gpg-agent into the rebuild
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/import.sh"
    imported_keyring="$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*.deb')"
    [[ -f "${imported_keyring}" ]]

    make_deb hello 2.0 amd64
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Package not replaced"* ]]
    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    assert_package "${packages}" hello 2.0
    assert_package "${packages}" noarch 1.0
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 1 ]]
    # the rebuilt keyring package is byte-identical to the published one (reproducible)
    mapfile -t rebuilt_keyrings < <(find "${TMPDIR}" -path '*/keyring/testrepo-keyring_*.deb')
    [[ "${#rebuilt_keyrings[@]}" -ge 2 ]]
    for rebuilt_keyring in "${rebuilt_keyrings[@]}"; do
        cmp "${imported_keyring}" "${rebuilt_keyring}"
    done
    cmp "${imported_keyring}" "$(find "${dir}/pool" -name 'testrepo-keyring_*.deb')"
}

@test "keeps the published package over a rebuild with the same name, version and architecture" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/import.sh"

    # rebuild hello 1.0 with different content, sorting first within scan-dir
    echo changed >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    mkdir -p "${SCAN_DIR}/0"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${SCAN_DIR}/0/hello_1.0_amd64.deb" >/dev/null
    rebuilt_sha="$(sha256sum "${SCAN_DIR}/0/hello_1.0_amd64.deb" | cut -d' ' -f1)"
    run ! cmp -s "${IMPORT_DIR}/hello_1.0_amd64.deb" "${SCAN_DIR}/0/hello_1.0_amd64.deb"

    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello_1.0_amd64.deb differs"* ]]
    cmp "${IMPORT_DIR}/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
    # the rebuild in scan-dir is left alone
    [[ "$(sha256sum "${SCAN_DIR}/0/hello_1.0_amd64.deb" | cut -d' ' -f1)" == "${rebuilt_sha}" ]]
}

@test "rebuilds an unsigned repo from an imported signed one without its keyring" {
    require apt-mirror
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/import.sh"

    export SIGNING_KEY="" ALLOW_UNSIGNED="true"
    run -0 "${ROOT}/repo.sh"
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    refute_package "${packages}" testrepo-keyring
    [[ ! -e "${dir}/gpg.key" ]]
}

@test "works with spaces in the import dir and a scan-dir different from the working directory" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    export IMPORT_DIR="${BATS_TEST_TMPDIR}/import with space" SCAN_DIR="${BATS_TEST_TMPDIR}/scan with space"
    mkdir -p "${BATS_TEST_TMPDIR}/cwd" "${SCAN_DIR}"
    cd "${BATS_TEST_TMPDIR}/cwd"
    run -0 "${ROOT}/import.sh"
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ -z "$(ls -A "${BATS_TEST_TMPDIR}/cwd")" ]]

    make_deb new 1.0 amd64
    run -0 "${ROOT}/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    assert_package "${packages}" new 1.0
}

@test "fails with a missing scan-dir even if packages were imported" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    export SCAN_DIR="${BATS_TEST_TMPDIR}/typo"
    run -0 "${ROOT}/import.sh"
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ ! -e "${SCAN_DIR}" ]]
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"::error title=Missing scan-dir::"* ]]
}
