"""Action inputs (environment variables set by action.yml) and their defaults."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import gha


def _env(environ: Mapping[str, str], name: str, default: str = "") -> str:
    """Like ``${NAME:-default}``: unset or empty gives the default."""
    return environ.get(name) or default


@dataclass(frozen=True)
class Config:
    repo_name: str
    scan_dir: Path
    # packages imported by the import step (its dir output), only read, kept apart from scan-dir; None if unset
    import_dir: Path | None
    keyring_name: str
    origin: str
    suite: str
    label: str
    codename: str
    # whitespace (incl. newlines) separated. Multiple components are declared in the distribution, packages are
    # added to the first one
    components: tuple[str, ...]
    # architectures input, empty: detected from the packages. Whitespace incl. newlines separates them
    architectures: tuple[str, ...]
    # fallbacks for packages without Section/Priority (reprepro refuses those)
    section: str
    priority: str
    limit: str
    maintainer: str
    homepage: str
    override: str
    nfpm: str
    # secrets: kept out of repr() (and removed from os.environ by repo.main)
    signing_key: str = field(repr=False)
    signing_key_passphrase: str = field(repr=False)
    allow_unsigned: bool
    # fail instead of keeping the published copy if a package differs from the published one
    # with the same name/version/arch
    fail_on_changed_package: bool
    published_url_input: str
    import_from_repo: str

    @property
    def component(self) -> str:
        return self.components[0]

    @property
    def signing_enabled(self) -> bool:
        return bool(self.signing_key)


def _check_repo_name(name: str) -> None:
    """The repo name is a directory name below the reprepro state, it must not leave it."""
    if not name or name in (".", "..") or "/" in name or any(c.isspace() or not c.isprintable() for c in name):
        gha.fail(
            "Invalid repo-name",
            (
                f"REPO_NAME {name!r} is not a valid repo-name: it must not be empty, '.' or '..' and must not contain "
                "'/', whitespace or control characters."
            ),
        )


def load(environ: Mapping[str, str] | None = None) -> Config:
    """Read the inputs. A missing or invalid REPO_NAME fails."""
    e = os.environ if environ is None else environ
    if "REPO_NAME" not in e:
        gha.fail("Missing repo-name", "REPO_NAME is not set.")
    repo_name = e["REPO_NAME"]
    _check_repo_name(repo_name)
    # only whitespace falls back to main
    components = tuple(_env(e, "COMPONENTS", "main").split()) or ("main",)
    owner = e.get("GITHUB_REPOSITORY_OWNER", "")
    return Config(
        repo_name=repo_name,
        scan_dir=Path(_env(e, "SCAN_DIR", os.getcwd())),
        import_dir=Path(e["IMPORT_DIR"]) if e.get("IMPORT_DIR") else None,
        # the input is a prefix, "-keyring" is always appended
        keyring_name=f"{_env(e, 'KEYRING_NAME', repo_name)}-keyring",
        origin=_env(e, "ORIGIN", repo_name),
        suite=_env(e, "SUITE", repo_name),
        label=_env(e, "LABEL", repo_name),
        codename=_env(e, "CODENAME", repo_name),
        components=components,
        architectures=tuple(_env(e, "ARCHITECTURES").split()),
        section=_env(e, "SECTION"),
        priority=_env(e, "PRIORITY"),
        limit=_env(e, "LIMIT", "0"),
        maintainer=_env(e, "MAINTAINER", f"apt-repo-action@{owner}"),
        homepage=_env(e, "HOMEPAGE", f"{e.get('GITHUB_SERVER_URL', '')}/{e.get('GITHUB_REPOSITORY', '')}"),
        override=_env(e, "OVERRIDE"),
        nfpm=_env(e, "NFPM", "/tmp/nfpm"),  # noqa: S108 - install location of the action's nfpm step
        signing_key=_env(e, "SIGNING_KEY"),
        signing_key_passphrase=_env(e, "SIGNING_KEY_PASSPHRASE"),
        allow_unsigned=_env(e, "ALLOW_UNSIGNED").lower() == "true",
        fail_on_changed_package=_env(e, "FAIL_ON_CHANGED_PACKAGE", "false").lower() == "true",
        published_url_input=_env(e, "PUBLISHED_URL"),
        import_from_repo=_env(e, "IMPORT_FROM_REPO"),
    )


@dataclass(frozen=True)
class Paths:
    """Work directories of one run. Created with mkdtemp (honours TMPDIR) and kept after the run
    (tests and debugging look at ``tmpdir/.repo``), only the gnupg home is removed."""

    tmpdir: Path
    repodir: Path

    @property
    def state(self) -> Path:
        """Working copy of the reprepro state (``.repo``), copied from scan-dir/.repo if present."""
        return self.tmpdir / ".repo"

    @property
    def gnupg(self) -> Path:
        return self.tmpdir / "gnupg"

    @property
    def keyring(self) -> Path:
        """Keyring package build dir (outside of scan-dir, the package is added explicitly)."""
        return self.tmpdir / "keyring"

    @property
    def published(self) -> Path:
        """Published packages downloaded for this run (published versions of changed rebuilds, kept keyring)."""
        return self.tmpdir / "published"

    @property
    def published_keyring(self) -> Path:
        """Newest published keyring package downloaded via published-url (for the version check only)."""
        return self.tmpdir / "published-keyring"
