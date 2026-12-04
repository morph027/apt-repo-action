# create-apt-repo

Create an APT repo using [reprepro](https://manpages.debian.org/bookworm/reprepro/reprepro.1.en.html).
Can be deployed to GH pages using [upload-pages-artifact](https://github.com/actions/upload-pages-artifact) and [deploy-pages](https://github.com/actions/deploy-pages) actions.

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
| `import-from-repo-regex` | `false` | `n/a` | `find -regex` pattern applied to imported packages, see the example in [Usage Example](#usage-example). Keep the keyring package (`_all.deb`) for signed repos, see [Key rotation](#key-rotation). |
| `import-from-repo-failure-allow` | `false` | `n/a` | Do not fail on import errors (e.g. first run). |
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

Tests use [bats-core](https://github.com/bats-core/bats-core), all tools are pinned in `mise.toml`.

```bash
mise install
# needs gnupg, dpkg-deb, envsubst, python3, curl
mise run test
```

`reprepro`, `apt-mirror` and `apt-get` missing on the host are taken from `tests/bin/container-tool`, which runs them from
`registry.gitlab.com/packaging/utils` in rootless podman (signing uses the host gpg-agent).
Tests whose system dependencies are missing are skipped.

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
    runs-on: ubuntu-latest
    outputs:
      artifact_id: ${{ steps.upload-artifact.outputs.artifact-id }}
      keyring: ${{ steps.create-apt-repo.outputs.keyring }}
      repo-name: ${{ steps.create-apt-repo.outputs.repo-name }}
      codename: ${{ steps.create-apt-repo.outputs.codename }}
      components: ${{ steps.create-apt-repo.outputs.components }}
    steps:
      - name: Checkout code
        uses: actions/checkout@v4
      - name: Setup Pages
        id: pages
        uses: actions/configure-pages@v4
      - name: Create packages
        run: |
          ...
          do something funny to create your packages using e.g. fpm, nfpm, ....
          ...
      - uses: morph027/apt-repo-action@v3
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
        uses: actions/upload-pages-artifact@v3
        with:
          name: github-pages
          path: ${{ steps.create-apt-repo.outputs.dir }}
  deploy:
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    runs-on: ubuntu-latest
    needs: build
    steps:
      - name: Deploy to GitHub Pages
        id: deployment
        uses: actions/deploy-pages@v4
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
reprepro database between workflow runs. To keep the current packages, you can set `import-from-repo-url` which will trigger an `apt-mirror` process on the existing repo before re-building the repo.

Imported packages are kept in a fresh temporary directory (below `${RUNNER_TEMP}`), `scan-dir` is not touched. apt-mirror runs in a
temporary directory too, which is removed afterwards. To keep the mirror instead, set the `APT_MIRROR_BASE_PATH` environment
variable. Do not reuse such a mirror for later runs: apt-mirror does not delete files that were removed from the repo, they would be
imported and published again.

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
      - uses: morph027/apt-repo-action@v3
        id: create-apt-repo
        with:
          ...
          import-from-repo-url: |
            deb-amd64 https://your-github-handle.github.io/your-github-repo-name/ jammy main
            deb-arm64 https://your-github-handle.github.io/your-github-repo-name/ jammy main
...
```

To import only some packages, set `import-from-repo-regex` (a `find -regex` pattern on the full path). For signed repos, keep the
keyring package (`_all.deb`), e.g. to import arm64 and architecture independent packages only:

```yaml
          import-from-repo-regex: '^.*_\(arm64\|all\)\.deb'
```
