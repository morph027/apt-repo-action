"""Signing key handling with gpg in a fresh, temporary GNUPGHOME."""

import contextlib
import datetime
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

from . import gha, proc
from .config import Paths


@contextlib.contextmanager
def home(paths: Paths) -> Iterator[Path]:
    """Fresh keyring: no old signatures merge into the exported key and neither secret key nor cached passphrase
    stay behind (e.g. on persistent self-hosted runners). Removed when the block is left, also on errors and
    signals (see ``__main__``); a signal arriving during the removal is delivered after it. A signal arriving before
    the removal defers signals (its SystemExit) does not skip the removal: it is retried, then the exit is raised."""
    home = paths.gnupg
    os.environ["GNUPGHOME"] = str(home)
    # set here, not in the finally: there its try is the first statement, no signal window before it
    cleaned = False
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        home.chmod(0o700)
        false = shutil.which("false") or ""
        # never ask interactively, a missing or wrong passphrase has to fail
        (home / "gpg-agent.conf").write_text(f"allow-preset-passphrase\npinentry-program {false}\n", encoding="utf-8")
        yield home
    finally:
        try:
            with proc.signals_deferred():
                _cleanup(home)
                cleaned = True
        except BaseException:
            # e.g. the SystemExit of __main__._on_signal for a signal arriving before signals_deferred installed its
            # handlers. This retry cannot be interrupted: _on_signal ignores further signals. Not repeated if only the
            # signal deferred during the removal is raised after it.
            if not cleaned:
                _cleanup(home)
            raise


def _cleanup(home: Path) -> None:
    """Stop the gpg-agent (it holds the preset passphrase), remove its socket dir and the keyring. Never fails, a
    missing gpgconf is not reported (not via proc.run: this also runs while the run is aborted)."""
    for args in (["gpgconf", "--kill", "all"], ["gpgconf", "--remove-socketdir"]):
        with contextlib.suppress(OSError):
            subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(home, ignore_errors=True)


def _colons(line: str) -> list[str]:
    return line.split(":")


def _field(fields: list[str], index: int) -> str:
    return fields[index] if index < len(fields) else ""


def _num(value: str) -> int:
    """A timestamp field, 0 if empty."""
    return int(value) if value.isdigit() else 0


def parse_secret_fingerprints(colons: str) -> list[str]:
    """Fingerprints of the secret (primary) keys, oldest first (by creation time, then fingerprint)."""
    rows: list[tuple[int, str]] = []
    want = False
    created = 0
    for line in colons.splitlines():
        f = _colons(line)
        if f[0] == "sec":
            created = _num(_field(f, 5))
            want = True
            continue
        if f[0] == "fpr" and want:
            rows.append((created, _field(f, 9)))
            want = False
    return [fpr for _, fpr in sorted(rows)]


def import_keys(signing_key: str) -> list[str]:
    """Import signing-key (output shown), fingerprints of all secret keys, oldest first.

    All of them sign the repo and go into gpg.key and the keyring package, which allows a key rotation.
    """
    # the exit status of gpg does not matter (e.g. a public key that is already known), the secret keys do
    proc.run(["gpg", "--batch", "--import"], check=False, stderr_to_stdout=True, input=signing_key + "\n")
    fingerprints = parse_secret_fingerprints(proc.output(["gpg", "--with-colons", "--list-secret-keys"], check=False))
    if not fingerprints:
        gha.fail("Invalid signing-key", "Could not import signing-key, see gpg output above.")
    return fingerprints


def _list_keys(fingerprint: str) -> str:
    return proc.output(["gpg", "--list-keys", "--with-colons", fingerprint], check=False)


def pub_fields(colons: str) -> list[str] | None:
    """Fields of the first ``pub`` line, None if there is none."""
    for line in colons.splitlines():
        if line.startswith("pub"):
            return _colons(line)
    return None


def _pub(fingerprint: str) -> list[str]:
    fields = pub_fields(_list_keys(fingerprint))
    if fields is None:
        gha.fail("Unknown signing key", f"Key {fingerprint} is not in the keyring.")
    return fields


def key_unusable(pub: list[str]) -> bool:
    """Validity e(xpired)/r(evoked), or no uppercase S (key can sign itself or with a subkey)."""
    return _field(pub, 1) in ("e", "r") or "S" not in _field(pub, 11)


def sign_expiry(colons: str) -> int:
    """When does the key lose its last way to sign? Primary key expiry, or the latest expiry of the valid signing
    capable keys, 0 = never."""

    def later(a: int, b: int) -> int:
        return 0 if a == 0 or b == 0 else max(a, b)

    primary = 0
    best = 0
    found = False
    for line in colons.splitlines():
        f = _colons(line)
        if f[0] == "pub":
            primary = _num(_field(f, 6))
            if "s" in _field(f, 11):
                best = primary
                found = True
        elif f[0] == "sub" and not re.search(r"[er]", _field(f, 1)) and "s" in _field(f, 11):
            e = _num(_field(f, 6))
            best = later(best, e) if found else e
            found = True
    if primary == 0:
        return best
    if best == 0:
        return primary
    return min(primary, best)


def check_keys(fingerprints: list[str]) -> None:
    """Fail for unusable keys, warn 30 days ahead of a key losing its ability to sign."""
    for fingerprint in fingerprints:
        if key_unusable(_pub(fingerprint)):
            gha.fail(
                "Unusable signing key",
                f"Key {fingerprint} is expired, revoked or cannot sign. Remove it from signing-key or extend its "
                "expiry date.",
            )
        expiry = sign_expiry(_list_keys(fingerprint))
        if 0 < expiry < int(time.time()) + 30 * 86400:
            gha.warning(
                "Signing key expires soon",
                f"Key {fingerprint} can sign until {format_date(expiry)}, extend its expiry date or rotate it "
                "(see README, Key rotation).",
            )


def parse_keygrips(colons: str) -> list[str]:
    return [_field(f, 9) for f in map(_colons, colons.splitlines()) if f[0] == "grp"]


def preset_passphrase(fingerprints: list[str], passphrase: str) -> None:
    """Preset the passphrase for every keygrip (primary and subkeys, signing may use a subkey).

    The passphrase goes via stdin, never as an argument visible in the process list. No-op without passphrase.
    """
    if not passphrase:
        return
    libexecdir = ""
    for fingerprint in fingerprints:
        keygrips = parse_keygrips(
            proc.output(["gpg", "--with-colons", "--with-keygrip", "--list-secret-keys", fingerprint], check=False)
        )
        for keygrip in keygrips:
            if not libexecdir:
                libexecdir = proc.output(["gpgconf", "--list-dirs", "libexecdir"]).rstrip("\n")
            proc.run([f"{libexecdir}/gpg-preset-passphrase", "--verbose", "--preset", keygrip], input=passphrase)


def export(fingerprints: list[str], armor: bool = False) -> bytes:
    args = ["gpg", "--export"] + (["--armor"] if armor else []) + list(fingerprints)
    return proc.run(args, capture=True, text=False).stdout


def creation_date(fingerprint: str) -> str:
    """Creation date of the primary key (pub field 6, unix time), identifies the key."""
    return _field(_pub(fingerprint), 5)


def parse_key_epoch(colons: str) -> int:
    """Newest timestamp of pub/sub/sig/rev lines (field 6), 0 if none."""
    newest = 0
    for line in colons.splitlines():
        f = _colons(line)
        if f[0] in ("pub", "sub", "sig", "rev"):
            newest = max(newest, _num(_field(f, 5)))
    return newest


def key_epoch(fingerprint: str) -> int:
    """Newest timestamp of the key material (primary key, subkeys, all signatures incl. new expiry dates and
    revocations): every added key material bumps it."""
    return parse_key_epoch(proc.output(["gpg", "--with-colons", "--list-sigs", fingerprint], check=False))


def usable_signing_fingerprints(colons: str) -> list[str]:
    """Fingerprints of the valid (not e/r/d/i) signing capable (lowercase s) primary keys and subkeys."""
    result: list[str] = []
    want = usable = False
    for line in colons.splitlines():
        f = _colons(line)
        if f[0] in ("pub", "sub"):
            usable = not re.search(r"[erdi]", _field(f, 1)) and "s" in _field(f, 11)
            want = True
            continue
        if f[0] == "fpr" and want:
            if usable:
                result.append(_field(f, 9))
            want = False
    return result


def good_signers(status: str) -> list[str]:
    """Signer fingerprints of all good signatures of a gpgv status output (VALIDSIG follows GOODSIG of the same
    signature, NEWSIG starts the next one)."""
    result: list[str] = []
    good = False
    for line in status.splitlines():
        f = line.split()
        if len(f) < 2:
            continue
        if f[1] == "NEWSIG":
            good = False
        if f[1] == "GOODSIG":
            good = True
        if f[1] == "VALIDSIG" and good:
            result.append(f[2] if len(f) > 2 else "")
            good = False
    return result


def release_verified(release: Path, signature: Path, fingerprints: list[str], workdir: Path) -> bool:
    """Is the Release signed by one of the signing keys? Only good signatures (GOODSIG, not REVKEYSIG/EXPKEYSIG/...)
    made by a currently valid signing capable key or subkey count, so a revoked or expired (e.g. compromised) subkey
    cannot vouch for the index."""
    keyring = workdir / "published-verify.gpg"
    # errors do not abort, the index is just not verified
    keyring.write_bytes(proc.run(["gpg", "--export", *fingerprints], check=False, capture=True, text=False).stdout)
    signing = usable_signing_fingerprints(
        proc.output(
            ["gpg", "--with-colons", "--with-subkey-fingerprints", "--list-keys", *fingerprints],
            check=False,
        )
    )
    result = proc.run(["gpgv", "--keyring", keyring, "--status-fd", "1", signature, release], check=False, capture=True)
    return any(signer in signing for signer in good_signers(result.stdout or ""))


# --- dates (UTC) ------------------------------------------------------------------------------------------------


def to_unix(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> int | None:
    """Unix time of a UTC date/time, None for impossible dates and years outside of 1-9999."""
    try:
        return int(datetime.datetime(y, mo, d, h, mi, s, tzinfo=datetime.UTC).timestamp())
    except ValueError, OverflowError:
        return None


def _utc(t: int) -> datetime.datetime:
    """ValueError/OverflowError beyond the year 9999."""
    return datetime.datetime.fromtimestamp(t, datetime.UTC)


def format_date(t: int) -> str:
    return f"{_utc(t):%Y-%m-%d}"


def format_version(t: int) -> str:
    return f"{_utc(t):%Y-%m-%d.%H%M%S}"


def format_mtime(t: int) -> str:
    """RFC 3339"""
    return f"{_utc(t):%Y-%m-%dT%H:%M:%SZ}"
