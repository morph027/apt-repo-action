"""Fixtures of the integration tests: bin/repo.sh and bin/import.sh end to end.

Every test below tests/integration gets the ``integration`` marker automatically (``pytest -m "not integration"`` or
``pytest tests/unit`` skips them). The package is ``integration`` (``__init__.py``), import helpers relatively::

    from .helpers import ROOT, Action, KeyGen, assert_package, refute_package, refute_package_version, require

Fixtures
--------
``action`` -> ``helpers.Action`` (function scope)
    Isolated environment, set in ``os.environ`` (via monkeypatch, restored after the test) so every subprocess
    inherits it:

    - reprepro/apt-get missing on the host and podman available: symlinks to tests/bin/container-tool in
      ``<tmp>/bin``, first on PATH. Skips (fails in CI, see ``require``) unless reprepro, gpg, gpgconf, dpkg-deb,
      nfpm are available.
    - GNUPGHOME=``action.gnupghome`` (0700, gpg-agent.conf ``pinentry-program false``), TMPDIR=``action.tmpdir``,
      GITHUB_OUTPUT=``action.github_output`` (empty file), GITHUB_REPOSITORY_OWNER=test-owner,
      GITHUB_SERVER_URL=https://github.com, GITHUB_REPOSITORY=test-owner/test-repo, REPO_NAME=testrepo,
      NFPM=<path of nfpm>, SCAN_DIR=``action.scan_dir``; SIGNING_KEY, SIGNING_KEY_PASSPHRASE, ALLOW_UNSIGNED,
      OVERRIDE are "", all other inputs and IMPORT_DIR, RUNNER_TEMP are unset.
    - cwd is the scan dir (``monkeypatch.chdir``; change it with the ``monkeypatch`` fixture or ``cwd=``).
    - ``action.tmp`` is the test dir: a short dir ``<basetemp>/<first 12 chars of the test
      name without test_><N>``, NOT ``tmp_path`` (don't use ``tmp_path`` next to it). With container-tool the agent
      socket ``$TMPDIR/tmp.XXXXXXXX/gnupg/S.gpg-agent`` must fit into 107 bytes, the fixture fails otherwise (use a
      shorter ``--basetemp``).
    - teardown: stops the HTTP servers, kills the agents and removes the socket dirs of all gnupg homes below
      ``action.tmp`` (``cleanup_gnupg_homes``).

``gen_key`` -> ``helpers.KeyGen`` (module scope: one generation per module and xdist worker)
    - ``gen_key(name: str, passphrase: str = "") -> str``: armored ed25519 secret key "Test <name>
      <<name>@example.invalid>" (no expiry), generated on first use, trailing newline stripped,
      e.g. ``action.setenv(SIGNING_KEY=gen_key("plain"))``.
    - ``gen_key.path(name) -> Path`` (``<keys dir>/<name>.asc``), ``gen_key.home(name) -> Path``
      (``keygen-<name>``, e.g. ``gpg(gen_key.home("other"), "--export", "--armor")``), ``gen_key.fingerprint(name)``.

``Action`` API (``Expect = int | "!" | None``: the exact exit code, ``"!"``: non-zero, None: unchecked; a mismatch
fails the test with the output)
    - ``setenv(**env: str | None)``: set/unset (None) environment variables for the rest of the test.
    - ``run(*cmd, expect=None, cwd=None, **env) -> Result``: any command with extra environment ``env``; ``Result``
      is a NamedTuple ``(returncode, output)``, output = stdout + stderr combined.
    - ``run_repo(*, expect=None, cwd=None, **env) -> Result``: bin/repo.sh, outputs appended to GITHUB_OUTPUT.
    - ``run_import(*, expect=None, cwd=None, **env) -> Result``: bin/import.sh with GITHUB_OUTPUT
      ``<tmp>/import_output``, then exports its ``dir`` output as IMPORT_DIR ("" if none): ``os.environ["IMPORT_DIR"]``.
    - ``gh_output(key) -> str``: last value of ``key`` in GITHUB_OUTPUT, "" if missing.
    - ``repo_dir() -> Path``: ``dir`` output of the last bin/repo.sh run, fails if empty (for runs without one use
      ``assert action.gh_output("dir") == ""``).
    - ``reuse_state()``: newest ``$TMPDIR/*/.repo`` -> ``scan_dir/.repo`` (``cp -R``), clears GITHUB_OUTPUT.
    - ``make_deb(name, version, arch, dest=None, fields=DEFAULT_FIELDS) -> Path``:
      ``<dest or scan_dir>/<name>_<version>_<arch>.deb``, built from ``<tmp>/build/<name>_<version>_<arch>``
      (control + usr/share/doc/<name>/README "<name> <version>"); default fields "Section: misc\\nPriority:
      optional", ``fields=""`` for none.
    - ``rebuild_changed_deb(name, version, arch, target, line="changed") -> Path``: rebuild a ``make_deb`` package
      with ``line`` appended to its README (same name/version/arch, other content) as ``target`` (a .deb or a dir).
    - ``make_dsc(name, version, dest=None, fields="") -> Path``: native ``<name>_<version>.dsc`` + ``.tar.gz``
      (built in ``<tmp>/build/<name>-<version>``), ``fields``: extra lines of the debian/control source stanza.
    - ``dated_gpg(name, epoch: int, *gpg_args, passphrase=None)``: gpg (``--batch --quiet --pinentry-mode loopback``,
      passphrase on stdin) with ``--faked-system-time <epoch>!`` on home ``dated_home(name)`` = ``<tmp>/dated-<name>``,
      e.g. ``action.dated_gpg("one", 1577836800, "--quick-gen-key", "One <one@example.invalid>", "ed25519", "sign",
      "20y")``. Fails the test if gpg fails. ``passphrase`` None: env DATED_PASSPHRASE or "".
    - ``dated_key(name, "fingerprint" | "export-secret-keys", passphrase=None) -> str`` (trailing newline stripped),
      ``dated_public_key(name) -> bytes`` (binary), ``dated_keys(*names, passphrase=None) -> str`` (signing-key
      secret with several keys).
    - ``verify_signature(repo: Path, codename: str, key: Path)``: gpgv of InRelease and Release.gpg against an armored
      or binary public key file, fails the test otherwise.
    - ``apt_setup(sources_line) -> Path``: private apt root ``<tmp>/apt`` (skips without apt-get), sets
      ``action.apt_root`` (assignable, e.g. to a copy); files referenced by the config must live below it.
      ``apt_client(*apt_get_args, expect=None) -> Result``: apt-get against ``action.apt_root``, cwd/downloads
      ``<apt_root>/download``.
    - ``serve_dir(directory) -> int`` (port), ``serve_redirect(target_port) -> int`` (301 to the same path on the
      target port): threaded in-process servers on 127.0.0.1 with a free port from the OS, serving while subprocesses
      run; ``stop_server()`` stops all of them (also at teardown).

Plain functions in ``helpers``
    ``require(*tools)`` (skip if one is missing from PATH, incl. the container-tool fallback; fails instead if env
    ``CI`` is truthy, so a missing tool cannot turn CI green), ``assert_package(packages: Path, name, version=None)``,
    ``refute_package(packages, name)``, ``refute_package_version(packages, name, version)`` (Packages index checks,
    ``Version:`` within 10 lines after ``Package: <name>``; refute_* accept a missing file), ``package_count(packages,
    name)``, ``run(*cmd, env=None, cwd=None, expect=None, input=None) -> Result``, ``gpg(home | None, *args,
    input=None, check=True) -> bytes`` (stdout only), ``kill_agents(home)``, ``files_equal(a, b)``, ``sha256(path |
    bytes)``, ``has_line(path, line)``, ``output_value(github_output_file, key)``, ``deb_field(deb, field)``,
    ``version_gt(a, b)``, ``built_keyrings(tmpdir)``, ``cleanup_gnupg_homes(path)``; constants ``ROOT``,
    ``DEFAULT_FIELDS``, ``TIMEOUT``. Helpers of the test_repo_*.py modules are in ``repo_helpers``.

Tests are isolated (own tmp dir, GNUPGHOME, ports from the OS) and run in parallel (``-n auto`` in addopts of
pyproject.toml, ``-n0`` to debug with pdb or ``-s``); keep new tests free of shared state outside ``action.tmp``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from .helpers import Action, KeyGen, cleanup_gnupg_homes

HERE = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test of tests/integration with ``integration``."""
    for item in items:
        if item.path.is_relative_to(HERE):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="module")
def gen_key(tmp_path_factory: pytest.TempPathFactory) -> Iterator[KeyGen]:
    """Signing keys generated once per test module, see the module docstring."""
    directory = tmp_path_factory.mktemp("keys")
    yield KeyGen(directory)
    cleanup_gnupg_homes(directory)


@pytest.fixture
def action(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Action]:
    """Isolated environment for one test, see the module docstring."""
    # a short dir instead of tmp_path: with container-tool, the action's agent socket below TMPDIR must fit into
    # sun_path (107 bytes), tmp_path (test name, plus popen-gw<N> with xdist) is too long for that
    tmp = tmp_path_factory.mktemp(request.node.name.removeprefix("test_")[:12])
    env = Action(tmp, monkeypatch)
    try:
        yield env
    finally:
        env.teardown()
