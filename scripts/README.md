# Gitee release mirror

`mirror_gitee_release.py` mirrors one complete, published stable GitHub release
from `shovelshit/lynkco-extractor` to the single Gitee repository
`shovelshit/lynkco-extractor`.
Only the eight exact names in `EXPECTED` are managed. The retired `lynkco-gui-windows-amd64.zip` attachment is removed when
`replace_existing=true`. Other attachments and other versions are never deleted. Use Actions for releases and repairs, not browser uploads.

## Credentials and triggering

GitHub Actions keeps the existing repository secret `GITEE_MIRROR_TOKEN` to
submit a small commit through Gitee's Contents API. It creates or updates only
the dedicated `gitee-mirror-trigger` branch and waits for a result matching the
GitHub run ID. The branch contains the generated `.workflow/release-mirror.yml`,
the runner scripts, `mirror-job.json` and `mirror-result.json`.
Gitee Go receives the push event, runs the mirror on its domestic runner, and
imports the repository's encrypted common variable `MIRROR_RELEASE_TOKEN`
through `ref_variable`. Gitee reserves the `GITEE_` prefix for system variables.
Only the mirror-job submission commit can execute the mirror. Setup and result
commits are no-ops. The Actions job remains active until the matching Gitee
result succeeds, fails, or reaches its deadline.

GitHub Release assets are public. The Gitee runner tries the fixed HTTPS
`gh-proxy.com` download route and falls back to the direct GitHub release URL.
Every file must match GitHub's SHA256 metadata and the release checksum list;
no authorization header or token is sent to the asset proxy. Keep both Gitee
tokens in their respective encrypted secret stores.

For a **new version**, first finish uploading all eight GitHub assets, including
`lynkco-update.json` and `SHA256SUMS.txt`, to a draft release; then publish it as a
stable release. The `release: published` event automatically mirrors it. A missing,
extra, uploading, malformed or checksum-invalid asset blocks all Gitee writes.
Uploading after publishing does not trigger another automatic mirror; use manual
dispatch once the GitHub release is complete. Drafts are rejected. Canonical beta prereleases remain prereleases.

For a **same-version replacement**, first finish replacing the canonical GitHub
release assets and update the checksum file to match. Keep the same stable tag.
Then run these commands (after this change is approved and published to `master`):

```sh
# Read-only preflight; downloads and hashes assets, prints each target's plan.
gh workflow run gitee-release-mirror.yml --repo shovelshit/lynkco-extractor --ref master \
  -f tag=vX.Y.Z -f replace_existing=true -f dry_run=true
# Apply only after reviewing the complete GitHub release and preflight output.
gh workflow run gitee-release-mirror.yml --repo shovelshit/lynkco-extractor --ref master \
  -f tag=vX.Y.Z -f replace_existing=true -f dry_run=false
```

Manual dispatch defaults to `dry_run=true`, `replace_existing=false`. To repair
missing assets without permitting changed-content replacement, set
`replace_existing=false -f dry_run=false`. Same-hash assets always skip upload.
Automatic published events use `replace_existing=false`, `dry_run=false`, so they
never silently replace conflicts. An existing formal Gitee release can be repaired
without deleting/recreating the release or changing its stable status.

## Integrity, replacement and recovery

The target uses one runner-local downloaded GitHub snapshot: eight GitHub SHA256
metadata digests plus the exact seven-entry `SHA256SUMS.txt` are verified before
writes. The script rechecks source asset identity (including IDs and timestamps)
after download, before changes, and before promotion/feed updates. An in-progress
or changed source aborts; finish GitHub uploads and rerun. Download counters alone
do not invalidate the snapshot.

Gitee attachments are enumerated with pagination using the attachment endpoint,
not inferred from generated source archives. Existing managed files are downloaded
and hashed. Conflicts abort unless replacement is explicitly enabled. Only each
conflicting attachment ID is deleted; the entire release/asset set is never deleted.
For each conflict the current old file is downloaded to a temporary recovery copy,
then its deletion is confirmed before upload. A failed or lost upload response is
reconciled against remote bytes. If the new bytes are absent, recovery attempts to
retain/restore and verify the old file. If recovery also fails, the Action fails
with an explicit repair message; rerunning repairs missing files from verified
GitHub assets. Do not manually delete a whole release to recover. Temporary copies
exist only on the runner for this run, and are not exported as artifacts.

Response-read interruptions (including `http.client.IncompleteRead`, other HTTP
protocol failures and I/O errors) fail closed for API/download operations.
Uploads use streaming curl multipart instead of building the complete payload in
memory, forces HTTP/1.1 and disables `Expect: 100-continue`. Every transfer has a 30-second connection limit, a 600-second overall
limit, and a process watchdog with five seconds of cleanup allowance. A heartbeat
prints the target, filename and elapsed seconds every 15 seconds; response logs
include HTTP status and elapsed time. Credentials pass through stdin only, never
argv, temporary files, response bodies or diagnostics. curl user config is disabled.
Transient transport/HTTP failures (including 409) are reconciled before any resend;
up to five attempts are allowed with bounded backoff. A successful HTTP response
also requires immediate remote enumeration and downloaded SHA256 verification.
Matching files skip upload, conflicting or unknown remote bytes fail closed, and
an absent file after all attempts fails the run. API and download socket limits
remain 90 and 180 seconds respectively; the workflow retains its 90-minute job
deadline. Repeated slow transfers can exhaust that job budget; use a new dispatch
after it finishes to resume by remote hash, without uploading completed assets.
After a replacement upload is interrupted, a fresh remote list and downloaded
hash decide the outcome: matching new bytes are accepted without reupload or
rollback; confirmed missing bytes trigger restoration of the old attachment rather
than another new-file attempt. Unknown remote state stops writes and fails the run,
without deleting or blindly overwriting anything. A failed release stage never
advances the raw feed; rerun after the transport is healthy to finish repair.

Seven non-manifest attachments are downloaded and hashed on Gitee before the
manifest attachment is uploaded. The manifest is uploaded last and read back.
Each target's eight final attachments are re-enumerated before promotion, and
the runner reuses a prior SHA256 check only if attachment ID and URL still match. Only after release verification passes does the
script attempt the root `lynkco-update.json` feed, using the same verified
manifest bytes. It checks GitHub latest before writing, uses Gitee contents SHA
for updates, and verifies public raw bytes even when contents already match.
Rerunning an old tag skips raw updates, preventing an old-version repair from
replacing the latest feed. Raw caching is retried boundedly; a mismatch fails the
run and must not be called success. A feed failure is repaired by rerunning;
matching releases/feeds do not need reuploading.

The GitHub trigger workflow retains one global concurrency group for **all tags and targets**,
with `cancel-in-progress: false`. Do not cancel a run during replacement; do not
run this script or mutate the targets concurrently outside this workflow. GitHub
may coalesce pending runs; explicitly redispatch any superseded repair that is
still needed. Upload interruption retries are bounded and check remote state
before retrying, including on already published releases.

## Gitee API limits and operating assumptions

Checked against the live [Gitee Open API 5.4.93 spec](https://gitee.com/api/v5/swagger_doc)
([documentation](https://gitee.com/api/v5/swagger)) on 2026-12-15:

- `GET /v5/repos/{owner}/{repo}/releases/{release_id}/attach_files` paginates
  attachments (`per_page` up to 100), with `id`, `name`, `browser_download_url`.
- `POST` to that endpoint uploads a file; `DELETE .../attach_files/{attach_file_id}`
  deletes one attachment and returns 204. There is no documented rename, replace
  transaction, compare-and-delete, or atomic multi-asset/multi-repository operation.
- Contents POST creates a file on existing `master`; PUT requires the blob SHA.
  Empty repository initialization is not promised. The target must already have
  a `master` branch; missing/inaccessible branches fail before writes there.

Consequently, replacement has a per-file download availability gap and may expose
mixed old/new release attachments while running. Temporary recovery is best effort,
not a transaction or durable backup. Process termination can leave one missing file;
a rerun restores from GitHub. The workflow lock only coordinates this workflow;
external writers and a new GitHub latest published between the final check and the
Gitee write cannot be atomically excluded.
This implementation has not performed destructive tests on production Gitee assets;
API permission, quota, CDN latency and real workflow success remain live checks.

## Verification and rollout

Offline developer checks (all synthetic, no credentials or publication):

```sh
python3 -m unittest discover -s scripts -p 'test*.py' -v
python3 -m py_compile scripts/mirror_gitee_release.py scripts/test_mirror_gitee_release.py
git diff --check
```

Tests cover conflict opt-in, hash skip, published missing-file repair, per-file
replacement, unrelated-asset retention, upload/delete lost responses, restoration,
failed restoration then rerun, incomplete/changed source blocking, pagination,
204 handling, zero-write preflight, latest race and raw no-op hash verification.
Response interruption regressions mock the curl process boundary and use real
urllib response parsing for API reads with synthetic responses: accepted upload, missing upload with
verified restoration, unknown state with no further writes, no credential details
in diagnostics, no raw advance on failure, and safe reruns.
Additional cases cover process heartbeat/deadline cleanup, curl/HTTP error codes,
HTTP success without persistence, retry and resume after partial completion.

After independent testing, acceptance and an authorized workflow publication,
first dispatch with `dry_run=true` against an existing complete stable tag; inspect
the target plan and raw diagnostics. This does not verify write permissions or
replacement behavior. Next use a fully synchronized tag with
`replace_existing=false,dry_run=false`: it should verify all eight attachments and
the raw file without uploading or deleting (a mismatched latest raw may still be
repaired, so inspect preflight first). For real replacement behavior, use separately
authorized disposable Gitee repositories and synthetic releases, never delete or
corrupt production assets for testing. Production success requires observing the
Action's final success plus the target's attachment SHA256 and raw verification
messages; local tests alone are not production acceptance.

For isolated test repositories only, `GITEE_MIRROR_TARGETS=owner/repo,other/repo`
overrides the target list. Empty, malformed and duplicate entries fail before
requests. Environment flags `REPLACE_EXISTING` and `DRY_RUN` accept only
`true` or `false`; normal operation uses the workflow rather than exporting tokens
locally. No browser upload or extra secret export is required.
