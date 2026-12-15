# Gitee release mirror

`mirror_gitee_release.py` mirrors one stable GitHub release from
`shovelshit/lynkco-extractor`. It requires `GH_TOKEN`, `GITEE_MIRROR_TOKEN`
and `RELEASE_TAG=vX.Y.Z` in the environment.

During migration it writes, in order, to Gitee `shovelshit/lynkco-extractor`
and `aka-ljf/lynkco-extractor-releases`. Override the complete list with
`GITEE_MIRROR_TARGETS=owner/repo,other/repo`. Empty, malformed and duplicate
entries are rejected before any request. Each target independently receives all
nine verified assets, then the root `lynkco-update.json` if this is GitHub's latest
release. Existing assets must match; existing manifest updates retain the SHA-based
PUT logic. A failure at one target does not prevent attempting the next target,
but any failure makes the overall command fail. Rerunning reconciles existing assets.

Each target must have a `master` branch and the token must be permitted to write
both repositories (including the organization's required permissions). A missing
or inaccessible `master` produces an actionable error before writes to that target.
For an empty repository, initialize `master` with a README in Gitee and retry;
for an existing repository, create `master` from the intended branch first.
The script does not overwrite branches or assume the contents API creates them:
[Gitee API documentation](https://gitee.com/api/v5/swagger) documents POST's optional
`branch` parameter and PUT's required blob `sha`, without promising empty-repository
initialization. New files on an existing `master` use POST; existing files use PUT.

Offline verification: `python3 -m unittest discover -s scripts -p 'test*.py' -v`.
These tests use synthetic clients and never publish to Gitee.
