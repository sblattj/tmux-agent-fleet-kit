# Releasing the Fleet UI app (`ui-v*`)

This page is about the app. The web page inside it ships with the kit: see
[The page on every kit release](#the-page-on-every-kit-release).

The desktop app has its own release line, separate from the kit (Q343). The kit ships the hub, `fleet ui` and the
web client in its `v*` releases. The app is a thin Tauri window on the hub's `/app/` page, and it ships on
`ui-v*` tags from `.github/workflows/ui-release.yml`.

| | Kit | App |
|---|---|---|
| Version file | `VERSION` | `ui/VERSION` |
| Tag | `v0.28.2` | `ui-v0.1.0` |
| Workflow | none (cut by hand, `cut-release` skill) | `ui-release.yml` |
| Release "Latest" badge | yes | never (`--latest=false`) |

## The version is four files

`ui/VERSION` is the source of truth. These must all hold the same `X.Y.Z`:

| File | Field |
|---|---|
| `ui/VERSION` | the whole file |
| `ui/src-tauri/tauri.conf.json` | `version` (stamped into every bundle and its file name) |
| `ui/package.json` | `version` |
| `ui/src-tauri/Cargo.toml` | `[package] version` (then build once so `Cargo.lock` follows) |

Plain `X.Y.Z` only: the Windows MSI bundler refuses a pre-release suffix such as `-rc.1`.

Check them locally:

```sh
bash test/test_ui_version.sh                          # the full test: files agree, self-tests, workflow lint
bash test/test_ui_version.sh --check --tag ui-v0.1.0   # what CI runs on a tag push
```

## Cutting a release

1. Bump all four files to the new version on a branch, commit (`refs #<issue>`), land it on `main`.
2. Run `bash test/test_ui_version.sh` on `main`. It must end `PASS test_ui_version.sh`.
3. Optional dry run: Actions, `ui-release`, "Run workflow" on `main` (or
   `gh workflow run ui-release.yml --ref main`). It runs the same version gate and all four builds, keeps the
   bundles on the run as artifacts for 7 days, and creates no release.
4. Tag and push:

   ```sh
   v=$(cat ui/VERSION)
   git tag -a "ui-v$v" -m "Fleet UI $v"
   git push origin "ui-v$v"
   ```

5. Watch the run (`gh run watch`). When it is green the release `ui-vX.Y.Z` exists with the bundles and
   `SHA256SUMS`. Check: `gh release view ui-vX.Y.Z --json assets --jq '.assets[].name'` lists the files in the
   table below.

A wrong tag fails the `version` job before anything builds. Delete the tag (`git push origin :refs/tags/ui-vX.Y.Z`
and `git tag -d ui-vX.Y.Z`), fix the files, and tag again. Re-running a failed run on the same tag replaces the
release's assets instead of making a second release.

## What the workflow does

| Job | Runs on | Does |
|---|---|---|
| `version` | every run | `test_ui_version.sh --check`, with `--tag` when the ref is a tag. Fails on any mismatch. |
| `build` | after `version`, four runners in parallel | `bun install --frozen-lockfile` in `ui/` (for the Tauri CLI), then `tauri build --ci --target <triple> --bundles <list>`, unsigned. Cargo output goes to the runner's temp dir, outside the checkout. Each bundle is renamed `fleet-ui-<version>-<label>.<ext>` and uploaded as an artifact. |
| `release` | a `ui-v*` tag push only | Downloads the artifacts, writes `SHA256SUMS`, and runs `gh release create --verify-tag --latest=false` with notes listing `ui/` commits since the previous `ui-v*` tag. |

Only `GITHUB_TOKEN` is used. Only the `release` job can write (`contents: write`); the rest read.

| Label | Runner | Target | Files |
|---|---|---|---|
| `macos-arm64` | `macos-latest` | `aarch64-apple-darwin` | `.dmg`, `.app.tar.gz` |
| `macos-x64` | `macos-latest` | `x86_64-apple-darwin` | `.dmg`, `.app.tar.gz` |
| `windows-x64` | `windows-latest` | `x86_64-pc-windows-msvc` | `-setup.exe` (NSIS), `.msi` |
| `linux-x64` | `ubuntu-22.04` | `x86_64-unknown-linux-gnu` | `.AppImage`, `.deb`, `.rpm` |

Linux builds on 22.04 so the bundles run on older glibc too. If `ui/src-tauri/icons/` holds no `.ico`, the
Windows job generates one from `icon.png` for that run only (the exe's resource needs it).

## Opening an unsigned build

The builds are not code-signed or notarized, so each OS warns once.

- **macOS:** open the `.dmg` and drag Fleet UI to Applications. The first launch is blocked: right-click the app,
  Open, then Open again. Or clear the quarantine flag: `xattr -dr com.apple.quarantine "/Applications/Fleet UI.app"`.
- **Windows:** SmartScreen says "Windows protected your PC". Click More info, then Run anyway.
- **Linux:** `chmod +x fleet-ui-*.AppImage` and run it, or install the `.deb` / `.rpm` with your package manager.

Check a download against `SHA256SUMS`: `shasum -a 256 -c SHA256SUMS --ignore-missing`.

The app still needs a kit checkout: it starts or finds the hub through `lib/fleet_ui.py`. Point it at your
checkout with `FLEET_KIT_ROOT` when it is not where the app was built.

## Troubleshooting

- **`version` fails:** the step prints which file disagrees. Bump it, or retag.
- **`bun install --frozen-lockfile` fails:** `ui/bun.lock` is out of date with `ui/package.json`. Run
  `bun install` in `ui/` and commit the lockfile.
- **`Collect bundles` fails with "expected N bundle(s)":** Tauri wrote a bundle somewhere else or skipped one. The
  step lists the bundle directory; compare it with the matrix's `bundles`.
- **Windows: `icons/icon.ico not found`:** the icon step did not run or `tauri icon` failed. Adding
  `ui/src-tauri/icons/icon.ico` to the repo (and to `bundle.icon` in `tauri.conf.json`) removes the step.

## The page on every kit release

Publishing a kit release `vX.Y.Z` starts `.github/workflows/ready-page.yml` (#1021). It builds `ui/` from the tag's
commit and adds two files to that release, about 0.5 MB together:

| File | Holds |
|---|---|
| `fleet-page-X.Y.Z.tar.gz` | the built page |
| `fleet-page-X.Y.Z.json` | the version, the id of the `ui/` source, the commit, and the sha256 of the archive and of each file |

The page is not in the tag: it would have to be built before the commit it names exists. So there is a gap of a few
minutes after a release is published. Who installs or updates in it has no ready page yet: Fleet UI builds the page
with bun or says what is missing, and looks again the next time it opens. `fleet update` says when it found the
release without its page, and `fleet ui page` looks again. The steps for whoever makes the release are
in the [README](../../README.md#releasing-the-kit).

**What the kit checks itself**, each time it takes a ready page: the record names this kit's version and this kit's own
`ui/`, the archive has the record's checksum and size, it holds exactly the files listed with their checksums, and the
page's own stamp names the same source. Later, a page with a changed or missing file counts as no page. That catches a
damaged, cut or wrong download.

**What it does not check:** both files come from the same release, so someone able to change the release could swap
both. For that, the workflow also makes a build provenance attestation, which GitHub signs and keeps apart from the
release. It says which workflow built the file, and from which commit. You can check it with a recent `gh`, signed in:

```sh
v=X.Y.Z; d=$(mktemp -d)
gh release download "v$v" -R sblattj/tmux-agent-fleet-kit -p 'fleet-page-*' -D "$d"
gh attestation verify "$d/fleet-page-$v.tar.gz" --repo sblattj/tmux-agent-fleet-kit \
  --signer-workflow sblattj/tmux-agent-fleet-kit/.github/workflows/ready-page.yml --source-ref "refs/tags/v$v"
```

A page made again later with a fixed workflow names `main` instead: the last line then needs
`--source-ref refs/heads/main`.

Don't want to rely on either? `fleet ui build --client --from-source` builds the page on your computer with bun.
