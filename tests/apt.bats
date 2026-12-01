#!/usr/bin/env bats
# End-to-end: consume the generated repos with a real apt client.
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
    make_deb hello 1.0 amd64
}

teardown() {
    stop_server
    common_teardown
}

build_and_serve() {
    run -0 "${ROOT}/repo.sh"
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
