"""gpg colon listing decisions the integration tests do not reach."""

import contextlib
import os
import signal
from collections.abc import Iterator
from pathlib import Path

import pytest

from apt_repo_action import config, gha, gpg

PUB = """\
tru::1:1796382927:0:3:1:5
pub:u:255:22:B1095FB379F8E9D3:1796382927:::u:::cSC:::::ed25519:::0:
fpr:::::::::7D8D96533A18032095C10713B1095FB379F8E9D3:
uid:u::::1796382927::B6FCC285224E107E4923897A5665889104A2A507::T <t@example.invalid>::::::::::0:
sub:u:255:22:E2B0B6F1DDB64D32:1796382927:1827918927:::::s:::::ed25519::
fpr:::::::::823A4A49D95A7AA12F034ABEE2B0B6F1DDB64D32:
"""


def test_sign_expiry() -> None:
    # primary never expires, signing subkey expires
    assert gpg.sign_expiry(PUB) == 1827918927
    # primary expires before the subkey
    text = "pub:u::::1:500:::::scSC\nsub:u::::1:900:::::s\n"
    assert gpg.sign_expiry(text) == 500
    # a non-expiring signing subkey wins over an expiring signing primary
    assert gpg.sign_expiry("pub:u::::1::::::scSC\nsub:u::::1:900:::::s\n") == 0
    # expired subkeys do not count
    assert gpg.sign_expiry("pub:u::::1::::::cSC\nsub:e::::1:900:::::s\nsub:u::::1:700:::::s\n") == 700
    # latest of the signing subkeys
    assert gpg.sign_expiry("pub:u::::1::::::cSC\nsub:u::::1:900:::::s\nsub:u::::1:700:::::s\n") == 900


def test_key_epoch() -> None:
    assert gpg.parse_key_epoch("") == 0
    # revocations count, uid timestamps do not
    assert gpg.parse_key_epoch("rev:::::2000000000:\nuid:::::3000000000:\n") == 2000000000


def test_usable_signing_fingerprints() -> None:
    assert gpg.usable_signing_fingerprints(PUB) == ["823A4A49D95A7AA12F034ABEE2B0B6F1DDB64D32"]
    # revoked and invalid subkeys are not accepted as signers of the published index
    text = (
        "pub:u::::1::::::scSC\nfpr:::::::::P:\nsub:r::::1::::::s\nfpr:::::::::R:\nsub:i::::1::::::s\nfpr:::::::::I:\n"
    )
    assert gpg.usable_signing_fingerprints(text) == ["P"]


def test_good_signers_one_validsig_per_goodsig() -> None:
    status = (
        "[GNUPG:] NEWSIG\n[GNUPG:] GOODSIG K1 a\n[GNUPG:] VALIDSIG F1 x\n"
        # a second VALIDSIG without its own GOODSIG (e.g. of a bad signature) does not count
        "[GNUPG:] BADSIG K2 b\n[GNUPG:] VALIDSIG F2 x\n"
    )
    assert gpg.good_signers(status) == ["F1"]


def test_secret_fingerprints_oldest_first() -> None:
    colons = (
        "sec:u:255:22:K:200:::\nfpr:::::::::B:\nsec:u:255:22:K:30:::\nfpr:::::::::C:\nsec:::::200:\nfpr:::::::::A:\n"
    )
    assert gpg.parse_secret_fingerprints(colons) == ["C", "A", "B"]


def test_unknown_key_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(gpg, "_list_keys", lambda _fpr: "")
    with pytest.raises(gha.ActionFailed):
        gpg.creation_date("F00")
    assert "::error title=Unknown signing key::Key F00 is not in the keyring." in capsys.readouterr().out


def test_signal_cannot_interrupt_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = config.Paths(tmp_path, tmp_path / "repo")
    monkeypatch.setenv("GNUPGHOME", "")
    # the gpgconf calls get a SIGTERM, which raises like the handler of __main__
    sent: list[int] = []

    def run(*_args: object, **_kwargs: object) -> None:
        sent.append(signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)

    def on_signal(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    monkeypatch.setattr(gpg.subprocess, "run", run)
    previous = signal.signal(signal.SIGTERM, on_signal)
    try:
        with pytest.raises(SystemExit) as exc, gpg.home(paths) as home:
            (home / "private-keys-v1.d").mkdir()
        assert exc.value.code == 143
        assert len(sent) == 2
        assert not home.exists()
        # the handler is back
        assert signal.getsignal(signal.SIGTERM) is on_signal
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_signal_before_cleanup_defers_signals_still_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = config.Paths(tmp_path, tmp_path / "repo")
    monkeypatch.setenv("GNUPGHOME", "")
    gpgconf: list[list[str]] = []
    monkeypatch.setattr(gpg.subprocess, "run", lambda args, **_kwargs: gpgconf.append(args))

    # a first signal right before signals_deferred installs its handlers: the SystemExit of __main__._on_signal
    @contextlib.contextmanager
    def interrupted() -> Iterator[None]:
        raise SystemExit(143)
        yield

    monkeypatch.setattr(gpg.proc, "signals_deferred", interrupted)
    with pytest.raises(SystemExit) as exc, gpg.home(paths) as home:
        (home / "private-keys-v1.d").mkdir()
    assert exc.value.code == 143
    assert not home.exists()
    # the agent is stopped too
    assert ["gpgconf", "--kill", "all"] in gpgconf
