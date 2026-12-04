#!/usr/bin/env bats
# End-to-end: consume the generated repos with a real apt client.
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
    make_deb hello 1.0 amd64
}

teardown() {
    stop_server
    common_teardown
}

build_and_serve() {
    run -0 "${ROOT}/bin/repo.sh"
    serve_dir "$(repo_dir)"
}

signed_repo() {
    export SIGNING_KEY
    SIGNING_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    build_and_serve
}

unsigned_repo() {
    export ALLOW_UNSIGNED="true"
    build_and_serve
}

assert_downloads_hello() {
    run -0 apt_client download hello
    [[ -f "${APT_ROOT}/download/hello_1.0_amd64.deb" ]]
}

@test "apt: signed repo with gpg.key as trusted key" {
    signed_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    cp "$(repo_dir)/gpg.key" "${APT_ROOT}/etc/apt/trusted.gpg.d/testrepo.asc"
    run -0 apt_client update
    assert_downloads_hello
}

@test "apt: signed repo with the keyring package installed" {
    signed_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    # "install" the keyring package into the private root
    dpkg-deb -x "$(find "$(repo_dir)/pool" -name 'testrepo-keyring_*_all.deb')" "${APT_ROOT}"
    [[ -n "$(find "${APT_ROOT}/etc/apt/trusted.gpg.d" -name 'testrepo-keyring-*.gpg')" ]]
    run -0 apt_client update
    assert_downloads_hello
    # keyring package itself is installable from the repo
    run -0 apt_client download testrepo-keyring
}

@test "apt: signed repo with signed-by" {
    signed_repo
    # apt needs a .asc/.gpg extension to detect the key format
    mkdir -p "${BATS_TEST_TMPDIR}/apt/keys"
    cp "$(repo_dir)/gpg.key" "${BATS_TEST_TMPDIR}/apt/keys/testrepo.asc"
    apt_setup "deb [signed-by=${BATS_TEST_TMPDIR}/apt/keys/testrepo.asc] http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 apt_client update
    assert_downloads_hello
}

@test "apt: signed repo without the key is rejected" {
    signed_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run ! apt_client update
    [[ "${output}" == *"NO_PUBKEY"* || "${output}" == *"is not signed"* || "${output}" == *"Missing key"* ]]
}

@test "apt: signed repo with a different key is rejected" {
    signed_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    gen_key other
    GNUPGHOME="${BATS_FILE_TMPDIR}/keygen-other" gpg --export --armor >"${APT_ROOT}/etc/apt/trusted.gpg.d/other.asc"
    run ! apt_client update
}

@test "apt: unsigned repo with trusted=yes" {
    unsigned_repo
    apt_setup "deb [trusted=yes] http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run -0 apt_client update
    assert_downloads_hello
}

@test "apt: unsigned repo without trusted=yes is rejected" {
    unsigned_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    run ! apt_client update
    [[ "${output}" == *"is not signed"* ]]
}

@test "apt: tampered package is rejected" {
    signed_repo
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
    cp "$(repo_dir)/gpg.key" "${APT_ROOT}/etc/apt/trusted.gpg.d/testrepo.asc"
    run -0 apt_client update
    # replace the package with a different build of the same name and version
    echo tampered >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${BATS_TEST_TMPDIR}/tampered.deb" >/dev/null
    pool_deb="$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb"
    run ! cmp -s "${BATS_TEST_TMPDIR}/tampered.deb" "${pool_deb}"
    cp "${BATS_TEST_TMPDIR}/tampered.deb" "${pool_deb}"
    run ! apt_client download hello
    [[ "${output}" == *"Hash Sum mismatch"* || "${output}" == *"unexpected size"* ]]
    [[ ! -e "${APT_ROOT}/download/hello_1.0_amd64.deb" ]]
}

# --- key rotation --------------------------------------------------------------

# build and serve the next state of the repo: rotation_phase <phase> <key names...>
rotation_phase() {
    local phase="$1"
    shift
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys "$@")"
    if [[ "${phase}" -gt 1 ]]; then
        reuse_state
    fi
    : >"${GITHUB_OUTPUT}"
    run -0 "${ROOT}/bin/repo.sh"
    phase_output="${output}"
    stop_server
    serve_dir "$(repo_dir)"
    # keeps the trusted keys of the client, only points it to the new server
    apt_setup "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main"
}

# install or upgrade the keyring package like dpkg does: remove the files of the installed version, unpack the new one
install_keyring() {
    rm -f "${APT_ROOT}"/download/*.deb
    run -0 apt_client download testrepo-keyring
    local deb file
    deb="$(find "${APT_ROOT}/download" -name 'testrepo-keyring_*.deb')"
    if [[ -f "${APT_ROOT}/keyring.list" ]]; then
        while read -r file; do
            rm -f "${APT_ROOT}/${file}"
        done <"${APT_ROOT}/keyring.list"
    fi
    dpkg-deb -x "${deb}" "${APT_ROOT}"
    dpkg-deb --fsys-tarfile "${deb}" | tar -t | grep '\.gpg$' >"${APT_ROOT}/keyring.list"
    keyring_version="$(dpkg-deb -f "${deb}" Version)"
}

trusted_keys() {
    find "${APT_ROOT}/etc/apt/trusted.gpg.d" -type f -printf '%f\n' | LC_ALL=C sort | xargs
}

@test "apt: key rotation with a transition period" {
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    dated_gpg one 1577836800 --quick-gen-key "One <one@example.invalid>" ed25519 sign 20y
    dated_gpg two 1609459200 --quick-gen-key "Two <two@example.invalid>" ed25519 sign 20y

    # 1. key 1 only: bootstrap with gpg.key, then switch to the keyring package
    rotation_phase 1 one
    cp "$(repo_dir)/gpg.key" "${APT_ROOT}/etc/apt/trusted.gpg.d/bootstrap.asc"
    run -0 apt_client update
    install_keyring
    rm "${APT_ROOT}/etc/apt/trusted.gpg.d/bootstrap.asc"
    [[ "$(trusted_keys)" == "testrepo-keyring-1577836800.gpg" ]]
    v1="${keyring_version}"
    # a client that never upgrades its keyring package
    cp -a "${APT_ROOT}" "${BATS_TEST_TMPDIR}/apt-stale"

    # 2. transition: both keys sign, clients trusting only key 1 still work and get key 2
    rotation_phase 2 one two
    run -0 apt_client update
    install_keyring
    [[ "$(trusted_keys)" == "testrepo-keyring-1577836800.gpg testrepo-keyring-1609459200.gpg" ]]
    v2="${keyring_version}"
    dpkg --compare-versions "${v2}" gt "${v1}"
    assert_downloads_hello

    # 3. key 1 removed: higher keyring version although no key material is newer, key 1 is dropped
    rotation_phase 3 two
    [[ "${phase_output}" == *"::notice title=Keyring version bumped::"* ]]
    run -0 apt_client update
    install_keyring
    [[ "$(trusted_keys)" == "testrepo-keyring-1609459200.gpg" ]]
    v3="${keyring_version}"
    dpkg --compare-versions "${v3}" gt "${v2}"
    rm -f "${APT_ROOT}"/download/*.deb
    assert_downloads_hello

    # clients that skipped the transition period only trust key 1 and are locked out
    APT_ROOT="${BATS_TEST_TMPDIR}/apt-stale"
    echo "deb http://127.0.0.1:${HTTP_PORT}/ testrepo main" >"${APT_ROOT}/etc/apt/sources.list"
    run ! apt_client update
    [[ "${output}" == *"NO_PUBKEY $(dated_key two fingerprint | tail -c 17)"* ]]
}
