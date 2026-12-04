"""Edits and queries of reprepro config files (``conf/distributions``, override files).

Distribution files are parsed like reprepro does: stanzas are separated by empty lines, field names are
case-insensitive, lines starting with whitespace (also whitespace-only ones) continue the previous field, "#" starts
a comment anywhere in a line and "#" lines do not end a field. Files are read with universal newlines and written with
LF; ``surrogateescape`` keeps arbitrary bytes.
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path

_BLANK = " \t"


def _read_lines(path: Path | str) -> list[str]:
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        lines = fh.read().split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _write_lines(path: Path | str, lines: list[str]) -> None:
    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
        fh.write("".join(line + "\n" for line in lines))


@dataclass
class _Field:
    name: str  # lowercase
    start: int  # index of the field line
    last: int  # index of the last (continuation) line
    value: str = ""  # without comments, lines joined with newlines

    @property
    def words(self) -> list[str]:
        return self.value.split()


@dataclass
class _Stanza:
    fields: list[_Field] = field(default_factory=list)
    end: int = 0  # index after the last field line

    def get(self, name: str) -> list[_Field]:
        return [f for f in self.fields if f.name == name.lower()]

    def value(self, name: str) -> str:
        found = self.get(name)
        return found[0].value.strip() if found else ""


def _stanzas(lines: list[str]) -> list[_Stanza]:
    stanzas: list[_Stanza] = []
    stanza: _Stanza | None = None
    current: _Field | None = None
    for i, line in enumerate(lines):
        if line == "":
            stanza = current = None
            continue
        if line.startswith("#"):
            continue
        content = line.split("#", 1)[0]
        if line[0] in _BLANK:
            if current is not None:
                current.value += "\n" + content
                current.last = i
                stanza.end = i + 1  # type: ignore[union-attr]
            continue
        name, _, value = content.partition(":")
        current = _Field(name.strip().lower(), i, i, value)
        if stanza is None:
            stanza = _Stanza()
            stanzas.append(stanza)
        stanza.fields.append(current)
        stanza.end = i + 1
    return stanzas


def _codename_stanza(stanzas: list[_Stanza], codename: str) -> _Stanza | None:
    return next((s for s in stanzas if s.value("Codename") == codename), None)


def _append_words(lines: list[str], fld: _Field, words: list[str]) -> None:
    """Append words to the last line of a field, before a comment."""
    line = lines[fld.last]
    content, hash_, comment = line.partition("#")
    lines[fld.last] = content.rstrip(_BLANK) + "".join(" " + w for w in words) + (f" #{comment}" if hash_ else "")


def _add_words(path: Path | str, codename: str, name: str, words: list[str]) -> list[str]:
    """Add the words missing in the field of the stanza of the codename (the field is added if missing)."""
    lines = _read_lines(path)
    stanza = _codename_stanza(_stanzas(lines), codename)
    if stanza is None:
        return []
    fields = stanza.get(name)
    have = {w for f in fields for w in f.words}
    added = [w for w in dict.fromkeys(words) if w not in have]
    if not added:
        return []
    if fields:
        _append_words(lines, fields[0], added)
    else:
        lines.insert(stanza.end, f"{name}: {' '.join(added)}")
    _write_lines(path, lines)
    return added


def repo_relative(path: Path | str) -> str:
    """The part after the last ``/.repo/``."""
    return str(path).rsplit("/.repo/", 1)[-1]


def add_architectures(path: Path | str, codename: str, architectures: list[str] | tuple[str, ...]) -> list[str]:
    """Add the architectures missing in the stanza of the codename, returns the added ones."""
    return _add_words(path, codename, "Architectures", list(architectures))


def append_component(path: Path | str, codename: str, component: str) -> bool:
    """Add the component to the stanza of the codename unless present. Returns True if added."""
    return bool(_add_words(path, codename, "Components", [component]))


def set_signwith(path: Path | str, key_ids: str) -> tuple[list[str], bool]:
    """Set SignWith of every stanza to the key ids (empty: remove it), keeping all other lines.

    Returns the previous key ids (sorted, unique) and whether any stanza had a SignWith field (also one without
    key ids, e.g. only a comment).
    """
    lines = _read_lines(path)
    old: set[str] = set()
    existed = False
    new = list(lines)
    # from the end, so the indices of earlier stanzas stay valid
    for stanza in reversed(_stanzas(lines)):
        fields = stanza.get("SignWith")
        if not fields and not key_ids:
            continue
        existed = existed or bool(fields)
        for fld in fields:
            old.update(fld.words)
        position = fields[0].start if fields else stanza.end
        for fld in reversed(fields):
            # keep "#" lines between continuation lines
            new[fld.start : fld.last + 1] = [
                line for line in lines[fld.start + 1 : fld.last + 1] if line.startswith("#")
            ]
        if key_ids:
            new.insert(position, f"SignWith: {key_ids}")
    if new != lines:
        _write_lines(path, new)
    return sorted(old), existed


def distribution_files(conf_dir: Path) -> list[Path]:
    """reprepro accepts conf/distributions as a file or as a directory of *.conf files (sorted)."""
    dist = conf_dir / "distributions"
    if dist.is_dir():
        return sorted(p for p in dist.iterdir() if p.is_file() and fnmatch.fnmatchcase(p.name, "*.conf"))
    return [dist]


def write_new_distributions(
    path: Path,
    *,
    origin: str,
    suite: str,
    label: str,
    codename: str,
    components: str,
    architectures: str,
    signwith: str | None,
    limit: str,
    deb_override: str | None,
) -> None:
    """Config of a new repository."""
    lines = [
        f"Origin: {origin}",
        f"Suite: {suite}",
        f"Label: {label}",
        f"Codename: {codename}",
        f"Components: {components}",
        f"Architectures: {architectures}",
    ]
    if signwith is not None:
        lines.append(f"SignWith: {signwith}")
    lines.append(f"Limit: {limit}")
    if deb_override is not None:
        lines.append(f"DebOverride: {deb_override}")
    _write_lines(path, lines)


# --- override files -------------------------------------------------------------------------------------------


def override_file(
    dist_confs: list[Path], field: str, codename: str, *, basedir: Path, conf_dir: Path, home: str, cwd: str
) -> str:
    """Override file configured for the codename (``DebOverride``/``DscOverride``), empty if none.

    Path prefixes like reprepro: ``+b/`` basedir, ``+o/`` outdir (= basedir), ``+c/`` confdir, ``~/`` home,
    ``./`` working directory, otherwise relative to confdir.
    """
    for dist_conf in dist_confs:
        stanza = _codename_stanza(_stanzas(_read_lines(dist_conf)), codename)
        file = stanza.value(field) if stanza else ""
        if not file:
            continue
        if file.startswith("/"):
            return file
        for prefix, base in (("+b/", basedir), ("+o/", basedir), ("+c/", conf_dir), ("~/", home), ("./", cwd)):
            if file.startswith(prefix):
                return f"{base}/{file[len(prefix) :]}"
        return f"{conf_dir}/{file}"
    return ""


def _override_entries(file: str) -> list[tuple[str, str, str]]:
    """(package, field, line) of the lines of an override file (``<package> <field> <value>``)."""
    if not file or not os.path.isfile(file):
        return []
    entries = []
    for line in _read_lines(file):
        name, key = [*line.split()[:2], "", ""][:2]
        entries.append((name, key, line))
    return entries


def override_case_warnings(file: str) -> list[str]:
    """``<line number>: <line>`` of entries whose field is section/priority in another spelling than reprepro's."""
    return [
        f"{number}: {line.strip()}"
        for number, (name, key, line) in enumerate(_override_entries(file), start=1)
        if not name.startswith("#") and key.lower() in ("section", "priority") and key not in ("Section", "Priority")
    ]


def _fnmatch(value: str, pattern: str) -> bool:
    """glibc fnmatch without flags, like reprepro: case-sensitive, ``[!...]`` and ``[^...]`` negate."""
    return fnmatch.fnmatchcase(value, pattern.replace("[^", "[!"))


def override_has_field(file: str, package: str, field: str) -> bool:
    """Does the override file set this field for the package?

    Like reprepro: explicit package entries win, otherwise the first matching pattern applies. Field names are
    case-sensitive, reprepro only takes the section/priority from "Section"/"Priority".
    """
    entries = _override_entries(file)
    explicit = [key for name, key, _ in entries if name == package]
    if explicit:
        return field in explicit
    patterns = [(name, key) for name, key, _ in entries if not name.startswith("#") and any(c in name for c in "*[?")]
    pattern = next((name for name, _ in patterns if _fnmatch(package, name)), None)
    return pattern is not None and (pattern, field) in patterns
