#!/usr/bin/env python3
"""Mirror one verified, stable GitHub release to each configured Gitee repository.

Only a complete, download-verified Gitee release is promoted from prerelease.
Credentials are read from the environment and never included in diagnostics.
"""

import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

SOURCE = "shovelshit/lynkco-extractor"
DEFAULT_TARGETS = (("shovelshit", "lynkco-extractor"), ("aka-ljf", "lynkco-extractor-releases"))
EXPECTED = frozenset({
    "lynkco-gui-windows-amd64.exe",
    "lynkco-gui-windows-amd64.zip",
    "lynkco-gui-darwin-arm64.dmg",
    "lynkco-gui-darwin-amd64.dmg",
    "lynkco-update-windows-amd64.zip",
    "lynkco-update-darwin-arm64.zip",
    "lynkco-update-darwin-amd64.zip",
    "lynkco-update.json",
    "SHA256SUMS.txt",
})
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
MAX_BYTES = 200 * 1024 * 1024


class MirrorError(Exception):
    pass


class RetryableUpload(MirrorError):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sums(data):
    try:
        lines = data.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise MirrorError("SHA256SUMS.txt is not ASCII") from exc
    result = {}
    for line in lines:
        match = re.fullmatch(r"([0-9a-fA-F]{64})  ([^/\\\r\n]+)", line)
        if not match or match[2] in result:
            raise MirrorError("SHA256SUMS.txt contains a malformed or duplicate entry")
        result[match[2]] = match[1].lower()
    if set(result) != EXPECTED - {"SHA256SUMS.txt"}:
        raise MirrorError("SHA256SUMS.txt does not list exactly the expected eight files")
    return result


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward an authorization header to a download redirect target."""

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        new = super().redirect_request(request, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise MirrorError("Download redirected away from HTTPS")
        new.remove_header("Authorization")
        return new


class Mirror:
    def __init__(self, github_token, gitee_token, target=DEFAULT_TARGETS[0]):
        self.owner, self.repo = target
        self.github_token = github_token
        self.gitee_token = gitee_token
        self.opener = urllib.request.build_opener(SafeRedirect())

    def request(self, url, *, method="GET", fields=None, token=None, accept=None):
        headers = {"User-Agent": "lynkco-release-mirror/1", "Accept": accept or "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if fields is not None:
            data = urllib.parse.urlencode(fields).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            with self.opener.open(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=90) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MirrorError(f"{method} request failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, ValueError) as exc:
            raise MirrorError(f"{method} request failed: {type(exc).__name__}") from None

    def github_release(self, tag):
        quoted = urllib.parse.quote(tag, safe="")
        return self.request(f"https://api.github.com/repos/{SOURCE}/releases/tags/{quoted}", token=self.github_token,
                            accept="application/vnd.github+json")

    def publish_stable_manifest(self, tag):
        latest = self.request(f"https://api.github.com/repos/{SOURCE}/releases/latest",
                              token=self.github_token, accept="application/vnd.github+json")
        if not latest or latest.get("tag_name") != tag:
            return
        assets = github_assets(latest)
        url, digest = assets["lynkco-update.json"]
        with tempfile.TemporaryDirectory(prefix="lynkco-current-") as directory:
            manifest = Path(directory) / "lynkco-update.json"
            self.download(url, manifest)
            if sha256(manifest) != digest:
                raise MirrorError("Current manifest GitHub checksum mismatch")
            encoded = base64.b64encode(manifest.read_bytes()).decode("ascii")
        path = f"https://gitee.com/api/v5/repos/{self.owner}/{self.repo}/contents/lynkco-update.json"
        query = urllib.parse.urlencode({"access_token": self.gitee_token, "ref": "master"})
        existing = self.request(f"{path}?{query}")
        if existing and "".join(existing.get("content", "").split()) == encoded:
            return
        fields = {"access_token": self.gitee_token, "branch": "master", "content": encoded,
                  "message": f"Publish signed update manifest for {tag}"}
        if existing:
            fields["sha"] = existing["sha"]
        if not self.request(path, method="PUT" if existing else "POST", fields=fields):
            raise MirrorError("Gitee stable manifest write was not confirmed")
        raw = f"https://gitee.com/{self.owner}/{self.repo}/raw/master/lynkco-update.json"
        with tempfile.TemporaryDirectory(prefix="lynkco-current-check-") as directory:
            path = Path(directory) / "lynkco-update.json"
            for attempt in range(6):
                download_gitee(self, raw, path, "lynkco-update.json (stable)")
                if sha256(path) == digest:
                    print(f"Verified Gitee stable manifest for {tag}", flush=True)
                    return
                if attempt < 5:
                    time.sleep(5)
        raise MirrorError("Gitee stable manifest checksum mismatch")

    def require_master(self):
        # Contents POST accepts an optional branch; it does not document creation
        # of a missing branch. Do not guess or overwrite another default branch.
        query = urllib.parse.urlencode({"access_token": self.gitee_token})
        branch = self.request(
            f"https://gitee.com/api/v5/repos/{self.owner}/{self.repo}/branches/master?{query}")
        if not branch:
            raise MirrorError(
                "master branch unavailable (repository may be empty or inaccessible); "
                "initialize master with a README in Gitee, or create master from the intended "
                "existing branch, verify token repository/groups permissions, then retry; "
                "no release or manifest was written to this target")

    def gitee_url(self, suffix):
        return f"https://gitee.com/api/v5/repos/{self.owner}/{self.repo}/releases{suffix}"

    def gitee_release(self, tag):
        quoted = urllib.parse.quote(tag, safe="")
        query = urllib.parse.urlencode({"access_token": self.gitee_token})
        return self.request(self.gitee_url(f"/tags/{quoted}?{query}"))

    def create_release(self, tag, source):
        fields = {"access_token": self.gitee_token, "tag_name": tag, "name": source.get("name") or tag,
                  "body": source.get("body") or f"Mirror of GitHub release {tag}",
                  "target_commitish": "master", "prerelease": "true"}
        return self.request(self.gitee_url(""), method="POST", fields=fields)

    def promote_release(self, release_id, tag, source):
        fields = {"access_token": self.gitee_token, "tag_name": tag, "name": source.get("name") or tag,
                  "body": source.get("body") or f"Mirror of GitHub release {tag}", "prerelease": "false"}
        return self.request(self.gitee_url(f"/{release_id}"), method="PATCH", fields=fields)

    def download(self, url, path):
        if urllib.parse.urlsplit(url).scheme != "https":
            raise MirrorError("Asset download URL is not HTTPS")
        try:
            with self.opener.open(urllib.request.Request(url, headers={"User-Agent": "lynkco-release-mirror/1"}), timeout=180) as response:
                with open(path, "wb") as output:
                    count = 0
                    while chunk := response.read(1024 * 1024):
                        count += len(chunk)
                        if count > MAX_BYTES:
                            raise MirrorError("Asset exceeds size limit")
                        output.write(chunk)
        except urllib.error.HTTPError as exc:
            raise MirrorError(f"Asset download failed with HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise MirrorError(f"Asset download failed: {type(exc).__name__}") from None

    def upload(self, release_id, name, path):
        boundary = "----lynkco" + uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"access_token\"\r\n\r\n"
                f"{self.gitee_token}\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        body += Path(path).read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(self.gitee_url(f"/{release_id}/attach_files"), data=body, method="POST",
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                                  "User-Agent": "lynkco-release-mirror/1", "Accept": "application/json"})
        try:
            with self.opener.open(request, timeout=600) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (408, 429, 500, 502, 503, 504):
                raise RetryableUpload(f"HTTP {exc.code}") from None
            raise MirrorError(f"Asset upload failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise RetryableUpload(type(exc).__name__) from None
        except ValueError as exc:
            raise MirrorError(f"Asset upload failed: {type(exc).__name__}") from None


def github_assets(source):
    assets = source.get("assets") or []
    names = [asset.get("name") for asset in assets]
    if len(names) != len(EXPECTED) or set(names) != EXPECTED:
        raise MirrorError("GitHub release must contain exactly the nine expected assets")
    result = {}
    for asset in assets:
        name = asset["name"]
        expected_url = f"https://github.com/{SOURCE}/releases/download/{source['tag_name']}/{name}"
        if asset.get("browser_download_url") != expected_url:
            raise MirrorError(f"Unexpected GitHub download URL for {name}")
        digest = asset.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
            raise MirrorError(f"Missing GitHub SHA256 digest for {name}")
        result[name] = (expected_url, digest[7:].lower())
    return result


def release_attachments(release):
    # Gitee also includes generated source archives in assets. Only actual
    # release attachments have one of our exact filenames.
    result = {}
    for asset in release.get("assets") or []:
        name = asset.get("name")
        if name in EXPECTED:
            if name in result or not asset.get("browser_download_url"):
                raise MirrorError(f"Duplicate or invalid Gitee attachment: {name}")
            result[name] = asset["browser_download_url"]
    return result



def download_gitee(client, url, path, name):
    for attempt in range(4):
        try:
            client.download(url, path)
            return
        except (MirrorError, TimeoutError, ConnectionError) as exc:
            if attempt == 3:
                raise MirrorError(f"Gitee download failed for {name}: {exc}") from None
            print(f"Waiting for Gitee attachment {name}: {exc}", flush=True)
            time.sleep(5 * (attempt + 1))


def upload_with_retry(client, tag, release_id, name, path, digest):
    for attempt in range(5):
        try:
            client.upload(release_id, name, path)
            return
        except RetryableUpload as err:
            # A timed-out response does not establish that Gitee rejected the upload.
            print(f"Upload {name} attempt {attempt + 1} interrupted ({err}); checking Gitee", flush=True)
            if attempt < 4:
                time.sleep(3 * (attempt + 1))
            release = client.gitee_release(tag)
            if not release or release.get("id") != release_id:
                raise MirrorError(f"Gitee release changed while uploading {name}") from None
            existing = release_attachments(release).get(name)
            if existing:
                checked = path.with_suffix(path.suffix + ".retry-check")
                download_gitee(client, existing, checked, name)
                if sha256(checked) != digest:
                    raise MirrorError(f"Existing Gitee attachment has different bytes: {name}") from None
                return
            if not release.get("prerelease") or attempt == 4:
                raise MirrorError(f"Gitee upload remained incomplete: {name} ({err})") from None


def mirror(client, tag):
    if not TAG.fullmatch(tag):
        raise MirrorError("Only canonical stable vX.Y.Z tags are supported")
    source = client.github_release(tag)
    if not source or source.get("tag_name") != tag or source.get("draft") or source.get("prerelease"):
        raise MirrorError("GitHub stable published release is unavailable")
    assets = github_assets(source)
    with tempfile.TemporaryDirectory(prefix="lynkco-mirror-") as directory:
        paths = {name: Path(directory) / name for name in EXPECTED}
        for name, (url, digest) in assets.items():
            client.download(url, paths[name])
            if sha256(paths[name]) != digest:
                raise MirrorError(f"GitHub SHA256 metadata mismatch: {name}")
        sums = parse_sums(paths["SHA256SUMS.txt"].read_bytes())
        for name, digest in sums.items():
            if sha256(paths[name]) != digest:
                raise MirrorError(f"SHA256SUMS.txt mismatch: {name}")

        destination = client.gitee_release(tag)
        if destination is None:
            destination = client.create_release(tag, source)
        if not destination or destination.get("tag_name") != tag or not destination.get("id"):
            raise MirrorError("Gitee release creation or lookup returned an invalid release")
        release_id = destination["id"]
        attachments = release_attachments(destination)
        for name in sorted(EXPECTED):
            if name in attachments:
                download_gitee(client, attachments[name], paths[name].with_suffix(paths[name].suffix + ".gitee"), name)
                if sha256(paths[name].with_suffix(paths[name].suffix + ".gitee")) != assets[name][1]:
                    raise MirrorError(f"Existing Gitee attachment has different bytes: {name}")
            else:
                if not destination.get("prerelease"):
                    raise MirrorError(f"Published Gitee release is missing attachment: {name}")
                print(f"Uploading {name}", flush=True)
                upload_with_retry(client, tag, release_id, name, paths[name], assets[name][1])
        # Fresh lookup and full download check before making the release public.
        destination = client.gitee_release(tag)
        if not destination or destination.get("id") != release_id:
            raise MirrorError("Gitee release disappeared after upload")
        attachments = release_attachments(destination)
        if set(attachments) != EXPECTED:
            raise MirrorError("Gitee release attachment list is incomplete")
        for name, url in attachments.items():
            checked = paths[name].with_suffix(paths[name].suffix + ".verified")
            download_gitee(client, url, checked, name)
            if sha256(checked) != assets[name][1]:
                raise MirrorError(f"Gitee download SHA256 mismatch: {name}")
        if destination.get("prerelease"):
            client.promote_release(release_id, tag, source)
            final = client.gitee_release(tag)
            if not final or final.get("prerelease") or final.get("id") != release_id:
                raise MirrorError("Gitee release promotion was not confirmed")
    return release_id


def parse_targets(value=None):
    """GITEE_MIRROR_TARGETS is a comma-separated owner/repo list."""
    if value is None:
        return DEFAULT_TARGETS
    targets = []
    for item in value.split(","):
        item = item.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", item) or item.split("/")[-1] in (".", ".."):
            raise MirrorError("GITEE_MIRROR_TARGETS must be a comma-separated owner/repo list")
        target = tuple(item.split("/"))
        if target in targets:
            raise MirrorError("GITEE_MIRROR_TARGETS contains a duplicate target")
        targets.append(target)
    return tuple(targets)


def mirror_targets(github_token, gitee_token, tag, targets):
    failures = []
    results = []
    for target in targets:
        label = "/".join(target)
        client = Mirror(github_token, gitee_token, target)
        try:
            client.require_master()
            release_id = mirror(client, tag)
            client.publish_stable_manifest(tag)
        except MirrorError as error:
            # Still attempt the legacy target so old clients are not stranded
            # when the new organization's permissions/bootstrap are incomplete.
            failures.append(f"{label}: {error}")
            continue
        results.append((target, release_id))
        print(f"Verified Gitee release {label} {tag} (id {release_id})", flush=True)
    if failures:
        raise MirrorError("; ".join(failures))
    return results


def main():
    tag = os.environ.get("RELEASE_TAG", "")
    github_token = os.environ.get("GH_TOKEN", "")
    gitee_token = os.environ.get("GITEE_MIRROR_TOKEN", "")
    if not github_token or not gitee_token:
        raise MirrorError("GH_TOKEN and GITEE_MIRROR_TOKEN are required")
    targets = parse_targets(os.environ.get("GITEE_MIRROR_TARGETS"))
    mirror_targets(github_token, gitee_token, tag, targets)


if __name__ == "__main__":
    try:
        main()
    except MirrorError as error:
        print(f"Release mirror failed: {error}", file=sys.stderr)
        sys.exit(1)
