# Releasing

All five SDKs and the protocol specification share one version. Pushing a tag
publishes one SDK. Each release workflow checks the tag against every version in
the checkout, runs that SDK's tests, installs the built package in an empty
project and runs its README example, and only then publishes.

| Order | SDK | Tag | Published to | Workflow | Secret |
|---|---|---|---|---|---|
| 1 | Python | `py-vX.Y.Z` | PyPI, `sw4rm-sdk` | `release-python.yml` | `PYPI_API_TOKEN` |
| 2 | JavaScript | `npm-vX.Y.Z` | npm, `@sw4rm/js-sdk` | `release-npm.yml` | `NPM_TOKEN` |
| 3 | Rust | `rs-vX.Y.Z` | crates.io, `sw4rm-sdk` | `release-rust.yml` | `CRATES_IO_TOKEN` |
| 4 | Elixir | `ex-vX.Y.Z` | Hex, `sw4rm_sdk` | `release-elixir.yml` | `HEX_API_KEY` |
| 5 | Common Lisp | `cl-vX.Y.Z` | GitHub release | `release-notes.yml` | none |

`release-notes.yml` also runs for the other four tags and creates their GitHub
release. It does not wait for the registry, so check the registry workflow too.

## Set up once

Only the repository owner can do these steps, in the GitHub settings:

1. Create the environment `production` and add yourself as a required reviewer.
   Without a reviewer, anyone who can push a tag can publish.
2. Store the secrets above as secrets of that environment, not of the
   repository. Limit each token to this one package where the registry allows it.
3. Enable private vulnerability reporting. [SECURITY.md](SECURITY.md) relies on it.

Enable the local hooks with `git config core.hooksPath .githooks`.

## Release a version

1. Set the version everywhere, in a pull request:

   ```bash
   python scripts/bump_version.py X.Y.Z
   python scripts/release_contract.py --write-docs
   ```

   A change to the protos, the specification or an SDK needs a new version only
   if the current one already has a release tag.
2. Update `documentation/release-status.md` with everything that an upgrading
   user must change.
3. Merge, wait until every check on `master` passes, then check it out.
4. Optional: push `py-test-vX.Y.Z` to publish to TestPyPI. It needs the secret
   `TEST_PYPI_API_TOKEN`. TestPyPI also refuses a version it already has.
5. Check that the release can start. This creates nothing:

   ```bash
   python scripts/release_all.py X.Y.Z
   ```

6. Release. This needs the GitHub CLI, `gh`, signed in with read access:

   ```bash
   python scripts/release_all.py X.Y.Z --push
   ```

   It pushes one tag, waits until its workflow succeeds, and goes on to the next.
   Approve each `production` deployment when GitHub asks. It stops at the first
   failure. Running it again continues where it stopped.

Push tags one at a time if you do it by hand
(`python scripts/release.py py X.Y.Z --push`). GitHub starts no workflow at all
when more than three tags arrive in one push.

## If a release stops half-way

First find out what is public. The registry decides, not the workflow result: an
upload can succeed and the step after it fail.

```bash
pip index versions sw4rm-sdk
npm view @sw4rm/js-sdk versions
cargo search sw4rm-sdk
mix hex.info sw4rm_sdk
```

| What happened | What to do |
|---|---|
| The workflow failed before publishing, for a reason outside the code (network, expired token, approval timeout) | Fix the cause and use "Re-run failed jobs" on that run. Then run `release_all.py X.Y.Z --push` again |
| The version is on the registry, but the workflow failed later | Do not re-run the publish job: the registry refuses the same version. Release the remaining SDKs one at a time with `release.py` |
| The code or the workflow must change | The tag cannot be reused. See below |
| No workflow started | Check that the tag is on GitHub. Delete it there only if nothing was published from it, then push it again on its own |

**Never move or reuse a tag from which something was published, and never
publish a version twice.** No registry accepts a second upload of the same
version, not even after it was deleted.

If one SDK cannot ship X.Y.Z after another one did, all of them move on together.
For example, if Python 0.7.0 is public and Rust 0.7.0 cannot be built, fix it, set
every version to 0.7.1 and release all five as 0.7.1. Say in
`documentation/release-status.md` which 0.7.0 packages exist.

## Withdraw a version

Withdraw a version that is broken or unsafe, and release a fixed one. Projects
that already locked the version can usually still install it.

| Registry | Command or page | Effect |
|---|---|---|
| PyPI | Project page, Manage, Release, Options, Yank | Only an exact pin (`==`) still installs it |
| npm | `npm deprecate @sw4rm/js-sdk@X.Y.Z "reason"` | Installs, with a warning. `npm unpublish` is only possible under npm's unpublish policy, and the version can never be used again |
| crates.io | `cargo yank sw4rm-sdk --version X.Y.Z` | New projects cannot select it. `--undo` reverses it |
| Hex | `mix hex.retire sw4rm_sdk X.Y.Z security --message "reason"` | Installs, with a warning |
| GitHub release | Edit the release and put the reason first | Keep the tag |

For a security problem, also publish the GitHub security advisory. See
[SECURITY.md](SECURITY.md).

## Secret scanning

`secrets-scan.yml` runs TruffleHog on pull requests, from an image pinned by
digest. No commit hook runs it. To scan staged files yourself, install TruffleHog
and run `python scripts/check_secrets.py`. Both skip Markdown and report only secrets that TruffleHog could verify with their provider, so they do
not replace a review.
