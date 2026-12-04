#!/bin/bash

set -e

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmpdir="$(mktemp -d)"
repodir="$(mktemp -d)"

set -u
# shellcheck disable=SC2153
repo_name="${REPO_NAME}"
set +u
scan_dir="${SCAN_DIR:-${PWD}}"
# packages imported by import.sh (its dir output), only read, kept apart from scan-dir
import_dir="${IMPORT_DIR:-}"
keyring_name="${KEYRING_NAME:-${repo_name}}-keyring"
origin="${ORIGIN:-${repo_name}}"
suite="${SUITE:-${repo_name}}"
label="${LABEL:-${repo_name}}"
codename="${CODENAME:-${repo_name}}"
components="${COMPONENTS:-main}"
# empty: detected from the packages (see detect_architectures)
architectures="${ARCHITECTURES:-}"
# fallbacks for packages without Section/Priority (reprepro refuses those)
section="${SECTION:-}"
priority="${PRIORITY:-}"
limit="${LIMIT:-0}"
maintainer="${MAINTAINER:-apt-repo-action@${GITHUB_REPOSITORY_OWNER}}"
homepage="${HOMEPAGE:-${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}}"
# shellcheck disable=SC2153
override="${OVERRIDE}"
nfpm="${NFPM:-/tmp/nfpm}"
# multiple components are declared in the distribution, packages are added to the first one
read -r -a components_list <<<"${components}"
if [[ "${#components_list[@]}" -eq 0 ]]; then
    components_list=(main)
fi
components="${components_list[*]}"
component="${components_list[0]}"
# arrays, so paths with spaces survive
reprepro_basedir=(reprepro -b "${tmpdir}/.repo/${repo_name}")
reprepro=("${reprepro_basedir[@]}" -C "${component}")

if [[ ! -d "${scan_dir}" ]]; then
    echo "::error title=Missing scan-dir::scan-dir ${scan_dir} does not exist."
    exit 1
fi
# a set but missing import dir means broken wiring, the old packages would silently drop out of the repo
if [[ -n "${import_dir}" && ! -d "${import_dir}" ]]; then
    echo "::error title=Missing import dir::IMPORT_DIR ${import_dir} does not exist."
    exit 1
fi

signing_enabled=""
fingerprints=()
# fail instead of keeping the published copy if a package differs from the published one with the same name/version/arch
fail_on_changed_package="${FAIL_ON_CHANGED_PACKAGE:-false}"
changed_packages=0

# a package differs from the published (or first found) one with the same name/version/arch, which is kept:
# clients would get hash sum mismatches if the pool file changed under the same name. changed_package <kept> <ignored>
changed_package() {
    changed_packages=$((changed_packages + 1))
    local level="warning"
    if [[ "${fail_on_changed_package,,}" == "true" ]]; then
        level="error"
    fi
    echo "::${level} title=Package not replaced::${package_name} ${package_version} (${package_arch}): $(package_origin "$2") differs from $(package_origin "$1"), which is kept. Bump the version to publish a changed package."
}

# the rebuilt keyring package only differs in package metadata (maintainer, homepage, section, priority, nfpm version)
# from the published one with the same version and the same keys
keyring_kept_notice() {
    echo "::notice title=Keyring package kept::The rebuilt ${package##*/} only differs in package metadata from the published one with the same version, keeping the published one. Metadata changes are published with the next key update."
}

# human readable origin of a package file: package_origin <path>
package_origin() {
    case "$1" in
    "${import_dir:-/nonexistent}"/*) echo "the published copy (imported)" ;;
    "${published_dir}"/*) echo "the published copy (${published_url})" ;;
    "${tmpdir}/.repo/"*) echo "the published copy (reprepro state in scan-dir/.repo)" ;;
    "${tmpdir}/keyring/"*) echo "the rebuilt keyring package" ;;
    "${scan_dir%/}"/*) echo "${1#"${scan_dir%/}"/} in scan-dir" ;;
    *) echo "${1##*/}" ;;
    esac
}

# .deb/.dsc files below a dir (none for an empty or missing dir), sorted
find_packages() {
    if [[ -n "$1" && -d "$1" ]]; then
        find "$1" -type f -regex '^.*\.\(deb\|dsc\)' | LC_ALL=C sort
    fi
}

# architectures of the packages below the dirs, space separated: binary architectures sorted, "source" (for .dsc)
# last, empty if none. "all" is no repository architecture (reprepro adds those packages to every architecture).
# detect_architectures <dir>...
detect_architectures() {
    local dir package arch archs=() has_source=""
    declare -A seen=()
    for dir in "$@"; do
        while IFS= read -r package; do
            [[ -n "${package}" ]] || continue
            if [[ "${package##*.}" == "dsc" ]]; then
                has_source=1
                continue
            fi
            arch="$(dpkg-deb -f "${package}" Architecture)"
            if [[ -n "${arch}" && "${arch}" != "all" ]]; then
                seen["${arch}"]=1
            fi
        done < <(find_packages "${dir}")
    done
    if [[ "${#seen[@]}" -gt 0 ]]; then
        mapfile -t archs < <(printf '%s\n' "${!seen[@]}" | LC_ALL=C sort)
    fi
    if [[ -n "${has_source}" ]]; then
        archs+=(source)
    fi
    echo "${archs[*]}"
}

# append the architectures missing in the Architectures field of the stanza of the codename, prints the added ones.
# add_architectures <distributions file> <codename> <space separated architectures>
# like reprepro: field names are case-insensitive, stanzas are separated by empty lines (a whitespace-only line is a
# continuation line), continuation lines (leading whitespace) belong to the previous field, "#" starts a comment
# anywhere in a line, "#" lines are kept and do not end a field. Codename and architectures are compared as plain
# strings, a stanza without the field gets one, added architectures go before a comment, CRLF line endings are kept.
add_architectures() {
    CODENAME="$2" ARCHS="$3" awk -v out="$1.new" '
        function trim(s) { gsub(/^[[:space:]]+|[[:space:]]+$/, "", s); return s }
        function flush(   i, k, nw, w, add, line, cr, c, pre) {
            add = ""
            if (n > 0 && trim(cn) == ENVIRON["CODENAME"]) {
                nw = split(ENVIRON["ARCHS"], w, " ")
                for (k = 1; k <= nw; k++) {
                    if (!(w[k] in have)) {
                        have[w[k]] = 1
                        add = add " " w[k]
                        print w[k]
                    }
                }
            }
            for (i = 1; i <= n; i++) {
                line = buf[i]
                if (i == archline && add != "") {
                    # before a comment and a trailing CR
                    cr = sub(/\r$/, "", line) ? "\r" : ""
                    c = index(line, "#")
                    if (c) {
                        pre = substr(line, 1, c - 1)
                        sub(/[[:space:]]+$/, "", pre)
                        line = pre add " " substr(line, c)
                    } else {
                        line = line add
                    }
                    line = line cr
                }
                print line > out
            }
            if (add != "" && !archline) print "Architectures:" add (crlf ? "\r" : "") > out
            n = 0; cn = ""; archline = 0; in_arch = 0; in_codename = 0; split("", have)
        }
        {
            raw = $0
            line = $0
            if (sub(/\r$/, "", line)) crlf = 1
        }
        line == "" { flush(); print raw > out; next }
        line ~ /^#/ { buf[++n] = raw; next }
        {
            buf[++n] = raw
            if (line ~ /^[[:space:]]/) {
                val = line
            } else {
                key = tolower(trim(substr(line, 1, index(line, ":") - 1)))
                val = index(line, ":") ? substr(line, index(line, ":") + 1) : ""
                in_arch = (key == "architectures")
                in_codename = (key == "codename")
                if (in_arch && !archline) archline = n
            }
            # like reprepro, a "#" starts a comment anywhere in a line
            sub(/#.*/, "", val)
            # the value may continue on the next lines
            if (in_codename) cn = cn " " val
            if (in_arch) {
                nv = split(val, v, " ")
                for (k = 1; k <= nv; k++) have[v[k]] = 1
            }
        }
        END { flush() }
    ' "$1" && mv "$1.new" "$1"
}

# key ids of all SignWith fields of a reprepro distributions file, one per line (incl. continuation lines)
# like reprepro, "#" lines are ignored and do not end a field, a "#" starts a comment anywhere in a line
signwith_values() {
    awk '
        { sub(/\r$/, "") }
        # an empty line ends the field, a line emptied by removing a comment does not
        /^$/ { in_signwith = 0; next }
        /^#/ { next }
        { sub(/#.*/, "") }
        /^[^[:space:]]/ { in_signwith = (tolower($0) ~ /^signwith:/); if (in_signwith) sub(/^[^:]*:/, "") }
        in_signwith { for (i = 1; i <= NF; i++) print $i }
    ' "$1" | sort -u
}

# does a reprepro distributions file have a SignWith field (with or without a value, e.g. only a comment)?
has_signwith() {
    awk '{ sub(/\r$/, "") } /^[^[:space:]#]/ && tolower($0) ~ /^signwith:/ { found = 1 } END { exit !found }' "$1"
}

# set SignWith of every stanza (empty value: remove it), set_signwith <distributions file> <key ids>
# field names are case-insensitive for reprepro, stanzas are separated by empty lines (a whitespace-only line is a
# continuation line), continuation lines (leading whitespace) belong to the previous field, "#" lines are kept and do
# not end a field
set_signwith() {
    awk -v signwith="${2:+SignWith: $2}" '
        function flush() {
            for (i = 1; i <= n; i++) print buf[i]
            if (fields && signwith != "") print signwith
            n = 0; fields = 0
        }
        /^\r?$/ { flush(); in_signwith = 0; print; next }
        /^#/ { buf[++n] = $0; next }
        /^[^[:space:]]/ { in_signwith = (tolower($0) ~ /^signwith:/) }
        in_signwith { next }
        {
            buf[++n] = $0
            fields = 1
        }
        END { flush() }
    ' "$1" >"$1.new"
    mv "$1.new" "$1"
}

# newest published keyring package (imported or in an existing reprepro state), empty if none
newest_published_keyring() {
    local deb version newest="" newest_version="" dirs=()
    for dir in "${import_dir}" "${published_keyring_dir}" "${scan_dir}/.repo/${repo_name}/pool"; do
        if [[ -n "${dir}" && -d "${dir}" ]]; then
            dirs+=("${dir}")
        fi
    done
    [[ "${#dirs[@]}" -gt 0 ]] || return 0
    while IFS= read -r -d '' deb; do
        [[ "$(dpkg-deb -f "${deb}" Package 2>/dev/null)" == "${keyring_name}" ]] || continue
        version="$(dpkg-deb -f "${deb}" Version)"
        if [[ -z "${newest}" ]] || dpkg --compare-versions "${version}" gt "${newest_version}"; then
            newest="${deb}"
            newest_version="${version}"
        fi
    done < <(find "${dirs[@]}" -type f -name "${keyring_name}_*.deb" -print0)
    echo "${newest}"
}

# does the keyring package ship exactly the key files of the dir? keyring_ships_keys <deb> <dir>
keyring_ships_keys() {
    local extracted
    extracted="$(mktemp -d "${tmpdir}/keyring-compare.XXXXXX")"
    dpkg-deb -x "$1" "${extracted}" &&
        diff -r "${extracted}/etc/apt/trusted.gpg.d" "$2" >/dev/null 2>&1
}

# do two keyring packages ship the same keys? same_keyring_keys <deb> <deb>
same_keyring_keys() {
    local extracted
    extracted="$(mktemp -d "${tmpdir}/keyring-compare.XXXXXX")"
    dpkg-deb -x "$2" "${extracted}" &&
        keyring_ships_keys "$1" "${extracted}/etc/apt/trusted.gpg.d"
}

# epoch and unix time of a keyring version <epoch>:YYYY-MM-DD[.HHMMSS], prints "<epoch> <time>",
# fails for other formats (incl. impossible dates)
keyring_version_epoch() {
    [[ "$1" =~ ^([0-9]+):([0-9]{4}-[0-9]{2}-[0-9]{2})(\.([0-9]{2})([0-9]{2})([0-9]{2}))?$ ]] || return 1
    local epoch="${BASH_REMATCH[1]}" time
    time="$(date -u -d "${BASH_REMATCH[2]} ${BASH_REMATCH[4]:-00}:${BASH_REMATCH[5]:-00}:${BASH_REMATCH[6]:-00}" +%s 2>/dev/null)" || return 1
    echo "${epoch} ${time}"
}

# is the version (without epoch) already used by a published keyring package, in any epoch?
# keyring_version_taken <version without epoch>, pool file names do not contain the epoch
keyring_version_taken() {
    local deb dir version
    for dir in "${import_dir}" "${published_keyring_dir}" "${scan_dir}/.repo/${repo_name}/pool"; do
        [[ -n "${dir}" && -d "${dir}" ]] || continue
        while IFS= read -r -d '' deb; do
            version="$(dpkg-deb -f "${deb}" Version 2>/dev/null)" || continue
            [[ "$(dpkg-deb -f "${deb}" Package 2>/dev/null)" == "${keyring_name}" && "${version#*:}" == "$1" ]] && return 0
        done < <(find "${dir}" -type f -name "${keyring_name}_*.deb" -print0)
    done
    awk -v name="${keyring_name}" -v version="$1" '$1 == name { v = $2; sub(/^[0-9]+:/, "", v); if (v == version) found = 1 } END { exit !found }' \
        "${published_index}"
}
if [[ -n "${SIGNING_KEY}" ]]; then
    signing_enabled="1"
elif [[ -n "${SIGNING_KEY_PASSPHRASE}" ]]; then
    # a passphrase without a key almost certainly means a missing/misnamed secret
    echo "::error title=Missing signing-key::signing-key-passphrase is set but signing-key is empty. Check that the signing-key secret exists and is available to this workflow run."
    exit 1
elif [[ "${ALLOW_UNSIGNED,,}" != "true" ]]; then
    # fail closed: an empty secret (typo, fork PR, Dependabot, ...) must not silently downgrade a signed repo
    echo "::error title=Missing signing-key::signing-key is empty. Provide a signing-key, or set allow-unsigned: true to explicitly publish an unsigned repository."
    exit 1
else
    echo "::warning title=Unsigned repository::No signing-key provided, so the repository will be published unsigned. Without a signature, clients cannot verify that packages are authentic and untampered, and APT will only accept the repo when explicitly marked as trusted (e.g. [trusted=yes]). Providing a signing-key is strongly recommended."
fi

# the currently published repository (e.g. the GitHub Pages base_url), to keep published packages and the keyring
# version consistent even without (full) import. Falls back to the first URL of import-from-repo-url.
published_url="${PUBLISHED_URL:-}"
if [[ -z "${published_url}" && -n "${IMPORT_FROM_REPO:-}" ]]; then
    published_url="$(grep -oE 'https?://[^[:space:]]+' <<<"${IMPORT_FROM_REPO}" | head -n1)"
fi
if [[ -n "${published_url}" && "${published_url}" != */ ]]; then
    published_url+="/"
fi
# published packages kept for this run (conflicting rebuilds, newest keyring) and the published index:
# one "<package> <version> <architecture> <sha256> <filename>" line per package
published_dir="${tmpdir}/published"
published_keyring_dir="${tmpdir}/published-keyring"
published_index="${tmpdir}/published-index"
: >"${published_index}"

# fetch_published <path below the published url> <destination>, prints the HTTP status (000 on errors,
# details in ${tmpdir}/curl.err)
fetch_published() {
    # the query string bypasses CDN caches (e.g. GitHub Pages caches for up to 10 minutes), redirects are followed
    # (e.g. github.io to a custom domain)
    local proto_redir="=http,https"
    # an https URL must not be downgraded by a redirect
    if [[ "${published_url}" == https://* ]]; then
        proto_redir="=https"
    fi
    curl -sS -L --proto-redir "${proto_redir}" --retry 2 -o "$2" -w '%{http_code}' "${published_url}$1?apt-repo-action=${RANDOM}${RANDOM}" \
        2>"${tmpdir}/curl.err" || true
}

# reason of a failed fetch_published: fetch_error <HTTP status>
fetch_error() {
    if [[ "$1" == "000" || -z "$1" ]]; then
        tail -n1 "${tmpdir}/curl.err" 2>/dev/null || true
    else
        echo "HTTP $1"
    fi
}

# download a published package (verified against the published index) to published_download:
# download_published <filename> <sha256> <dir>
download_published() {
    local code
    published_download="$3/${1##*/}"
    mkdir -p "$3"
    code="$(fetch_published "$1" "${published_download}")"
    if [[ "${code}" != "200" ]]; then
        echo "::error title=Published package unavailable::Could not download ${published_url}$1 ($(fetch_error "${code}")), it is listed in the published index."
        exit 1
    fi
    if [[ "$(sha256sum "${published_download}" | cut -d' ' -f1)" != "$2" ]]; then
        echo "::error title=Published package unavailable::${published_url}$1 does not match the SHA256 of the published index."
        exit 1
    fi
}

# is the published Release signed by one of the current signing keys? published_release_verified <Release>
# Only good signatures (GOODSIG, not REVKEYSIG/EXPKEYSIG/...) made by a currently valid signing capable key or
# subkey of signing-key count, so a revoked or expired (e.g. compromised) subkey cannot vouch for the index.
published_release_verified() {
    local code keyring="${tmpdir}/published-verify.gpg" signer
    code="$(fetch_published "dists/${codename}/Release.gpg" "$1.gpg")"
    [[ "${code}" == "200" ]] || return 1
    gpg --export "${fingerprints[@]}" >"${keyring}"
    local signing_fingerprints=()
    mapfile -t signing_fingerprints < <(gpg --with-colons --with-subkey-fingerprints --list-keys "${fingerprints[@]}" |
        awk -F: '
            $1 == "pub" || $1 == "sub" { usable = ($2 !~ /[erdi]/ && $12 ~ /s/); want = 1; next }
            $1 == "fpr" && want { if (usable) print $10; want = 0 }
        ')
    # signer of every good signature (VALIDSIG follows GOODSIG of the same signature, NEWSIG starts the next one)
    while read -r signer; do
        if [[ " ${signing_fingerprints[*]} " == *" ${signer} "* ]]; then
            return 0
        fi
    done < <(gpgv --keyring "${keyring}" --status-fd 1 "$1.gpg" "$1" 2>/dev/null | awk '
        $2 == "NEWSIG" { good = 0 }
        $2 == "GOODSIG" { good = 1 }
        $2 == "VALIDSIG" && good { print $3 }
    ')
    return 1
}

load_published_index() {
    [[ -n "${published_url}" ]] || return 0
    if ! command -v curl >/dev/null 2>&1; then
        echo "::warning title=Published repository unavailable::curl not found, published packages are not checked."
        return 0
    fi
    if [[ "${published_url}" == http://* ]]; then
        echo "::warning title=Insecure published-url::${published_url} is not HTTPS, the published index could be tampered with in transit."
    fi
    local release="${tmpdir}/published-Release" code component arch suffix path packages="${tmpdir}/published-Packages" listed sha
    code="$(fetch_published "dists/${codename}/Release" "${release}")"
    case "${code}" in
    200) ;;
    404)
        echo "::notice title=No published repository::${published_url}dists/${codename}/Release not found (e.g. first run), published packages are not checked."
        return 0
        ;;
    *)
        echo "::warning title=Published repository unavailable::Could not fetch ${published_url}dists/${codename}/Release ($(fetch_error "${code}")), published packages are not checked."
        return 0
        ;;
    esac
    # trust the index only if it is signed by a current signing key, the downloaded keyring and packages end up in
    # the new repo signed by these keys
    if [[ -n "${signing_enabled}" ]] && ! published_release_verified "${release}"; then
        echo "::warning title=Published repository not verified::${published_url}dists/${codename}/Release is not signed by any key of signing-key (e.g. previously unsigned or a key replaced without transition period), published packages are not checked: changed packages are not detected (also not with fail-on-changed-package) and the keyring version is not checked against the published one in this run."
        return 0
    fi
    local release_components release_archs
    read -r -a release_components < <(awk -F': ' '$1 == "Components" { print $2 }' "${release}") || true
    read -r -a release_archs < <(awk -F': ' '$1 == "Architectures" { print $2 }' "${release}") || true
    if [[ "${#release_components[@]}" -eq 0 || "${#release_archs[@]}" -eq 0 ]]; then
        echo "::warning title=Published repository unavailable::${published_url}dists/${codename}/Release lists no Components or Architectures, published packages are not checked."
        return 0
    fi
    for component in "${release_components[@]}"; do
        for arch in "${release_archs[@]}"; do
            [[ "${arch}" != "source" ]] || continue
            listed=""
            for suffix in "" .gz .xz; do
                path="${component}/binary-${arch}/Packages${suffix}"
                # SHA256 of the index as listed in the (verified) Release
                sha="$(awk -v path="${path}" '/^SHA256:/ { in_sha = 1; next } /^[^ ]/ { in_sha = 0 } in_sha && $3 == path { print $1; exit }' "${release}")"
                [[ -n "${sha}" ]] || continue
                listed=1
                code="$(fetch_published "dists/${codename}/${path}" "${packages}${suffix}")"
                if [[ "${code}" != "200" ]] || [[ "$(sha256sum "${packages}${suffix}" | cut -d' ' -f1)" != "${sha}" ]]; then
                    # try the next compression
                    continue
                fi
                case "${suffix}" in
                "") cat "${packages}" ;;
                .gz) gzip -dc "${packages}${suffix}" ;;
                .xz) xz -dc "${packages}${suffix}" ;;
                esac | awk '
                    # entries without any of the fields are skipped, they would shift the columns
                    function flush() { if (p != "" && v != "" && a != "" && s != "" && f != "") print p, v, a, s, f; p = v = a = s = f = "" }
                    /^Package: / { p = $2 } /^Version: / { v = $2 } /^Architecture: / { a = $2 }
                    /^SHA256: / { s = $2 } /^Filename: / { f = $2 }
                    /^[[:space:]]*$/ { flush() }
                    END { flush() }
                ' >>"${published_index}"
                listed="done"
                break
            done
            if [[ "${listed}" == "1" ]]; then
                echo "::warning title=Published repository unavailable::Could not fetch ${published_url}dists/${codename}/${component}/binary-${arch}/Packages matching the published Release, its packages are not checked."
            fi
        done
    done
    sort -u -o "${published_index}" "${published_index}"
    # the newest published keyring package, for the keyring version check. Only kept in the new repo if it ships
    # exactly the current keys (see the keyring block), it is not trusted otherwise.
    if [[ -n "${signing_enabled}" ]]; then
        local name version filename newest="" newest_version="" newest_sha=""
        while read -r name version _ sha filename; do
            if [[ -z "${newest}" ]] || dpkg --compare-versions "${version}" gt "${newest_version}"; then
                newest="${filename}"
                newest_version="${version}"
                newest_sha="${sha}"
            fi
        done < <(awk -v name="${keyring_name}" '$1 == name' "${published_index}")
        if [[ -n "${newest}" ]]; then
            download_published "${newest}" "${newest_sha}" "${published_keyring_dir}"
        fi
    fi
}

# published entry of a package: published_entry <package> <version> <architecture>, prints "<sha256> <filename>"
published_entry() {
    awk -v p="$1" -v v="$2" -v a="$3" '$1 == p && $2 == v && $3 == a { print $4, $5; exit }' "${published_index}"
}

if [[ -n "${signing_enabled}" ]]; then
    # import signing key into a fresh keyring: no old signatures merge into the exported key and neither
    # secret key nor cached passphrase stay behind (e.g. on persistent self-hosted runners)
    export GNUPGHOME="${tmpdir}/gnupg"
    install -d -m 700 "${GNUPGHOME}"
    {
        echo "allow-preset-passphrase"
        # never ask interactively, a missing or wrong passphrase has to fail
        echo "pinentry-program $(type -P false)"
    } >"${GNUPGHOME}/gpg-agent.conf"
    trap 'gpgconf --kill all >/dev/null 2>&1 || true; gpgconf --remove-socketdir >/dev/null 2>&1 || true; rm -rf "${tmpdir}/gnupg"' EXIT
    gpg --batch --import <<<"${SIGNING_KEY}" 2>&1 | tee "${tmpdir}/gpg.log"
    # all imported secret keys sign the repo and go into gpg.key and the keyring package, which allows a key
    # rotation: add the new key, keep both for a transition period, then remove the old one.
    # oldest first, for a stable order
    mapfile -t fingerprints < <(gpg --with-colons --list-secret-keys |
        awk -F: '$1 == "sec" { created = $6; want = 1; next } $1 == "fpr" && want { print created, $10; want = 0 }' |
        sort -n -k1,1 -k2,2 | cut -d' ' -f2)
    if [[ "${#fingerprints[@]}" -eq 0 ]]; then
        echo "::error title=Invalid signing-key::Could not import signing-key, see gpg output above."
        exit 1
    fi
    for fingerprint in "${fingerprints[@]}"; do
        IFS=':' read -r -a pub < <(gpg --list-keys --with-colons "${fingerprint}" | grep '^pub' --color=never)
        # validity e(xpired)/r(evoked), uppercase S: key can sign (itself or a subkey)
        if [[ "${pub[1]}" == [er] || "${pub[11]}" != *S* ]]; then
            echo "::error title=Unusable signing key::Key ${fingerprint} is expired, revoked or cannot sign. Remove it from signing-key or extend its expiry date."
            exit 1
        fi
        # an expired key fails the whole run, warn ahead: when does the key lose its last way to sign?
        # (primary key expiry, or the latest expiry of the valid signing capable keys, 0 = never)
        sign_expiry="$(gpg --list-keys --with-colons "${fingerprint}" | awk -F: '
            function later(a, b) { return (a == 0 || b == 0) ? 0 : (a > b ? a : b) }
            $1 == "pub" { primary = ($7 == "" ? 0 : $7 + 0); if ($12 ~ /s/) { best = primary; found = 1 } }
            $1 == "sub" && $2 !~ /[er]/ && $12 ~ /s/ {
                e = ($7 == "" ? 0 : $7 + 0)
                best = found ? later(best, e) : e
                found = 1
            }
            END {
                if (primary == 0) print best + 0
                else if (best == 0) print primary
                else print (primary < best ? primary : best)
            }')"
        if [[ "${sign_expiry}" -gt 0 && "${sign_expiry}" -lt "$(($(date +%s) + 30 * 86400))" ]]; then
            echo "::warning title=Signing key expires soon::Key ${fingerprint} can sign until $(date -u -d "@${sign_expiry}" +%Y-%m-%d), extend its expiry date or rotate it (see README, Key rotation)."
        fi
    done
    # needs the signing keys to verify the published index
    load_published_index
    keyring_epoch=0
    keyring_files=()
    # build the keyring package outside of scan-dir, it is added to the repo explicitly
    keyring_dir="${tmpdir}/keyring"
    mkdir -p "${keyring_dir}/trusted.gpg.d"
    for fingerprint in "${fingerprints[@]}"; do
        if [[ -n "${SIGNING_KEY_PASSPHRASE}" ]]; then
            # every keygrip (primary and subkeys, signing may use a subkey), one passphrase for all keys.
            # passphrase via stdin (printf is a builtin), never as argument visible in the process list
            while read -r keygrip; do
                printf '%s' "${SIGNING_KEY_PASSPHRASE}" |
                    "$(gpgconf --list-dirs libexecdir)/gpg-preset-passphrase" --verbose --preset "${keygrip}"
            done < <(gpg --with-colons --with-keygrip --list-secret-keys "${fingerprint}" | awk -F: '$1 == "grp" { print $10 }')
        fi
        IFS=':' read -r -a pub < <(gpg --list-keys --with-colons "${fingerprint}" | grep '^pub' --color=never)
        # creation date identifies the key, keeps the file name stable across key updates
        creation_date="${pub[5]}"
        keyring_file="${keyring_name}-${creation_date}.gpg"
        if [[ -e "${keyring_dir}/trusted.gpg.d/${keyring_file}" ]]; then
            # two keys created in the same second
            keyring_file="${keyring_name}-${creation_date}-${fingerprint: -16}.gpg"
        fi
        # newest timestamp of the key material (primary key, subkeys, all signatures incl. new expiry dates
        # and revocations), used for version and reproducible mtime: every added key material bumps it
        key_epoch="$(gpg --with-colons --list-sigs "${fingerprint}" |
            awk -F: '$1 ~ /^(pub|sub|sig|rev)$/ && $6 + 0 > max { max = $6 + 0 } END { print max + 0 }')"
        if [[ "${key_epoch}" -gt "${keyring_epoch}" ]]; then
            keyring_epoch="${key_epoch}"
        fi
        gpg --export "${fingerprint}" >"${keyring_dir}/trusted.gpg.d/${keyring_file}"
        keyring_files+=("${keyring_file}")
    done
    # version <deb epoch>:YYYY-MM-DD.HHMMSS of the newest key material. Epoch 1 keeps upgrades working from the former
    # (unix timestamp) versions, the time suffix sorts after the former date-only versions and separates key updates
    # on the same day. The deb epoch is raised if needed, so a higher version than the published one is always possible.
    keyring_deb_epoch=1
    keyring_version="$(date -u -d "@${keyring_epoch}" +%Y-%m-%d.%H%M%S)"

    # never publish a lower or equal version for different keys (e.g. after removing a key or key material),
    # and keep the version of the published keyring package if it ships the same keys
    published_keyring="$(newest_published_keyring)"
    if [[ -n "${published_keyring}" ]]; then
        published_version="$(dpkg-deb -f "${published_keyring}" Version)"
        published_parsed=""
        if published_parsed="$(keyring_version_epoch "${published_version}")"; then
            read -r published_deb_epoch published_time <<<"${published_parsed}"
        else
            published_parsed=""
            # other format, e.g. set manually: its epoch, if any
            published_deb_epoch=0
            if [[ "${published_version}" =~ ^([0-9]+): ]]; then
                published_deb_epoch="${BASH_REMATCH[1]}"
            fi
        fi
        if [[ -n "${published_parsed}" && "${published_deb_epoch}" -ge 1 ]] &&
            keyring_ships_keys "${published_keyring}" "${keyring_dir}/trusted.gpg.d"; then
            # same keys: same version and mtime, so an unchanged rebuild is identical to the published package
            # (not for epoch 0, nfpm cannot reproduce it: such a version gets a new one in epoch 1)
            keyring_deb_epoch="${published_deb_epoch}"
            keyring_version="${published_version#*:}"
            keyring_epoch="${published_time}"
            # downloaded via published-url: keep the published file, it ships exactly the current keys
            if [[ "${published_keyring}" == "${published_keyring_dir}/"* ]]; then
                mkdir -p "${published_dir}"
                cp "${published_keyring}" "${published_dir}/"
            fi
        else
            # other keys (or a foreign version format): a higher version than the published one, within its epoch
            if [[ "${published_deb_epoch}" -gt "${keyring_deb_epoch}" ]]; then
                keyring_deb_epoch="${published_deb_epoch}"
            fi
            keyring_notice=""
            if ! dpkg --compare-versions "${keyring_deb_epoch}:${keyring_version}" gt "${published_version}"; then
                if [[ -n "${published_parsed}" ]]; then
                    keyring_epoch="$((published_time + 1))"
                    keyring_notice="Keyring version bumped::The keys changed, but ${keyring_deb_epoch}:${keyring_version} would not be higher than the published ${published_version}"
                    keyring_version="$(date -u -d "@${keyring_epoch}" +%Y-%m-%d.%H%M%S)"
                else
                    keyring_notice="Keyring epoch raised::The published ${published_version} has another version format and is not lower than ${keyring_deb_epoch}:${keyring_version}"
                    keyring_deb_epoch="$((published_deb_epoch + 1))"
                fi
            fi
            # pool file names do not contain the epoch: a version used in another epoch would collide
            while keyring_version_taken "${keyring_version}"; do
                keyring_epoch="$((keyring_epoch + 1))"
                keyring_version="$(date -u -d "@${keyring_epoch}" +%Y-%m-%d.%H%M%S)"
            done
            # after the collision check, so the notice shows the version actually built
            if [[ -n "${keyring_notice}" ]]; then
                echo "::notice title=${keyring_notice}, using ${keyring_deb_epoch}:${keyring_version}."
            fi
        fi
    elif [[ -n "$(find_packages "${import_dir}")" ]]; then
        # packages were imported, but not the keyring (e.g. filtered by import-from-repo-regex): a removed key could
        # be republished with the same version, which clients never upgrade to
        echo "::warning title=Published keyring package not imported::Packages were imported, but no ${keyring_name} package. If this repository was signed before, include the keyring package in import-from-repo-regex, otherwise removing a key from signing-key may not reach clients (see README, Key rotation). On the first signed run this can be ignored."
    fi
    keyring_mtime="$(date -u -d "@${keyring_epoch}" +%Y-%m-%dT%H:%M:%SZ)"

    keyring_contents=""
    for keyring_file in "${keyring_files[@]}"; do
        keyring_contents+="${keyring_contents:+, }{src: trusted.gpg.d/${keyring_file}, dst: /etc/apt/trusted.gpg.d/}"
    done

    # render nfpm config template, only substitute the listed variables
    # shellcheck disable=SC2016
    KEYRING_NAME="${keyring_name}" \
        KEYRING_VERSION="${keyring_version}" \
        KEYRING_EPOCH="${keyring_deb_epoch}" \
        KEYRING_MTIME="${keyring_mtime}" \
        KEYRING_CONTENTS="[${keyring_contents}]" \
        KEYRING_SECTION="${section:-misc}" \
        KEYRING_PRIORITY="${priority:-optional}" \
        MAINTAINER="${maintainer}" \
        REPO_NAME="${repo_name}" \
        HOMEPAGE="${homepage}" \
        envsubst '${KEYRING_NAME} ${KEYRING_VERSION} ${KEYRING_EPOCH} ${KEYRING_MTIME} ${KEYRING_CONTENTS} ${KEYRING_SECTION} ${KEYRING_PRIORITY} ${MAINTAINER} ${REPO_NAME} ${HOMEPAGE}' \
        <"${script_dir}/keyring-nfpm.yaml" >"${keyring_dir}/keyring-nfpm.yaml"

    # contents src paths are relative to the keyring dir
    (cd "${keyring_dir}" && "${nfpm}" package --config keyring-nfpm.yaml --packager deb --target "${keyring_dir}/")
    keyring_debs=("${keyring_dir}"/*.deb)
else
    # unsigned: nothing to verify the published index with
    load_published_index
fi

# architectures input unset: the architectures of the imported and scanned packages (the keyring package and the
# published copies of rebuilds add none), appended to an existing config below.
# whitespace incl. newlines separates them (e.g. a YAML block scalar)
read -r -d '' -a architectures_list <<<"${architectures}" || true
detected_architectures=()
if [[ "${#architectures_list[@]}" -eq 0 ]]; then
    read -r -a detected_architectures <<<"$(detect_architectures "${import_dir}" "${scan_dir}")"
    echo "Detected architectures: ${detected_architectures[*]:-none}"
    architectures_list=("${detected_architectures[@]}")
    # a new config needs a binary architecture: amd64 for only arch-independent or source packages (or none)
    if [[ "${#architectures_list[@]}" -eq 0 || "${architectures_list[0]}" == "source" ]]; then
        architectures_list=(amd64 "${architectures_list[@]}")
    fi
fi
architectures="${architectures_list[*]}"

if [ -d "${scan_dir}/.repo" ]; then
    cp -Rv "${scan_dir}/.repo" "${tmpdir}"/
else
    # add repo config template if none exists
    mkdir -p "${tmpdir}/.repo/${repo_name}/conf"
    (
        echo "Origin: ${origin}"
        echo "Suite: ${suite}"
        echo "Label: ${label}"
        echo "Codename: ${codename}"
        echo "Components: ${components}"
        echo "Architectures: ${architectures}"
        if [[ -n "${signing_enabled}" ]]; then
            echo "SignWith: ${fingerprints[*]}"
        fi
        echo "Limit: ${limit}"
    ) >>"${tmpdir}/.repo/${repo_name}/conf/distributions"
    if [[ -n "${override}" ]]; then
        echo "DebOverride: ${override##*/}" >>"${tmpdir}/.repo/${repo_name}/conf/distributions"
        cp -v "${override}" "${tmpdir}/.repo/${repo_name}/conf/${override##*/}"
    fi
fi

# reprepro accepts conf/distributions as a file or as a directory of *.conf files
conf_dir="${tmpdir}/.repo/${repo_name}/conf"
if [[ -d "${conf_dir}/distributions" ]]; then
    mapfile -t dist_confs < <(find "${conf_dir}/distributions" -maxdepth 1 -type f -name '*.conf' | sort)
else
    dist_confs=("${conf_dir}/distributions")
fi

for dist_conf in "${dist_confs[@]}"; do
    # append missing components (whole words, "main" must not match "mainline")
    for c in "${components_list[@]}"; do
        if ! grep -Eq "^Components:(.*[[:space:]])?${c}([[:space:]]|$)" "${dist_conf}"; then
            sed -i "s,^Components: \(.*\),Components: \1 ${c}," "${dist_conf}"
        fi
    done
    # detected architectures missing in the stanza of the codename, e.g. a package of a new architecture
    # (only the actually detected ones, not the amd64 fallback of a new config)
    if [[ "${#detected_architectures[@]}" -gt 0 ]]; then
        added_architectures="$(add_architectures "${dist_conf}" "${codename}" "${detected_architectures[*]}")"
        while IFS= read -r a; do
            [[ -n "${a}" ]] || continue
            echo "::notice title=Architecture added::Added ${a} to Architectures of ${codename} in ${dist_conf##*/.repo/}."
        done <<<"${added_architectures}"
    fi
done

# export key, configure reprepro (sign w/ multiple keys)
if [[ -n "${signing_enabled}" ]]; then
    # always from the current signing-key, a key rotation must reach gpg.key
    gpg --export --armor "${fingerprints[@]}" >"${tmpdir}/.repo/gpg.key"
    for dist_conf in "${dist_confs[@]}"; do
        sed -i 's,##SIGNING_KEY_ID##,'"${fingerprints[*]}"',' "${dist_conf}"
        signwith_before="$(signwith_values "${dist_conf}")"
        # every distribution stanza signs with exactly the keys of signing-key (e.g. config created by a previous
        # unsigned run, or a key rotation)
        set_signwith "${dist_conf}" "${fingerprints[*]}"
        signwith_after="$(signwith_values "${dist_conf}")"
        if [[ -z "${signwith_before}" ]]; then
            echo "::notice title=SignWith added::Added missing SignWith to ${dist_conf##*/.repo/}, the repository will be signed from now on."
        elif [[ "${signwith_before}" != "${signwith_after}" ]]; then
            echo "::notice title=SignWith updated::SignWith of ${dist_conf##*/.repo/} set to the keys of signing-key: ${fingerprints[*]}"
        fi
    done
else
    # no key to sign with: drop SignWith from existing config (case-insensitive, like reprepro) and stale public key
    for dist_conf in "${dist_confs[@]}"; do
        if has_signwith "${dist_conf}"; then
            echo "::warning title=SignWith removed::Removed SignWith from ${dist_conf##*/.repo/} because no signing-key was provided."
            set_signwith "${dist_conf}" ""
        fi
    done
    rm -f "${tmpdir}/.repo/gpg.key"
fi

# add packages, in order of precedence for the same name/version/arch:
# 1. imported (already published, pool files must not change under the same name)
# 2. downloaded from the published repo (newest keyring, published versions of changed rebuilds)
# 3. the freshly built keyring package
# 4. scan-dir
mapfile -t imported_packages < <(find_packages "${import_dir}")
mapfile -t scanned_packages < <(find_packages "${scan_dir}")
if [[ -s "${published_index}" ]]; then
    # rebuilds that differ from the published package with the same name/version/arch: keep the published one
    # (the keyring package is handled by the keyring version check)
    rebuilt_packages=("${scanned_packages[@]}")
    for package in "${rebuilt_packages[@]}"; do
        [[ "${package##*.}" == "deb" ]] || continue
        read -r published_sha published_filename < <(published_entry "$(dpkg -f "${package}" Package)" \
            "$(dpkg -f "${package}" Version)" "$(dpkg -f "${package}" Architecture)") || continue
        package_sha="$(sha256sum "${package}" | cut -d' ' -f1)"
        if [[ "${package_sha}" != "${published_sha}" && ! -e "${published_dir}/${published_filename##*/}" ]]; then
            download_published "${published_filename}" "${published_sha}" "${published_dir}"
        fi
    done
fi
mapfile -t published_packages < <(find_packages "${published_dir}")
packages=("${imported_packages[@]}" "${published_packages[@]}")
if [[ -n "${signing_enabled}" ]]; then
    packages+=("${keyring_debs[@]}")
fi
packages+=("${scanned_packages[@]}")

# override file configured for the codename: override_file <DebOverride|DscOverride>
override_file() {
    local dist_conf file
    for dist_conf in "${dist_confs[@]}"; do
        # like reprepro: a "#" starts a comment anywhere in a line, values may continue on the next lines
        file="$(CODENAME="${codename}" awk -v key="${1,,}" '
            function trim(s) { gsub(/^[[:space:]]+|[[:space:]]+$/, "", s); return s }
            function flush() {
                if (trim(cn) == ENVIRON["CODENAME"] && trim(ov) != "") print trim(ov)
                cn = ""; ov = ""; field = ""
            }
            { sub(/\r$/, "") }
            /^$/ { flush(); next }
            /^#/ { next }
            {
                line = $0
                sub(/#.*/, "", line)
                if (line ~ /^[[:space:]]/) {
                    v = line
                } else {
                    field = tolower(substr(line, 1, index(line, ":") - 1))
                    v = index(line, ":") ? substr(line, index(line, ":") + 1) : ""
                }
                if (field == "codename") cn = cn " " v
                if (field == key) ov = ov " " v
            }
            END { flush() }
        ' "${dist_conf}")"
        if [[ -n "${file}" ]]; then
            # path prefixes like reprepro: +b/ basedir, +o/ outdir (= basedir), +c/ confdir, ~/ home,
            # ./ working directory, otherwise relative to confdir
            case "${file}" in
            /*) ;;
            +b/* | +o/*) file="${tmpdir}/.repo/${repo_name}/${file#+?/}" ;;
            +c/*) file="${conf_dir}/${file#+c/}" ;;
            \~/*) file="${HOME}/${file#\~/}" ;;
            ./*) file="${PWD}/${file#./}" ;;
            *) file="${conf_dir}/${file}" ;;
            esac
            echo "${file}"
            return
        fi
    done
}
deb_override="$(override_file DebOverride)"

# reprepro only honours "Section"/"Priority" in override files, other spellings are likely typos
warn_override_case() {
    local file="$1" line
    [[ -n "${file}" && -f "${file}" ]] || return 0
    while read -r line; do
        echo "::warning title=Override field ignored::${file##*/.repo/}:${line} is ignored by reprepro for the section/priority, use Section or Priority."
    done < <(awk '$1 !~ /^#/ && tolower($2) ~ /^(section|priority)$/ && $2 !~ /^(Section|Priority)$/ { print NR ": " $0 }' "${file}")
}
warn_override_case "${deb_override}"
warn_override_case "$(override_file DscOverride)"

# does the override file set this field for the package? override_has_field <file> <package> <Section|Priority>
# like reprepro: explicit package entries win, otherwise the first matching pattern applies.
# Field names are case-sensitive here, reprepro only takes the section/priority from "Section"/"Priority".
override_has_field() {
    local file="$1" pkg="$2" field="$3" name key _ explicit="" pattern=""
    [[ -n "${file}" && -f "${file}" ]] || return 1
    while read -r name key _ || [[ -n "${name}" ]]; do
        if [[ "${name}" == "${pkg}" ]]; then
            explicit=1
            [[ "${key}" == "${field}" ]] && return 0
        fi
    done <"${file}"
    [[ -z "${explicit}" ]] || return 1
    while read -r name key _ || [[ -n "${name}" ]]; do
        [[ "${name}" == \#* || "${name}" != *[\*\[\?]* ]] && continue
        # shellcheck disable=SC2053
        if [[ -z "${pattern}" && "${pkg}" == ${name} ]]; then
            pattern="${name}"
        fi
        if [[ -n "${pattern}" && "${name}" == "${pattern}" && "${key}" == "${field}" ]]; then
            return 0
        fi
    done <"${file}"
    return 1
}

# section/priority inputs only fill fields neither the package nor the override file sets
# needs_fallback <Section|Priority> <input value> <current value> <override file> <package name>
needs_fallback() {
    [[ -n "$2" && -z "$3" ]] && ! override_has_field "$4" "$5" "$1"
}

includedebs=()
includedebs_s=()
includedebs_p=()
includedebs_sp=()
includedscs=()
declare -A seen_packages=()

for package in "${packages[@]}"; do
    if [ "${package##*.}" == "dsc" ]; then
        package_name="${package##*/}"
        package_name="${package_name%%_*}"
        package_version="$(grep '^Version:' "${package}" | cut -d' ' -f2)"
        package_arch="source"
    else
        package_name="$(dpkg -f "${package}" Package)"
        package_version="$(dpkg -f "${package}" Version)"
        package_arch="$(dpkg -f "${package}" Architecture)"
    fi
    if [[ -z "${signing_enabled}" && "${package_name}" == "${keyring_name}" ]]; then
        # e.g. mirrored via import-from-repo-url from a previously signed repo
        printf "\e[0;33mSkipping keyring package %s (repository is unsigned)\e[0m\n" "${package##*/}"
        continue
    fi
    printf "\e[1;36m[%s %s] Checking for package %s %s (%s) in current repo cache ...\e[0m " "${codename}" "${component}" "${package_name}" "${package_version}" "${package_arch}"
    case "${package_arch}" in
    "all")
        # shellcheck disable=SC2016
        filter='Package (=='"${package_name}"'), $Version (=='"${package_version}"')'
        ;;
    *)
        # shellcheck disable=SC2016
        filter='Package (=='"${package_name}"'), $Version (=='"${package_version}"'), $Architecture (=='"${package_arch}"')'
        ;;
    esac
    # skip packages already present in an existing repo db (copied from scan-dir/.repo)
    if [ -d "${tmpdir}/.repo/${repo_name}/db" ]; then
        # shellcheck disable=SC2016
        published="$("${reprepro[@]}" --list-format 'found ${Filename}\n' listfilter "${codename}" "${filter}" | head -n1)"
        if [[ -n "${published}" ]]; then
            printf "\e[0;32mOK\e[0m\n"
            # .dsc entries have no Filename, only binary packages are compared
            published_filename="${published#found }"
            published_file="${tmpdir}/.repo/${repo_name}/${published_filename}"
            if [[ -n "${published_filename}" && -f "${published_file}" ]] && ! cmp -s "${published_file}" "${package}"; then
                if [[ "${package_name}" == "${keyring_name}" ]] && same_keyring_keys "${published_file}" "${package}"; then
                    keyring_kept_notice
                else
                    changed_package "${published_file}" "${package}"
                fi
            fi
            continue
        fi
    fi
    # same package found multiple times (e.g. imported and rebuilt, or in several dirs), the first one wins
    package_key="${package_name} ${package_version} ${package_arch}"
    if [[ -n "${seen_packages[${package_key}]:-}" ]]; then
        printf "\e[0;32mOK\e[0m\n"
        if ! cmp -s "${seen_packages[${package_key}]}" "${package}"; then
            if [[ "${package_name}" == "${keyring_name}" ]] && same_keyring_keys "${seen_packages[${package_key}]}" "${package}"; then
                keyring_kept_notice
            else
                changed_package "${seen_packages[${package_key}]}" "${package}"
            fi
        fi
        continue
    fi
    seen_packages["${package_key}"]="${package}"
    printf "\e\033[0;38;5;166mAdding\e[0m\n"
    if [ "${package##*.}" == "dsc" ]; then
        includedscs+=("${package}")
        continue
    fi
    # section/priority inputs only fill fields neither the package nor the override file sets
    fallback=""
    if needs_fallback Section "${section}" "$(dpkg -f "${package}" Section)" "${deb_override}" "${package_name}"; then
        fallback+="S"
    fi
    if needs_fallback Priority "${priority}" "$(dpkg -f "${package}" Priority)" "${deb_override}" "${package_name}"; then
        fallback+="P"
    fi
    case "${fallback}" in
    S) includedebs_s+=("${package}") ;;
    P) includedebs_p+=("${package}") ;;
    SP) includedebs_sp+=("${package}") ;;
    *) includedebs+=("${package}") ;;
    esac
done

if [[ "${changed_packages}" -gt 0 && "${fail_on_changed_package,,}" == "true" ]]; then
    echo "::error title=Changed packages::${changed_packages} package(s) differ from the published one with the same name, version and architecture, see above. Bump their versions."
    exit 1
fi

# includedeb <reprepro options...> -- <packages...>
includedeb() {
    local options=()
    while [[ "$1" != "--" ]]; do
        options+=("$1")
        shift
    done
    shift
    if [[ "$#" -gt 0 ]]; then
        "${reprepro[@]}" "${options[@]}" -vvv includedeb "${codename}" "$@"
    fi
}
includedeb -- "${includedebs[@]}"
includedeb -S "${section}" -- "${includedebs_s[@]}"
includedeb -P "${priority}" -- "${includedebs_p[@]}"
includedeb -S "${section}" -P "${priority}" -- "${includedebs_sp[@]}"

# .dsc files never contain section/priority. reprepro takes them from DscOverride or guesses them
# from the sources, the inputs are only used for what reprepro reports as missing.
for includedsc in "${includedscs[@]}"; do
    dsc_status=0
    "${reprepro[@]}" -vvv includedsc "${codename}" "${includedsc}" >"${tmpdir}/includedsc.log" 2>&1 || dsc_status=$?
    cat "${tmpdir}/includedsc.log"
    if [[ "${dsc_status}" -eq 0 ]]; then
        continue
    fi
    dsc_options=()
    if [[ -n "${section}" ]] && grep -qi 'no section' "${tmpdir}/includedsc.log"; then
        dsc_options+=(-S "${section}")
    fi
    if [[ -n "${priority}" ]] && grep -qi 'no priority' "${tmpdir}/includedsc.log"; then
        dsc_options+=(-P "${priority}")
    fi
    if [[ "${#dsc_options[@]}" -eq 0 ]]; then
        exit "${dsc_status}"
    fi
    "${reprepro[@]}" "${dsc_options[@]}" -vvv includedsc "${codename}" "${includedsc}"
done

checkpool_status=0
"${reprepro_basedir[@]}" -v checkpool fast >"${tmpdir}/missing" 2>&1 || checkpool_status=$?
cat "${tmpdir}/missing"
if [[ "${checkpool_status}" -ne 0 ]]; then
    printf "\e[0;36mStarting repo cache cleanup ...\e[0m\n"
    mapfile -t missingfiles < <(grep "Missing file" "${tmpdir}/missing" | grep --color=never -o "/.*\.deb")
    for missingfile in "${missingfiles[@]}"; do
        missingfile="${missingfile##*/}"
        name="$(cut -d'_' -f 1 <<<"${missingfile}")"
        version="$(cut -d'_' -f 2 <<<"${missingfile}")"
        echo "cleanup missing file ${missingfile} from repo"
        "${reprepro[@]}" \
            -v \
            remove \
            "${codename}" \
            "${name}=${version}"
    done
fi

if [[ -z "${signing_enabled}" ]]; then
    # drop keyring package left over from a previously signed repo
    if "${reprepro_basedir[@]}" listfilter "${codename}" "Package (== ${keyring_name})" | grep -q '.*'; then
        echo "::warning title=Keyring package removed::Removed ${keyring_name} from the repository because it is unsigned."
        "${reprepro_basedir[@]}" -v remove "${codename}" "${keyring_name}"
    fi
fi

# always (re-)export, so a changed SignWith (signed <-> unsigned) is applied even if no packages changed.
# reprepro writes InRelease/Release.gpg when signing and deletes stale ones otherwise.
"${reprepro_basedir[@]}" -v export

# pool is missing for an empty repo
mkdir -p "${tmpdir}/.repo/${repo_name}/pool"
cp -Rv "${tmpdir}/.repo/${repo_name}"/{dists,pool} "${repodir}"/
if [[ -n "${signing_enabled}" ]]; then
    cp -v "${tmpdir}/.repo/gpg.key" "${repodir}"/
fi

# See https://github.com/actions/upload-pages-artifact#example-permissions-fix-for-linux
chmod -c -R +rX "${repodir}"

{
    echo "dir=${repodir}"
    # empty if unsigned
    echo "keyring=${signing_enabled:+${keyring_name}}"
    # effective values (defaults applied), e.g. for the APT source line of the repo
    echo "repo-name=${repo_name}"
    echo "codename=${codename}"
    echo "components=${components}"
} >>"${GITHUB_OUTPUT}"
