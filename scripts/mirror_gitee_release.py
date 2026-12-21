#!/usr/bin/env python3
"""Mirror one verified stable or Beta GitHub release to the configured Gitee repository.

Only a complete, download-verified stable release is promoted from prerelease.
Beta releases remain prereleases and never publish the stable manifest.
Credentials are read from the environment and never included in diagnostics.
"""

import base64
import builtins
import concurrent.futures
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SOURCE = "shovelshit/lynkco-extractor"
DEFAULT_TARGETS = (("shovelshit", "lynkco-extractor"),)
EXPECTED = frozenset({
    "lynkco-gui-windows-amd64.exe",
    "lynkco-gui-darwin-arm64.dmg",
    "lynkco-gui-darwin-amd64.dmg",
    "lynkco-update-windows-amd64.zip",
    "lynkco-update-darwin-arm64.zip",
    "lynkco-update-darwin-amd64.zip",
    "lynkco-update.json",
    "SHA256SUMS.txt",
})
WINDOWS_EXE = "lynkco-gui-windows-amd64.exe"
WINDOWS_MSI = "lynkco-installer-windows-amd64.msi"
WINDOWS_USER_ZIP = "lynkco-gui-windows-amd64.zip"
MANAGED = EXPECTED | {WINDOWS_MSI, WINDOWS_USER_ZIP}
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-beta\.[1-9][0-9]*)?\Z")
MAX_BYTES = 200 * 1024 * 1024
UPLOAD_CONNECT_SECONDS = 30
UPLOAD_TOTAL_SECONDS = 3600
UPLOAD_WATCHDOG_SECONDS = UPLOAD_TOTAL_SECONDS + 5
UPLOAD_WORKERS = 2
SOURCE_PROXY = "https://gh-proxy.com/"
DRILL_TAG = "v0.3.17-mirror-drill"
MANIFEST = "lynkco-update.json"
LOG_LOCK = threading.Lock()
UPLOAD_HEARTBEAT_SECONDS = 30
UPLOAD_ATTEMPTS = 3
REQUEST_ATTEMPTS = 4
REQUEST_TIMEOUT_SECONDS = 30
REQUEST_RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# Includes response-read failures such as IncompleteRead, BadStatusLine and SSL
# errors. Only exception types, never their potentially sensitive text, are logged.
TRANSPORT_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)


def log(*args, **kwargs):
    with LOG_LOCK:
        kwargs.setdefault("flush", True)
        builtins.print(*args, **kwargs)


def upload_worker_count(value=None):
    value = os.environ.get("UPLOAD_WORKERS", str(UPLOAD_WORKERS)) if value is None else value
    try:
        return max(1, min(9, int(value)))
    except (TypeError, ValueError):
        raise MirrorError("UPLOAD_WORKERS must be an integer") from None


def format_upload_progress(label, uploaded, total, attempt, started, now=None):
    """Render one safe upload progress line from measured stream progress."""
    now = time.monotonic() if now is None else now
    elapsed = max(0.0, now - started)
    uploaded = max(0, int(uploaded))
    if total is None or total <= 0:
        percent = "unknown"
    else:
        uploaded = min(uploaded, int(total))
        percent = f"{uploaded / total * 100:.1f}%"
    rate = uploaded / elapsed if elapsed > 0 else 0.0
    return f"Upload progress {label}: {percent} rate={rate:.1f} B/s"


def parse_curl_progress(line, total):
    """Convert curl's real progress-meter percentage into transferred bytes."""
    match = re.search(r"(\d+(?:\.\d+)?)%", line)
    if not match:
        return None
    percent = min(100.0, max(0.0, float(match.group(1))))
    if total is None or total <= 0:
        return None
    return min(int(total), int(round(total * percent / 100.0)))


class MirrorError(Exception):
    pass


class RetryableUpload(MirrorError):
    pass


def is_drill(tag):
    return tag == DRILL_TAG and os.environ.get("MIRROR_DRILL") == "true"


def prerelease_tag(tag):
    return isinstance(tag, str) and ("-beta." in tag or is_drill(tag))


def expected_assets(tag):
    if is_drill(tag):
        return (EXPECTED - {WINDOWS_EXE}) | {WINDOWS_MSI}
    if not isinstance(tag, str) or not TAG.fullmatch(tag):
        raise MirrorError("Only canonical vX.Y.Z or vX.Y.Z-beta.N tags are supported")
    version = tuple(map(int, tag[1:].split("-beta.", 1)[0].split(".")))
    if version >= (0, 3, 12):
        return (EXPECTED - {WINDOWS_EXE}) | {WINDOWS_MSI}
    if tag == "v0.3.8":
        return EXPECTED | {WINDOWS_USER_ZIP}
    return EXPECTED


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sums(data, expected):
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
    if set(result) != expected - {"SHA256SUMS.txt"}:
        raise MirrorError(f"SHA256SUMS.txt does not list exactly the expected {len(expected) - 1} files")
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

    def upload_client(self):
        # An opener and retry state belong to exactly one asset worker.
        return Mirror(self.github_token, self.gitee_token, (self.owner, self.repo))

    def request(self, url, *, method="GET", fields=None, token=None, accept=None, not_found_ok=True):
        headers = {"User-Agent": "lynkco-release-mirror/1", "Accept": accept or "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if fields is not None:
            data = urllib.parse.urlencode(fields).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        method = method.upper()
        retryable = method == "GET" and fields is None
        attempts = REQUEST_ATTEMPTS if retryable else 1
        for attempt in range(attempts):
            try:
                request = urllib.request.Request(url, data=data, headers=headers, method=method)
                with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    return True if response.status == 204 else json.load(response)
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and not_found_ok:
                    return None
                if exc.code not in REQUEST_RETRY_STATUS or attempt == attempts - 1:
                    raise MirrorError(f"{method} request failed with HTTP {exc.code}") from None
            except TRANSPORT_ERRORS as exc:
                if attempt == attempts - 1:
                    raise MirrorError(f"{method} request failed: {type(exc).__name__}") from None
            except ValueError as exc:
                raise MirrorError(f"{method} request failed: {type(exc).__name__}") from None
            time.sleep(2 * (attempt + 1))
        raise MirrorError(f"{method} request failed")

    def github_release(self, tag):
        quoted = urllib.parse.quote(tag, safe="")
        return self.request(f"https://api.github.com/repos/{SOURCE}/releases/tags/{quoted}", token=self.github_token,
                            accept="application/vnd.github+json")

    def publish_stable_manifest(self, tag, prepared, dry_run=False):
        source, paths, assets = prepared
        if prerelease_tag(tag) or source.get("prerelease") is not False:
            raise MirrorError("Prerelease cannot publish master/lynkco-update.json")
        # Never download a new, potentially changed manifest after release verification.
        ensure_source_unchanged(self, tag, source)
        latest = self.request(f"https://api.github.com/repos/{SOURCE}/releases/latest",
                              token=self.github_token, accept="application/vnd.github+json")
        if not latest or latest.get("tag_name") != tag:
            log(f"Skip stable manifest: {tag} is not GitHub latest", flush=True)
            return
        if github_assets(latest) != assets:
            raise MirrorError("GitHub latest changed; retry with a complete source release")
        digest = assets["lynkco-update.json"][1]
        encoded = base64.b64encode(paths["lynkco-update.json"].read_bytes()).decode("ascii")
        path = f"https://gitee.com/api/v5/repos/{self.owner}/{self.repo}/contents/lynkco-update.json"
        query = urllib.parse.urlencode({"access_token": self.gitee_token, "ref": "master"})
        existing = self.request(f"{path}?{query}")
        needs_write = not existing or "".join(existing.get("content", "").split()) != encoded
        if dry_run:
            log(f"Stable manifest {tag}: {'would update' if needs_write else 'contents match'}", flush=True)
            raw = f"https://gitee.com/{self.owner}/{self.repo}/raw/master/lynkco-update.json"
            checked = paths["lynkco-update.json"].with_suffix(".raw-check")
            try:
                download_gitee(self, raw, checked, "lynkco-update.json (preflight)")
                log(f"Stable raw {tag}: {'matches' if sha256(checked) == digest else 'differs'}", flush=True)
            except MirrorError:
                log(f"Stable raw {tag}: unavailable", flush=True)
            return
        if needs_write:
            # Recheck immediately before writing; Actions serializes all mirror tags.
            current = self.request(f"https://api.github.com/repos/{SOURCE}/releases/latest",
                                   token=self.github_token, accept="application/vnd.github+json")
            if not current or current.get("tag_name") != tag or github_assets(current) != assets:
                raise MirrorError("GitHub latest changed before manifest write; rerun")
            fields = {"access_token": self.gitee_token, "branch": "master", "content": encoded,
                      "message": f"Publish signed update manifest for {tag}"}
            if existing:
                fields["sha"] = existing["sha"]
            if not self.request(path, method="PUT" if existing else "POST", fields=fields):
                raise MirrorError("Gitee stable manifest write was not confirmed")
        raw = f"https://gitee.com/{self.owner}/{self.repo}/raw/master/lynkco-update.json"
        checked = paths["lynkco-update.json"].with_suffix(".raw-check")
        for attempt in range(6):
            download_gitee(self, raw, checked, "lynkco-update.json (stable)")
            if sha256(checked) == digest:
                log(f"Verified Gitee stable manifest for {tag}", flush=True)
                return
            if attempt < 5:
                time.sleep(5)
        raise MirrorError("Gitee stable manifest checksum mismatch")

    def require_master(self):
        # Contents POST accepts an optional branch; it does not document creation
        # of a missing branch. Do not guess or overwrite another default branch.
        query = urllib.parse.urlencode({"access_token": self.gitee_token})
        label = f"{self.owner}/{self.repo}"
        try:
            branch = self.request(
                f"https://gitee.com/api/v5/repos/{label}/branches/master?{query}", not_found_ok=False)
        except MirrorError as error:
            ambiguity = ("HTTP 404 alone cannot distinguish a missing branch/repository from hidden access; "
                         if str(error) == "GET request failed with HTTP 404" else "")
            raise MirrorError(
                f"master branch check failed for {label}: {error}; {ambiguity}"
                "verify repository/branch existence and token permissions before retrying; "
                "no release or manifest was written to this target") from None
        if not branch:
            raise MirrorError(
                f"master branch check returned an empty response for {label}; "
                "branch availability is unconfirmed; verify the API response and "
                "repository/token access before retrying; "
                "no release or manifest was written to this target")

    def gitee_url(self, suffix):
        return f"https://gitee.com/api/v5/repos/{self.owner}/{self.repo}/releases{suffix}"

    def gitee_release(self, tag):
        quoted = urllib.parse.quote(tag, safe="")
        query = urllib.parse.urlencode({"access_token": self.gitee_token})
        release = self.request(self.gitee_url(f"/tags/{quoted}?{query}"))
        if release:
            attachments = []
            for page in range(1, 101):
                batch = self.request(self.gitee_url(
                    f"/{release['id']}/attach_files?{query}&per_page=100&page={page}"))
                if not isinstance(batch, list):
                    raise MirrorError("Gitee attachment enumeration failed")
                attachments.extend(batch)
                if len(batch) < 100:
                    break
            else:
                raise MirrorError("Gitee attachment enumeration exceeded safe page limit")
            release["assets"] = attachments
        return release

    def delete_attachment(self, release_id, attachment_id):
        if not isinstance(attachment_id, int) or isinstance(attachment_id, bool) or attachment_id <= 0:
            raise MirrorError("Gitee attachment has no valid ID; refusing deletion")
        query = urllib.parse.urlencode({"access_token": self.gitee_token})
        self.request(self.gitee_url(f"/{release_id}/attach_files/{attachment_id}?{query}"), method="DELETE")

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
        except TRANSPORT_ERRORS as exc:
            raise MirrorError(f"Asset download failed: {type(exc).__name__}") from None

    def upload(self, release_id, name, path):
        # curl streams the file and enforces both connection and wall-clock limits.
        # Pass authentication only through an anonymous pipe, never argv or disk.
        if name not in MANAGED:
            raise MirrorError("Refusing upload of unmanaged filename")
        def quote_config(value):
            return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace(
                '\r', '\\r').replace('\n', '\\n') + '"'
        config = 'form-string = ' + quote_config('access_token=' + self.gitee_token) + '\n'
        command = ['curl', '--disable', '--proto', '=https',
                   '--http1.1', '--header', 'Expect:', '--progress-bar',
                   '--connect-timeout', str(UPLOAD_CONNECT_SECONDS),
                   '--max-time', str(UPLOAD_TOTAL_SECONDS),
                   '--speed-limit', '5120', '--speed-time', '120', '--config', '-',
                   '--form', f'file=@"{Path(path).resolve()}";filename="{name}"',
                   '--header', 'Accept: application/json',
                   '--user-agent', 'lynkco-release-mirror/2',
                   '--write-out', '\n%{http_code}', self.gitee_url(f'/{release_id}/attach_files')]
        started = time.monotonic()
        label = f'{self.owner}/{self.repo} {name}'
        attempt = getattr(self, "current_upload_attempt", 1)
        total = Path(path).stat().st_size
        uploaded = 0
        log(f'Upload transfer {label}: bytes={total} attempt={attempt}', flush=True)
        try:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as process:
                # curl's progress meter is emitted by the real transfer stream
                # on stderr. Consume it concurrently so it cannot block curl;
                # never print the response body or stderr itself.
                progress_stop = threading.Event()
                def read_progress():
                    nonlocal uploaded
                    stream = getattr(process, "stderr", None)
                    if not isinstance(stream, io.BufferedIOBase):
                        return
                    while not progress_stop.is_set():
                        chunk = stream.read(256)
                        if not chunk:
                            return
                        for line in re.split(br"[\r\n]+", chunk):
                            measured = parse_curl_progress(line.decode("ascii", errors="ignore"), total)
                            if measured is not None and measured >= uploaded:
                                uploaded = measured
                progress_thread = threading.Thread(target=read_progress, daemon=True)
                progress_thread.start()
                pending = config.encode('utf-8')
                try:
                    # Real Popen streams are drained manually so the progress
                    # reader and the response reader never race in communicate().
                    if isinstance(process.stdin, io.BufferedIOBase):
                        process.stdin.write(pending)
                        process.stdin.close()
                        while process.poll() is None:
                            remaining = UPLOAD_WATCHDOG_SECONDS - (time.monotonic() - started)
                            if remaining <= 0:
                                raise RetryableUpload('upload watchdog deadline exceeded')
                            try:
                                process.wait(timeout=min(UPLOAD_HEARTBEAT_SECONDS, remaining))
                            except subprocess.TimeoutExpired:
                                log(format_upload_progress(label, uploaded, total, attempt,
                                                           started), flush=True)
                        output = process.stdout.read()
                    else:
                        # Lightweight test doubles and compatibility shims may
                        # expose only communicate(); retain their bounded path.
                        while True:
                            remaining = UPLOAD_WATCHDOG_SECONDS - (time.monotonic() - started)
                            if remaining <= 0:
                                raise RetryableUpload('upload watchdog deadline exceeded')
                            try:
                                output, _ = process.communicate(input=pending,
                                    timeout=min(UPLOAD_HEARTBEAT_SECONDS, remaining))
                                break
                            except subprocess.TimeoutExpired:
                                pending = None
                                log(format_upload_progress(label, uploaded, total, attempt,
                                                           started), flush=True)
                finally:
                    progress_stop.set()
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
                    progress_thread.join(timeout=1)
                # Never echo response bodies, stderr, config or command objects.
                if process.returncode:
                    raise RetryableUpload(f'curl exit {process.returncode}')
                status = output.rsplit(b'\n', 1)[-1].decode('ascii', errors='replace')
                if status in ('408', '409', '429', '500', '502', '503', '504'):
                    raise RetryableUpload(f'HTTP {status}')
                if not re.fullmatch(r'2[0-9]{2}', status):
                    raise MirrorError('Asset upload failed with HTTP ' +
                                      (status if re.fullmatch(r'[0-9]{3}', status) else 'unknown'))
                log(f'Upload response {label}: HTTP {status} elapsed={time.monotonic() - started:.1f}s; verifying', flush=True)
        except OSError as exc:
            raise MirrorError(f'Upload process unavailable: {type(exc).__name__}') from None


def github_assets(source):
    expected = expected_assets(source.get("tag_name"))
    assets = source.get("assets") or []
    names = [asset.get("name") for asset in assets]
    if len(names) != len(expected) or set(names) != expected:
        raise MirrorError(f"GitHub release must contain exactly the {len(expected)} expected assets for {source['tag_name']}")
    result = {}
    for asset in assets:
        name = asset["name"]
        if asset.get("state", "uploaded") != "uploaded":
            raise MirrorError(f"GitHub asset is not fully uploaded: {name}")
        expected_url = f"https://github.com/{SOURCE}/releases/download/{source['tag_name']}/{name}"
        if asset.get("browser_download_url") != expected_url:
            raise MirrorError(f"Unexpected GitHub download URL for {name}")
        digest = asset.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
            raise MirrorError(f"Missing GitHub SHA256 digest for {name}")
        result[name] = (expected_url, digest[7:].lower())
    return result


def release_attachments(release, tag):
    # Gitee also includes generated source archives in assets. Only actual
    # release attachments have one of our exact filenames.
    expected = expected_assets(tag)
    result = {}
    for asset in release.get("assets") or []:
        name = asset.get("name")
        if name in expected:
            if name in result or not asset.get("browser_download_url"):
                raise MirrorError(f"Duplicate or invalid Gitee attachment: {name}")
            result[name] = asset["browser_download_url"]
    return result


def retired_attachments(release, tag):
    """Return explicitly retired managed attachments that must be removed."""
    retired = MANAGED - expected_assets(tag)
    result = {}
    for asset in release.get("assets") or []:
        name = asset.get("name")
        if name in retired:
            if name in result or asset.get("id") is None:
                raise MirrorError(f"Duplicate or invalid retired Gitee attachment: {name}")
            result[name] = asset
    return result


def remove_retired_attachments(client, tag, release_id):
    current = client.gitee_release(tag)
    if not current or current.get("id") != release_id:
        raise MirrorError("Gitee release changed before retired attachment cleanup")
    for name, asset in sorted(retired_attachments(current, tag).items()):
        client.delete_attachment(release_id, asset["id"])
        remaining = client.gitee_release(tag)
        if not remaining or remaining.get("id") != release_id:
            raise MirrorError("Gitee release changed during retired attachment cleanup")
        if name in retired_attachments(remaining, tag):
            raise MirrorError(f"Retired Gitee attachment was not removed: {name}")
        log(f"Removed retired Gitee attachment: {name}", flush=True)



def download_gitee(client, url, path, name):
    for attempt in range(4):
        try:
            client.download(url, path)
            return
        except (MirrorError, TimeoutError, ConnectionError) as exc:
            if attempt == 3:
                raise MirrorError(f"Gitee download failed for {name}: {exc}") from None
            log(f"Waiting for Gitee attachment {name}: {exc}", flush=True)
            time.sleep(5 * (attempt + 1))


def upload_with_retry(client, tag, release_id, name, path, digest, retry_missing=True):
    def reconcile():
        release = client.gitee_release(tag)
        if not release or release.get("id") != release_id:
            raise MirrorError(f"Gitee release changed while uploading {name}")
        existing = release_attachments(release, tag).get(name)
        if not existing:
            return False
        checked = path.with_suffix(path.suffix + ".retry-check")
        download_gitee(client, existing, checked, name)
        if sha256(checked) != digest:
            raise MirrorError(f"Existing Gitee attachment has different bytes: {name}")
        asset = next(asset for asset in release["assets"] if asset.get("name") == name)
        return asset.get("id"), existing, digest

    for attempt in range(UPLOAD_ATTEMPTS):
        # A restart or a lost response may already have committed these bytes.
        verified = reconcile()
        if verified:
            log(f"Asset {name}: skip (remote SHA256 matches)", flush=True)
            return verified
        interrupted = None
        try:
            client.current_upload_attempt = attempt + 1
            client.upload(release_id, name, path)
        except RetryableUpload as err:
            interrupted = err
            log(f"Asset {name}: interrupted ({err}); checking Gitee", flush=True)
        # Even HTTP 2xx does not establish persistence or correct bytes.
        verified = reconcile()
        if verified:
            log(f"Asset {name}: verified SHA256={digest}", flush=True)
            return verified
        if not retry_missing or attempt == UPLOAD_ATTEMPTS - 1:
            raise MirrorError(f"Gitee upload remained incomplete: {name} ({interrupted or 'not visible after response'})")
        delay = 3 * (attempt + 1)
        log(f"Asset {name}: retry in {delay}s ({interrupted or 'not visible after response'})", flush=True)
        time.sleep(delay)


def ensure_source_unchanged(client, tag, source):
    # Includes asset IDs/timestamps/sizes when GitHub supplies them, not just names.
    def identity(release):
        if not release:
            return None
        return ({key: release.get(key) for key in
                 ("id", "tag_name", "draft", "prerelease", "name", "body", "published_at", "updated_at")},
                sorted((tuple((key, asset.get(key)) for key in
                              ("id", "name", "size", "state", "digest", "updated_at", "browser_download_url"))
                        for asset in release.get("assets", [])), key=str))
    if identity(client.github_release(tag)) != identity(source):
        raise MirrorError("GitHub release changed during mirroring; rerun after uploads finish")


def parallel_assets(names, workers, operation, stage):
    """Join all isolated asset workers and fail closed before the next stage."""
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(operation, name): name for name in names}
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except Exception as error:
                detail = str(error) if isinstance(error, MirrorError) else type(error).__name__
                failures.append(f"{futures[future]}: {detail}")
    if failures:
        raise MirrorError(f"Parallel {stage} failed: " + "; ".join(sorted(failures)))


def download_source_asset(url, path, digest, name):
    """Try the fixed public proxy, then GitHub directly; trust only GitHub's digest."""
    proxy = SOURCE_PROXY + url
    for round_index in range(3):
        # Later rounds rotate the route order: a proxy that truncates large
        # files should not also consume the direct attempt's bandwidth window.
        candidates = (proxy, url) if round_index % 2 == 0 else (url, proxy)
        for candidate in candidates:
            started = time.monotonic()
            try:
                result = subprocess.run(
                    ["curl", "--disable", "--proto", "=https", "--proto-redir", "=https",
                     "--location", "--fail", "--silent", "--show-error", "--connect-timeout", "15",
                     "--max-time", "300", "--max-filesize", str(MAX_BYTES),
                     "--output", str(path), candidate],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=305)
                if result.returncode == 0 and path.is_file() and path.stat().st_size <= MAX_BYTES and sha256(path) == digest:
                    log(f"Source transfer {name}: bytes={path.stat().st_size} elapsed={time.monotonic()-started:.3f}s")
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
            route = "proxy" if candidate != url else "direct"
            log(f"Source transfer {name}: attempt {round_index + 1} failed on {route}; trying next route")
            path.unlink(missing_ok=True)
    raise MirrorError(f"GitHub download failed or checksum mismatched: {name}")


def prepare_source(client, tag, directory, upload_workers=None):
    upload_workers = upload_worker_count() if upload_workers is None else upload_workers
    if not TAG.fullmatch(tag) and not is_drill(tag):
        raise MirrorError("Only canonical vX.Y.Z or vX.Y.Z-beta.N tags are supported")
    source = client.github_release(tag)
    if (not source or source.get("tag_name") != tag or source.get("draft") is not False
            or source.get("prerelease") is not prerelease_tag(tag)):
        raise MirrorError("GitHub published release tag/prerelease status mismatch or draft")
    assets = github_assets(source)
    paths = {name: Path(directory) / name for name in assets}
    def download_source(name):
        worker = client.upload_client()
        url, digest = assets[name]
        log(f"Source asset {name}: downloading", flush=True)
        if os.environ.get("GITHUB_ASSET_PROXY") == "true":
            download_source_asset(url, paths[name], digest, name)
        else:
            worker.download(url, paths[name])
        if sha256(paths[name]) != digest:
            raise MirrorError(f"GitHub SHA256 metadata mismatch: {name}")
        log(f"Source asset {name}: verified SHA256={digest}", flush=True)
    parallel_assets(assets, upload_workers, download_source, "source downloads")
    sums = parse_sums(paths["SHA256SUMS.txt"].read_bytes(), expected_assets(tag))
    for name, digest in sums.items():
        if sha256(paths[name]) != digest:
            raise MirrorError(f"SHA256SUMS.txt mismatch: {name}")
    ensure_source_unchanged(client, tag, source)
    return source, paths, assets


def replace_attachment(client, tag, release_id, name, path, digest, backup, preflight=None):
    # API offers DELETE + POST, not rename or a transactional replacement.
    # Re-read the ID and bytes immediately before touching just this attachment.
    current = client.gitee_release(tag)
    if not current or current.get("id") != release_id:
        raise MirrorError("Gitee release changed before replacement")
    attachments = release_attachments(current, tag)
    url = attachments.get(name)
    if not url:
        return upload_with_retry(client, tag, release_id, name, path, digest)
    asset = next(asset for asset in current["assets"] if asset.get("name") == name)
    if (preflight is not None and preflight[0] is not None and
            (asset.get("id"), url) == preflight[:2] and Path(preflight[2]).is_file()):
        # Preflight files live until every replacement/recovery worker has joined.
        backup, old_digest = preflight[2:]
    else:
        download_gitee(client, url, backup, name)
        old_digest = sha256(backup)
    if old_digest == digest:
        return asset.get("id"), url, digest
    try:
        client.delete_attachment(release_id, asset.get("id"))
        remaining = client.gitee_release(tag)
        if not remaining or remaining.get("id") != release_id or name in release_attachments(remaining, tag):
            raise MirrorError(f"Gitee deletion not confirmed: {name}")
        # Reconcile each attempt before retrying the new bytes. Only recover
        # the previous attachment if the replacement cannot be completed.
        return upload_with_retry(client, tag, release_id, name, path, digest)
    except MirrorError as failure:
        # A lost response can mean success. Never delete a newly observed asset.
        try:
            remaining = client.gitee_release(tag)
            if not remaining or remaining.get("id") != release_id:
                raise MirrorError("Gitee release changed during recovery")
            url = release_attachments(remaining, tag).get(name)
            if url:
                checked = path.with_suffix(path.suffix + ".recovery-check")
                download_gitee(client, url, checked, name)
                if sha256(checked) == digest:
                    recovered = next(asset for asset in remaining["assets"] if asset.get("name") == name)
                    return recovered.get("id"), url, digest
                if sha256(checked) != old_digest:
                    raise MirrorError("Unexpected attachment bytes; refusing recovery overwrite")
            else:
                upload_with_retry(client, tag, release_id, name, backup, old_digest)
                remaining = client.gitee_release(tag)
                if not remaining or remaining.get("id") != release_id:
                    raise MirrorError("Gitee release changed after recovery")
                url = release_attachments(remaining, tag).get(name)
                if not url:
                    raise MirrorError("Restored attachment missing")
                checked = path.with_suffix(path.suffix + ".restore-check")
                download_gitee(client, url, checked, name)
                if sha256(checked) != old_digest:
                    raise MirrorError("Restored attachment checksum mismatch")
            log(f"Previous attachment retained/restored: {name}; rerun to finish", flush=True)
        except MirrorError as recovery:
            raise MirrorError(f"Replacement failed for {name}; recovery failed ({recovery}); "
                              "rerun the Action to repair from GitHub") from None
        raise MirrorError(f"Replacement failed for {name}: {failure}; previous bytes restored; rerun") from None


def mirror(client, tag, replace_existing=False, dry_run=False, prepared=None):
    upload_workers = upload_worker_count()
    with tempfile.TemporaryDirectory(prefix="lynkco-mirror-") as directory:
        source, paths, assets = prepared or prepare_source(client, tag, directory, upload_workers)
        expected = expected_assets(tag)
        beta = prerelease_tag(tag)
        destination = client.gitee_release(tag)
        if beta and destination and destination.get("prerelease") is not True:
            raise MirrorError("Beta Gitee release must remain prerelease; refusing writes")
        retired = retired_attachments(destination or {}, tag)
        if retired and not replace_existing:
            raise MirrorError("Gitee release contains retired attachments: " +
                              ", ".join(sorted(retired)) +
                              "; dispatch with replace_existing=true to remove them")
        # Preflight every managed existing attachment before any target mutation.
        attachments = release_attachments(destination or {}, tag)
        preflight = {}
        preflight_lock = threading.Lock()

        def check_existing(name):
            worker = client.upload_client()
            url = attachments[name]
            log(f"Asset {name}: checking existing SHA256", flush=True)
            checked = Path(directory) / (name + ".gitee")
            download_gitee(worker, url, checked, name)
            old_digest = sha256(checked)
            asset = next(asset for asset in destination["assets"] if asset.get("name") == name)
            with preflight_lock:
                preflight[name] = (asset.get("id"), url, checked, old_digest)
            if old_digest == assets[name][1]:
                log(f"Asset {name}: skip (remote SHA256 matches)", flush=True)
        parallel_assets(attachments, upload_workers, check_existing, "preflight downloads")
        verified = {name: (asset_id, url, digest)
                    for name, (asset_id, url, _, digest) in preflight.items()
                    if digest == assets[name][1]}
        conflicts = sorted(name for name in attachments if name not in verified)
        log(f"Plan {tag}: skip {len(attachments) - len(conflicts)}, "
              f"add {len(expected - attachments.keys())}, replace {len(conflicts)}", flush=True)
        if conflicts and not replace_existing:
            raise MirrorError("Existing Gitee attachment has different bytes: " + ", ".join(conflicts) +
                              "; dispatch with replace_existing=true after reviewing GitHub assets")
        if dry_run:
            return destination.get("id") if destination else None
        ensure_source_unchanged(client, tag, source)
        if destination is None:
            destination = client.create_release(tag, source)
        if not destination or destination.get("tag_name") != tag or not destination.get("id"):
            raise MirrorError("Gitee release creation or lookup returned an invalid release")
        if beta and destination.get("prerelease") is not True:
            raise MirrorError("Beta Gitee release creation did not retain prerelease")
        release_id = destination["id"]
        if retired:
            remove_retired_attachments(client, tag, release_id)
        pending = sorted(set(conflicts) | (expected - attachments.keys()),
                         key=lambda name: (paths[name].stat().st_size, name))
        failures = []

        def upload_asset(name):
            worker = client.upload_client()
            # Keep all retry/recovery/check files private to this worker, too.
            with tempfile.TemporaryDirectory(prefix="asset-", dir=directory) as asset_directory:
                path = Path(asset_directory) / name
                shutil.copyfile(paths[name], path)
                if name in conflicts:
                    log(f"Asset {name}: replacing conflicting attachment")
                    ensure_source_unchanged(worker, tag, source)
                    return replace_attachment(worker, tag, release_id, name, path, assets[name][1],
                                              Path(asset_directory) / (name + ".backup"), preflight[name])
                return upload_with_retry(worker, tag, release_id, name, path, assets[name][1])

        def upload_group(names):
            log(f"Parallel uploads: {len(names)} assets, workers={upload_workers}")
            with concurrent.futures.ThreadPoolExecutor(max_workers=upload_workers) as executor:
                futures = {executor.submit(upload_asset, name): name for name in names}
                for future in concurrent.futures.as_completed(futures):
                    name = futures[future]
                    try:
                        verified[name] = future.result()
                    except Exception as error:
                        detail = str(error) if isinstance(error, MirrorError) else type(error).__name__
                        failures.append(f"{name}: {detail}")
                        log(f"Asset {name}: FAILED ({detail})")
            if failures:
                raise MirrorError("Parallel asset uploads failed: " + "; ".join(sorted(failures)))

        # All other attachments have been checked before the manifest is written.
        upload_group([name for name in pending if name != MANIFEST])
        if MANIFEST in pending:
            ensure_source_unchanged(client, tag, source)
            upload_group([MANIFEST])
        destination = client.gitee_release(tag)
        if not destination or destination.get("id") != release_id:
            raise MirrorError("Gitee release disappeared after upload")
        attachments = release_attachments(destination, tag)
        if set(attachments) != expected:
            raise MirrorError("Gitee release attachment list is incomplete")
        def verify_final(name):
            asset = next(asset for asset in destination["assets"] if asset.get("name") == name)
            recorded = verified.get(name)
            asset_id = asset.get("id")
            if (recorded and isinstance(asset_id, int) and not isinstance(asset_id, bool) and asset_id > 0
                    and (asset_id, attachments[name], assets[name][1]) == recorded
                    and urllib.parse.urlsplit(attachments[name]).scheme == "https"):
                log(f"Asset {name}: final SHA256 verified from current attachment record={recorded[2]}", flush=True)
                return
            worker = client.upload_client()
            checked = Path(directory) / (name + ".verified")
            log(f"Asset {name}: final SHA256 verification", flush=True)
            download_gitee(worker, attachments[name], checked, name)
            if sha256(checked) != assets[name][1]:
                raise MirrorError(f"Gitee download SHA256 mismatch: {name}")
            log(f"Asset {name}: final SHA256 verified={assets[name][1]}", flush=True)
        parallel_assets(attachments, upload_workers, verify_final, "final SHA256 verification")
        ensure_source_unchanged(client, tag, source)
        if beta:
            if destination.get("prerelease") is not True:
                raise MirrorError("Beta Gitee release no longer prerelease")
            log(f"Beta {tag}: retained prerelease=true; promotion skipped", flush=True)
        elif destination.get("prerelease"):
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


def mirror_targets(github_token, gitee_token, tag, targets, replace_existing=False, dry_run=False):
    started = time.monotonic()
    failures = []
    results = []
    with tempfile.TemporaryDirectory(prefix="lynkco-source-") as directory:
        # Configured targets share one verified GitHub snapshot, even on partial failure.
        first = Mirror(github_token, gitee_token, targets[0])
        prepared = prepare_source(first, tag, directory)
        verified_clients = []
        for index, target in enumerate(targets):
            label = "/".join(target)
            log(f"Target {label}: starting {tag}", flush=True)
            client = first if index == 0 else Mirror(github_token, gitee_token, target)
            try:
                client.require_master()
                release_id = mirror(client, tag, replace_existing, dry_run, prepared)
            except MirrorError as error:
                log(f"Target {label}: FAILED ({error})", flush=True)
                failures.append(f"{label}: {error}")
                continue
            results.append((target, release_id))
            verified_clients.append((label, client))
            log(f"{'Preflight' if dry_run else 'Verified'} Gitee release {label} {tag} (id {release_id})", flush=True)
        # Do not advance a raw feed if any release failed verification.
        if prerelease_tag(tag):
            log(f"Skip stable manifest for Beta {tag}: master/lynkco-update.json must remain unchanged", flush=True)
        elif not failures or dry_run:
            for label, client in verified_clients:
                try:
                    client.publish_stable_manifest(tag, prepared, dry_run=dry_run)
                except MirrorError as error:
                    failures.append(f"{label}: {error}")
    if failures:
        raise MirrorError("; ".join(failures))
    log(f"Mirror complete {tag}: elapsed={time.monotonic()-started:.3f}s")
    return results


def env_flag(name):
    value = os.environ.get(name, "false").lower()
    if value not in ("true", "false"):
        raise MirrorError(f"{name} must be true or false")
    return value == "true"


def main():
    tag = os.environ.get("RELEASE_TAG", "")
    github_token = os.environ.get("GH_TOKEN", "")
    gitee_token = os.environ.get("MIRROR_RELEASE_TOKEN") or os.environ.get("GITEE_MIRROR_TOKEN", "")
    if not gitee_token:
        raise MirrorError("A Gitee mirror token is required")
    targets = parse_targets(os.environ.get("GITEE_MIRROR_TARGETS"))
    mirror_targets(github_token, gitee_token, tag, targets,
                   env_flag("REPLACE_EXISTING"), env_flag("DRY_RUN"))


if __name__ == "__main__":
    try:
        main()
    except MirrorError as error:
        log(f"Release mirror failed: {error}", file=sys.stderr)
        sys.exit(1)
