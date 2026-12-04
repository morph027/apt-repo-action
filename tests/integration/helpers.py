"""Helpers of the integration tests (see the conftest docstring for the API)."""

from __future__ import annotations

import filecmp
import functools
import hashlib
import http.server
import os
import pwd
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTAINER_TOOL = ROOT / "tests" / "bin" / "container-tool"
# tools taken from CONTAINER_TOOL (rootless podman) if missing on the host
CONTAINER_TOOLS = ("reprepro", "apt-get")
# inputs cleared for every test
CLEARED_INPUTS = ("SIGNING_KEY", "SIGNING_KEY_PASSPHRASE", "ALLOW_UNSIGNED", "OVERRIDE")
UNSET_INPUTS = (
    *("SCAN_DIR", "KEYRING_NAME", "ORIGIN", "SUITE", "LABEL", "CODENAME", "COMPONENTS", "ARCHITECTURES", "SECTION"),
    *("PRIORITY", "LIMIT", "MAINTAINER", "HOMEPAGE", "FAIL_ON_CHANGED_PACKAGE", "PUBLISHED_URL", "IMPORT_FROM_REPO"),
    # set by run_import (dir output of bin/import.sh) like the action does, never inherited
    *("IMPORT_DIR", "RUNNER_TEMP"),
)
# make_deb: control fields if none are given
DEFAULT_FIELDS = "Section: misc\nPriority: optional"
# sun_path of a unix socket (108 bytes incl. NUL on Linux)
MAX_SOCKET_PATH = 107
# the agent socket of the action's gnupg home in the reprepro container: ${TMPDIR}/tmp.XXXXXXXX/gnupg/S.gpg-agent
AGENT_SOCKET_SUFFIX = "/tmp.XXXXXXXX/gnupg/S.gpg-agent"
# subprocesses are killed after this many seconds (a hanging server/agent must not block the suite)
TIMEOUT = 900

Expect = int | Literal["!"] | None


class Result(NamedTuple):
    """Exit code and combined stdout/stderr of a command."""

    returncode: int
    output: str


def which(cmd: str) -> str | None:
    """Path of a command on the current PATH (incl. the per-test bin dir)."""
    return shutil.which(cmd, path=os.environ.get("PATH"))


def in_ci() -> bool:
    """CI is set to a truthy value (GitHub Actions sets ``CI=true``)."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no")


def require(*tools: str) -> None:
    """Skip the test if one of the commands is unavailable, fail it instead in CI (``in_ci``): a missing tool must
    not turn CI green."""
    for tool in tools:
        if which(tool) is None:
            message = f"{tool} not installed"
            if in_ci():
                pytest.fail(f"{message} (CI is set, not skipping)", pytrace=False)
            pytest.skip(message)


def check_result(cmd: Sequence[str | Path], result: Result, expect: Expect) -> Result:
    """Fail the test unless the exit code matches ``expect`` (int: exactly, ``"!"``: non-zero, None: anything)."""
    if expect is None:
        return result
    ok = result.returncode != 0 if expect == "!" else result.returncode == expect
    if not ok:
        wanted = "non-zero" if expect == "!" else str(expect)
        args = " ".join(str(c) for c in cmd)
        pytest.fail(f"{args}: exit code {result.returncode}, expected {wanted}\n{result.output}", pytrace=False)
    return result


def run(
    *cmd: str | Path,
    env: dict[str, str | None] | None = None,
    cwd: Path | str | None = None,
    expect: Expect = None,
    input: str | bytes | None = None,
) -> Result:
    """Run a command: environment of the test (os.environ) plus ``env`` (None unsets), stdout and stderr combined,
    exit code checked against ``expect`` (see ``check_result``)."""
    full_env = dict(os.environ)
    for key, value in (env or {}).items():
        if value is None:
            full_env.pop(key, None)
        else:
            full_env[key] = value
    proc = subprocess.run(
        [str(c) for c in cmd],
        env=full_env,
        cwd=cwd,
        input=input.encode() if isinstance(input, str) else input,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=TIMEOUT,
        check=False,
    )
    return check_result(cmd, Result(proc.returncode, proc.stdout.decode(errors="replace")), expect)


def gpg_env(home: Path) -> dict[str, str | None]:
    return {"GNUPGHOME": str(home)}


LOOPBACK = ("--batch", "--pinentry-mode", "loopback", "--passphrase-fd", "0")


def gpg(home: Path | None, *args: str | Path, input: str | bytes | None = None, check: bool = True) -> bytes:
    """stdout of gpg (stderr is not mixed in, like ``$(gpg ...)``) on ``home`` (None: GNUPGHOME of the test),
    fails the test if gpg fails and ``check`` is set."""
    env = dict(os.environ) if home is None else {**os.environ, "GNUPGHOME": str(home)}
    proc = subprocess.run(
        ["gpg", *(str(a) for a in args)],
        env=env,
        input=input.encode() if isinstance(input, str) else input,
        capture_output=True,
        timeout=TIMEOUT,
        check=False,
    )
    if check and proc.returncode != 0:
        pytest.fail(
            f"gpg {' '.join(map(str, args))}: exit code {proc.returncode}\n{proc.stderr.decode()}", pytrace=False
        )
    return proc.stdout


def kill_agents(home: Path) -> None:
    run("gpgconf", "--kill", "all", env=gpg_env(home))


def cleanup_gnupg_homes(path: Path) -> None:
    """Stop the agents of all gnupg homes below ``path`` and remove their socket dirs (/run/user/<uid>/gnupg/d.*),
    every gpg call on a non-default home creates one."""
    markers = {"pubring.kbx", "trustdb.gpg", "gpg-agent.conf"}
    homes = sorted({Path(d) for d, _, files in os.walk(path) if markers & set(files)})
    if which("gpgconf") is None:
        return
    for home in homes:
        kill_agents(home)
        run("gpgconf", "--remove-socketdir", env=gpg_env(home))


def secure_dir(path: Path) -> Path:
    """``install -d -m 700``."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


# --- Packages indexes --------------------------------------------------------


def _versions(packages: Path, name: str) -> list[str] | None:
    """``Version:`` lines within 10 lines after each ``Package: <name>`` line (like ``grep -A10``), None if the
    package is not listed or the file does not exist."""
    try:
        lines = packages.read_text(encoding="utf-8", errors="replace").split("\n")
    except FileNotFoundError:
        return None
    starts = [i for i, line in enumerate(lines) if line == f"Package: {name}"]
    if not starts:
        return None
    return [
        line.removeprefix("Version: ") for i in starts for line in lines[i : i + 11] if line.startswith("Version: ")
    ]


def assert_package(packages: Path, name: str, version: str | None = None) -> None:
    """Assert that a package (optionally in this version) is listed in a Packages index."""
    versions = _versions(packages, name)
    assert versions is not None, f"package {name} not found in {packages}"
    if version:
        assert version in versions, f"package {name} version {version} not found in {packages}"


def refute_package(packages: Path, name: str) -> None:
    """Assert that a package is not listed in a Packages index (a missing file is fine)."""
    assert _versions(packages, name) is None, f"package {name} unexpectedly found in {packages}"


def refute_package_version(packages: Path, name: str, version: str) -> None:
    """Assert that a package version is not listed in a Packages index (a missing file is fine)."""
    assert version not in (_versions(packages, name) or []), (
        f"package {name} version {version} unexpectedly found in {packages}"
    )


def package_count(packages: Path, name: str) -> int:
    """Number of stanzas of package ``name`` in a Packages index."""
    return packages.read_text().split("\n").count(f"Package: {name}")


def deb_field(deb: Path, field: str) -> str:
    """Control field of a package (``dpkg-deb -f``)."""
    return run("dpkg-deb", "-f", deb, field, expect=0).output.rstrip("\n")


def version_gt(a: str, b: str) -> bool:
    """``dpkg --compare-versions <a> gt <b>``."""
    return run("dpkg", "--compare-versions", a, "gt", b).returncode == 0


def files_equal(a: Path, b: Path) -> bool:
    """``cmp -s``."""
    return filecmp.cmp(a, b, shallow=False)


def sha256(data: Path | bytes) -> str:
    """Hex SHA256 of a file or of bytes."""
    return hashlib.sha256(data if isinstance(data, bytes) else data.read_bytes()).hexdigest()


def has_line(path: Path, line: str) -> bool:
    """The file contains exactly this line."""
    return line in path.read_text().splitlines()


def output_value(path: Path, key: str) -> str:
    """Last value of ``key`` in a GITHUB_OUTPUT file ("" if not set)."""
    values = [line.split("=", 1)[1] for line in path.read_text().split("\n") if line.startswith(f"{key}=")]
    return values[-1] if values else ""


def built_keyrings(tmpdir: Path) -> list[Path]:
    """Keyring packages built by the runs below ``tmpdir`` (``<TMPDIR>/**/keyring/testrepo-keyring_*.deb``), sorted."""
    return [p for p in sorted(tmpdir.rglob("testrepo-keyring_*.deb")) if p.parent.name == "keyring"]


# --- signing keys --------------------------------------------------------------


class KeyGen:
    """Signing keys generated once per test module, see the ``gen_key`` fixture."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self._keys: dict[str, str] = {}

    def __call__(self, name: str, passphrase: str = "") -> str:
        """Armored secret key ``name`` (generated on first use, passphrase only used then), trailing newline
        stripped."""
        if name not in self._keys:
            require("gpg", "gpgconf")
            home = secure_dir(self.home(name))
            # passphrase via stdin, it may start with a dash
            uid = f"Test {name} <{name}@example.invalid>"
            gpg(home, *LOOPBACK, "--quiet", "--quick-gen-key", uid, "ed25519", "sign", "never", input=passphrase)
            armored = gpg(home, *LOOPBACK, "--quiet", "--armor", "--export-secret-keys", input=passphrase)
            self.path(name).write_bytes(armored)
            kill_agents(home)
            self._keys[name] = armored.decode().rstrip("\n")
        return self._keys[name]

    def path(self, name: str) -> Path:
        """File with the armored secret key (``<keys dir>/<name>.asc``), exists after ``gen_key(name)``."""
        return self.dir / f"{name}.asc"

    def home(self, name: str) -> Path:
        """GNUPGHOME the key was generated in (``<keys dir>/keygen-<name>``)."""
        return self.dir / f"keygen-{name}"

    def fingerprint(self, name: str) -> str:
        """Fingerprint of the (primary) key."""
        self(name)
        listing = gpg(None, "--show-keys", "--with-colons", self.path(name)).decode()
        return next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))


# --- HTTP servers ------------------------------------------------------------


class _QuietFiles(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


class _Redirect(http.server.BaseHTTPRequestHandler):
    target: int

    def do_GET(self) -> None:
        self.send_response(301)
        self.send_header("Location", f"http://127.0.0.1:{self.target}{self.path}")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


class Servers:
    """HTTP servers on 127.0.0.1 with a free port from the OS, served by threads of the test process (they keep
    serving while a subprocess like bin/repo.sh runs)."""

    def __init__(self) -> None:
        self._servers: list[http.server.ThreadingHTTPServer] = []

    def start(self, handler: type[http.server.BaseHTTPRequestHandler] | functools.partial) -> int:
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self._servers.append(httpd)
        return int(httpd.server_address[1])

    def stop(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._servers.clear()


# --- the per-test environment --------------------------------------------------


class Action:
    """Isolated environment of one test, see the conftest docstring."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp
        self._monkeypatch = monkeypatch
        self._servers = Servers()
        self.apt_root: Path | None = None

        # tools missing on the host: use the containerized ones via rootless podman
        if which("podman"):
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            for tool in CONTAINER_TOOLS:
                if which(tool) is None:
                    (bin_dir / tool).symlink_to(CONTAINER_TOOL)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        require("reprepro", "gpg", "gpgconf", "dpkg-deb", "nfpm")
        self.tmpdir = tmp / "tmp"
        reprepro = which("reprepro")
        socket = f"{self.tmpdir}{AGENT_SOCKET_SUFFIX}"
        if reprepro and Path(reprepro).resolve() == CONTAINER_TOOL and len(socket) > MAX_SOCKET_PATH:
            # container-tool binds the host agent socket into the gnupg home, gpg cannot sign with a longer path
            pytest.fail(f"agent socket path too long for container-tool ({len(socket)} > {MAX_SOCKET_PATH}): {socket}")

        # non-default GNUPGHOME gets its own agent socket, never touches the user's agent/keyring
        self.gnupghome = secure_dir(tmp / "gnupg")
        # never pop up a pinentry, a missing passphrase has to fail
        (self.gnupghome / "gpg-agent.conf").write_text(f"pinentry-program {shutil.which('false')}\n")
        # the action honors TMPDIR (temporary dirs), keeps repo output inside the test dir
        self.tmpdir.mkdir()
        self.github_output = tmp / "github_output"
        self.github_output.touch()
        self.scan_dir = tmp / "scan"
        self.scan_dir.mkdir()

        for name in UNSET_INPUTS:
            monkeypatch.delenv(name, raising=False)
        self.setenv(
            GNUPGHOME=str(self.gnupghome),
            TMPDIR=str(self.tmpdir),
            GITHUB_OUTPUT=str(self.github_output),
            GITHUB_REPOSITORY_OWNER="test-owner",
            GITHUB_SERVER_URL="https://github.com",
            GITHUB_REPOSITORY="test-owner/test-repo",
            REPO_NAME="testrepo",
            NFPM=which("nfpm"),
            SCAN_DIR=str(self.scan_dir),
            **dict.fromkeys(CLEARED_INPUTS, ""),
        )
        monkeypatch.chdir(self.scan_dir)

    def teardown(self) -> None:
        self.stop_server()
        kill_agents(self.gnupghome)
        cleanup_gnupg_homes(self.tmp)

    # --- environment and runs ----------------------------------------------------

    def setenv(self, **env: str | None) -> None:
        """Set (None: unset) environment variables for the rest of the test, restored afterwards."""
        for key, value in env.items():
            if value is None:
                self._monkeypatch.delenv(key, raising=False)
            else:
                self._monkeypatch.setenv(key, value)

    def run(self, *cmd: str | Path, expect: Expect = None, cwd: Path | None = None, **env: str | None) -> Result:
        """Run any command in the test environment plus ``env``, see ``helpers.run``."""
        return run(*cmd, env=env, cwd=cwd, expect=expect)

    def run_repo(self, *, expect: Expect = None, cwd: Path | None = None, **env: str | None) -> Result:
        """Run bin/repo.sh, its outputs are appended to GITHUB_OUTPUT."""
        return self.run(ROOT / "bin" / "repo.sh", expect=expect, cwd=cwd, **env)

    def run_import(self, *, expect: Expect = None, cwd: Path | None = None, **env: str | None) -> Result:
        """Run bin/import.sh with its own GITHUB_OUTPUT (``<tmp>/import_output``) and export its ``dir`` output as
        IMPORT_DIR (empty if none) for the following bin/repo.sh runs, like the action does."""
        import_output = self.tmp / "import_output"
        import_output.write_text("")
        result = self.run(ROOT / "bin" / "import.sh", cwd=cwd, **{"GITHUB_OUTPUT": str(import_output), **env})
        self.setenv(IMPORT_DIR=output_value(import_output, "dir"))
        return check_result([ROOT / "bin" / "import.sh"], result, expect)

    def gh_output(self, key: str) -> str:
        """Last value of ``key`` in GITHUB_OUTPUT ("" if not set)."""
        return output_value(self.github_output, key)

    def repo_dir(self) -> Path:
        """Repo output dir (``dir`` output) of the last bin/repo.sh run, fails the test if there is none (check
        ``gh_output("dir") == ""`` for runs without one)."""
        value = self.gh_output("dir")
        assert value, f"no dir output in {self.github_output}"
        return Path(value)

    def reuse_state(self) -> None:
        """Use the reprepro state (.repo) of the last bin/repo.sh run as scan-dir/.repo for the next run and clear
        GITHUB_OUTPUT."""
        states = sorted((p for p in self.tmpdir.glob("*/.repo") if p.is_dir()), key=lambda p: p.stat().st_mtime)
        if not states:
            pytest.fail(f"no reprepro state found in {self.tmpdir}", pytrace=False)
        target = self.scan_dir / ".repo"
        if target.exists() or target.is_symlink():
            shutil.rmtree(target)
        # cp -R: new timestamps (no copystat), the next run's state is the newest one then
        run("cp", "-R", states[-1], target, expect=0)
        self.github_output.write_text("")

    # --- packages ----------------------------------------------------------------

    def make_deb(
        self, name: str, version: str, arch: str, dest: Path | None = None, fields: str = DEFAULT_FIELDS
    ) -> Path:
        """Build a minimal binary package ``<dest>/<name>_<version>_<arch>.deb`` (dest: scan dir) from
        ``<tmp>/build/<name>_<version>_<arch>``. ``fields``: extra control fields, "" for none (no Section/Priority)."""
        dest = dest or self.scan_dir
        build = self.tmp / "build" / f"{name}_{version}_{arch}"
        (build / "DEBIAN").mkdir(parents=True, exist_ok=True)
        (build / "usr" / "share" / "doc" / name).mkdir(parents=True, exist_ok=True)
        dest.mkdir(parents=True, exist_ok=True)
        control = (
            f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\nMaintainer: Test <test@example.invalid>\n"
            f"Description: {name} test package\n"
        )
        if fields:
            control += f"{fields}\n"
        (build / "DEBIAN" / "control").write_text(control)
        (build / "usr" / "share" / "doc" / name / "README").write_text(f"{name} {version}\n")
        deb = dest / f"{name}_{version}_{arch}.deb"
        run("dpkg-deb", "--root-owner-group", "--build", build, deb, expect=0)
        return deb

    def rebuild_changed_deb(self, name: str, version: str, arch: str, target: Path, line: str = "changed") -> Path:
        """Rebuild a package of ``make_deb`` (same name, version, arch) with ``line`` appended to its README, i.e.
        different content. ``target``: the .deb to write, or a dir for ``<target>/<name>_<version>_<arch>.deb``."""
        build = self.tmp / "build" / f"{name}_{version}_{arch}"
        with (build / "usr" / "share" / "doc" / name / "README").open("a") as readme:
            readme.write(f"{line}\n")
        if target.is_dir():
            target = target / f"{name}_{version}_{arch}.deb"
        target.parent.mkdir(parents=True, exist_ok=True)
        run("dpkg-deb", "--root-owner-group", "--build", build, target, expect=0)
        return target

    def make_dsc(self, name: str, version: str, dest: Path | None = None, fields: str = "") -> Path:
        """Build a minimal native source package ``<dest>/<name>_<version>.dsc`` + ``.tar.gz`` (dest: scan dir)
        without dpkg-source. Like every .dsc it has no Section/Priority, ``fields`` are extra fields of the source
        stanza of its debian/control."""
        dest = dest or self.scan_dir
        build = self.tmp / "build" / f"{name}-{version}"
        tarball = f"{name}_{version}.tar.gz"
        (build / "debian" / "source").mkdir(parents=True, exist_ok=True)
        dest.mkdir(parents=True, exist_ok=True)
        control = f"Source: {name}\n"
        if fields:
            control += f"{fields}\n"
        control += (
            f"Maintainer: Test <test@example.invalid>\n\nPackage: {name}\nArchitecture: all\n"
            f"Description: {name} test package\n"
        )
        (build / "debian" / "control").write_text(control)
        (build / "debian" / "changelog").write_text(
            f"{name} ({version}) unstable; urgency=medium\n\n  * test\n\n"
            " -- Test <test@example.invalid>  Tue, 01 Dec 2026 00:00:00 +0000\n"
        )
        (build / "debian" / "source" / "format").write_text("3.0 (native)\n")
        run("tar", "-C", build.parent, "-czf", dest / tarball, build.name, expect=0)
        data = (dest / tarball).read_bytes()
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        sha256 = hashlib.sha256(data).hexdigest()
        dsc = dest / f"{name}_{version}.dsc"
        dsc.write_text(
            f"Format: 3.0 (native)\nSource: {name}\nBinary: {name}\nArchitecture: all\nVersion: {version}\n"
            f"Maintainer: Test <test@example.invalid>\nChecksums-Sha256:\n {sha256} {len(data)} {tarball}\n"
            f"Files:\n {md5} {len(data)} {tarball}\n"
        )
        return dsc

    # --- dated keys --------------------------------------------------------------

    def dated_home(self, name: str) -> Path:
        """GNUPGHOME of a dated key (``<tmp>/dated-<name>``)."""
        return self.tmp / f"dated-{name}"

    @staticmethod
    def _dated_passphrase(passphrase: str | None) -> str:
        return os.environ.get("DATED_PASSPHRASE", "") if passphrase is None else passphrase

    def dated_gpg(self, name: str, epoch: int, *args: str, passphrase: str | None = None) -> None:
        """gpg on the home of dated key ``name`` with frozen faked system time ``epoch`` (e.g. ``--quick-gen-key``),
        passphrase (loopback, stdin) default: DATED_PASSPHRASE or none. Fails the test if gpg fails."""
        home = secure_dir(self.dated_home(name))
        gpg(
            home,
            *LOOPBACK,
            "--quiet",
            "--faked-system-time",
            f"{epoch}!",
            *args,
            input=self._dated_passphrase(passphrase),
        )
        kill_agents(home)

    def dated_key(
        self,
        name: str,
        what: Literal["fingerprint", "export-secret-keys"],
        passphrase: str | None = None,
    ) -> str:
        """Fingerprint or armored secret key(s) of dated key ``name`` (trailing newline stripped), binary public key:
        ``dated_public_key``."""
        if what == "export-secret-keys":
            return self.dated_keys(name, passphrase=passphrase)
        listing = gpg(self.dated_home(name), "--with-colons", "--list-keys").decode().splitlines()
        return next(line.split(":")[9] for line in listing if line.split(":")[0] == "fpr")

    def dated_public_key(self, name: str) -> bytes:
        """Binary public key export of dated key ``name``."""
        return gpg(self.dated_home(name), "--export")

    def dated_keys(self, *names: str, passphrase: str | None = None) -> str:
        """signing-key secret with several dated keys."""
        passphrase = self._dated_passphrase(passphrase)
        exports = [
            gpg(self.dated_home(name), *LOOPBACK, "--armor", "--export-secret-keys", input=passphrase, check=False)
            for name in names
        ]
        return b"".join(exports).decode().rstrip("\n")

    # --- signatures --------------------------------------------------------------

    def verify_signature(self, repo: Path, codename: str, key: Path) -> None:
        """Verify InRelease and Release.gpg of a distribution against an armored or binary public key file."""
        keyring = self.tmp / "verify-keyring.gpg"
        dearmored = subprocess.run(
            ["gpg", "--dearmor"], input=key.read_bytes(), capture_output=True, timeout=TIMEOUT, check=False
        )
        if dearmored.returncode == 0:
            keyring.write_bytes(dearmored.stdout)
        else:
            shutil.copyfile(key, keyring)
        dists = repo / "dists" / codename
        run("gpgv", "--keyring", keyring, dists / "InRelease", expect=0)
        run("gpgv", "--keyring", keyring, dists / "Release.gpg", dists / "Release", expect=0)

    # --- apt client ------------------------------------------------------------

    def apt_setup(self, sources_line: str) -> Path:
        """Private apt client root ``<tmp>/apt`` (no root privileges, host apt config untouched) with this
        sources.list line, sets ``apt_root``. Files referenced by the apt config (e.g. signed-by keys) have to live
        below it. Skips without apt-get. Keeps existing files (trusted keys) except status and sources.list."""
        require("apt-get")
        root = self.tmp / "apt"
        for sub in (
            "etc/apt/trusted.gpg.d", "etc/apt/sources.list.d", "etc/apt/preferences.d", "etc/apt/apt.conf.d",
            "var/lib/apt/lists/partial", "var/cache/apt/archives/partial", "var/lib/dpkg", "download",
        ):  # fmt: skip
            (root / sub).mkdir(parents=True, exist_ok=True)
        (root / "var/lib/dpkg/status").write_text("")
        (root / "etc/apt/sources.list").write_text(f"{sources_line}\n")
        self.apt_root = root
        return root

    def apt_client(self, *args: str, expect: Expect = None) -> Result:
        """apt-get against ``apt_root`` (assignable, e.g. a copied root), downloads go to ``<apt_root>/download``."""
        root = self.apt_root
        assert root is not None, "apt_setup first"
        return self.run(
            "apt-get", "-q",
            "-o", f"Dir={root}",
            "-o", f"Dir::State::status={root}/var/lib/dpkg/status",
            "-o", "Debug::NoLocking=1",
            "-o", f"APT::Sandbox::User={pwd.getpwuid(os.getuid()).pw_name}",
            "-o", "APT::Architecture=amd64",
            "-o", "APT::Update::Error-Mode=any",
            *args,
            expect=expect, cwd=root / "download",
        )  # fmt: skip

    # --- HTTP ----------------------------------------------------------------------

    def serve_dir(self, directory: Path) -> int:
        """Serve a directory via HTTP on 127.0.0.1 until the end of the test (or ``stop_server``), returns the port."""
        return self._servers.start(functools.partial(_QuietFiles, directory=str(directory)))

    def serve_redirect(self, target_port: int) -> int:
        """Redirect (301) every GET to the same path on another local port, returns the port."""
        handler = type("Redirect", (_Redirect,), {"target": target_port})
        return self._servers.start(handler)

    def stop_server(self) -> None:
        """Stop all servers of this test (also done at teardown)."""
        self._servers.stop()
