#!/usr/bin/env bats
# Tests for bin/repo.sh: repo creation, signing, config handling.
# every @test runs in its own subshell, exports are meant to be test-local
# shellcheck disable=SC2030,SC2031

# shell and option special characters, must survive the way to gpg-preset-passphrase unchanged
# shellcheck disable=SC2016
PROTECTED_PASSPHRASE='-s3cr3t pass "q" '\''x'\'' $HOME \ end'

teardown_file() {
    load test_helper
    cleanup_gnupg_homes "${BATS_FILE_TMPDIR}"
}

setup_file() {
    load test_helper
    require gpg gpgconf
    gen_key plain
    gen_key protected "${PROTECTED_PASSPHRASE}"
}

setup() {
    load test_helper
    common_setup
    PLAIN_KEY="$(cat "${BATS_FILE_TMPDIR}/plain.asc")"
    PROTECTED_KEY="$(cat "${BATS_FILE_TMPDIR}/protected.asc")"
}

teardown() {
    common_teardown
}

# --- input validation -------------------------------------------------------

@test "fails without signing-key unless allow-unsigned is set" {
    make_deb hello 1.0 amd64
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Missing signing-key::signing-key is empty"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "fails with signing-key-passphrase but without signing-key" {
    export SIGNING_KEY_PASSPHRASE="foo" ALLOW_UNSIGNED="true"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"signing-key-passphrase is set but signing-key is empty"* ]]
}

@test "fails with an invalid signing-key" {
    export SIGNING_KEY="this is not a key"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Invalid signing-key::"* ]]
}

@test "fails without repo-name" {
    unset REPO_NAME
    export ALLOW_UNSIGNED="true"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"REPO_NAME"* ]]
}

# --- unsigned ---------------------------------------------------------------

@test "creates an unsigned repo with allow-unsigned" {
    export ALLOW_UNSIGNED="true"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::warning title=Unsigned repository::"* ]]

    dir="$(repo_dir)"
    [[ -d "${dir}" ]]
    [[ -f "${dir}/dists/testrepo/Release" ]]
    [[ ! -e "${dir}/dists/testrepo/InRelease" ]]
    [[ ! -e "${dir}/dists/testrepo/Release.gpg" ]]
    [[ ! -e "${dir}/gpg.key" ]]
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello 1.0
    [[ -f "${dir}/pool/main/h/hello/hello_1.0_amd64.deb" ]]
    # no keyring package for unsigned repos
    [[ ! -d "${dir}/pool/main/t/testrepo-keyring" ]]
    grep -qx "keyring=" "${GITHUB_OUTPUT}"
}

@test "allow-unsigned is case-insensitive" {
    export ALLOW_UNSIGNED="TRUE"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
}

@test "unsigned repo skips a keyring package found in scan-dir" {
    export ALLOW_UNSIGNED="true"
    make_deb hello 1.0 amd64
    make_deb testrepo-keyring 1.0 all
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Skipping keyring package testrepo-keyring_1.0_all.deb"* ]]
    dir="$(repo_dir)"
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello
    refute_package "${dir}/dists/testrepo/main/binary-amd64/Packages" testrepo-keyring
}

# --- signed -----------------------------------------------------------------

@test "creates a signed repo with an unprotected key" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"

    dir="$(repo_dir)"
    [[ -f "${dir}/gpg.key" ]]
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    assert_package "${packages}" testrepo-keyring
    [[ "$(gh_output keyring)" == "testrepo-keyring" ]]
}

@test "creates a signed repo with a passphrase-protected key" {
    export SIGNING_KEY="${PROTECTED_KEY}" SIGNING_KEY_PASSPHRASE="${PROTECTED_PASSPHRASE}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"

    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello 1.0
}

@test "never passes the passphrase as command line argument" {
    export SIGNING_KEY="${PROTECTED_KEY}" SIGNING_KEY_PASSPHRASE="${PROTECTED_PASSPHRASE}"
    # shim gpgconf, so bin/repo.sh runs a logging gpg-preset-passphrase wrapper
    local shim="${BATS_TEST_TMPDIR}/shim" real_gpgconf real_libexec
    real_gpgconf="$(command -v gpgconf)"
    real_libexec="$(gpgconf --list-dirs libexecdir)"
    mkdir -p "${shim}/bin" "${shim}/libexec"
    cat >"${shim}/bin/gpgconf" <<EOF
#!/bin/bash
if [[ "\$*" == "--list-dirs libexecdir" ]]; then
    echo "${shim}/libexec"
    exit 0
fi
exec "${real_gpgconf}" "\$@"
EOF
    cat >"${shim}/libexec/gpg-preset-passphrase" <<EOF
#!/bin/bash
printf '%s\n' "\$@" >>"${shim}/args.log"
exec "${real_libexec}/gpg-preset-passphrase" "\$@"
EOF
    chmod +x "${shim}/bin/gpgconf" "${shim}/libexec/gpg-preset-passphrase"
    make_deb hello 1.0 amd64
    PATH="${shim}/bin:${PATH}" run -0 "${ROOT}/bin/repo.sh"

    # the wrapper was used, the passphrase still worked, but never showed up in the arguments
    [[ -s "${shim}/args.log" ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
    run ! grep -F -- "${PROTECTED_PASSPHRASE}" "${shim}/args.log"
    run ! grep -F -- "s3cr3t" "${shim}/args.log"
}

@test "fails with a passphrase-protected key but no passphrase" {
    export SIGNING_KEY="${PROTECTED_KEY}"
    make_deb hello 1.0 amd64
    run ! "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Could not finish exporting 'testrepo'"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "fails with a passphrase-protected key and a wrong passphrase" {
    export SIGNING_KEY="${PROTECTED_KEY}" SIGNING_KEY_PASSPHRASE="wrong"
    make_deb hello 1.0 amd64
    run ! "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Could not finish exporting 'testrepo'"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "keyring package contains the public key and verifies the repo" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run -0 "${ROOT}/bin/repo.sh"

    dir="$(repo_dir)"
    deb="$(find "${dir}/pool" -name 'testrepo-keyring_*_all.deb')"
    [[ -f "${deb}" ]]
    [[ "$(dpkg-deb -f "${deb}" Package)" == "testrepo-keyring" ]]
    [[ "$(dpkg-deb -f "${deb}" Version)" =~ ^1:[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{6}$ ]]
    [[ "$(dpkg-deb -f "${deb}" Maintainer)" == "apt-repo-action@test-owner" ]]
    [[ "$(dpkg-deb -f "${deb}" Homepage)" == "https://github.com/test-owner/test-repo" ]]

    dpkg-deb -x "${deb}" "${BATS_TEST_TMPDIR}/keyring"
    mapfile -t keys < <(find "${BATS_TEST_TMPDIR}/keyring/etc/apt/trusted.gpg.d" -name 'testrepo-keyring-*.gpg')
    [[ "${#keys[@]}" -eq 1 ]]
    verify_signature "${dir}" testrepo "${keys[0]}"
}

@test "keyring package is reproducible" {
    export SIGNING_KEY="${PLAIN_KEY}"
    for run in 1 2; do
        export SCAN_DIR="${BATS_TEST_TMPDIR}/scan-${run}"
        mkdir -p "${SCAN_DIR}"
        cd "${SCAN_DIR}"
        run -0 "${ROOT}/bin/repo.sh"
        find "$(repo_dir)/pool" -name 'testrepo-keyring_*.deb' -exec sha256sum {} + | cut -d' ' -f1 >"${BATS_TEST_TMPDIR}/sha-${run}"
    done
    [[ -s "${BATS_TEST_TMPDIR}/sha-1" ]]
    cmp "${BATS_TEST_TMPDIR}/sha-1" "${BATS_TEST_TMPDIR}/sha-2"
}

@test "custom keyring-name, maintainer and homepage" {
    export SIGNING_KEY="${PLAIN_KEY}" KEYRING_NAME="custom" MAINTAINER="Jane <jane@example.invalid>" HOMEPAGE="https://example.invalid"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "$(gh_output keyring)" == "custom-keyring" ]]
    deb="$(find "$(repo_dir)/pool" -name 'custom-keyring_*_all.deb')"
    [[ "$(dpkg-deb -f "${deb}" Maintainer)" == "Jane <jane@example.invalid>" ]]
    [[ "$(dpkg-deb -f "${deb}" Homepage)" == "https://example.invalid" ]]
}

# --- repo layout / config ---------------------------------------------------

@test "applies origin, suite, label, codename, components and architectures" {
    export ALLOW_UNSIGNED="true" ORIGIN="my-origin" SUITE="stable" LABEL="my-label" CODENAME="noble" \
        COMPONENTS="contrib" ARCHITECTURES="amd64 arm64"
    make_deb hello 1.0 amd64
    make_deb hello 1.0 arm64
    make_deb noarch 2.0 all
    run -0 "${ROOT}/bin/repo.sh"

    dir="$(repo_dir)"
    release="${dir}/dists/noble/Release"
    grep -qx "Origin: my-origin" "${release}"
    grep -qx "Suite: stable" "${release}"
    grep -qx "Label: my-label" "${release}"
    grep -qx "Codename: noble" "${release}"
    grep -qx "Components: contrib" "${release}"
    grep -qx "Architectures: amd64 arm64" "${release}"
    for arch in amd64 arm64; do
        assert_package "${dir}/dists/noble/contrib/binary-${arch}/Packages" hello 1.0
        # arch all packages are published for every architecture
        assert_package "${dir}/dists/noble/contrib/binary-${arch}/Packages" noarch 2.0
    done
}

@test "detects architectures from the packages" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    make_deb hello 1.0 arm64
    make_deb hello 1.0 amd64
    make_deb noarch 2.0 all
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Detected architectures: amd64 arm64 source"* ]]
    dir="$(repo_dir)"
    # reprepro lists no "source" in the Release Architectures, but exports the Sources index
    grep -qx "Architectures: amd64 arm64" "${dir}/dists/testrepo/Release"
    gzip -dc "${dir}/dists/testrepo/main/source/Sources.gz" | grep -q '^Package: srcpkg$'
    for arch in amd64 arm64; do
        assert_package "${dir}/dists/testrepo/main/binary-${arch}/Packages" hello 1.0
        assert_package "${dir}/dists/testrepo/main/binary-${arch}/Packages" noarch 2.0
    done
}

@test "detects imported architectures" {
    export ALLOW_UNSIGNED="true" IMPORT_DIR="${BATS_TEST_TMPDIR}/import"
    make_deb old 1.0 i386 "${IMPORT_DIR}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: amd64 i386" "$(repo_dir)/dists/testrepo/Release"
}

@test "falls back to amd64 for arch-independent packages only" {
    export ALLOW_UNSIGNED="true"
    make_deb noarch 2.0 all
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: amd64" "$(repo_dir)/dists/testrepo/Release"
}

@test "appends detected architectures to an existing config" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added arm64 to Architectures"* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64 arm64" "${dir}/dists/testrepo/Release"
    assert_package "${dir}/dists/testrepo/main/binary-arm64/Packages" hello 1.0
}

@test "an architectures input is not extended" {
    export ALLOW_UNSIGNED="true" ARCHITECTURES="amd64"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"Detected architectures"* ]]
    grep -qx "Architectures: amd64" "$(repo_dir)/dists/testrepo/Release"
}

# write the reprepro config of an existing state: write_conf <printf format> [args...]
write_conf() {
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    # shellcheck disable=SC2059
    printf "$@" >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
}

@test "appends detected architectures only to the stanza of the codename" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: other\nComponents: main\nArchitectures: amd64 arm64\n\nCodename: testrepo\nComponents: main\nArchitectures: amd64\n'
    make_deb hello 1.0 arm64
    make_deb hello 1.0 i386
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    # arm64 of the other stanza does not count, i386 is not added to it
    grep -qx "Architectures: amd64 arm64 i386" "${dir}/dists/testrepo/Release"
    grep -qx "Architectures: amd64 arm64" "${dir}/dists/other/Release"
}

@test "appends detected architectures only to the conf file of the codename" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf/distributions"
    for codename in other testrepo; do
        printf 'Codename: %s\nComponents: main\nArchitectures: amd64\n' "${codename}" \
            >"${SCAN_DIR}/.repo/testrepo/conf/distributions/${codename}.conf"
    done
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64 arm64" "${dir}/dists/testrepo/Release"
    grep -qx "Architectures: amd64" "${dir}/dists/other/Release"
}

@test "appends detected architectures to a lowercase field without space" {
    export ALLOW_UNSIGNED="true"
    write_conf 'codename: testrepo\ncomponents: main\narchitectures:amd64\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added arm64 to Architectures of testrepo"* ]]
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "adds a missing Architectures field to the stanza of the codename" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\nComponents: main\n# comment\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "architectures on a continuation line are not appended again" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n# comment\n arm64\n'
    make_deb hello 1.0 amd64
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"title=Architecture added"* ]]
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "a whitespace-only line does not end the stanza (like reprepro)" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\n'
    make_deb hello 1.0 amd64
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added arm64 to Architectures of testrepo"* ]]
    [[ "${output}" != *"Added amd64"* ]]
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "appends detected architectures for a codename on a continuation line" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename:\n testrepo\nComponents: main\nArchitectures: amd64\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "architectures in comments do not count, added ones go before the comment (like reprepro)" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo # x\nComponents: main\nArchitectures: amd64 # arm64\n # i386\n'
    make_deb hello 1.0 arm64
    make_deb hello 1.0 i386
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added arm64 to Architectures of testrepo"* ]]
    [[ "${output}" == *"Added i386 to Architectures of testrepo"* ]]
    grep -qx "Architectures: amd64 arm64 i386" "$(repo_dir)/dists/testrepo/Release"
}

@test "a comment may start within a word (like reprepro)" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\nComponents: main\nArchitectures: amd64 arm64#x\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"title=Architecture added"* ]]
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "appends detected architectures to a CRLF config" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\r\nComponents: main\r\nArchitectures: amd64\r\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "appends source for a source package to an existing config" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    write_conf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n'
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added source to Architectures of testrepo"* ]]
    gzip -dc "$(repo_dir)/dists/testrepo/main/source/Sources.gz" | grep -q '^Package: srcpkg$'
}

@test "a new config of source packages only gets amd64" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Detected architectures: source"* ]]
    grep -qx "Architectures: amd64" "$(repo_dir)/dists/testrepo/Release"
    gzip -dc "$(repo_dir)/dists/testrepo/main/source/Sources.gz" | grep -q '^Package: srcpkg$'
}

@test "the amd64 fallback is not appended to an existing config" {
    export ALLOW_UNSIGNED="true"
    write_conf 'Codename: testrepo\nComponents: main\nArchitectures: arm64\n'
    make_deb noarch 2.0 all
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Detected architectures: none"* ]]
    [[ "${output}" != *"title=Architecture added"* ]]
    grep -qx "Architectures: arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "an architectures input may span several lines" {
    export ALLOW_UNSIGNED="true" ARCHITECTURES=$'amd64\narm64\n'
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Architectures: amd64 arm64" "$(repo_dir)/dists/testrepo/Release"
}

@test "adds a package found multiple times only once" {
    export ALLOW_UNSIGNED="true"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/a"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/b"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "$(grep -c '^Package: hello$' "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages")" -eq 1 ]]
}

@test "keeps multiple versions of a package" {
    export ALLOW_UNSIGNED="true"
    make_deb hello 1.0 amd64
    make_deb hello 2.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello 1.0
    assert_package "${packages}" hello 2.0
}

@test "applies an override file" {
    export ALLOW_UNSIGNED="true" OVERRIDE="${BATS_TEST_TMPDIR}/override.testrepo"
    echo "hello Priority extra" >"${OVERRIDE}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    grep -A10 '^Package: hello$' "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages" | grep -qx "Priority: extra"
}

@test "uses an existing .repo config from scan-dir" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    cat >"${SCAN_DIR}/.repo/testrepo/conf/distributions" <<EOF
Origin: from-config
Codename: testrepo
Components: main
Architectures: amd64
EOF
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    grep -qx "Origin: from-config" "$(repo_dir)/dists/testrepo/Release"
}

@test "appends missing component to an existing config" {
    export ALLOW_UNSIGNED="true" COMPONENTS="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    grep -qx "Components: main extra" "${dir}/dists/testrepo/Release"
    assert_package "${dir}/dists/testrepo/extra/binary-amd64/Packages" hello
}

@test "supports conf/distributions as a directory of *.conf files" {
    export SIGNING_KEY="${PLAIN_KEY}" CODENAME="one"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf/distributions"
    for codename in one two; do
        printf 'Codename: %s\nComponents: main\nArchitectures: amd64\n' "${codename}" \
            >"${SCAN_DIR}/.repo/testrepo/conf/distributions/${codename}.conf"
    done
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    # SignWith is added to all distributions
    verify_signature "${dir}" one "${dir}/gpg.key"
    verify_signature "${dir}" two "${dir}/gpg.key"
    assert_package "${dir}/dists/one/main/binary-amd64/Packages" hello
}

@test "sets SignWith to the keys for a v3 ##SIGNING_KEY_ID## placeholder in an existing config" {
    export SIGNING_KEY="${PLAIN_KEY}"
    fpr="$(gpg --show-keys --with-colons "${BATS_FILE_TMPDIR}/plain.asc" | awk -F: '/^fpr/ { print $10; exit }')"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith: ##SIGNING_KEY_ID##\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    run -0 "${ROOT}/bin/repo.sh"
    # the placeholder is a comment for reprepro, no longer special: SignWith counts as missing
    [[ "${output}" == *"::notice title=SignWith added::"* ]]
    grep -qx "SignWith: ${fpr}" "${TMPDIR}"/tmp.*/.repo/testrepo/conf/distributions
    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

# --- signed <-> unsigned transitions ----------------------------------------

@test "signs a repo whose existing config lacks SignWith" {
    export SIGNING_KEY="${PLAIN_KEY}"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::notice title=SignWith added::"* ]]
    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "drops SignWith and gpg.key from an existing config when unsigned" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nsignwith: DEADBEEF\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    echo "stale" >"${SCAN_DIR}/.repo/gpg.key"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::warning title=SignWith removed::"* ]]
    dir="$(repo_dir)"
    [[ ! -e "${dir}/dists/testrepo/InRelease" ]]
    [[ ! -e "${dir}/gpg.key" ]]
}

@test "removes the keyring package from an existing signed repo db when unsigned" {
    # first run: signed repo, keep its reprepro state as .repo for the second run
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    state="$(find "${TMPDIR}" -mindepth 2 -maxdepth 2 -type d -name .repo)"
    [[ -d "${state}/testrepo/db" ]]

    export SIGNING_KEY="" ALLOW_UNSIGNED="true" SCAN_DIR="${BATS_TEST_TMPDIR}/scan-2"
    mkdir -p "${SCAN_DIR}"
    cp -R "${state}" "${SCAN_DIR}/"
    cd "${SCAN_DIR}"
    : >"${GITHUB_OUTPUT}"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::warning title=Keyring package removed::"* ]]
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    refute_package "${packages}" testrepo-keyring
    [[ ! -e "${dir}/dists/testrepo/InRelease" ]]
}

@test "cleans up db entries whose pool files are missing" {
    export ALLOW_UNSIGNED="true"
    make_deb gone 1.0 amd64 "${BATS_TEST_TMPDIR}/old"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    reprepro -b "${SCAN_DIR}/.repo/testrepo" includedeb testrepo "${BATS_TEST_TMPDIR}/old/gone_1.0_amd64.deb"
    rm -r "${SCAN_DIR}/.repo/testrepo/pool"

    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"cleanup missing file gone_1.0_amd64.deb from repo"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    refute_package "${packages}" gone
}

# existing repo db with hello 1.0 and a rebuild with different content in scan-dir
changed_package_in_db() {
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64 "${BATS_TEST_TMPDIR}/old"
    reprepro -b "${SCAN_DIR}/.repo/testrepo" includedeb testrepo "${BATS_TEST_TMPDIR}/old/hello_1.0_amd64.deb"
    original="$(sha256sum "${SCAN_DIR}/.repo/testrepo/pool/main/h/hello/hello_1.0_amd64.deb" | cut -d' ' -f1)"

    # same name/version/arch but different content: reprepro would refuse it, so it must be skipped
    echo changed >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    mkdir -p "${SCAN_DIR}/new"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${SCAN_DIR}/new/hello_1.0_amd64.deb" >/dev/null
    run ! cmp -s "${BATS_TEST_TMPDIR}/old/hello_1.0_amd64.deb" "${SCAN_DIR}/new/hello_1.0_amd64.deb"
}

@test "skips packages already present in an existing repo db, warns if they changed" {
    export ALLOW_UNSIGNED="true"
    changed_package_in_db
    run -0 "${ROOT}/bin/repo.sh"
    grep -F "Checking for package hello 1.0 (amd64)" <<<"${output}" | grep -q "OK"
    [[ "${output}" != *"Adding"* ]]
    [[ "${output}" == *"::warning title=Package not replaced::hello 1.0 (amd64): new/hello_1.0_amd64.deb in scan-dir differs from the published copy (reprepro state in scan-dir/.repo), which is kept."* ]]
    [[ "$(sha256sum "$(repo_dir)/pool/main/h/hello/hello_1.0_amd64.deb" | cut -d' ' -f1)" == "${original}" ]]
}

@test "no warning for an unchanged package already present in an existing repo db" {
    export ALLOW_UNSIGNED="true"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    reprepro -b "${SCAN_DIR}/.repo/testrepo" includedeb testrepo "${SCAN_DIR}/hello_1.0_amd64.deb"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"Package not replaced"* ]]
}

@test "fail-on-changed-package fails for a changed package in an existing repo db" {
    export ALLOW_UNSIGNED="true" FAIL_ON_CHANGED_PACKAGE="true"
    changed_package_in_db
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Package not replaced::hello 1.0 (amd64): new/hello_1.0_amd64.deb in scan-dir differs from the published copy (reprepro state in scan-dir/.repo), which is kept."* ]]
    [[ "${output}" == *"::error title=Changed packages::1 package(s) differ"* ]]
    [[ -z "$(repo_dir)" ]]
}

@test "fail-on-changed-package fails for a changed duplicate in scan-dir" {
    export ALLOW_UNSIGNED="true" FAIL_ON_CHANGED_PACKAGE="TRUE"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/a"
    echo changed >>"${BATS_TEST_TMPDIR}/build/hello_1.0_amd64/usr/share/doc/hello/README"
    mkdir -p "${SCAN_DIR}/b"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/build/hello_1.0_amd64" "${SCAN_DIR}/b/hello_1.0_amd64.deb" >/dev/null
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Changed packages::"* ]]
}

@test "fail-on-changed-package keeps working for identical duplicates and keyring metadata changes" {
    export SIGNING_KEY="${PLAIN_KEY}" FAIL_ON_CHANGED_PACKAGE="true"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/a"
    cp "${SCAN_DIR}/a/hello_1.0_amd64.deb" "${BATS_TEST_TMPDIR}/hello.deb"
    mkdir -p "${SCAN_DIR}/b"
    cp "${BATS_TEST_TMPDIR}/hello.deb" "${SCAN_DIR}/b/"
    run_signed first
    same_version_keyring metadata
    run_signed second
    [[ "${output}" == *"::notice title=Keyring package kept::"* ]]
    [[ "${output}" != *"Changed packages"* ]]
}

# --- scan-dir / working directory --------------------------------------------

@test "includes the keyring package with a scan-dir different from the working directory" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64
    mkdir -p "${BATS_TEST_TMPDIR}/cwd"
    cd "${BATS_TEST_TMPDIR}/cwd"
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    assert_package "${packages}" testrepo-keyring
    # nothing written to the working directory
    [[ -z "$(ls -A "${BATS_TEST_TMPDIR}/cwd")" ]]
}

@test "does not modify scan-dir" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/sub"
    before="$(find "${SCAN_DIR}" -printf '%P %s\n' | sort)"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "$(find "${SCAN_DIR}" -printf '%P %s\n' | sort)" == "${before}" ]]
}

@test "fails with a non-existing scan-dir" {
    export ALLOW_UNSIGNED="true" SCAN_DIR="${BATS_TEST_TMPDIR}/does-not-exist"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Missing scan-dir::"* ]]
    [[ ! -e "${SCAN_DIR}" ]]
}

@test "creates an empty repo from an empty scan-dir" {
    export ALLOW_UNSIGNED="true"
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    [[ -f "${dir}/dists/testrepo/Release" ]]
    [[ ! -s "${dir}/dists/testrepo/main/binary-amd64/Packages" ]]
}

# --- package handling ---------------------------------------------------------

@test "adds packages whose file names contain each other" {
    export ALLOW_UNSIGNED="true"
    # the file name of libhello contains hello_1.0_amd64.deb, the order of both must not matter
    make_deb hello 1.0 amd64
    make_deb libhello 1.0 amd64 "${SCAN_DIR}/a"
    make_deb libhello 1.0 amd64 "${SCAN_DIR}/z"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/zz"
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" libhello 1.0
    assert_package "${packages}" hello 1.0
}

@test "adds a package with the same name and version for several architectures" {
    export ALLOW_UNSIGNED="true" ARCHITECTURES="amd64 arm64"
    make_deb hello 1.0 amd64
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello 1.0
    assert_package "${dir}/dists/testrepo/main/binary-arm64/Packages" hello 1.0
}

@test "multiple components: declares all, adds packages to the first" {
    export ALLOW_UNSIGNED="true" COMPONENTS="main contrib"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    grep -qx "Components: main contrib" "${dir}/dists/testrepo/Release"
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello
    [[ -f "${dir}/dists/testrepo/contrib/binary-amd64/Packages" ]]
    refute_package "${dir}/dists/testrepo/contrib/binary-amd64/Packages" hello
}

@test "appends a missing component only if not present as whole word" {
    export ALLOW_UNSIGNED="true" COMPONENTS="main"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: mainline\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    grep -qx "Components: mainline main" "${dir}/dists/testrepo/Release"
    assert_package "${dir}/dists/testrepo/main/binary-amd64/Packages" hello
}

# --- limit ----------------------------------------------------------------------

@test "limit keeps only the newest versions" {
    export ALLOW_UNSIGNED="true" LIMIT="2"
    for version in 1.0 2.0 3.0; do
        make_deb hello "${version}" amd64
    done
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    refute_package_version "${packages}" hello 1.0
    assert_package "${packages}" hello 2.0
    assert_package "${packages}" hello 3.0
    [[ ! -e "${dir}/pool/main/h/hello/hello_1.0_amd64.deb" ]]
}

@test "limit drops old versions from an existing repo" {
    export ALLOW_UNSIGNED="true" LIMIT="1"
    make_deb hello 1.0 amd64 "${BATS_TEST_TMPDIR}/v1"
    export SCAN_DIR="${BATS_TEST_TMPDIR}/v1"
    run -0 "${ROOT}/bin/repo.sh"

    export SCAN_DIR="${BATS_TEST_TMPDIR}/scan"
    reuse_state
    make_deb hello 2.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    refute_package_version "${packages}" hello 1.0
    assert_package "${packages}" hello 2.0
    [[ ! -e "${dir}/pool/main/h/hello/hello_1.0_amd64.deb" ]]
}

# --- idempotency ----------------------------------------------------------------

@test "re-running on the previous state adds nothing and keeps the repo valid" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    first="$(repo_dir)"
    pool_first="$(cd "${first}" && find pool -type f -exec sha256sum {} + | sort)"

    reuse_state
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"Adding"* ]]
    second="$(repo_dir)"
    [[ "${second}" != "${first}" ]]
    [[ "$(cd "${second}" && find pool -type f -exec sha256sum {} + | sort)" == "${pool_first}" ]]
    cmp "${first}/dists/testrepo/main/binary-amd64/Packages" "${second}/dists/testrepo/main/binary-amd64/Packages"
    cmp "${first}/gpg.key" "${second}/gpg.key"
    verify_signature "${second}" testrepo "${second}/gpg.key"
}

# --- output hygiene -------------------------------------------------------------

@test "output dir is world-readable" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    [[ -z "$(find "${dir}" ! -perm -o+r)" ]]
    [[ -z "$(find "${dir}" -type d ! -perm -o+x)" ]]
}

@test "GITHUB_OUTPUT contains exactly the outputs (signed, defaults)" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run -0 "${ROOT}/bin/repo.sh"
    mapfile -t lines <"${GITHUB_OUTPUT}"
    [[ "${#lines[@]}" -eq 5 ]]
    [[ "${lines[0]}" == "dir=${TMPDIR}/"* ]]
    [[ "${lines[1]}" == "keyring=testrepo-keyring" ]]
    [[ "${lines[2]}" == "repo-name=testrepo" ]]
    [[ "${lines[3]}" == "codename=testrepo" ]]
    [[ "${lines[4]}" == "components=main" ]]
}

@test "GITHUB_OUTPUT contains exactly the outputs (unsigned, custom codename and components)" {
    export ALLOW_UNSIGNED="true" CODENAME="noble" COMPONENTS="  main   contrib "
    run -0 "${ROOT}/bin/repo.sh"
    mapfile -t lines <"${GITHUB_OUTPUT}"
    [[ "${#lines[@]}" -eq 5 ]]
    [[ "${lines[0]}" == "dir=${TMPDIR}/"* ]]
    [[ "${lines[1]}" == "keyring=" ]]
    [[ "${lines[2]}" == "repo-name=testrepo" ]]
    [[ "${lines[3]}" == "codename=noble" ]]
    # normalized whitespace, usable as is in a sources.list line
    [[ "${lines[4]}" == "components=main contrib" ]]
}

# the "Adding summary" step of the README usage example, fed with the outputs of a real run
# readme_summary <page url>
readme_summary() {
    require yq
    local script="${BATS_TEST_TMPDIR}/summary.sh"
    sed -n '/^## Usage Example/,/^```$/p' "${ROOT}/README.md" | sed '1,/^```yaml$/d;$d' |
        yq -r '.jobs.deploy.steps[] | select(.name == "Adding summary") | .run' >"${script}"
    [[ -s "${script}" ]]
    GITHUB_STEP_SUMMARY="${BATS_TEST_TMPDIR}/summary.md" PAGE_URL="$1" \
        KEYRING="$(gh_output keyring)" REPO_NAME="$(gh_output repo-name)" \
        CODENAME="$(gh_output codename)" COMPONENTS="$(gh_output components)" \
        bash -eu "${script}"
    cat "${BATS_TEST_TMPDIR}/summary.md"
}

@test "README summary step renders the APT setup from the outputs (signed)" {
    export SIGNING_KEY="${PLAIN_KEY}" CODENAME="noble" COMPONENTS="main contrib"
    run -0 "${ROOT}/bin/repo.sh"
    run -0 readme_summary "https://example.invalid/repo"
    [[ "${output}" == *'sudo curl -sfLo /etc/apt/trusted.gpg.d/testrepo-keyring.asc https://example.invalid/repo/gpg.key'* ]]
    [[ "${output}" == *'echo "deb https://example.invalid/repo/ noble main contrib" | sudo tee /etc/apt/sources.list.d/testrepo.list'* ]]
    [[ "${output}" == *'sudo apt-get update && sudo apt-get install testrepo-keyring && sudo rm /etc/apt/trusted.gpg.d/testrepo-keyring.asc'* ]]
    [[ "${output}" != *"trusted=yes"* ]]
}

@test "README summary step renders the APT setup from the outputs (unsigned)" {
    export ALLOW_UNSIGNED="true"
    run -0 "${ROOT}/bin/repo.sh"
    run -0 readme_summary "https://example.invalid/repo/"
    [[ "${output}" == *'echo "deb [trusted=yes] https://example.invalid/repo/ testrepo main" | sudo tee /etc/apt/sources.list.d/testrepo.list'* ]]
    [[ "${output}" != *"gpg.key"* ]]
}

@test "output dir only contains dists, pool and gpg.key" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run -0 "${ROOT}/bin/repo.sh"
    [[ "$(find "$(repo_dir)" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort | xargs)" == "dists gpg.key pool" ]]
}

# --- paths with spaces ------------------------------------------------------------

@test "works with spaces in TMPDIR and scan-dir (signed)" {
    export SIGNING_KEY="${PLAIN_KEY}" TMPDIR="${BATS_TEST_TMPDIR}/tmp with space" SCAN_DIR="${BATS_TEST_TMPDIR}/scan with space"
    mkdir -p "${TMPDIR}" "${SCAN_DIR}"
    cd "${SCAN_DIR}"
    make_deb hello 1.0 amd64 "${SCAN_DIR}/sub dir"
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    [[ "${dir}" == "${TMPDIR}/"* ]]
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    packages="${dir}/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    assert_package "${packages}" testrepo-keyring
}

@test "works with spaces in an existing state and missing pool files" {
    export ALLOW_UNSIGNED="true" TMPDIR="${BATS_TEST_TMPDIR}/tmp with space" SCAN_DIR="${BATS_TEST_TMPDIR}/scan with space"
    mkdir -p "${TMPDIR}" "${SCAN_DIR}/.repo/testrepo/conf"
    cd "${SCAN_DIR}"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\n' >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb gone 1.0 amd64 "${BATS_TEST_TMPDIR}/old"
    reprepro -b "${SCAN_DIR}/.repo/testrepo" includedeb testrepo "${BATS_TEST_TMPDIR}/old/gone_1.0_amd64.deb"
    rm -r "${SCAN_DIR}/.repo/testrepo/pool"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    refute_package "${packages}" gone
}

# --- section / priority ---------------------------------------------------------

# field value of a package stanza: stanza_field <Packages/Sources file> <name> <field>
stanza_field() {
    awk -v pkg="$2" -v field="$3" '
        /^Package: / { in_pkg = ($2 == pkg) }
        in_pkg && index($0, field ": ") == 1 { print substr($0, length(field) + 3); exit }
    ' "$1"
}

@test "rejects a package without section/priority when no fallback is set" {
    export ALLOW_UNSIGNED="true"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    make_deb hello 1.0 amd64
    run ! "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"No section given for 'bare'"* ]]
}

@test "section/priority fill missing fields" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "utils" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "extra" ]]
}

@test "section/priority only fill the missing field" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    make_deb nosection 1.0 amd64 "${SCAN_DIR}" "Priority: important"
    make_deb nopriority 1.0 amd64 "${SCAN_DIR}" "Section: games"
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" nosection Section)" == "utils" ]]
    [[ "$(stanza_field "${packages}" nosection Priority)" == "important" ]]
    [[ "$(stanza_field "${packages}" nopriority Section)" == "games" ]]
    [[ "$(stanza_field "${packages}" nopriority Priority)" == "extra" ]]
}

@test "section/priority never override a package's own values" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" hello Section)" == "misc" ]]
    [[ "$(stanza_field "${packages}" hello Priority)" == "optional" ]]
}

@test "includes a source package with section/priority" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" ARCHITECTURES="amd64 source"
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    # reprepro exports Sources gzipped only
    sources="${BATS_TEST_TMPDIR}/Sources"
    gzip -dc "${dir}/dists/testrepo/main/source/Sources.gz" >"${sources}"
    [[ -s "${sources}" ]]
    [[ "$(awk '/^Package: srcpkg$/ { p = 1 } p && /^Section: / { print $2; exit }' "${sources}")" == "utils" ]]
    [[ "$(awk '/^Package: srcpkg$/ { p = 1 } p && /^Priority: / { print $2; exit }' "${sources}")" == "extra" ]]
    [[ -f "${dir}/pool/main/s/srcpkg/srcpkg_1.0.dsc" ]]
    [[ -f "${dir}/pool/main/s/srcpkg/srcpkg_1.0.tar.gz" ]]
}

@test "keyring package defaults to section misc and priority optional" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run -0 "${ROOT}/bin/repo.sh"
    deb="$(find "$(repo_dir)/pool" -name 'testrepo-keyring_*_all.deb')"
    [[ "$(dpkg-deb -f "${deb}" Section)" == "misc" ]]
    [[ "$(dpkg-deb -f "${deb}" Priority)" == "optional" ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" testrepo-keyring Section)" == "misc" ]]
}

@test "keyring package uses section/priority" {
    export SIGNING_KEY="${PLAIN_KEY}" SECTION="admin" PRIORITY="important"
    run -0 "${ROOT}/bin/repo.sh"
    deb="$(find "$(repo_dir)/pool" -name 'testrepo-keyring_*_all.deb')"
    [[ "$(dpkg-deb -f "${deb}" Section)" == "admin" ]]
    [[ "$(dpkg-deb -f "${deb}" Priority)" == "important" ]]
}

@test "rejects a source package without section/priority" {
    export ALLOW_UNSIGNED="true" ARCHITECTURES="amd64 source"
    make_dsc srcpkg 1.0
    run ! "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"No section and no priority for 'srcpkg'"* ]]
}

@test "section/priority never override the override file" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" OVERRIDE="${BATS_TEST_TMPDIR}/override.testrepo"
    printf 'bare Section games\n' >"${OVERRIDE}"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "games" ]]
    # not set by the override file, so the input fills it
    [[ "$(stanza_field "${packages}" bare Priority)" == "extra" ]]
}

@test "section/priority respect override file patterns like reprepro" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" OVERRIDE="${BATS_TEST_TMPDIR}/override.testrepo"
    # first matching pattern wins, explicit entries disable patterns for that package
    printf '# comment\nb* Priority important\nba* Section games\nboth Section admin\n' >"${OVERRIDE}"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    make_deb both 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "utils" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "important" ]]
    [[ "$(stanza_field "${packages}" both Section)" == "admin" ]]
    [[ "$(stanza_field "${packages}" both Priority)" == "extra" ]]
}

@test "section/priority respect an override file of an existing config" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: other\nComponents: main\nArchitectures: amd64\n\nCodename: testrepo\nComponents: main\nArchitectures: amd64\ndeboverride: my-override\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    printf 'bare Section games\nbare Priority important\n' >"${SCAN_DIR}/.repo/testrepo/conf/my-override"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "games" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "important" ]]
}

@test "section/priority respect an override file after a whitespace-only line (like reprepro)" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\nDebOverride: my-override\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    printf 'bare Section games\nbare Priority important\n' >"${SCAN_DIR}/.repo/testrepo/conf/my-override"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "games" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "important" ]]
}

@test "section/priority respect an override file with comments and continuation lines (like reprepro)" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename:\n testrepo # c\nComponents: main\nArchitectures: amd64\nDebOverride: # c\n my-override # c\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    printf 'bare Section games\nbare Priority important\n' >"${SCAN_DIR}/.repo/testrepo/conf/my-override"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "games" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "important" ]]
}

@test "section/priority never override what reprepro finds for a source package" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" ARCHITECTURES="amd64 source"
    make_dsc srcpkg 1.0 "${SCAN_DIR}" "Section: games
Priority: important"
    run -0 "${ROOT}/bin/repo.sh"
    sources="${BATS_TEST_TMPDIR}/Sources"
    gzip -dc "$(repo_dir)/dists/testrepo/main/source/Sources.gz" >"${sources}"
    [[ "$(stanza_field "${sources}" srcpkg Section)" == "games" ]]
    [[ "$(stanza_field "${sources}" srcpkg Priority)" == "important" ]]
}

@test "section/priority fill fields the override file sets with wrong case (reprepro ignores those)" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" OVERRIDE="${BATS_TEST_TMPDIR}/override.testrepo"
    printf '# section in a comment\nbare section games\nbare PRIORITY important\n' >"${OVERRIDE}"
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(stanza_field "${packages}" bare Section)" == "utils" ]]
    [[ "$(stanza_field "${packages}" bare Priority)" == "extra" ]]
    # likely typos are reported
    [[ "${output}" == *"::warning title=Override field ignored::"*"2: bare section games"* ]]
    [[ "${output}" == *"::warning title=Override field ignored::"*"3: bare PRIORITY important"* ]]
    [[ "${output}" != *"1: # section"* ]]
}

@test "section/priority respect override files referenced with +b/, +o/, +c/, ./ and ~/" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf/distributions" "${SCAN_DIR}/.repo/testrepo/overrides" \
        "${SCAN_DIR}/.repo/testrepo/conf/ov" "${SCAN_DIR}/.repo/testrepo/outdir-ov" "${SCAN_DIR}/ovwd"
    local codename prefix codenames=(one two four five)
    # ~/ only with a native reprepro: the containerized one has its own home,
    # and a changed HOME would move the rootless podman image store into the test dir
    if [[ "$(command -v reprepro)" != "${BATS_TEST_TMPDIR}/bin/reprepro" ]]; then
        export HOME="${BATS_TEST_TMPDIR}/home"
        mkdir -p "${HOME}"
        codenames+=(three)
    fi
    for codename in "${codenames[@]}"; do
        case "${codename}" in
        one) prefix="+b/overrides" ;;
        two) prefix="+c/ov" ;;
        three) prefix="~" ;;
        four) prefix="+o/outdir-ov" ;;
        # relative to the working directory, which is scan-dir here
        five) prefix="./ovwd" ;;
        esac
        printf 'Codename: %s\nComponents: main\nArchitectures: amd64\nDebOverride: %s/override.%s\n' "${codename}" "${prefix}" "${codename}" \
            >"${SCAN_DIR}/.repo/testrepo/conf/distributions/${codename}.conf"
    done
    printf 'bare Section games\nbare Priority important\n' | tee \
        "${SCAN_DIR}/.repo/testrepo/overrides/override.one" \
        "${SCAN_DIR}/.repo/testrepo/conf/ov/override.two" \
        "${SCAN_DIR}/.repo/testrepo/outdir-ov/override.four" \
        "${SCAN_DIR}/ovwd/override.five" >/dev/null
    if [[ " ${codenames[*]} " == *" three "* ]]; then
        cp "${SCAN_DIR}/.repo/testrepo/overrides/override.one" "${HOME}/override.three"
    fi
    make_deb bare 1.0 amd64 "${SCAN_DIR}" ""
    for codename in "${codenames[@]}"; do
        export CODENAME="${codename}"
        : >"${GITHUB_OUTPUT}"
        run -0 "${ROOT}/bin/repo.sh"
        packages="$(repo_dir)/dists/${codename}/main/binary-amd64/Packages"
        [[ "$(stanza_field "${packages}" bare Section)" == "games" ]]
        [[ "$(stanza_field "${packages}" bare Priority)" == "important" ]]
    done
}

@test "section/priority only fill the field reprepro misses for a source package" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" ARCHITECTURES="amd64 source"
    make_dsc srcpkg 1.0 "${SCAN_DIR}" "Section: games"
    run -0 "${ROOT}/bin/repo.sh"
    sources="${BATS_TEST_TMPDIR}/Sources"
    gzip -dc "$(repo_dir)/dists/testrepo/main/source/Sources.gz" >"${sources}"
    [[ "$(stanza_field "${sources}" srcpkg Section)" == "games" ]]
    [[ "$(stanza_field "${sources}" srcpkg Priority)" == "extra" ]]
}

@test "section/priority never override a DscOverride file" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64 source\nDscOverride: dsc-override\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    printf 'srcpkg Section admin\nsrcpkg Priority important\n' >"${SCAN_DIR}/.repo/testrepo/conf/dsc-override"
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    sources="${BATS_TEST_TMPDIR}/Sources"
    gzip -dc "$(repo_dir)/dists/testrepo/main/source/Sources.gz" >"${sources}"
    [[ "$(stanza_field "${sources}" srcpkg Section)" == "admin" ]]
    [[ "$(stanza_field "${sources}" srcpkg Priority)" == "important" ]]
}

@test "ignores packages in the former default import dir" {
    export ALLOW_UNSIGNED="true" RUNNER_TEMP="${BATS_TEST_TMPDIR}/runner"
    make_deb stale 1.0 amd64 "${RUNNER_TEMP}/apt-repo-action-import"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" hello
    refute_package "${packages}" stale
}

# --- keyring version ----------------------------------------------------------------

# run bin/repo.sh with a fresh output, keyring_deb then points to the published keyring package
# (bin/repo.sh uses its own fresh gnupg home), run_signed <label>
run_signed() {
    : >"${GITHUB_OUTPUT}"
    run -0 "${ROOT}/bin/repo.sh"
    # the highest version, file names do not sort like versions
    local deb
    keyring_deb=""
    while IFS= read -r deb; do
        if [[ -z "${keyring_deb}" ]] ||
            dpkg --compare-versions "$(dpkg-deb -f "${deb}" Version)" gt "$(dpkg-deb -f "${keyring_deb}" Version)"; then
            keyring_deb="${deb}"
        fi
    done < <(find "$(repo_dir)/pool" -name 'testrepo-keyring_*_all.deb')
}

@test "keyring version follows key updates (new expiry date, new subkey)" {
    # 2020-01-01 00:00:00, 2021-06-01 12:00:00, 2022-03-01 08:09:10 UTC
    dated_gpg key 1577836800 --quick-gen-key "Dated <dated@example.invalid>" ed25519 sign 20y
    fpr="$(dated_key key fingerprint)"
    local step versions=()
    for step in initial expiry subkey; do
        case "${step}" in
        expiry) dated_gpg key 1622548800 --quick-set-expire "${fpr}" 0 ;;
        subkey) dated_gpg key 1646122150 --quick-add-key "${fpr}" ed25519 sign 0 ;;
        esac
        export SIGNING_KEY
        SIGNING_KEY="$(dated_key key export-secret-keys)"
        run_signed "${step}"
        verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
        versions+=("$(dpkg-deb -f "${keyring_deb}" Version)")
        # the keyring package ships the current key material, under a stable file name
        dpkg-deb -x "${keyring_deb}" "${BATS_TEST_TMPDIR}/keyring-${step}"
        cmp "${BATS_TEST_TMPDIR}/keyring-${step}/etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg" <(dated_key key export)
    done
    [[ "${versions[0]}" == "1:2020-01-01.000000" ]]
    [[ "${versions[1]}" == "1:2021-06-01.120000" ]]
    [[ "${versions[2]}" == "1:2022-03-01.080910" ]]
    dpkg --compare-versions "${versions[1]}" gt "1:2020-01-01"
}

# imported keyring package derived from the freshly built one: same_version_keyring <metadata|keys>
same_version_keyring() {
    local built src="${BATS_TEST_TMPDIR}/same-version-keyring"
    built="$(find "${TMPDIR}" -path '*/keyring/testrepo-keyring_*.deb' | head -n1)"
    rm -rf "${src}"
    dpkg-deb -R "${built}" "${src}"
    case "$1" in
    metadata) sed -i 's/^Maintainer: .*/Maintainer: Someone Else <else@example.invalid>/' "${src}/DEBIAN/control" ;;
    keys) cat "${BATS_FILE_TMPDIR}/plain.asc" >>"${src}"/etc/apt/trusted.gpg.d/*.gpg ;;
    esac
    export IMPORT_DIR="${BATS_TEST_TMPDIR}/import"
    mkdir -p "${IMPORT_DIR}"
    dpkg-deb --root-owner-group --build "${src}" "${IMPORT_DIR}/${built##*/}" >/dev/null
}

@test "keeps a published keyring package differing only in metadata, with a notice" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    same_version_keyring metadata
    run_signed second
    [[ "${output}" == *"::notice title=Keyring package kept::"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
    cmp "${IMPORT_DIR}"/testrepo-keyring_*.deb "${keyring_deb}"
}

@test "bumps the keyring version if the published one has different keys at the same version" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    same_version_keyring keys
    published_version="$(dpkg-deb -f "${IMPORT_DIR}"/testrepo-keyring_*.deb Version)"
    run_signed second
    [[ "${output}" == *"::notice title=Keyring version bumped::"* ]]
    [[ "${output}" != *"Package not replaced"* ]]
    rebuilt_version="$(dpkg-deb -f "${keyring_deb}" Version)"
    dpkg --compare-versions "${rebuilt_version}" gt "${published_version}"
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    assert_package "${packages}" testrepo-keyring "${published_version}"
    assert_package "${packages}" testrepo-keyring "${rebuilt_version}"
}

@test "keeps the published keyring version if the keys are unchanged" {
    # e.g. a repo published with the former date-only versions: no new keyring package just for the scheme
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    same_version_keyring metadata
    deb="$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*.deb')"
    dpkg-deb -R "${deb}" "${BATS_TEST_TMPDIR}/old-scheme"
    sed -i 's/^Version: .*/Version: 1:2020-01-01/' "${BATS_TEST_TMPDIR}/old-scheme/DEBIAN/control"
    rm "${deb}"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/old-scheme" "${IMPORT_DIR}/testrepo-keyring_2020-01-01_all.deb" >/dev/null
    run_signed second
    [[ "${output}" != *"Keyring version bumped"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 1 ]]
    assert_package "${packages}" testrepo-keyring "1:2020-01-01"
}

@test "signs with all keys of signing-key, oldest first" {
    # 2021-01-01 and 2020-01-01 UTC, given newest first
    dated_gpg new 1609459200 --quick-gen-key "New <new@example.invalid>" ed25519 sign 20y
    dated_gpg old 1577836800 --quick-gen-key "Old <old@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys new old)"
    run_signed both
    dir="$(repo_dir)"
    # InRelease and Release.gpg carry a valid signature of each key
    local name
    for name in old new; do
        dated_key "${name}" export >"${BATS_TEST_TMPDIR}/${name}.gpg"
    done
    cat "${BATS_TEST_TMPDIR}/old.gpg" "${BATS_TEST_TMPDIR}/new.gpg" >"${BATS_TEST_TMPDIR}/both.gpg"
    verify_signature "${dir}" testrepo "${BATS_TEST_TMPDIR}/both.gpg"
    for name in old new; do
        gpgv --keyring "${BATS_TEST_TMPDIR}/both.gpg" --status-fd 1 "${dir}/dists/testrepo/InRelease" 2>/dev/null |
            grep -q "^\[GNUPG:\] VALIDSIG $(dated_key "${name}" fingerprint) "
        gpgv --keyring "${BATS_TEST_TMPDIR}/both.gpg" --status-fd 1 "${dir}/dists/testrepo/Release.gpg" "${dir}/dists/testrepo/Release" 2>/dev/null |
            grep -q "^\[GNUPG:\] VALIDSIG $(dated_key "${name}" fingerprint) "
    done
    [[ "$(gpg --show-keys --with-colons "${dir}/gpg.key" | awk -F: '/^fpr/ && !s[$0]++ { print $10 }' | wc -l)" -eq 2 ]]
    grep -qx "SignWith: $(dated_key old fingerprint) $(dated_key new fingerprint)" "${TMPDIR}"/tmp.*/.repo/testrepo/conf/distributions
    # one file per key, version of the newest key material
    [[ "$(dpkg-deb -f "${keyring_deb}" Version)" == "1:2021-01-01.000000" ]]
    dpkg-deb -x "${keyring_deb}" "${BATS_TEST_TMPDIR}/keyring"
    cmp "${BATS_TEST_TMPDIR}/keyring/etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg" "${BATS_TEST_TMPDIR}/old.gpg"
    cmp "${BATS_TEST_TMPDIR}/keyring/etc/apt/trusted.gpg.d/testrepo-keyring-1609459200.gpg" "${BATS_TEST_TMPDIR}/new.gpg"
}

@test "replaces a stale SignWith of an existing config" {
    export SIGNING_KEY="${PLAIN_KEY}"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    echo "stale" >"${SCAN_DIR}/.repo/gpg.key"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::notice title=SignWith updated::"* ]]
    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    [[ "$(head -n1 "${dir}/gpg.key")" == "-----BEGIN PGP PUBLIC KEY BLOCK-----" ]]
}

@test "a whitespace-only line does not end the stanza for SignWith (like reprepro)" {
    export SIGNING_KEY="${PLAIN_KEY}"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::notice title=SignWith updated::"* ]]
    dir="$(repo_dir)"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "fails with an expired signing key" {
    # created 2020-01-01, expired 2021
    dated_gpg expired 1577836800 --quick-gen-key "Expired <expired@example.invalid>" ed25519 sign 1y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys expired)"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Unusable signing key::Key $(dated_key expired fingerprint) is expired"* ]]
}

@test "presets the passphrase for a signing subkey" {
    # the primary key can only certify, signing needs the subkey and its passphrase
    export DATED_PASSPHRASE="${PROTECTED_PASSPHRASE}"
    dated_gpg sub 1577836800 --quick-gen-key "Sub <sub@example.invalid>" ed25519 cert 0
    dated_gpg sub 1577836801 --quick-add-key "$(dated_key sub fingerprint)" ed25519 sign 0
    export SIGNING_KEY SIGNING_KEY_PASSPHRASE="${PROTECTED_PASSPHRASE}"
    SIGNING_KEY="$(dated_keys sub)"
    unset DATED_PASSPHRASE
    run_signed sub
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "fails with a set but missing IMPORT_DIR" {
    export ALLOW_UNSIGNED="true" IMPORT_DIR="${BATS_TEST_TMPDIR}/does-not-exist"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Missing import dir::"* ]]
}

@test "signs with a fresh keyring, GNUPGHOME is neither used nor touched" {
    # 2020-01-01 00:00:00 and 2021-06-01 12:00:00 UTC
    dated_gpg key 1577836800 --quick-gen-key "Dated <dated@example.invalid>" ed25519 sign 20y
    fpr="$(dated_key key fingerprint)"
    # e.g. a persistent self-hosted runner: the environment keyring has the key with its old self-signature
    gpg --batch --quiet --import <(dated_key key export)
    dated_gpg key 1622548800 --quick-set-expire "${fpr}" 0
    export SIGNING_KEY
    SIGNING_KEY="$(dated_key key export-secret-keys)"
    before="$(gpg --with-colons --list-sigs | sha256sum)"
    socketdirs_before="$(socketdirs)"
    run -0 "${ROOT}/bin/repo.sh"
    socketdirs_after="$(socketdirs)"

    # no old signatures merged in: the keyring ships exactly the current key
    deb="$(find "$(repo_dir)/pool" -name 'testrepo-keyring_*_all.deb')"
    [[ "$(dpkg-deb -f "${deb}" Version)" == "1:2021-06-01.120000" ]]
    dpkg-deb -x "${deb}" "${BATS_TEST_TMPDIR}/keyring"
    cmp "${BATS_TEST_TMPDIR}/keyring/etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg" <(dated_key key export)
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
    # the environment keyring is unchanged and got no secret key, the temporary keyring is gone
    [[ "$(gpg --with-colons --list-sigs | sha256sum)" == "${before}" ]]
    [[ -z "$(gpg --list-secret-keys)" ]]
    [[ -z "$(find "${TMPDIR}" -type d -name gnupg)" ]]
    # nor its agent socket dir
    [[ "${socketdirs_after}" == "${socketdirs_before}" ]]
}

# agent socket dirs of non-default gnupg homes
socketdirs() {
    find "$(dirname "$(gpgconf --list-dirs socketdir)")" -mindepth 1 -maxdepth 1 -name 'd.*' 2>/dev/null | sort
}

# distributions file with a multi-line SignWith between other fields
multiline_signwith_config() {
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n FEDCBA9876543210\nComponents: main\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
}

@test "replaces a multi-line SignWith" {
    export SIGNING_KEY="${PLAIN_KEY}"
    multiline_signwith_config
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::notice title=SignWith updated::"* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64" "${dir}/dists/testrepo/Release"
    grep -qx "Components: main" "${dir}/dists/testrepo/Release"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    run ! grep -r FEDCBA9876543210 "${TMPDIR}"/tmp.*/.repo/testrepo/conf
}

@test "removes a multi-line SignWith when unsigned" {
    export ALLOW_UNSIGNED="true"
    multiline_signwith_config
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::warning title=SignWith removed::"* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64" "${dir}/dists/testrepo/Release"
    [[ ! -e "${dir}/dists/testrepo/InRelease" ]]
}

@test "removes a SignWith without key ids when unsigned" {
    export ALLOW_UNSIGNED="true"
    # the placeholder of the former template is a comment for reprepro, as are the other values
    for signwith in 'SignWith: ##SIGNING_KEY_ID##' 'SignWith:#c\n 0123456789ABCDEF' 'SignWith:\n 0123456789ABCDEF'; do
        rm -rf "${SCAN_DIR}/.repo"
        mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
        # shellcheck disable=SC2059
        printf "Codename: testrepo\nComponents: main\nArchitectures: amd64\n${signwith}\n" \
            >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
        make_deb hello 1.0 amd64
        run -0 "${ROOT}/bin/repo.sh"
        [[ "${output}" == *"::warning title=SignWith removed::"* ]]
        [[ ! -e "$(repo_dir)/dists/testrepo/InRelease" ]]
    done
}

@test "keeps a SignWith key after a comment-only first line" {
    export SIGNING_KEY="${PLAIN_KEY}"
    fpr="$(gpg --show-keys --with-colons "${BATS_FILE_TMPDIR}/plain.asc" | awk -F: '/^fpr/ { print $10; exit }')"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith:#c\n %s\n' "${fpr}" \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"title=SignWith"* ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

# two keys, then only the newer one: rotate_to_newer_key, sets bumped_version
rotate_to_newer_key() {
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    dated_gpg one 1577836800 --quick-gen-key "One <one@example.invalid>" ed25519 sign 20y
    dated_gpg two 1609459200 --quick-gen-key "Two <two@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys one two)"
    make_deb hello 1.0 amd64
    run_signed both
    reuse_state
    SIGNING_KEY="$(dated_keys two)"
    run_signed two
    [[ "${output}" == *"::notice title=Keyring version bumped::"* ]]
    bumped_version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${bumped_version}" == "1:2021-01-01.000001" ]]
}

@test "does not bump the keyring version again on a rerun" {
    rotate_to_newer_key
    reuse_state
    run_signed rerun
    [[ "${output}" != *"Keyring version bumped"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 2 ]]
    assert_package "${packages}" testrepo-keyring "${bumped_version}"
}

@test "limit 1 keeps only the bumped keyring version" {
    export LIMIT=1
    rotate_to_newer_key
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 1 ]]
    assert_package "${packages}" testrepo-keyring "${bumped_version}"
}

@test "bumps the keyring version above a published date-only version" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    same_version_keyring keys
    deb="$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*.deb')"
    dpkg-deb -R "${deb}" "${BATS_TEST_TMPDIR}/date-only"
    sed -i 's/^Version: .*/Version: 1:2030-01-01/' "${BATS_TEST_TMPDIR}/date-only/DEBIAN/control"
    rm "${deb}"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/date-only" "${IMPORT_DIR}/testrepo-keyring_2030-01-01_all.deb" >/dev/null
    run_signed second
    [[ "$(dpkg-deb -f "${keyring_deb}" Version)" == "1:2030-01-01.000001" ]]
}

@test "keys created in the same second get separate keyring files" {
    dated_gpg first 1577836800 --quick-gen-key "First <first@example.invalid>" ed25519 sign 20y
    dated_gpg second 1577836800 --quick-gen-key "Second <second@example.invalid>" ed25519 sign 20y
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys first second)"
    run_signed same
    mapfile -t files < <(dpkg-deb -c "${keyring_deb}" | grep -o 'testrepo-keyring-[^ ]*\.gpg$' | sort)
    [[ "${#files[@]}" -eq 2 ]]
    [[ " ${files[*]} " == *" testrepo-keyring-1577836800.gpg "* ]]
    [[ " ${files[*]} " =~ \ testrepo-keyring-1577836800-[0-9A-F]{16}\.gpg\  ]]
}

@test "fails with a revoked signing key" {
    dated_gpg revoked 1577836800 --quick-gen-key "Revoked <revoked@example.invalid>" ed25519 sign 20y
    fpr="$(dated_key revoked fingerprint)"
    # gpg creates a revocation certificate along with the key, ":" guards it against accidental import
    sed 's/^:-----BEGIN/-----BEGIN/' "${BATS_TEST_TMPDIR}/dated-revoked/openpgp-revocs.d/${fpr}.rev" |
        GNUPGHOME="${BATS_TEST_TMPDIR}/dated-revoked" gpg --batch --quiet --import 2>/dev/null
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys revoked)"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Unusable signing key::Key ${fpr} is expired, revoked or cannot sign"* ]]
}

@test "fails with a key that can only certify" {
    dated_gpg cert 1577836800 --quick-gen-key "Cert <cert@example.invalid>" ed25519 cert 0
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys cert)"
    run -1 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::error title=Unusable signing key::Key $(dated_key cert fingerprint) is expired, revoked or cannot sign"* ]]
}

@test "warns if a signing key expires within 30 days" {
    # created a year ago, expires in about 15 days
    dated_gpg soon "$(($(date +%s) - 365 * 86400))" --quick-gen-key "Soon <soon@example.invalid>" ed25519 sign 380d
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys soon)"
    run_signed soon
    [[ "${output}" == *"::warning title=Signing key expires soon::Key $(dated_key soon fingerprint) can sign until"* ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "warns if a signing subkey expires within 30 days, but not if another one lasts" {
    dated_gpg subs "$(($(date +%s) - 365 * 86400))" --quick-gen-key "Subs <subs@example.invalid>" ed25519 cert 0
    dated_gpg subs "$(($(date +%s) - 365 * 86400 + 1))" --quick-add-key "$(dated_key subs fingerprint)" ed25519 sign 380d
    export SIGNING_KEY
    SIGNING_KEY="$(dated_keys subs)"
    run_signed short
    [[ "${output}" == *"::warning title=Signing key expires soon::"* ]]
    dated_gpg subs "$(($(date +%s) - 365 * 86400 + 2))" --quick-add-key "$(dated_key subs fingerprint)" ed25519 sign 0
    SIGNING_KEY="$(dated_keys subs)"
    run_signed lasting
    [[ "${output}" != *"Signing key expires soon"* ]]
}

@test "warns if packages were imported, but no keyring package" {
    export SIGNING_KEY="${PLAIN_KEY}" IMPORT_DIR="${BATS_TEST_TMPDIR}/import"
    make_deb old 1.0 amd64 "${IMPORT_DIR}"
    run_signed filtered
    [[ "${output}" == *"::warning title=Published keyring package not imported::"* ]]
    assert_package "$(repo_dir)/dists/testrepo/main/binary-amd64/Packages" old
}

@test "a comment inside a multi-line SignWith does not end it (like reprepro)" {
    export SIGNING_KEY="${PLAIN_KEY}"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n# keep me\n FEDCBA9876543210\nComponents: main\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64" "${dir}/dists/testrepo/Release"
    grep -qx "Components: main" "${dir}/dists/testrepo/Release"
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
    conf="$(find "${TMPDIR}" -path '*/.repo/testrepo/conf/distributions')"
    run ! grep -q FEDCBA9876543210 "${conf}"
    grep -qx "# keep me" "${conf}"
}

@test "no SignWith notice for an unchanged SignWith with a comment" {
    export SIGNING_KEY="${PLAIN_KEY}"
    fpr="$(gpg --show-keys --with-colons "${BATS_FILE_TMPDIR}/plain.asc" | awk -F: '/^fpr/ { print $10; exit }')"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith: %s # current key\n' "${fpr}" \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"title=SignWith"* ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "adds SignWith to a SignWith with only a comment" {
    export SIGNING_KEY="${PLAIN_KEY}"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith: # no key yet\n' \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"::notice title=SignWith added::"* ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "signed: detected architectures, the keyring package adds none" {
    export SIGNING_KEY="${PLAIN_KEY}"
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Detected architectures: arm64"$'\n'* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: arm64" "${dir}/dists/testrepo/Release"
    assert_package "${dir}/dists/testrepo/main/binary-arm64/Packages" testrepo-keyring
    [[ ! -e "${dir}/dists/testrepo/main/binary-amd64" ]]
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "signed: appends detected architectures to an existing signed config" {
    export SIGNING_KEY="${PLAIN_KEY}"
    fpr="$(gpg --show-keys --with-colons "${BATS_FILE_TMPDIR}/plain.asc" | awk -F: '/^fpr/ { print $10; exit }')"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\nComponents: main\nArchitectures: amd64\nSignWith: %s\n' "${fpr}" \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    make_deb hello 1.0 arm64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" == *"Added arm64 to Architectures of testrepo"* ]]
    [[ "${output}" != *"title=SignWith"* ]]
    dir="$(repo_dir)"
    grep -qx "Architectures: amd64 arm64" "${dir}/dists/testrepo/Release"
    for arch in amd64 arm64; do
        assert_package "${dir}/dists/testrepo/main/binary-${arch}/Packages" hello 1.0
        assert_package "${dir}/dists/testrepo/main/binary-${arch}/Packages" testrepo-keyring
    done
    verify_signature "${dir}" testrepo "${dir}/gpg.key"
}

@test "no SignWith notice for an unchanged SignWith in a CRLF config" {
    export SIGNING_KEY="${PLAIN_KEY}"
    fpr="$(gpg --show-keys --with-colons "${BATS_FILE_TMPDIR}/plain.asc" | awk -F: '/^fpr/ { print $10; exit }')"
    mkdir -p "${SCAN_DIR}/.repo/testrepo/conf"
    printf 'Codename: testrepo\r\nComponents: main\r\nArchitectures: amd64\r\nSignWith: %s\r\n' "${fpr}" \
        >"${SCAN_DIR}/.repo/testrepo/conf/distributions"
    make_deb hello 1.0 amd64
    run -0 "${ROOT}/bin/repo.sh"
    [[ "${output}" != *"title=SignWith"* ]]
    verify_signature "$(repo_dir)" testrepo "$(repo_dir)/gpg.key"
}

@test "skips a source package already present in an existing repo db" {
    export ALLOW_UNSIGNED="true" SECTION="utils" PRIORITY="extra" ARCHITECTURES="amd64 source"
    make_dsc srcpkg 1.0
    run -0 "${ROOT}/bin/repo.sh"
    reuse_state
    run -0 "${ROOT}/bin/repo.sh"
    grep -F "Checking for package srcpkg 1.0 (source)" <<<"${output}" | grep -q "OK"
    [[ "${output}" != *"Adding"* && "${output}" != *"Package not replaced"* ]]
}

@test "keyring metadata changes with an existing reprepro state are no changed package" {
    export SIGNING_KEY="${PLAIN_KEY}" FAIL_ON_CHANGED_PACKAGE="true"
    run_signed first
    reuse_state
    export MAINTAINER="Someone Else <else@example.invalid>"
    run_signed second
    [[ "${output}" == *"::notice title=Keyring package kept::"* ]]
    [[ "${output}" != *"Package not replaced"* && "${output}" != *"Changed packages"* ]]
}

# published keyring package with other keys (or same keys: metadata) and the given version:
# published_keyring_version <keys|metadata> <version>
published_keyring_version() {
    same_version_keyring "$1"
    local deb
    deb="$(find "${IMPORT_DIR}" -name 'testrepo-keyring_*.deb')"
    rm -rf "${BATS_TEST_TMPDIR}/version-scheme"
    dpkg-deb -R "${deb}" "${BATS_TEST_TMPDIR}/version-scheme"
    sed -i "s/^Version: .*/Version: $2/" "${BATS_TEST_TMPDIR}/version-scheme/DEBIAN/control"
    rm "${deb}"
    dpkg-deb --root-owner-group --build "${BATS_TEST_TMPDIR}/version-scheme" "${IMPORT_DIR}/testrepo-keyring_published_all.deb" >/dev/null
}

@test "raises the keyring epoch above a published version in another format" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    # sorts above any epoch 2 version in our format
    published_keyring_version keys "2:9999"
    run_signed second
    [[ "${output}" == *"::notice title=Keyring epoch raised::"* ]]
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${version}" =~ ^3:[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{6}$ ]]
    dpkg --compare-versions "${version}" gt "2:9999"
}

@test "stays in a higher published epoch if that is enough" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    published_keyring_version keys "2:1"
    run_signed second
    [[ "${output}" != *"Keyring epoch raised"* ]]
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${version}" =~ ^2:[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{6}$ ]]
    dpkg --compare-versions "${version}" gt "2:1"
}

@test "bumps within a higher published epoch in our format" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    published_keyring_version keys "3:2099-01-01.000000"
    run_signed second
    [[ "$(dpkg-deb -f "${keyring_deb}" Version)" == "3:2099-01-01.000001" ]]
}

@test "keeps a higher published epoch if the keys are unchanged" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    published_keyring_version metadata "3:2030-01-01"
    run_signed second
    [[ "${output}" != *"Keyring version bumped"* && "${output}" != *"Keyring epoch raised"* ]]
    packages="$(repo_dir)/dists/testrepo/main/binary-amd64/Packages"
    [[ "$(grep -c '^Package: testrepo-keyring$' "${packages}")" -eq 1 ]]
    assert_package "${packages}" testrepo-keyring "3:2030-01-01"
}

@test "avoids a keyring version used in another epoch (pool file names have no epoch)" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    built="$(find "${TMPDIR}" -path '*/keyring/testrepo-keyring_*.deb' | head -n1)"
    built_version="$(dpkg-deb -f "${built}" Version)"
    # same keys, but a higher version in another format, next to the former 1:<version>
    published_keyring_version metadata "2:9999"
    cp "${built}" "${IMPORT_DIR}/"
    run_signed second
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${version}" == 3:* ]]
    [[ "${version#3:}" != "${built_version#1:}" ]]
    dpkg --compare-versions "${version}" gt "2:9999"
    # the notice shows the version actually built
    [[ "${output}" == *"::notice title=Keyring epoch raised::"*", using ${version}."* ]]
}

@test "a published epoch 0 keyring with the computed version gets a new epoch 1 version and pool file" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    built="$(find "${TMPDIR}" -path '*/keyring/testrepo-keyring_*.deb' | head -n1)"
    built_version="$(dpkg-deb -f "${built}" Version)"
    published_keyring_version metadata "0:${built_version#1:}"
    run_signed second
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${version}" == 1:* && "${version#1:}" != "${built_version#1:}" ]]
    dpkg --compare-versions "${version}" gt "${built_version#1:}"
}

@test "treats a published keyring version with an impossible date as another format" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    # same keys: the published version would be kept, which needs its time
    published_keyring_version metadata "1:2021-02-30"
    run_signed second
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    dpkg --compare-versions "${version}" gt "1:2021-02-30"
}

@test "does not keep a published keyring version in epoch 0" {
    export SIGNING_KEY="${PLAIN_KEY}"
    run_signed first
    published_keyring_version metadata "0:2020-01-01"
    run_signed second
    version="$(dpkg-deb -f "${keyring_deb}" Version)"
    [[ "${version}" == 1:* ]]
    dpkg --compare-versions "${version}" gt "0:2020-01-01"
}
