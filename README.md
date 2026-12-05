# create-apt-repo

Create an APT repo using [reprepro](https://manpages.debian.org/bookworm/reprepro/reprepro.1.en.html).
Can be deployed to GH pages using [upload-pages-artifact](https://github.com/actions/upload-pages-artifact) and [deploy-pages](https://github.com/actions/deploy-pages) actions.

## Supported runners

ubuntu-24.04 and ubuntu-26.04, x86_64 only (the action downloads the `Linux_x86_64` build of nfpm). ubuntu-22.04 is not
supported: the [reprepro repository](https://packaging.gitlab.io/reprepro-multiple-versions/) the action installs reprepro
from no longer serves jammy (v3 is affected the same way).

## Breaking changes in v4

- The `APT_MIRROR_BASE_PATH` environment variable was removed (it is ignored): imported packages are always downloaded into a
  temporary directory that is removed afterwards, a mirror is no longer kept.
- apt-mirror is no longer used or installed, the import downloads the packages itself. `import-from-repo-url` only supports
  `deb`/`deb-src` lines of the `mirror.list` syntax: `set ...` (incl. `set defaultarch`), `clean ...`, `skip-clean ...` and any
  other line are ignored with an `Unsupported import-from-repo-url line` warning; flat repositories (without components) and
  `ftp://` URLs are not supported, and only the files listed in the current indexes are imported (see `import-from-repo-url` in
  the [Usage Example](#usage-example)). `deb` without architecture fails if `dpkg --print-architecture` does not work (no `i386`
  fallback).
- `import-from-repo-url` is no longer interpreted like `echo -e`: only a literal `\n` (backslash, `n`) is a line break, all
  other backslashes stay as they are.
- `import-from-repo-regex` is a Python regular expression searched (`re.search`, not anchored) in the pool path of each file
  (`Filename` of the index, e.g. `pool/main/h/hello/hello_1.0_amd64.deb`), no longer a `find -regex` pattern matched against the
  whole apt-mirror path. Convert `\(`, `\)`, `\|` to `(`, `)`, `|` (they now match literal characters, a pattern containing them
  gets a `find-style import-from-repo-regex` warning), e.g. `^.*_\(arm64\|all\)\.deb` becomes `_(arm64|all)\.deb$`. Paths
  of the apt-mirror directory layout (absolute like `^/...`, a directory before `pool/` or the repo host) usually match
  nothing: when such a pattern matches none of the listed files, the failure comes with an
  `apt-mirror-style import-from-repo-regex` warning. The default (`\.deb$`, `.deb` files only) is unchanged, an invalid
  pattern fails the import (also with `import-from-repo-failure-allow`). A pattern that matches none of the listed files
  fails the import (a warning with `import-from-repo-failure-allow`), instead of publishing a repo without the previously
  published packages.
- An index (component/architecture) that is not listed in the `Release` fails the import (a warning with
  `import-from-repo-failure-allow`). `import-from-repo-failure-allow` is only enabled by `true` (case-insensitive), other
  non-empty values like `1` or `yes` no longer enable it.
- Indexes are verified against the `SHA256` field of the `Release`: a `Release` with only `MD5Sum`/`SHA1` fails the import (a
  warning with `import-from-repo-failure-allow`), the published index of such a `published-url` is not checked.
- All network errors are retried (as well as HTTP 408, 429 and 5xx), `Retry-After` is honoured up to 30 seconds, at most 10
  redirects are followed.
- `repo-name` is validated: it must not be empty, `.` or `..` and must not contain `/`, whitespace or control characters.
- `components` uses all whitespace separated words, also from further lines (packages are added to the first component).
- An existing reprepro config in `scan-dir/.repo` is rewritten with LF line endings, only the stanza of the codename gets
  missing `Components` and detected `Architectures`. `SignWith` is still set in every stanza: always to the keys of
  `signing-key` (`##SIGNING_KEY_ID##` is no longer special), removed when unsigned.
- `override` is ignored with an `Override ignored` warning if `scan-dir/.repo` exists (set `DebOverride` in its
  `conf/distributions` instead); an `override` ending with `/` or a missing override file fails the run.
- Symlinks in `scan-dir/.repo` are copied as the files they point to.
- nfpm no longer sees the job's environment when building the keyring package (v3 expanded `$NAME` of any job variable in
  `maintainer`, `homepage` and `repo-name`): it still expands `$NAME`/`${NAME}` in these inputs (and `keyring-name`), but
  with a minimal environment, mostly to an empty string. Each such input gets a `Keyring metadata` warning, avoid `$` in
  them. Its nfpm config is written as JSON, so any other character is kept literally.
- The action runs on Python via [setup-uv](https://github.com/astral-sh/setup-uv): uv 0.13.9 is put on `PATH` and
  `UV_CACHE_DIR`/`UV_PYTHON_INSTALL_DIR` are set for the rest of the job. It needs Python 3.14: ubuntu-26.04 has it as the
  system Python, on runners without it (e.g. ubuntu-24.04) uv downloads a managed CPython. setup-uv caches it on
  GitHub-hosted runners, except for release, tag, `pull_request_target` and `workflow_run` events, where it is
  downloaded on every run. Self-hosted runners without Python 3.14 need network access to download it. python-debian (the
  action's only dependency) is downloaded whenever setup-uv's cache is cold or disabled (e.g. on every run of the
  [Usage Example](#usage-example), it runs on release), always from the URL pinned in `uv.lock`
  (`files.pythonhosted.org`, directly or via `HTTPS_PROXY`): index or mirror settings (`UV_INDEX`, `UV_INDEX_URL`,
  `UV_EXTRA_INDEX_URL`, `UV_DEFAULT_INDEX`, `UV_FIND_LINKS` of the caller's job are unset, see `bin/uv-env.sh`, and
  indexes in a `uv.toml`) do not apply.

## Inputs

| Input | Required? | Default | Description |
| ----- | --------- | ------- | ----------- |
| `repo-name` | `true` | `n/a` | Repository name |
| `scan-dir` | `false` | `$PWD` | Scan this directory for packages to include in the repo. |
| `keyring-name` | `false` | `${{ inputs.repo-name }}-keyring` | Keyring package name (signed repos only). |
| `origin` | `false` | `${{ inputs.repo-name }}` | [Origin](https://wiki.debian.org/DebianRepository/Format#Origin) |
| `suite` | `false` | `${{ inputs.repo-name }}` | [Suite](https://wiki.debian.org/DebianRepository/Format#Suite) |
| `label` | `false` | `${{ inputs.repo-name }}` | [Label](https://wiki.debian.org/DebianRepository/Format#Label) |
| `codename` | `false` | `${{ inputs.repo-name }}` | [Codename](https://wiki.debian.org/DebianRepository/Format#Codename) |
| `components` | `false` | `main` | [Components](https://wiki.debian.org/DebianRepository/Format#Components) |
| `architectures` | `false` | detected | Space separated [Architectures](https://wiki.debian.org/DebianRepository/Format#Architectures). If unset, detected from the imported and scanned packages: their binary architectures, plus `source` if there are `.dsc` files. A new config gets `amd64` if there is no binary architecture (only architecture independent (`all`) or source packages, or none). Detected architectures missing in the stanza of the codename of an existing `scan-dir/.repo` config are appended to it. Without `scan-dir/.repo`, only architectures of this run's packages are listed: import the others with `import-from-repo-url` (one `deb-<arch>` line per architecture) or set `architectures`. |
| `section` | `false` | `n/a` | [Section](https://www.debian.org/doc/debian-policy/ch-archive.html#sections) for packages without one (reprepro refuses those, `.dsc` files never have one). Only used if neither the package, the `Section` entry of the override file nor (for `.dsc`) the sources provide it. Packages imported via `import-from-repo-url` are added again, so they get the current value too. Also used for the keyring package (default `misc`). |
| `priority` | `false` | `n/a` | [Priority](https://www.debian.org/doc/debian-policy/ch-archive.html#priorities) for packages without one, same rules as `section`. Keyring package default `optional`. |
| `limit` | `false` | `0` | How many package versions to keep (0 = unlimited). |
| `signing-key` | `false`* | `n/a` | **Recommended.** Private gpg key(s) for signing, all keys sign the repo (see [Key rotation](#key-rotation)). *Required unless `allow-unsigned` is `true`. Please use secrets! |
| `signing-key-passphrase` | `false` | `n/a` | Passphrase for `signing-key` (if the key is protected), the same for all keys. Please use secrets! |
| `allow-unsigned` | `false` | `false` | Set to `true` to explicitly publish an unsigned repo when `signing-key` is empty (no `SignWith`, no `gpg.key`, no keyring package). Without it, an empty `signing-key` fails the action. Not recommended, see [Unsigned repositories](#unsigned-repositories). |
| `import-from-repo-url` | `false` | `n/a` | Import existing packages from this repo url. Workaround for immutable GH actions cache. |
| `import-from-repo-regex` | `false` | `\.deb$` | Python regex searched in the pool path of imported files (e.g. `pool/main/h/hello/hello_1.0_amd64.deb`), see the example in [Usage Example](#usage-example). Keep the keyring package (`_all.deb`) for signed repos, see [Key rotation](#key-rotation). |
| `import-from-repo-failure-allow` | `false` | `n/a` | Set to `true` to not fail on import errors (e.g. first run), they are warnings then. |
| `fail-on-changed-package` | `false` | `false` | Fail if a package differs from the published one with the same name, version and architecture (e.g. rebuilt without a version bump). Otherwise the published one is kept with a warning, see [Changed packages](#changed-packages). |
| `published-url` | `false` | first URL of `import-from-repo-url` | URL of the currently published repo, e.g. the `base_url` output of `actions/configure-pages`. Its package index keeps published packages and the keyring version consistent, see [Changed packages](#changed-packages). |
| `maintainer` | `false` | `apt-repo-action@${GITHUB_REPOSITORY_OWNER}` | Package maintainer for keyring package (signed repos only). |
| `homepage` | `false` | `${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}` | Homepage for keyring package (signed repos only). |
| `override` | `false` | `n/a` | Optional override file (see [man page](https://manpages.debian.org/unstable/reprepro/reprepro.1.en.html#OVERRIDE_FILES)) |

## Outputs

| Output | Description |
| ------ | ----------- |
| `dir` | The directory containing the ready to deploy APT repo |
| `keyring` | The name of the created keyring (empty if unsigned) |
| `repo-name` | The repository name |
| `codename` | The codename the packages were added to (`codename` input, defaults to `repo-name`) |
| `components` | The space separated components (`components` input, defaults to `main`) |

The outputs contain everything needed for the APT source of the repo, see the summary step in the [Usage Example](#usage-example).

## Unsigned repositories

> [!WARNING]
> Without a `signing-key`, clients cannot verify that packages are authentic and untampered.
> APT only accepts such a repo with `[trusted=yes]`, which disables **all** signature checks for that source:
> anyone who can tamper with the hosting or the transport can serve packages that are installed as root.
> Only use `allow-unsigned: true` for testing or trusted internal setups.

Switching an existing repo between signed and unsigned is handled automatically: `SignWith` is added or removed
in the reprepro config, the repo is re-exported, and `gpg.key` and the keyring package are dropped when unsigned.
Clients have to update their APT source accordingly.

## Key rotation

`signing-key` may contain several private keys (e.g. both exported into one secret). All of them sign the repo
(`InRelease`/`Release.gpg` carry one signature per key), and `gpg.key` as well as the keyring package contain all of them.
APT accepts the repo as long as one signature comes from a key it trusts. To replace a key:

1. Add the new key to `signing-key`, keep the old one. The keyring package gets a new version with both keys.
2. Keep both keys for a transition period long enough for all clients to upgrade the keyring package.
3. Remove the old key from `signing-key`, before it expires (gpg refuses to sign with an expired key). The keyring
   package gets a new version again (always higher than the published one, even if no key material is newer), and
   upgrading it removes the old key from the clients.

Only clients using the keyring package follow a rotation automatically. Clients that just copied `gpg.key` into
`/etc/apt/trusted.gpg.d/` have to replace it manually, clients that skipped the transition period are locked out until
they fetch the new key. The summary step of the [Usage Example](#usage-example) sets clients up with the keyring package.

The version check needs the published keyring package: set `published-url` (e.g. the `base_url` of `actions/configure-pages`,
see the [Usage Example](#usage-example)), use `import-from-repo-url` (including the keyring package, an `_all.deb`, in
`import-from-repo-regex`), or keep the reprepro state in `scan-dir/.repo`. Otherwise removing a key republishes the same version
with other keys, which clients never upgrade to. If packages were imported but no keyring package, the action warns about it.
A key that can sign for less than 30 days produces a warning, an expired one fails the run.

`SignWith` of an existing reprepro config in `scan-dir/.repo` is always set to the keys of `signing-key`.

## Changed packages

A package rebuilt with the same name, version and architecture but different content would replace the published pool file under the
same name, clients get hash sum mismatches (e.g. while the CDN still serves the old index). If the published package is known, it is
kept and a warning is shown. With `fail-on-changed-package: true` the action fails instead. Bump the version to publish a changed package.

The published package is known if it is imported via `import-from-repo-url`, in the reprepro state in `scan-dir/.repo`, or listed in
the package index of `published-url` (defaults to the first URL of `import-from-repo-url`). With `published-url`, only the index
(`Release`, `Packages`) is downloaded, plus the published versions of changed packages and the newest keyring package. Pass the
`base_url` output of `actions/configure-pages` as in the [Usage Example](#usage-example). If the published repo does not exist yet
(first run) or cannot be fetched, the check is skipped with a notice or warning. Source packages are not checked.

For signed repos the index is only used if its `Release` carries a good signature of a currently valid (not expired or revoked)
signing key or subkey of `signing-key`, and the `Packages` indexes have to
match the hashes in `Release`, as downloaded packages end up in the new, signed repo. A published keyring package is only
republished if it ships exactly the current keys. Use an `https://` URL, `http://` gives a warning, redirects from `https://` must
stay on `https://`. The age of the published `Release` is not checked: someone able to write to the published site (or to intercept
plain HTTP) could serve an older, still validly signed `Release` and hide newer published packages from the check.

Without any of these, a rebuild replaces a published package silently.

## Development

The action is implemented in Python (`src/apt_repo_action`), `bin/repo.sh` and `bin/import.sh` run it via
[uv](https://docs.astral.sh/uv/) (`uv run --frozen --no-dev ... python -P -m apt_repo_action repo|import`, the `UV_*`
variables of the caller's job that would change the project, interpreter or packages are unset, see `bin/uv-env.sh`).
Python >= 3.14 (`.python-version`), the only runtime dependency is `python-debian` (pinned in `uv.lock`). The project is
not built or installed (`tool.uv.package = false`), it runs from `src` (`PYTHONPATH`). The import downloads with Python itself,
apt-mirror is not needed.

All tools (nfpm, uv, yamllint, jactionlint) are pinned in `mise.toml`, the Python dependencies (incl. the dev tools
pytest, pytest-xdist, PyYAML and ruff) in `uv.lock`.

```bash
mise install
uv sync --frozen
mise run test   # uv run --frozen pytest -q -rs: unit and integration tests
mise run lint   # ruff check and ruff format --check
```

The tests are pytest only:

- `tests/unit`: edge cases of the Python code and the `action.yml` <-> code <-> README <-> `mise.toml` contract, no
  system dependencies (`uv run --frozen pytest tests/unit`).
- `tests/integration`: `bin/repo.sh` and `bin/import.sh` end to end with real gpg, reprepro and apt-get, plus yamllint
  and jactionlint. Marked `integration` automatically (`pytest -m "not integration"` skips them), fixtures and helpers
  are documented in its `conftest.py`.

The tests run in parallel (pytest-xdist `-n auto` in `pyproject.toml`), use `-n0` for debugging (`pdb`, `-s`), e.g.
`uv run --frozen pytest -n0 -s tests/integration/test_import.py -k published_url`.

System dependencies of the integration tests: `gpg`, `gpg-agent`, `gpgv`, `dpkg-deb` and `reprepro` (plus `apt-get`
for the apt client tests, `nfpm` comes from mise). `reprepro` and `apt-get` missing on the host are taken from `tests/bin/container-tool`,
which runs them from `registry.gitlab.com/packaging/utils` in rootless podman (signing uses the host gpg-agent). Tests
whose tools are missing are skipped (`-rs` lists them); with `CI` set (GitHub Actions does that) they fail instead.
[pre-commit](https://pre-commit.com/) runs shellcheck, shfmt, ruff and `mise test`.

## Usage Example

```yaml

# yamllint disable rule:truthy
on:
  release:
    types:
      - published

permissions:
  contents: read
  pages: write
  id-token: write

env:
  REPO_NAME: caddy
  CODENAME: jammy
  COMPONENTS: main

jobs:
  build:
    runs-on: ubuntu-26.04
    outputs:
      artifact_id: ${{ steps.upload-artifact.outputs.artifact_id }}
      keyring: ${{ steps.create-apt-repo.outputs.keyring }}
      repo-name: ${{ steps.create-apt-repo.outputs.repo-name }}
      codename: ${{ steps.create-apt-repo.outputs.codename }}
      components: ${{ steps.create-apt-repo.outputs.components }}
    steps:
      - name: Checkout code
        uses: actions/checkout@v7
      - name: Setup Pages
        id: pages
        uses: actions/configure-pages@v6
      - name: Create packages
        run: |
          ...
          do something funny to create your packages using e.g. fpm, nfpm, ....
          ...
      - uses: morph027/apt-repo-action@v4
        id: create-apt-repo
        with:
          repo-name: ${{ env.REPO_NAME }}
          # for an unsigned repo (not recommended), omit signing-key and set allow-unsigned: true
          signing-key: ${{ secrets.SIGNING_KEY }}
          # keeps published packages and the keyring version consistent, see "Changed packages"
          published-url: ${{ steps.pages.outputs.base_url }}
          codename: ${{ env.CODENAME }}
          components: ${{ env.COMPONENTS }}
          # architectures are detected from the packages (incl. imported ones), set architectures to override them
      - name: Upload Pages artifact
        id: upload-artifact
        uses: actions/upload-pages-artifact@v5
        with:
          name: github-pages
          path: ${{ steps.create-apt-repo.outputs.dir }}
  deploy:
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    runs-on: ubuntu-26.04
    needs: build
    steps:
      - name: Deploy to GitHub Pages
        id: deployment
        uses: actions/deploy-pages@v5
      - name: Adding summary
        env:
          KEYRING: ${{ needs.build.outputs.keyring }}
          REPO_NAME: ${{ needs.build.outputs.repo-name }}
          CODENAME: ${{ needs.build.outputs.codename }}
          COMPONENTS: ${{ needs.build.outputs.components }}
          PAGE_URL: ${{ steps.deployment.outputs.page_url }}
        run: |
          PAGE_URL="${PAGE_URL%/}/"
          {
            echo ':rocket:'
            echo ''
            echo '```bash'
            if [ -n "${KEYRING}" ]; then
              echo "sudo curl -sfLo /etc/apt/trusted.gpg.d/${KEYRING}.asc ${PAGE_URL}gpg.key"
              echo "echo \"deb ${PAGE_URL} ${CODENAME} ${COMPONENTS}\" | sudo tee /etc/apt/sources.list.d/${REPO_NAME}.list"
              # the keyring package replaces the bootstrap key and follows key rotations
              echo "sudo apt-get update && sudo apt-get install ${KEYRING} && sudo rm /etc/apt/trusted.gpg.d/${KEYRING}.asc"
            else
              # unsigned repo (allow-unsigned), APT needs to be told to trust it
              echo "echo \"deb [trusted=yes] ${PAGE_URL} ${CODENAME} ${COMPONENTS}\" | sudo tee /etc/apt/sources.list.d/${REPO_NAME}.list"
            fi
            echo '```'
          } >> "${GITHUB_STEP_SUMMARY}"
```

Due to current cache limitations ([A cache today is immutable and cannot be updated](https://github.com/actions/cache/blob/main/tips-and-workarounds.md#update-a-cache)), we can't store the
reprepro database between workflow runs. To keep the current packages, you can set `import-from-repo-url`, the packages of the
existing repo are downloaded before re-building the repo.

`import-from-repo-url` uses the `deb`/`deb-src` lines of the [apt-mirror](https://github.com/apt-mirror/apt-mirror)
`mirror.list` syntax, one repository per line (a literal `\n` also separates lines, other backslashes are kept as they are):

- `deb-<arch> [options] <url> <codename> <component>...`: the binary packages of these components for `<arch>`. `deb` without
  architecture uses the runner's (`dpkg --print-architecture`, the import fails if that does not work), the option
  `[arch=<arch>,...]` sets the architectures (other options are ignored). Architecture independent packages are listed in every
  `binary-<arch>` index and downloaded once.
- `deb-src <url> <codename> <component>...`: the source packages (`.dsc` and the files listed for it in `Sources`). Only
  imported if `import-from-repo-regex` matches them, the default matches `.deb` files only.
- Comments and blank lines are ignored, any other line (e.g. `set ...`, `clean ...`) is ignored with a warning. Flat
  repositories (`<url> ./` without components) are not supported, only `http://` and `https://` URLs (`http://` with an
  `Insecure import-from-repo-url` warning, once per URL). User info (`https://user:password@host/...`) is sent as HTTP Basic auth
  to that scheme, host and port only (not after a redirect to another one), the password is never logged by the action. Pass
  such a URL (also in `published-url`) from a secret: the runner prints the step inputs unmasked otherwise. The URLs are
  removed from the environment once read, so reprepro, gpg and nfpm do not inherit them.

Per distribution the `Release` (or `InRelease`) is fetched, then the `Packages`/`Sources` index of every component (and
architecture) verified against the SHA256 of the `Release`, then the files listed in the index that match
`import-from-repo-regex`, verified against their SHA256 and Size. Index entries with an unsafe file name (absolute, `..`, not a
package file name, ...) or without `Filename` are skipped with an `Invalid index entry` warning. An unreachable repo, a missing
`Release`, a `Release` without `SHA256`, an index that is not listed in the `Release` or cannot be fetched, a hash mismatch, a
failed download, no packages at all or none matching `import-from-repo-regex` fail the
import, with `import-from-repo-failure-allow: true` they are warnings and whatever could be downloaded is imported. Signatures are
not verified (the import runs before the signing keys are set up, it trusts the transport, use `https://`, and the hashes of the
`Release`); the repo step verifies the published index separately against `signing-key` (see
[Changed packages](#changed-packages)) and signs the new repo.

Imported packages are kept in a fresh temporary directory (below `${RUNNER_TEMP}`), `scan-dir` is not touched. The downloads go to
a temporary work directory, are moved to the import dir, and the work directory is removed afterwards. Only the files currently
listed in the indexes and matching `import-from-repo-regex` are imported; files with the same name from different paths are
imported once if identical, otherwise the import fails.

The keyring package version is derived from the newest timestamp of the signing key material (new expiry date, new subkey, new
signature, revocation, added key). If the keys differ from the newest published keyring package but the version would not be higher
(e.g. after removing a key or key material), the published version plus one second is used instead, so clients always get the change.
The version keeps the epoch of the published one (normally `1:`); if the published version has another format (e.g. set manually)
and cannot be exceeded otherwise, the epoch is raised. As pool file names do not contain the epoch, a time already used by a
published keyring in another epoch is skipped.
If the keys are unchanged, the published version is kept: if only package metadata differs (`maintainer`, `homepage`, `section`,
`priority` or the nfpm version), the published keyring package stays with a notice, those changes are published with the next key update.
A published version in epoch 0 (e.g. `0:YYYY-MM-DD`) is never kept, it is replaced by a version in epoch 1.

```yaml
...
      - uses: morph027/apt-repo-action@v4
        id: create-apt-repo
        with:
          ...
          import-from-repo-url: |
            deb-amd64 https://your-github-handle.github.io/your-github-repo-name/ jammy main
            deb-arm64 https://your-github-handle.github.io/your-github-repo-name/ jammy main
...
```

To import only some packages, set `import-from-repo-regex`: a [Python regular expression](https://docs.python.org/3/library/re.html)
searched (`re.search`, anchor with `^`/`$` as needed) in the pool path of each file, the `Filename` of `Packages` (e.g.
`pool/main/h/hello/hello_1.0_amd64.deb`) or, for `deb-src`, the `Directory` of `Sources` joined with the file name (e.g.
`pool/main/h/hello/hello_1.0.dsc`). Only matching files are downloaded, the default `\.deb$` matches `.deb` files only (no
`.udeb`, no source files). For signed repos, keep the keyring package (`_all.deb`), e.g. to import arm64 and architecture
independent packages only:

```yaml
          import-from-repo-regex: '_(arm64|all)\.deb$'
```
