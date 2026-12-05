"""Import the packages of existing repositories (import-from-repo-url) into a fresh import dir.

import-from-repo-url lists one repository per line in mirror.list syntax (``deb[-<arch>] [options] <url> <codename>
<component>...``, ``deb-src ...``, a literal ``\\n`` also separates lines). Per distribution its Release (or
InRelease) is fetched, per component/architecture the Packages (Sources) index verified against the SHA256 of the
Release, then the pool files of the index whose path (Packages ``Filename``, Sources ``Directory``/file) matches
import-from-repo-regex (a Python regex, ``re.search``), verified against the SHA256 and Size of the index.

Trust: signatures are not verified (the import runs before the repo step, there are no keys yet), the transport
(use HTTPS) and the Release hashes are trusted. The repo step verifies the published index separately
(published-url) and signs the new repository.

Everything goes into fresh temp dirs created here, nothing that existed before is reused or deleted:
- the import dir is handed to the repo step via the dir output (IMPORT_DIR there), kept apart from scan-dir
- downloads and indexes live in a work dir, removed when done; downloads are stored flat by basename in
  ``<work dir>/downloads`` and moved into the import dir
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from debian import deb822

from . import gha, http, index, proc

# .deb files only (no .udeb, no source files)
DEFAULT_REGEX = r"\.deb$"
# the escaped groups/alternatives of the find -regex (emacs) syntax of v3
_FIND_STYLE_RE = re.compile(r"\\[()|]")
FAILURE_TITLE = "Import failed"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _echo(line: str) -> None:
    """gha.echo without URL passwords."""
    gha.echo(http.redact(line))


def _warning(title: str, message: str) -> None:
    gha.warning(title, http.redact(message))


# --- mirror.list ---

_DEB_LINE_RE = re.compile(
    r"[\t ]*(?P<type>deb-src|deb)(?:-(?P<arch>[\w\-]+))?[\t ]+(?:\[(?P<options>[^\]]+)\][\t ]+)?"
    r"(?P<uri>\S+)[\t ]+(?P<components>.+)",
    re.ASCII,
)


@dataclass(frozen=True)
class Source:
    """A deb/deb-src line: archs is empty for deb-src."""

    kind: str
    archs: tuple[str, ...]
    uri: str
    distribution: str
    components: tuple[str, ...]


def dpkg_architecture() -> str:
    """``dpkg --print-architecture``, the run fails if it does not work."""
    try:
        result = proc.run(["dpkg", "--print-architecture"], check=False, capture=True)
    except proc.MissingTool:
        problem = "dpkg not found"
    else:
        arch = result.stdout.strip()
        if result.returncode == 0 and arch:
            return arch
        problem = result.stderr.strip() or f"exit code {result.returncode}"
    gha.fail(
        "Unknown architecture",
        f"dpkg --print-architecture failed ({problem}), it is needed for a deb line of import-from-repo-url "
        "without architecture: use deb-<arch> or [arch=<arch>,...].",
    )


def parse_mirror_list(text: str, default_arch: Callable[[], str] = dpkg_architecture) -> list[Source]:
    """The deb/deb-src lines of a mirror.list. Comments and blank lines are ignored, other lines are warned about.
    default_arch is called once, for the first deb line without architecture."""
    sources: list[Source] = []
    defaultarch: str | None = None
    for number, line in enumerate(text.split("\n"), 1):
        if re.match(r"\s*#", line) or not line.strip():
            continue
        m = _DEB_LINE_RE.fullmatch(line)
        if not m:
            _warning(
                "Unsupported import-from-repo-url line",
                f"Line {number} is ignored, it is no deb/deb-src line: {line.strip()}",
            )
            continue
        words = m.group("components").split()
        archs: tuple[str, ...] = ()
        if m.group("type") == "deb":
            for option in (m.group("options") or "").split():
                key, _, value = option.partition("=")
                if key == "arch" and value:
                    archs = tuple(a for a in value.split(",") if a)
            if not archs and m.group("arch"):
                archs = (m.group("arch"),)
            if not archs:
                if defaultarch is None:
                    defaultarch = default_arch()
                archs = (defaultarch,)
        sources.append(Source(m.group("type"), archs, m.group("uri"), words[0], tuple(words[1:])))
    return sources


def _join(uri: str, path: str) -> str:
    return f"{uri.rstrip('/')}/{path}"


# --- indexes ---


@dataclass(frozen=True)
class File:
    """A pool file listed in an index."""

    url: str
    sha256: str
    size: int | None
    # path in the repository (Packages Filename, Sources Directory/file), matched by import-from-repo-regex
    filename: str

    @property
    def name(self) -> str:
        return self.filename.rsplit("/", 1)[-1]


def index_files(paragraphs: list[deb822.Deb822], kind: str, uri: str, where: str) -> list[File]:
    """The pool files of Packages (kind deb) or Sources (deb-src) paragraphs, unsafe or unverifiable entries are
    skipped with a warning."""
    files: list[File] = []

    def invalid(what: str, problem: str) -> None:
        _warning("Invalid index entry", f"{what} in {where} is ignored: {problem}.")

    def add(filename: str, sha256: str, size: str, suffixes: tuple[str, ...], what: str) -> None:
        sha256 = sha256.lower()
        problem = index.invalid_index_path(filename, suffixes)
        if problem:
            invalid(f"{what} {filename!r}", problem)
        elif not _SHA256_RE.fullmatch(sha256):
            invalid(f"{what} {filename}", "no valid SHA256")
        elif size and not (size.isascii() and size.isdigit()):
            invalid(f"{what} {filename}", f"invalid Size {size!r}")
        else:
            files.append(File(_join(uri, filename), sha256, int(size) if size else None, filename))

    for p in paragraphs:
        what = f"{p.get('Package', '?')} {p.get('Version', '?')}"
        if kind == "deb":
            if "Filename" in p:
                add(p["Filename"], p.get("SHA256", ""), p.get("Size", ""), index.BINARY_SUFFIXES, what)
            else:
                invalid(what, "no Filename")
            continue
        checksums = p.get("Checksums-Sha256") or []
        # deb822.Sources: a list of {sha256, size, name} (a dict for a single-line value)
        entries = checksums if isinstance(checksums, list) else [checksums]
        if not entries:
            invalid(what, "no Checksums-Sha256")
            continue
        directory = p.get("Directory", "")
        for entry in entries:
            name = entry.get("name", "")
            if len(entry) != 3 or " " in name or "/" in name:
                invalid(what, f"invalid Checksums-Sha256 line {' '.join(entry.values())!r}")
                continue
            add(
                f"{directory}/{name}" if directory else name,
                entry["sha256"],
                entry["size"],
                index.SOURCE_SUFFIXES,
                what,
            )
    return files


class _Importer:
    def __init__(self, work_dir: Path, allow_failure: bool) -> None:
        # the downloads, flat (the basenames are unique, see _unique_names)
        self.downloads = work_dir / "downloads"
        self.work_dir = work_dir
        self.allow_failure = allow_failure
        self.failures = 0
        self._releases: dict[tuple[str, str], deb822.Release | None] = {}
        self._insecure: set[str] = set()
        # (uri, distribution) of the Releases without SHA256 already reported
        self._no_sha256: set[tuple[str, str]] = set()

    def fail(self, message: str) -> None:
        """A failure: an error (the import fails), a warning with import-from-repo-failure-allow."""
        self.failures += 1
        (gha.warning if self.allow_failure else gha.error)(FAILURE_TITLE, http.redact(message))

    def release(self, uri: str, distribution: str) -> deb822.Release | None:
        """The (In)Release of a distribution, None (after a failure) if it cannot be fetched."""
        key = (uri, distribution)
        if key not in self._releases:
            self._releases[key] = self._fetch_release(uri, distribution)
        return self._releases[key]

    def _fetch_release(self, uri: str, distribution: str) -> deb822.Release | None:
        problems = []
        for name in ("Release", "InRelease"):
            url = _join(uri, f"dists/{distribution}/{name}")
            fd, tmp = tempfile.mkstemp(prefix="release.", dir=self.work_dir)
            os.close(fd)
            dest = Path(tmp)
            try:
                response = http.fetch(http.cache_busting(url), dest, index.MAX_RELEASE_BYTES)
                if response.ok:
                    _echo(f"Fetched {url}")
                    return index.parse_release(dest.read_bytes())
            finally:
                dest.unlink(missing_ok=True)
            problems.append(f"{url} ({response.error})")
        self.fail(f"Could not fetch the Release of {uri} {distribution}: {', '.join(problems)}.")
        return None

    def index(self, source: Source, release: deb822.Release, path: str) -> list[File]:
        """The files of dists/<distribution>/<path> (Packages or Sources, any compression listed in the Release)."""
        dist_url = _join(source.uri, f"dists/{source.distribution}/")
        result = index.fetch_index(dist_url, release, path, self.work_dir)
        if result.url:
            _echo(f"Fetched {result.url}")
            return index_files(result.paragraphs, source.kind, source.uri, result.url)
        if result.failures:
            self.fail(f"Could not fetch {dist_url}{path}: {', '.join(result.failures)}.")
        else:
            self.fail(f"{dist_url}{path} is not listed in the Release of {source.distribution}.")
        return []

    def files(self, sources: list[Source]) -> list[File]:
        """The files listed in the indexes of all sources, the first one of every URL."""
        found: dict[str, File] = {}
        for source in sources:
            if not source.components:
                self.fail(
                    f"{source.uri} {source.distribution}: flat repositories (without components) are not supported."
                )
                continue
            if not re.match(r"https?://", source.uri):
                self.fail(f"{source.uri}: only http:// and https:// URLs are supported.")
                continue
            if source.uri.startswith("http://") and source.uri not in self._insecure:
                self._insecure.add(source.uri)
                _warning(
                    "Insecure import-from-repo-url",
                    f"{source.uri} is not HTTPS, imported packages could be tampered with in transit.",
                )
            release = self.release(source.uri, source.distribution)
            if release is None:
                continue
            if not release.get("SHA256"):
                if (source.uri, source.distribution) not in self._no_sha256:
                    self._no_sha256.add((source.uri, source.distribution))
                    self.fail(
                        f"The Release of {source.uri} {source.distribution} has no SHA256 field (e.g. only MD5Sum or "
                        "SHA1), its indexes cannot be verified: since v4 they are verified against the SHA256 of the "
                        "Release only."
                    )
                continue
            for component in source.components:
                if source.kind == "deb-src":
                    paths = [f"{component}/source/Sources"]
                else:
                    paths = [f"{component}/binary-{arch}/Packages" for arch in source.archs]
                for path in paths:
                    for file in self.index(source, release, path):
                        found.setdefault(file.url, file)
        return list(found.values())

    def download(self, file: File) -> Path | None:
        """Download a file into the work dir, None after a failure (nothing is left then)."""
        try:
            target = index.path_inside(self.downloads, file.name)
        except ValueError as exc:
            self.fail(str(exc))
            return None
        try:
            self.downloads.mkdir(exist_ok=True)
            _echo(f"Downloading {file.url}")
            problem = index.download(file.url, target, file.sha256, file.size)
            if not problem:
                target.chmod(0o644)
                return target
            if problem.startswith("does not match"):
                self.fail(f"{file.url} {problem}.")
            else:
                self.fail(f"Could not download {file.url} ({problem}).")
        except OSError as exc:
            self.fail(f"Could not store {file.url} as {target}: {exc}")
        target.unlink(missing_ok=True)
        return None

    def stop_on_failure(self) -> None:
        if self.failures and not self.allow_failure:
            raise gha.ActionFailed(1)


def _unique_names(files: list[File], importer: _Importer) -> list[File]:
    """The files without a second one of the same basename (they all go into the import dir): skipped if it has the
    same SHA256, a failure if it differs."""
    first: dict[str, File] = {}
    unique = []
    for file in files:
        name = file.name
        other = first.setdefault(name, file)
        if other is file:
            unique.append(file)
        elif other.sha256 == file.sha256:
            _echo(f"Skipping {file.url}, identical to {other.url}")
        else:
            importer.fail(f"{file.url} differs from {other.url}, both would be imported as {name}.")
    return unique


def _compile_regex(pattern: str) -> re.Pattern[str]:
    """import-from-repo-regex, a failure if invalid, a warning if it looks like the find -regex syntax of v3."""
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        gha.fail("Invalid import-from-repo-regex", f"{pattern}: {exc}")
    if _FIND_STYLE_RE.search(pattern):
        gha.warning(
            "find-style import-from-repo-regex",
            f"{pattern} contains \\(, \\) or \\|, which match literal characters: since v4 it is a Python "
            "regex searched in the pool path (like pool/main/h/hello/hello_1.0_amd64.deb), not a find -regex. "
            "The README example ^.*_\\(arm64\\|all\\)\\.deb becomes _(arm64|all)\\.deb$",
        )
    return regex


# a pool path is relative (pool/...), without the mirror host: an absolute path or a "/" before pool/ (like
# apt-mirror's <base_path>/mirror/<host>/<path>/pool/...) usually matches nothing (but dists/<suite>/pool/... does)
_LAYOUT_RE = re.compile(r"^\^?/|/pool/")


def _warn_layout_regex(pattern: str, sources: list[Source]) -> None:
    """A warning, when import-from-repo-regex matched nothing, if it looks like a path of the apt-mirror directory
    layout of v3 (absolute, a dir before pool/ or the host of a repo). Not when something matched: a "/" before
    pool/ is legitimate for Filenames like dists/<suite>/pool/... (e.g. Docker's repo)."""
    # urlsplit lowercases the hostname, DNS names are case-insensitive
    hosts = {urllib.parse.urlsplit(s.uri).hostname or "" for s in sources}
    lowered = pattern.lower()
    if _LAYOUT_RE.search(pattern) or any(h and (h in lowered or re.escape(h) in lowered) for h in hosts):
        gha.warning(
            "apt-mirror-style import-from-repo-regex",
            f"{pattern} looks like a path of the apt-mirror directory layout (absolute, a dir before pool/ or the "
            "repo host): since v4 it is a Python regex searched in the pool path (like "
            "pool/main/h/hello/hello_1.0_amd64.deb).",
        )


def main() -> None:
    env = os.environ
    work_root = env.get("RUNNER_TEMP") or env.get("TMPDIR") or "/tmp"  # noqa: S108
    import_dir = tempfile.mkdtemp(prefix="apt-repo-action-import.", dir=work_root)
    work_dir = tempfile.mkdtemp(prefix="apt-repo-action-mirror.", dir=work_root)
    try:
        _import(Path(import_dir), Path(work_dir))
    finally:
        with proc.signals_deferred():
            shutil.rmtree(work_dir, ignore_errors=True)


def _import(import_dir: Path, work_dir: Path) -> None:
    env = os.environ
    gha.set_outputs(dir=str(import_dir))

    # a literal \n (backslash, n) separates lines too, e.g. for a single-line input. Removed from the environment
    # (it may contain passwords), dpkg is the only child
    repos = env.pop("IMPORT_FROM_REPO", "").replace("\\n", "\n")
    if not repos:
        gha.notice("Skipping", "Skipping import")
        return

    importer = _Importer(work_dir, env.get("IMPORT_FROM_REPO_FAILURE_ALLOW", "").lower() == "true")
    regex = _compile_regex(env.get("IMPORT_FROM_REPO_REGEX") or DEFAULT_REGEX)
    sources = parse_mirror_list(repos)

    files = importer.files(sources)
    importer.stop_on_failure()
    if not files:
        if not importer.failures:
            importer.fail("The import-from-repo-url indexes list no packages, nothing to import.")
        importer.stop_on_failure()
        return

    # filter before downloading, on the path in the repository
    wanted = [f for f in files if regex.search(f.filename)]
    gha.echo(f"{len(wanted)} of {len(files)} listed files match import-from-repo-regex {regex.pattern}")
    if not wanted:
        _warn_layout_regex(regex.pattern, sources)
        # the repo step would publish a repo without the previously published packages
        importer.fail(
            f"None of the {len(files)} files listed in the import-from-repo-url indexes match import-from-repo-regex "
            f"{regex.pattern} (searched in the pool path, like pool/main/h/hello/hello_1.0_amd64.deb), nothing to "
            "import."
        )
        importer.stop_on_failure()
        return
    wanted = _unique_names(wanted, importer)
    importer.stop_on_failure()
    downloaded = []
    for file in wanted:
        target = importer.download(file)
        importer.stop_on_failure()
        if target is not None:
            downloaded.append(target)

    for src in downloaded:
        # the work dir is removed afterwards, no need for a second copy
        dst = import_dir / src.name
        shutil.move(src, dst)
        gha.echo(f"renamed '{src}' -> '{dst}'")
