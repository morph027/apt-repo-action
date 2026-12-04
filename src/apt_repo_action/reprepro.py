"""reprepro calls of a run: ``reprepro -b <state>/<repo> [-C <component>] ...``."""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

from . import gha, proc
from .config import Config, Paths


def _show(data: bytes) -> None:
    """Captured output as is on stdout."""
    gha.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


class Reprepro:
    def __init__(self, cfg: Config, paths: Paths) -> None:
        self.cfg = cfg
        self.basedir = paths.state / cfg.repo_name
        self.base: list[proc.Arg] = ["reprepro", "-b", self.basedir]
        self.cmd: list[proc.Arg] = [*self.base, "-C", cfg.component]

    @property
    def has_db(self) -> bool:
        return (self.basedir / "db").is_dir()

    def find_filename(self, filter_: str) -> str | None:
        """Filename of the first match of a listfilter in the db (empty for .dsc), None if nothing matches."""
        # stderr is shown, the exit code is ignored
        out = proc.output(
            [*self.cmd, "--list-format", "found ${Filename}\\n", "listfilter", self.cfg.codename, filter_],
            check=False,
            show_stderr=True,
        )
        first = out.split("\n", 1)[0]
        return first.removeprefix("found ") if first else None

    def includedeb(self, options: Sequence[str], debs: Sequence[Path]) -> None:
        if debs:
            proc.run([*self.cmd, *options, "-vvv", "includedeb", self.cfg.codename, *debs])

    def includedsc(self, dsc: Path) -> None:
        """.dsc files never contain section/priority. reprepro takes them from DscOverride or guesses them from
        the sources, the inputs are only used for what reprepro reports as missing."""
        args = [*self.cmd, "-vvv", "includedsc", self.cfg.codename, dsc]
        result = proc.run(args, check=False, capture=True, stderr_to_stdout=True, text=False)
        _show(result.stdout or b"")
        if result.returncode == 0:
            return
        text = proc.decode(result.stdout)
        options: list[str] = []
        if self.cfg.section and re.search("no section", text, re.IGNORECASE):
            options += ["-S", self.cfg.section]
        if self.cfg.priority and re.search("no priority", text, re.IGNORECASE):
            options += ["-P", self.cfg.priority]
        if not options:
            raise gha.ActionFailed(proc.exit_code(result.returncode))
        proc.run([*self.cmd, *options, "-vvv", "includedsc", self.cfg.codename, dsc])

    def remove_missing(self) -> None:
        """Remove the db entries of the codename whose pool files are missing (e.g. a scan-dir/.repo committed
        without its pool), so the packages can be added again."""
        if not self.has_db:
            return
        listing = proc.output(
            [
                *self.base,
                "--list-format",
                "${$filekey}\\t${$component}\\t${$architecture}\\t${$type}\\t${Package}\\t${Version}\\n",
                "list",
                self.cfg.codename,
            ]
        )
        entries = [line.split("\t") for line in listing.splitlines() if line.count("\t") == 5]
        missing = [e for e in entries if not (self.basedir / e[0]).is_file()]
        if not missing:
            return
        gha.echo("\x1b[0;36mStarting repo cache cleanup ...\x1b[0m")
        for filekey, component, arch, type_, name, version in missing:
            gha.echo(f"cleanup missing file {filekey.rsplit('/', 1)[-1]} from repo")
            # per architecture: an arch "all" package is listed (and removed) once per architecture
            proc.run(
                [
                    *self.base,
                    *("-C", component, "-A", arch, "-T", type_),
                    "--export=silent-never",
                    "-v",
                    "remove",
                    self.cfg.codename,
                    f"{name}={version}",
                ]
            )

    def remove_unsigned_keyring(self) -> None:
        """Drop the keyring package left over from a previously signed repo."""
        keyring = self.cfg.keyring_name
        listed = proc.output(
            [*self.base, "listfilter", self.cfg.codename, f"Package (== {keyring})"], check=False, show_stderr=True
        )
        if listed:
            gha.warning("Keyring package removed", f"Removed {keyring} from the repository because it is unsigned.")
            proc.run([*self.base, "-v", "remove", self.cfg.codename, keyring])

    def export(self) -> None:
        proc.run([*self.base, "-v", "export"])
