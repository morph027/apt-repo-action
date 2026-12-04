# shellcheck shell=bash
# Shared helpers for the bats test suite.

bats_require_minimum_version 1.5.0

ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/.." && pwd)"
export ROOT

# skip the test if one of the given commands is unavailable
require() {
    local cmd
    for cmd in "$@"; do
        command -v "${cmd}" >/dev/null 2>&1 || skip "${cmd} not installed"
    done
}

# isolated environment for every test: own gnupg home, temp dirs and GitHub env
common_setup() {
    # tools missing on the host: use the containerized ones via rootless podman
    if command -v podman >/dev/null 2>&1; then
        local tool
        mkdir -p "${BATS_TEST_TMPDIR}/bin"
        for tool in reprepro apt-get; do
            if ! command -v "${tool}" >/dev/null 2>&1; then
                ln -s "${ROOT}/tests/bin/container-tool" "${BATS_TEST_TMPDIR}/bin/${tool}"
            fi
        done
        PATH="${BATS_TEST_TMPDIR}/bin:${PATH}"
    fi
    require reprepro gpg gpgconf dpkg-deb nfpm

    # non-default GNUPGHOME gets its own agent socket, never touches the user's agent/keyring
    export GNUPGHOME="${BATS_TEST_TMPDIR}/gnupg"
    install -d -m 700 "${GNUPGHOME}"
    # never pop up a pinentry, a missing passphrase has to fail
    echo "pinentry-program $(command -v false)" >"${GNUPGHOME}/gpg-agent.conf"

    # the action honors TMPDIR (temporary dirs), keeps repo output inside the test dir
    export TMPDIR="${BATS_TEST_TMPDIR}/tmp"
    mkdir -p "${TMPDIR}"

    export GITHUB_OUTPUT="${BATS_TEST_TMPDIR}/github_output"
    : >"${GITHUB_OUTPUT}"
    export GITHUB_REPOSITORY_OWNER="test-owner"
    export GITHUB_SERVER_URL="https://github.com"
    export GITHUB_REPOSITORY="test-owner/test-repo"

    export REPO_NAME="testrepo"
    export SIGNING_KEY="" SIGNING_KEY_PASSPHRASE="" ALLOW_UNSIGNED="" OVERRIDE=""
    unset SCAN_DIR KEYRING_NAME ORIGIN SUITE LABEL CODENAME COMPONENTS ARCHITECTURES SECTION PRIORITY LIMIT MAINTAINER HOMEPAGE FAIL_ON_CHANGED_PACKAGE PUBLISHED_URL IMPORT_FROM_REPO
    NFPM="$(command -v nfpm)"
    export NFPM

    export SCAN_DIR="${BATS_TEST_TMPDIR}/scan"
    mkdir -p "${SCAN_DIR}"
    # set by run_import (dir output of bin/import.sh) like the action does, never inherited
    unset IMPORT_DIR RUNNER_TEMP
    cd "${SCAN_DIR}" || return 1
}

common_teardown() {
    gpgconf --kill all >/dev/null 2>&1 || true
    cleanup_gnupg_homes "${BATS_TEST_TMPDIR}"
}

# stop the agents of all gnupg homes below a dir and remove their socket dirs (/run/user/<uid>/gnupg/d.*),
# every gpg call on a non-default home creates one
cleanup_gnupg_homes() {
    local home
    while IFS= read -r home; do
        GNUPGHOME="${home}" gpgconf --kill all >/dev/null 2>&1 || true
        GNUPGHOME="${home}" gpgconf --remove-socketdir >/dev/null 2>&1 || true
    done < <(find "$1" \( -name pubring.kbx -o -name trustdb.gpg -o -name gpg-agent.conf \) -printf '%h\n' 2>/dev/null | sort -u)
}

# generate a signing key once per file: gen_key <name> [passphrase]
# writes the armored secret key to ${BATS_FILE_TMPDIR}/<name>.asc
gen_key() {
    local name="$1" passphrase="${2:-}" home="${BATS_FILE_TMPDIR}/keygen-$1"
    install -d -m 700 "${home}"
    # passphrase via stdin, it may start with a dash
    printf '%s' "${passphrase}" | GNUPGHOME="${home}" gpg --batch --quiet --pinentry-mode loopback --passphrase-fd 0 \
        --quick-gen-key "Test ${name} <${name}@example.invalid>" ed25519 sign never
    printf '%s' "${passphrase}" | GNUPGHOME="${home}" gpg --batch --quiet --pinentry-mode loopback --passphrase-fd 0 \
        --armor --export-secret-keys >"${BATS_FILE_TMPDIR}/${name}.asc"
    GNUPGHOME="${home}" gpgconf --kill all
}

# key with fixed timestamps (frozen faked system time) for keyring version tests, passphrase from
# DATED_PASSPHRASE (default: none). dated_gpg <name> <epoch> <gpg args...>, key home ${BATS_TEST_TMPDIR}/dated-<name>
dated_gpg() {
    local name="$1" epoch="$2" home="${BATS_TEST_TMPDIR}/dated-$1"
    shift 2
    install -d -m 700 "${home}"
    printf '%s' "${DATED_PASSPHRASE:-}" | GNUPGHOME="${home}" gpg --batch --quiet --pinentry-mode loopback --passphrase-fd 0 \
        --faked-system-time "${epoch}!" "$@" 2>/dev/null
    GNUPGHOME="${home}" gpgconf --kill all
}

# dated_key <name> <export|export-secret-keys|fingerprint|created>
dated_key() {
    local home="${BATS_TEST_TMPDIR}/dated-$1"
    case "$2" in
    fingerprint) GNUPGHOME="${home}" gpg --with-colons --list-keys | awk -F: '/^fpr/ { print $10; exit }' ;;
    created) GNUPGHOME="${home}" gpg --with-colons --list-keys | awk -F: '/^pub/ { print $6; exit }' ;;
    export) GNUPGHOME="${home}" gpg --export ;;
    export-secret-keys)
        printf '%s' "${DATED_PASSPHRASE:-}" |
            GNUPGHOME="${home}" gpg --batch --pinentry-mode loopback --passphrase-fd 0 --armor --export-secret-keys
        ;;
    esac
}

# signing-key secret with several keys: dated_keys <name>...
dated_keys() {
    local name
    for name in "$@"; do
        dated_key "${name}" export-secret-keys
    done
}

# build a minimal binary package: make_deb <name> <version> <arch> [dest dir] [extra control fields]
# extra control fields default to Section and Priority, pass "" for a package without both
make_deb() {
    local name="$1" version="$2" arch="$3" dest="${4:-${SCAN_DIR}}"
    local fields="Section: misc
Priority: optional"
    if [[ "$#" -ge 5 ]]; then
        fields="$5"
    fi
    local build="${BATS_TEST_TMPDIR}/build/${name}_${version}_${arch}"
    mkdir -p "${build}/DEBIAN" "${build}/usr/share/doc/${name}" "${dest}"
    {
        cat <<EOF
Package: ${name}
Version: ${version}
Architecture: ${arch}
Maintainer: Test <test@example.invalid>
Description: ${name} test package
EOF
        if [[ -n "${fields}" ]]; then
            echo "${fields}"
        fi
    } >"${build}/DEBIAN/control"
    echo "${name} ${version}" >"${build}/usr/share/doc/${name}/README"
    dpkg-deb --root-owner-group --build "${build}" "${dest}/${name}_${version}_${arch}.deb" >/dev/null
}

# build a minimal native source package (.dsc + .tar.gz) without dpkg-source:
# make_dsc <name> <version> [dest dir] [extra fields of the source stanza in debian/control]
# like every .dsc it carries no Section/Priority, its debian/control only has the given extra fields
make_dsc() {
    local name="$1" version="$2" dest="${3:-${SCAN_DIR}}" fields="${4:-}"
    local build="${BATS_TEST_TMPDIR}/build/${name}-${version}" tarball="${name}_${version}.tar.gz"
    mkdir -p "${build}/debian/source" "${dest}"
    {
        echo "Source: ${name}"
        if [[ -n "${fields}" ]]; then
            echo "${fields}"
        fi
        printf 'Maintainer: Test <test@example.invalid>\n\nPackage: %s\nArchitecture: all\nDescription: %s test package\n' "${name}" "${name}"
    } >"${build}/debian/control"
    printf '%s (%s) unstable; urgency=medium\n\n  * test\n\n -- Test <test@example.invalid>  Tue, 01 Dec 2026 00:00:00 +0000\n' \
        "${name}" "${version}" >"${build}/debian/changelog"
    echo "3.0 (native)" >"${build}/debian/source/format"
    tar -C "${build}/.." -czf "${dest}/${tarball}" "${name}-${version}"
    local size md5 sha256
    size="$(stat -c %s "${dest}/${tarball}")"
    md5="$(md5sum "${dest}/${tarball}" | cut -d' ' -f1)"
    sha256="$(sha256sum "${dest}/${tarball}" | cut -d' ' -f1)"
    cat >"${dest}/${name}_${version}.dsc" <<EOF
Format: 3.0 (native)
Source: ${name}
Binary: ${name}
Architecture: all
Version: ${version}
Maintainer: Test <test@example.invalid>
Checksums-Sha256:
 ${sha256} ${size} ${tarball}
Files:
 ${md5} ${size} ${tarball}
EOF
}

# value of a key from GITHUB_OUTPUT
gh_output() {
    grep "^$1=" "${GITHUB_OUTPUT}" | tail -n1 | cut -d= -f2-
}

# run bin/import.sh like the action: run_import [run options like -0]
# its dir output is exported as IMPORT_DIR for the following bin/repo.sh run
run_import() {
    local import_output="${BATS_TEST_TMPDIR}/import_output"
    : >"${import_output}"
    run "$@" env GITHUB_OUTPUT="${import_output}" "${ROOT}/bin/import.sh"
    IMPORT_DIR="$(grep '^dir=' "${import_output}" | cut -d= -f2-)"
    export IMPORT_DIR
}

# repo output dir of the last bin/repo.sh run
repo_dir() {
    gh_output dir
}

# use the reprepro state (.repo) of the last bin/repo.sh run as scan-dir/.repo for the next run
reuse_state() {
    local state
    state="$(find "${TMPDIR}" -mindepth 2 -maxdepth 2 -type d -name .repo -printf '%T@ %p\n' | sort -n | tail -n1 | cut -d' ' -f2-)"
    [[ -d "${state}" ]] || {
        echo "no reprepro state found in ${TMPDIR}"
        return 1
    }
    rm -rf "${SCAN_DIR}/.repo"
    cp -R "${state}" "${SCAN_DIR}/.repo"
    : >"${GITHUB_OUTPUT}"
}

# private apt client root, needs no root privileges and leaves the host apt config untouched
# (files referenced by the apt config, e.g. signed-by keys, have to live below ${APT_ROOT})
# apt_setup <sources.list line>
apt_setup() {
    require apt-get
    APT_ROOT="${BATS_TEST_TMPDIR}/apt"
    mkdir -p "${APT_ROOT}"/etc/apt/{trusted.gpg.d,sources.list.d,preferences.d,apt.conf.d} \
        "${APT_ROOT}"/var/lib/apt/lists/partial "${APT_ROOT}"/var/cache/apt/archives/partial \
        "${APT_ROOT}"/var/lib/dpkg "${APT_ROOT}/download"
    : >"${APT_ROOT}/var/lib/dpkg/status"
    echo "$1" >"${APT_ROOT}/etc/apt/sources.list"
}

# apt-get against the private root, downloads go to ${APT_ROOT}/download
apt_client() {
    (
        cd "${APT_ROOT}/download" || exit 1
        apt-get -q \
            -o Dir="${APT_ROOT}" \
            -o Dir::State::status="${APT_ROOT}/var/lib/dpkg/status" \
            -o Debug::NoLocking=1 \
            -o APT::Sandbox::User="$(id -un)" \
            -o APT::Architecture=amd64 \
            -o APT::Update::Error-Mode=any \
            "$@"
    )
}

# verify InRelease and Release.gpg of a distribution against an armored or binary public key
# verify_signature <repo dir> <codename> <key file>
verify_signature() {
    local dir="$1" codename="$2" key="$3" keyring="${BATS_TEST_TMPDIR}/verify-keyring.gpg"
    gpg --dearmor <"${key}" >"${keyring}" 2>/dev/null || cp "${key}" "${keyring}"
    gpgv --keyring "${keyring}" "${dir}/dists/${codename}/InRelease"
    gpgv --keyring "${keyring}" "${dir}/dists/${codename}/Release.gpg" "${dir}/dists/${codename}/Release"
}

# assert that a package is listed in a Packages index: assert_package <Packages file> <name> [version]
assert_package() {
    grep -q "^Package: $2$" "$1" || {
        echo "package $2 not found in $1"
        return 1
    }
    if [[ -n "${3:-}" ]]; then
        grep -A10 "^Package: $2$" "$1" | grep -q "^Version: $3$" || {
            echo "package $2 version $3 not found in $1"
            return 1
        }
    fi
}

refute_package() {
    if grep -q "^Package: $2$" "$1" 2>/dev/null; then
        echo "package $2 unexpectedly found in $1"
        return 1
    fi
}

# refute_package_version <Packages file> <name> <version>
refute_package_version() {
    if grep -A10 "^Package: $2$" "$1" 2>/dev/null | grep -q "^Version: $3$"; then
        echo "package $2 version $3 unexpectedly found in $1"
        return 1
    fi
}

# serve a directory via http in the background: serve_dir <dir>, sets HTTP_PORT
serve_dir() {
    require python3 curl
    HTTP_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export HTTP_PORT
    # close fd 3, otherwise bats waits for the background process
    python3 -m http.server --bind 127.0.0.1 --directory "$1" "${HTTP_PORT}" >"${BATS_TEST_TMPDIR}/http.log" 2>&1 3>&- &
    echo "$!" >"${BATS_TEST_TMPDIR}/http.pid"
    local _
    for _ in $(seq 50); do
        curl -fs -o /dev/null "http://127.0.0.1:${HTTP_PORT}/" && return 0
        sleep 0.1
    done
    echo "http server did not start"
    return 1
}

stop_server() {
    local pid
    for pid in "${BATS_TEST_TMPDIR}"/*.pid; do
        if [[ -f "${pid}" ]]; then
            kill "$(cat "${pid}")" 2>/dev/null || true
        fi
    done
}

# redirect every request to another local port: serve_redirect <target port>, sets REDIRECT_PORT
serve_redirect() {
    require python3 curl
    REDIRECT_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    export REDIRECT_PORT
    cat >"${BATS_TEST_TMPDIR}/redirect.py" <<'EOF'
import http.server
import sys

target = sys.argv[2]


class Redirect(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(301)
        self.send_header("Location", "http://127.0.0.1:" + target + self.path)
        self.end_headers()


http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Redirect).serve_forever()
EOF
    python3 "${BATS_TEST_TMPDIR}/redirect.py" "${REDIRECT_PORT}" "$1" >"${BATS_TEST_TMPDIR}/redirect.log" 2>&1 3>&- &
    echo "$!" >"${BATS_TEST_TMPDIR}/redirect.pid"
    local _
    for _ in $(seq 50); do
        curl -s -o /dev/null "http://127.0.0.1:${REDIRECT_PORT}/" && return 0
        sleep 0.1
    done
    echo "redirect server did not start"
    return 1
}
