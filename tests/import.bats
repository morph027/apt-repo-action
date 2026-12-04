#!/usr/bin/env bats
# Tests for import.sh and the import -> rebuild round trip.
# every @test runs in its own subshell, exports are meant to be test-local
# shellcheck disable=SC2030,SC2031

teardown_file() {
    load test_helper
    cleanup_gnupg_homes "${BATS_FILE_TMPDIR}"
}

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
    run_import -0
    [[ "${output}" == *"::notice title=Skipping::Skipping import"* ]]
}

@test "imports packages from an existing repo into the import dir" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0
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
    run_import -0
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ -f "${IMPORT_DIR}/hello_1.0_arm64.deb" ]]
}

@test "filters imported packages with import-from-repo-regex" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main" IMPORT_FROM_REPO_REGEX='^.*/hello_.*\.deb'
    run_import -0
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ ! -e "${IMPORT_DIR}/noarch_1.0_all.deb" ]]
}

@test "fails on an unreachable repo" {
    require apt-mirror python3
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${port}/ testrepo main"
    run_import -1
}

@test "ignores an unreachable repo with import-from-repo-failure-allow" {
    require apt-mirror python3
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${port}/ testrepo main" IMPORT_FROM_REPO_FAILURE_ALLOW="true"
    run_import -0
    [[ -z "$(find "${IMPORT_DIR}" "${SCAN_DIR}" -name '*.deb' 2>/dev/null)" ]]
}

@test "uses a fresh import dir and never deletes an inherited IMPORT_DIR" {
    # e.g. a job-level env, it must neither be deleted nor used
    export IMPORT_DIR="${BATS_TEST_TMPDIR}/precious"
    mkdir -p "${IMPORT_DIR}"
    touch "${IMPORT_DIR}/keep_1.0_amd64.deb"
    run_import -0
    [[ -f "${BATS_TEST_TMPDIR}/precious/keep_1.0_amd64.deb" ]]
    [[ "${IMPORT_DIR}" != "${BATS_TEST_TMPDIR}/precious" && "${IMPORT_DIR}" == "${TMPDIR}/"* ]]
    [[ -d "${IMPORT_DIR}" && -z "$(ls -A "${IMPORT_DIR}")" ]]
}

@test "uses a fresh apt-mirror base path for every run and removes it afterwards" {
    require apt-mirror python3
    unset APT_MIRROR_BASE_PATH
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${port}/ testrepo main" IMPORT_FROM_REPO_FAILURE_ALLOW="true"
    local paths=()
    for _ in 1 2; do
        run_import -0
        paths+=("$(sed -n 's/^Mirroring into //p' <<<"${output}")")
    done
    [[ "${paths[0]}" == "${TMPDIR}/apt-repo-action-mirror."*/apt-mirror ]]
    [[ "${paths[0]}" != "${paths[1]}" ]]
    # only the (empty) import dirs are left
    [[ -z "$(find "${TMPDIR}" -maxdepth 1 -name 'apt-repo-action-mirror.*')" ]]
}

@test "keeps a given apt-mirror base path" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ -n "$(find "${APT_MIRROR_BASE_PATH}/mirror" -name 'hello_1.0_amd64.deb')" ]]
}

@test "publishes a new keyring version after a key update, the old one stays installable" {
    require apt-mirror
    # 2020-01-01 00:00:00 and 2021-06-01 12:00:00 UTC
    dated_gpg key 1577836800 --quick-gen-key "Dated <dated@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_key key export-secret-keys)"
    serve_source_repo
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0
    dated_gpg key 1622548800 --quick-set-expire "$(dated_key key fingerprint)" 0
    SIGNING_KEY="$(dated_key key export-secret-keys)"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Package not replaced"* && "${output}" != *"Keyring package kept"* ]]
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" testrepo-keyring "1:2020-01-01.000000"
    assert_package "${packages}" testrepo-keyring "1:2021-06-01.120000"
    dpkg-deb -x "$(find "${dir}/pool" -name 'testrepo-keyring_2021-06-01.120000_all.deb')" "${BATS_TEST_TMPDIR}/new-keyring"
    cmp "${BATS_TEST_TMPDIR}/new-keyring/etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg" <(dated_key key export)
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "rebuilds a signed repo from an imported one and adds new packages" {
    require apt-mirror
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    # signed source repo must not leak its gpg-agent into the rebuild
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0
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
    run_import -0

    # rebuild hello 1.0 with different content, sorting first within scan-dir
    echo changed >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    mkdir -p "${SCAN_DIR}/0"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${SCAN_DIR}/0/hello_1.0_amd64.deb" >/dev/null
    rebuilt_sha="$(sha256sum "${SCAN_DIR}/0/hello_1.0_amd64.deb" | cut -d' ' -f1)"
    run ! cmp -s "${IMPORT_DIR}/hello_1.0_amd64.deb" "${SCAN_DIR}/0/hello_1.0_amd64.deb"

    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64): 0/hello_1.0_amd64.deb in scan-dir differs from the published copy (imported), which is kept."* ]]
    cmp "${IMPORT_DIR}/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
    # the rebuild in scan-dir is left alone
    [[ "$(sha256sum "${SCAN_DIR}/0/hello_1.0_amd64.deb" | cut -d' ' -f1)" == "${rebuilt_sha}" ]]

    # fail-on-changed-package: same situation fails, nothing is published
    export FAIL_ON_CHANGED_PACKAGE="true"
    : >"${GITHUB_OUTPUT}"
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"::error title=Package not replaced::hello 1.0 (amd64): 0/hello_1.0_amd64.deb in scan-dir differs from the published copy (imported), which is kept."* ]]
    [[ "${output}" == *"::error title=Changed packages::1 package(s) differ"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "rebuilds an unsigned repo from an imported signed one without its keyring" {
    require apt-mirror
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0

    export SIGNING_KEY="" ALLOW_UNSIGNED="true"
    run -0 "${ROOT}/repo.sh"
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    refute_package "${packages}" testrepo-keyring
    [[ ! -e "${dir}/gpg.key" ]]
}

@test "works with spaces in the temp dir and a scan-dir different from the working directory" {
    require apt-mirror
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    export TMPDIR="${BATS_TEST_TMPDIR}/tmp with space" SCAN_DIR="${BATS_TEST_TMPDIR}/scan with space"
    mkdir -p "${BATS_TEST_TMPDIR}/cwd" "${SCAN_DIR}" "${TMPDIR}"
    cd "${BATS_TEST_TMPDIR}/cwd"
    run_import -0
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
    run_import -0
    [[ -f "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    [[ ! -e "${SCAN_DIR}" ]]
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"::error title=Missing scan-dir::"* ]]
}

@test "publishes a higher keyring version after removing a key, also via import" {
    require apt-mirror
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    dated_gpg one 1577836800 --quick-gen-key "One <one@example.invalid>" ed25519 sign 20y
    dated_gpg two 1609459200 --quick-gen-key "Two <two@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys one two)"
    serve_source_repo
    gpgconf --kill all

    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run_import -0
    published="$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*.deb')"
    [[ "$(dpkg-deb -f "${published}" Version)" == "1:2021-01-01.000000" ]]

    SIGNING_KEY="$(dated_keys two)"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::notice title=Keyring version bumped::"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" testrepo-keyring "1:2021-01-01.000000"
    assert_package "${packages}" testrepo-keyring "1:2021-01-01.000001"
    dpkg-deb -c "$(find "$(repo_dir)/pool" -name 'testrepo-keyring_2021-01-01.000001_all.deb')" >"${BATS_TEST_TMPDIR}/contents"
    grep -q 'testrepo-keyring-1609459200.gpg' "${BATS_TEST_TMPDIR}/contents"
    run ! grep -q 'testrepo-keyring-1577836800.gpg' "${BATS_TEST_TMPDIR}/contents"
}

@test "the import-from-repo-regex example of the README keeps arm64 and the keyring package" {
    require apt-mirror
    regex="$(sed -n "s/^ *import-from-repo-regex: '\(.*\)'$/\1/p" "${ROOT}/README.md")"
    [[ -n "${regex}" ]]
    # action.yml shows the same example
    grep -qF -- "${regex}" "${ROOT}/action.yml"
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    gpgconf --kill all
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main
deb-arm64 http://127.0.0.1:${HTTP_PORT}/ testrepo main" IMPORT_FROM_REPO_REGEX="${regex}"
    run_import -0
    [[ -f "${IMPORT_DIR}/hello_1.0_arm64.deb" ]]
    [[ -f "${IMPORT_DIR}/noarch_1.0_all.deb" ]]
    [[ -n "$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*_all.deb')" ]]
    [[ ! -e "${IMPORT_DIR}/hello_1.0_amd64.deb" ]]
    export ARCHITECTURES="amd64 arm64"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Published keyring package not imported"* ]]
}

# --- published-url ---------------------------------------------------------------

# rebuild hello 1.0 of the source repo with different content into scan-dir
changed_rebuild() {
    echo changed >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${SCAN_DIR}/hello_1.0_amd64.deb" >/dev/null
    run ! cmp -s "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "${SCAN_DIR}/hello_1.0_amd64.deb"
}

@test "published-url keeps the published package over a changed rebuild, without import" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    # without trailing slash, like the base_url of actions/configure-pages
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64): hello_1.0_amd64.deb in scan-dir differs from the published copy (http://127.0.0.1:${HTTP_PORT}/), which is kept."* ]]
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
    # unchanged published packages are not downloaded
    [[ ! -e "$(repo_dir)/pool/main/n/noarch" ]]
}

@test "published-url detects architectures of this run's packages, not of the published index" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    # published: hello amd64 + arm64, noarch. Rebuilt: a changed hello amd64 only
    changed_rebuild
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"Detected architectures: amd64"$'\n'* ]]
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64)"* ]]
    dir="$(repo_dir)"
    # arm64 of the published index is not listed (it would be an empty binary-arm64 without import), the downloaded
    # published copy of the rebuild is added
    grep -qx "Architectures: amd64" "${dir}/dists/testrepo/Release"
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "${dir}/pool/main/h/hello/hello_1.0_amd64.deb"
    [[ ! -e "${dir}/dists/testrepo/main/binary-arm64" ]]
}

@test "published-url: the downloaded keyring package adds no architecture (signed)" {
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    serve_source_repo
    make_deb other 1.0 i386
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"Detected architectures: i386"$'\n'* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: i386" "${dir}/dists/testrepo/Release"
    # the published keyring package (same keys) is kept and published for i386
    keyring="$(find "${SOURCE_REPO}/pool" -name 'testrepo-keyring_*_all.deb')"
    cmp "${keyring}" "${dir}/pool/main/t/testrepo-keyring/${keyring##*/}"
    assert_package "${dir}/dists/testrepo/main/binary-i386/Packages" testrepo-keyring
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "published-url with fail-on-changed-package fails for a changed rebuild" {
    export ALLOW_UNSIGNED="true" FAIL_ON_CHANGED_PACKAGE="true"
    serve_source_repo
    changed_rebuild
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"::error title=Changed packages::1 package(s) differ"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "published-url accepts an unchanged rebuild silently" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    cp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "${SCAN_DIR}/"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Package not replaced"* && "${output}" != *"published packages are not checked"* ]]
    assert_package "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages" hello 1.0
}

@test "published-url defaults to the first import-from-repo-url" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    # no import run, the URL alone enables the check
    export IMPORT_FROM_REPO="deb-amd64 http://127.0.0.1:${HTTP_PORT}/ testrepo main
deb-arm64 http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64): hello_1.0_amd64.deb in scan-dir differs from the published copy (http://127.0.0.1:${HTTP_PORT}/), which is kept."* ]]
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
}

@test "published-url without a published repo (first run) only notices" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${BATS_TEST_TMPDIR}/empty-site"
    serve_dir "${BATS_TEST_TMPDIR}/empty-site"
    make_deb hello 1.0 amd64
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::notice title=No published repository::"* ]]
    assert_package "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages" hello 1.0
}

@test "published-url unreachable only warns" {
    require python3
    export ALLOW_UNSIGNED="true"
    port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    make_deb hello 1.0 amd64
    export PUBLISHED_URL="http://127.0.0.1:${port}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository unavailable::"* ]]
}

@test "published-url provides the published keyring for the version check, without import" {
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    dated_gpg one 1577836800 --quick-gen-key "One <one@example.invalid>" ed25519 sign 20y
    dated_gpg two 1609459200 --quick-gen-key "Two <two@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys one two)"
    serve_source_repo
    SIGNING_KEY="$(dated_keys two)"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::notice title=Keyring version bumped::"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    # the new keyring is higher, the published one ships other keys and is not republished
    assert_package "${packages}" testrepo-keyring "1:2021-01-01.000001"
    refute_package_version "${packages}" testrepo-keyring "1:2021-01-01.000000"
}

# rewrite the SHA256 entries of a Release after editing its indexes: fix_release <repo dir>
fix_release() {
    local release="$1/dists/testrepo/Release" path sha size
    while read -r _ _ path; do
        if [[ -f "$1/dists/testrepo/${path}" ]]; then
            sha="$(sha256sum "$1/dists/testrepo/${path}" | cut -d' ' -f1)"
            size="$(stat -c %s "$1/dists/testrepo/${path}")"
            awk -v path="${path}" -v line=" ${sha} ${size} ${path}" '
                /^SHA256:/ { in_sha = 1; print; next } /^[^ ]/ { in_sha = 0 }
                in_sha && $3 == path { print line; next } { print }
            ' "${release}" >"${release}.new"
            mv "${release}.new" "${release}"
        fi
    done < <(awk '/^SHA256:/ { in_sha = 1; next } /^[^ ]/ { in_sha = 0 } in_sha' "${release}")
}

@test "published-url warns about plain HTTP" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    make_deb new 1.0 amd64
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Insecure published-url::"* ]]
}

@test "published-url ignores an index not signed by signing-key" {
    # published unsigned, now signed: nothing to verify the index with
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    export ALLOW_UNSIGNED="" SIGNING_KEY PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository not verified::"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
}

@test "published-url ignores an index signed by another key, its keyring is not published" {
    dated_gpg foreign 1577836800 --quick-gen-key "Foreign <foreign@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys foreign)"
    serve_source_repo
    gpgconf --kill all
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository not verified::"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 1 ]]
    refute_package_version "${packages}" testrepo-keyring "1:2020-01-01.000000"
}

@test "published-url fails if a listed package cannot be downloaded" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    rm "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"::error title=Published package unavailable::Could not download http://127.0.0.1:${HTTP_PORT}/pool/main/h/hello/hello_1.0_amd64.deb (HTTP 404)"* ]]
}

@test "published-url fails if a listed package does not match the index" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    cp "${SCAN_DIR}/hello_1.0_amd64.deb" "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -1 "${ROOT}/repo.sh"
    [[ "${output}" == *"does not match the SHA256 of the published index"* ]]
}

@test "published-url uses a compressed index if the plain one is missing" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    find "${SOURCE_REPO}/dists" -name Packages -delete
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64)"* ]]
    [[ "${output}" != *"are not checked"* ]]
}

@test "published-url skips an index that does not match the Release" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    # e.g. a stale CDN copy of the index
    find "${SOURCE_REPO}/dists" -name 'Packages*' -path '*binary-amd64*' -exec sh -c 'echo stale >>"$1"' _ {} \;
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository unavailable::Could not fetch http://127.0.0.1:${HTTP_PORT}/dists/testrepo/main/binary-amd64/Packages matching the published Release"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
}

@test "published-url skips index entries with missing fields" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    local index
    for index in "${SOURCE_REPO}"/dists/testrepo/main/binary-*/Packages; do
        # noarch loses its SHA256
        awk '/^Package: / { p = $2 } !(p == "noarch" && /^SHA256: /)' "${index}" >"${index}.new"
        mv "${index}.new" "${index}"
        gzip -9c "${index}" >"${index}.gz"
    done
    fix_release "${SOURCE_REPO}"
    make_deb noarch 1.0 all
    echo changed >>"${BATS_TEST_TMPDIR}/build/noarch_1.0_all/usr/share/doc/noarch/README"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/noarch_1.0_all" "${SCAN_DIR}/noarch_1.0_all.deb" >/dev/null
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    # the index was used, only the incomplete entry is ignored
    [[ "${output}" != *"are not checked"* && "${output}" != *"Package not replaced"* ]]
    cmp "${SCAN_DIR}/noarch_1.0_all.deb" "$(repo_dir)/pool/main/n/noarch/noarch_1.0_all.deb"
}

@test "published-url follows redirects" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    changed_rebuild
    serve_redirect "${HTTP_PORT}"
    export PUBLISHED_URL="http://127.0.0.1:${REDIRECT_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64)"* ]]
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
}

@test "published-url together with an existing reprepro state" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    # the reprepro state of the published repo, kept in scan-dir
    cp -R "$(find "${TMPDIR}" -mindepth 2 -maxdepth 2 -type d -name .repo | head -n1)" "${SCAN_DIR}/.repo"
    changed_rebuild
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64): hello_1.0_amd64.deb in scan-dir differs from the published copy"* ]]
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
}

# signing key whose primary can only certify, signing uses a subkey: subkey_signing_key <name> <epoch>
subkey_signing_key() {
    dated_gpg "$1" "$2" --quick-gen-key "$1 <$1@example.invalid>" ed25519 cert 0
    dated_gpg "$1" "$(($2 + 1))" --quick-add-key "$(dated_key "$1" fingerprint)" ed25519 sign 0
}

@test "published-url verifies an index signed by a signing subkey" {
    subkey_signing_key sub 1577836800
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys sub)"
    serve_source_repo
    gpgconf --kill all
    changed_rebuild
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Published repository not verified"* ]]
    # the signed, verified path keeps the published package
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64)"* ]]
    cmp "${SOURCE_REPO}/pool/main/h/hello/hello_1.0_amd64.deb" "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "published-url bumps the keyring after removing a subkey-signed key, without import" {
    # key material: one 2020-01-01 00:00:01, two 2021-01-01 00:00:01 (UTC)
    subkey_signing_key one 1577836800
    subkey_signing_key two 1609459200
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys one two)"
    serve_source_repo
    gpgconf --kill all
    SIGNING_KEY="$(dated_keys two)"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Published repository not verified"* ]]
    [[ "${output}" == *"::notice title=Keyring version bumped::"* ]]
    assert_package "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages" testrepo-keyring "1:2021-01-01.000002"
}

@test "published-url warns about a Release without Components or Architectures" {
    export ALLOW_UNSIGNED="true"
    serve_source_repo
    sed -i '/^Components:/d' "${SOURCE_REPO}/dists/testrepo/Release"
    make_deb new 1.0 amd64
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"lists no Components or Architectures, published packages are not checked"* ]]
}

# fingerprint of the first subkey of a dated key: dated_subkey <name>
dated_subkey() {
    GNUPGHOME="${BATS_TEST_TMPDIR}/dated-$1" gpg --with-colons --with-subkey-fingerprints --list-keys |
        awk -F: '$1 == "sub" { want = 1; next } $1 == "fpr" && want { print $10; exit }'
}

# publish with a subkey-signed key, then make that subkey unusable (revoke|expire) and add a new signing subkey
published_with_unusable_subkey() {
    subkey_signing_key sub 1577836800
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys sub)"
    serve_source_repo
    gpgconf --kill all
    local fpr subkey home="${BATS_TEST_TMPDIR}/dated-sub"
    fpr="$(dated_key sub fingerprint)"
    subkey="$(dated_subkey sub)"
    case "$1" in
    revoke)
        printf 'key %s\nrevkey\ny\n0\n\ny\nsave\n' "${subkey}" |
            GNUPGHOME="${home}" gpg --batch --command-fd 0 --pinentry-mode loopback --passphrase '' --edit-key "${fpr}" 2>/dev/null
        ;;
    # expired one day after 2020-01-01 00:00:02
    expire) dated_gpg sub 1577836802 --quick-set-expire "${fpr}" 1d "${subkey}" ;;
    esac
    dated_gpg sub 1577836803 --quick-add-key "${fpr}" ed25519 sign 0
    SIGNING_KEY="$(dated_keys sub)"
    changed_rebuild
}

@test "published-url does not accept an index signed by a revoked subkey" {
    published_with_unusable_subkey revoke
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository not verified::"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
}

@test "published-url does not accept an index signed by an expired subkey" {
    published_with_unusable_subkey expire
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" == *"::warning title=Published repository not verified::"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
}

@test "published-url accepts an index signed by a revoked subkey and a valid key together" {
    published_with_unusable_subkey revoke
    # the published Release gets an additional signature of a second, valid key
    dated_gpg other 1577836900 --quick-gen-key "Other <other@example.invalid>" ed25519 sign 0
    local release="${SOURCE_REPO}/dists/testrepo/Release" signatures="${BATS_TEST_TMPDIR}/other.sig"
    GNUPGHOME="${BATS_TEST_TMPDIR}/dated-other" gpg --batch --quiet --armor --detach-sign -o "${signatures}" "${release}"
    cat "${signatures}" >>"${release}.gpg"
    SIGNING_KEY="$(dated_keys sub other)"
    export PUBLISHED_URL="http://127.0.0.1:${HTTP_PORT}/"
    run -0 "${ROOT}/repo.sh"
    [[ "${output}" != *"Published repository not verified"* ]]
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64)"* ]]
}
