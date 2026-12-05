"""The currently published repository (e.g. the GitHub Pages base_url): its verified package index keeps published
packages and the keyring version consistent even without (full) import."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import NamedTuple

from debian import deb822

from . import debs, gha, gpg, http, index
from .config import Config, Paths
from .index import MAX_RELEASE_BYTES, invalid_index_path, path_inside

# C locale [[:space:]]
_URL_RE = re.compile(r"https?://[^ \t\n\v\f\r]+")
# fields an entry of the published index needs
_FIELDS = ("Package", "Version", "Architecture", "SHA256", "Filename")


def derive_url(published_url: str, import_from_repo: str) -> str:
    """published-url, falling back to the first URL of import-from-repo-url, with a trailing "/" (may be "")."""
    url = published_url
    if not url and import_from_repo:
        m = _URL_RE.search(import_from_repo)
        url = m.group(0) if m else ""
    if url and not url.endswith("/"):
        url += "/"
    return url


class Entry(NamedTuple):
    """A package of the published index."""

    package: str
    version: str
    architecture: str
    # lower case
    sha256: str
    filename: str
    # None if the index has no Size for it
    size: int | None


def entries(paragraphs: list[deb822.Deb822], url: str) -> list[Entry]:
    """The entries of the Packages paragraphs. Paragraphs without one of the fields, with an unsafe Filename or an
    invalid Size are skipped with a warning."""
    result = []
    for paragraph in paragraphs:
        values = tuple(paragraph.get(f) or "" for f in _FIELDS)
        p, v, a, sha256, filename = values
        size = paragraph.get("Size") or ""
        missing = [f for f, value in zip(_FIELDS, values, strict=True) if not value]
        if missing:
            problem = f"it has no {', '.join(missing)}"
        elif problem := invalid_index_path(filename):
            problem = f"its Filename {filename!r} is not safe: {problem}"
        elif size and not (size.isascii() and size.isdigit()):
            problem = f"its Size {size!r} is no number"
        if problem:
            gha.warning(
                "Invalid index entry",
                f"{p or '?'} {v or '?'} ({a or '?'}) in the index of {url} is ignored, {problem}.",
            )
            continue
        result.append(Entry(p, v, a, sha256.lower(), filename, int(size) if size else None))
    return result


class Published:
    def __init__(self, cfg: Config, paths: Paths) -> None:
        self.cfg = cfg
        self.paths = paths
        self.url: str = derive_url(cfg.published_url_input, cfg.import_from_repo)
        # (package, version, architecture) -> first entry in index order
        self.index: dict[tuple[str, str, str], Entry] = {}
        # without duplicates, in index order
        self.all_entries: list[Entry] = []

    def _fetch(self, path: str, dest: Path, max_bytes: int) -> http.Response:
        return http.fetch(http.cache_busting(f"{self.url}{path}"), dest, max_bytes)

    def download(self, entry: Entry, dest: Path) -> Path:
        """Download a published package (verified against the SHA256 and Size of the published index) into the dir
        dest."""
        filename = entry.filename
        shown = http.redact(self.url)
        problem = invalid_index_path(filename)
        if problem:
            # load() skips such entries already
            gha.fail("Invalid index entry", f"{shown}: {filename!r} ({problem}).")
        dest.mkdir(parents=True, exist_ok=True)
        try:
            target = path_inside(dest, filename.rsplit("/", 1)[-1])
        except ValueError as exc:
            gha.fail("Invalid index entry", str(exc))
        problem = index.download(f"{self.url}{filename}", target, entry.sha256, entry.size, cache_bust=True)
        if problem == index.SHA256_MISMATCH or problem.startswith(index.SIZE_MISMATCH):
            # another Size is another content, so also another SHA256
            size = problem.removeprefix(index.SIZE_MISMATCH).strip(" ()")
            gha.fail(
                "Published package unavailable",
                f"{shown}{filename} does not match the SHA256 of the published index"
                f"{f' (Size {size})' if problem != index.SHA256_MISMATCH else ''}.",
            )
        if problem:
            gha.fail(
                "Published package unavailable",
                f"Could not download {shown}{filename} ({problem}), it is listed in the published index.",
            )
        return target

    def entry(self, package: str, version: str, arch: str) -> Entry | None:
        return self.index.get((package, version, arch))

    def load(self, codename: str, fingerprints: list[str]) -> None:
        """Load the published index (with notices/warnings). fingerprints empty: unsigned, the index is not verified
        and the keyring is not downloaded."""
        if not self.url:
            return
        # the URL as shown (without password)
        url = http.redact(self.url)
        if urllib.parse.urlsplit(self.url).scheme.lower() == "http":
            gha.warning(
                "Insecure published-url",
                f"{url} is not HTTPS, the published index could be tampered with in transit.",
            )
        release_file = self.paths.tmpdir / "published-Release"
        response = self._fetch(f"dists/{codename}/Release", release_file, MAX_RELEASE_BYTES)
        if response.status == 404:
            gha.notice(
                "No published repository",
                f"{url}dists/{codename}/Release not found (e.g. first run), published packages are not checked.",
            )
            return
        if not response.ok:
            gha.warning(
                "Published repository unavailable",
                f"Could not fetch {url}dists/{codename}/Release ({response.error}), published packages are not "
                "checked.",
            )
            return
        # trust the index only if it is signed by a current signing key, the downloaded keyring and packages end up
        # in the new repo signed by these keys
        if fingerprints and not self._release_verified(codename, release_file, fingerprints):
            gha.warning(
                "Published repository not verified",
                f"{url}dists/{codename}/Release is not signed by any key of signing-key (e.g. previously unsigned or "
                "a key replaced without transition period), published packages are not checked: changed packages "
                "are not detected (also not with fail-on-changed-package) and the keyring version is not checked "
                "against the published one in this run.",
            )
            return
        release = index.parse_release(release_file.read_bytes())
        components = (release.get("Components") or "").split()
        archs = (release.get("Architectures") or "").split()
        if not components or not archs:
            gha.warning(
                "Published repository unavailable",
                f"{url}dists/{codename}/Release lists no Components or Architectures, published packages are not "
                "checked.",
            )
            return
        if not release.get("SHA256"):
            gha.warning(
                "Published repository unavailable",
                f"{url}dists/{codename}/Release has no SHA256 field (e.g. only MD5Sum or SHA1), its indexes cannot be "
                "verified, published packages are not checked.",
            )
            return
        found: list[Entry] = []
        for component in components:
            for arch in archs:
                if arch == "source":
                    continue
                path = f"{component}/binary-{arch}/Packages"
                result = index.fetch_index(f"{self.url}dists/{codename}/", release, path, self.paths.tmpdir)
                if result.url:
                    found += entries(result.paragraphs, url)
                elif result.failures:
                    gha.warning(
                        "Published repository unavailable",
                        f"Could not fetch {url}dists/{codename}/{path} matching the published Release "
                        f"({', '.join(result.failures)}), its packages are not checked.",
                    )
        self.all_entries = list(dict.fromkeys(found))
        self.index = {}
        for e in self.all_entries:
            self.index.setdefault((e.package, e.version, e.architecture), e)
        # the newest published keyring package, for the keyring version check. Only kept in the new repo if it ships
        # exactly the current keys (see keyring.build), it is not trusted otherwise.
        if fingerprints:
            newest: Entry | None = None
            for e in (e for e in self.all_entries if e.package == self.cfg.keyring_name):
                if newest is None or debs.version_gt(e.version, newest.version):
                    newest = e
            if newest is not None:
                self.download(newest, self.paths.published_keyring)

    def _release_verified(self, codename: str, release: Path, fingerprints: list[str]) -> bool:
        signature = Path(f"{release}.gpg")
        if not self._fetch(f"dists/{codename}/Release.gpg", signature, MAX_RELEASE_BYTES).ok:
            return False
        return gpg.release_verified(release, signature, fingerprints, self.paths.tmpdir)
