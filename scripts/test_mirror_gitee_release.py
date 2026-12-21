import hashlib
import threading
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mirror_gitee_release as module

# Explicit synthetic targets retain optional multi-target regression coverage.
TEST_TARGETS = (('shovelshit', 'lynkco-extractor'), ('test-team', 'mirror-fixture'))


class FakeClient:
    def __init__(self, tag="v0.2.6"):
        self.tag = tag
        self.expected = module.expected_assets(tag)
        self.bytes = {name: name.encode() for name in self.expected - {"SHA256SUMS.txt"}}
        self.bytes["SHA256SUMS.txt"] = "".join(
            hashlib.sha256(self.bytes[name]).hexdigest() + "  " + name + "\n"
            for name in sorted(self.bytes)
        ).encode()
        self.source = {"tag_name": self.tag, "name": self.tag, "body": "test", "draft": False,
                       "prerelease": False, "assets": [
                           {"name": name, "browser_download_url": self.github_url(name),
                            "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
                           for name, data in self.bytes.items()]}
        self.gitee = None
        self.attachments = {}
        self.uploads = 0
        self.promotions = 0
        self.deletions = []

    def upload_client(self):
        return self

    def github_url(self, name):
        return f"https://github.com/{module.SOURCE}/releases/download/{self.tag}/{name}"

    def github_release(self, tag):
        return self.source if tag == self.tag else None

    def gitee_release(self, tag):
        if self.gitee is None:
            return None
        return {**self.gitee, "assets": [
            {"id": sorted(self.expected).index(name) + 1 if name in self.expected else 999,
             "name": name, "browser_download_url": "https://gitee.test/" + name}
            for name in self.attachments]}

    def create_release(self, tag, source):
        self.gitee = {"id": 42, "tag_name": tag, "prerelease": True}
        return self.gitee_release(tag)

    def promote_release(self, release_id, tag, source):
        self.promotions += 1
        self.gitee["prerelease"] = False

    def upload(self, release_id, name, path):
        self.uploads += 1
        self.attachments[name] = Path(path).read_bytes()

    def delete_attachment(self, release_id, attachment_id):
        self.deletions.append(attachment_id)
        asset = next(asset for asset in self.gitee_release(self.tag)['assets']
                     if asset['id'] == attachment_id)
        del self.attachments[asset['name']]

    def download(self, url, path):
        name = url.rsplit("/", 1)[-1]
        Path(path).write_bytes(self.attachments[name] if "gitee.test" in url else self.bytes[name])


class RequestRetryTests(unittest.TestCase):
    def test_get_retries_transport_errors_with_bounded_timeout(self):
        import io
        client = module.Mirror("gh-token", "gitee-token")
        response = io.BytesIO(b'{"ok": true}')
        response.status = 200
        errors = [module.urllib.error.URLError("token-must-not-leak") for _ in range(3)]
        with patch.object(client.opener, "open", side_effect=[*errors, response]) as opened, \
             patch.object(module.time, "sleep") as sleep:
            self.assertEqual(client.request("https://gitee.test/api"), {"ok": True})
        self.assertEqual(opened.call_count, 4)
        self.assertEqual([call.kwargs["timeout"] for call in opened.call_args_list], [30] * 4)
        self.assertEqual([call.args[0].get_method() for call in opened.call_args_list], ["GET"] * 4)
        self.assertEqual([call.args[0].full_url for call in opened.call_args_list], ["https://gitee.test/api"] * 4)
        self.assertEqual([call.args[0].headers.get("Authorization") for call in opened.call_args_list], [None] * 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4, 6])

    def test_non_idempotent_post_does_not_retry_transport_error(self):
        import urllib.error
        client = module.Mirror("gh-token", "gitee-token")
        secret = "token-must-not-leak"
        with patch.object(client.opener, "open", side_effect=urllib.error.URLError(secret)) as opened, \
             patch.object(module.time, "sleep") as sleep:
            with self.assertRaisesRegex(module.MirrorError, "POST request failed: URLError") as raised:
                client.request("https://gitee.test/api", method="POST", fields={"access_token": secret})
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()
        self.assertNotIn(secret, str(raised.exception))


class BetaTests(unittest.TestCase):
    def beta_client(self):
        client = FakeClient()
        client.tag = 'v0.3.7-beta.1'
        client.source.update(tag_name=client.tag, prerelease=True)
        for asset in client.source['assets']:
            asset['browser_download_url'] = client.github_url(asset['name'])
        client.require_master = lambda: None
        client.publish_stable_manifest = unittest.mock.Mock(side_effect=AssertionError('stable write'))
        client.promote_release = unittest.mock.Mock(side_effect=AssertionError('promotion'))
        return client

    def test_beta_eight_assets_verified_without_promotion_or_master_write(self):
        client = self.beta_client()
        download = client.download
        final = []
        def checked(url, path):
            download(url, path)
            if str(path).endswith('.verified'):
                final.append(Path(path).name.removesuffix('.verified'))
        client.download = checked
        with patch.object(module, 'Mirror', return_value=client):
            module.mirror_targets('fixture', 'fixture', client.tag, module.DEFAULT_TARGETS)
        self.assertEqual(final, [])
        self.assertEqual(client.uploads, 8)
        self.assertEqual(set(client.attachments), module.EXPECTED)
        self.assertTrue(client.gitee['prerelease'])
        client.promote_release.assert_not_called()
        client.publish_stable_manifest.assert_not_called()

    def test_beta_rejects_draft_status_mismatch_and_noncanonical_tags(self):
        for tag, draft, prerelease in (
                ('v0.3.7-beta.1', True, True), ('v0.3.7-beta.1', False, False),
                ('v0.3.7', False, True), ('v0.3.7', True, False),
                ('v0.3.7-beta.0', False, True), ('v0.3.7-beta.01', False, True),
                ('v00.3.7-beta.1', False, True), ('v0.3.7-beta.1\n', False, True)):
            with self.subTest(tag=tag, draft=draft, prerelease=prerelease):
                client = self.beta_client()
                client.tag = tag
                client.source.update(tag_name=tag, draft=draft, prerelease=prerelease)
                with self.assertRaises(module.MirrorError):
                    module.mirror(client, tag)
                self.assertIsNone(client.gitee)
                self.assertEqual(client.uploads, 0)

    def test_beta_rejects_remote_stable_before_writes_and_after_upload(self):
        for changed_after_upload in (False, True):
            with self.subTest(changed_after_upload=changed_after_upload):
                client = self.beta_client()
                if not changed_after_upload:
                    client.gitee = {'id': 42, 'tag_name': client.tag, 'prerelease': False}
                else:
                    upload = client.upload
                    def changed(*args):
                        upload(*args)
                        client.gitee['prerelease'] = False
                    client.upload = changed
                with self.assertRaisesRegex(module.MirrorError, 'prerelease'):
                    module.mirror(client, client.tag)
                if not changed_after_upload:
                    self.assertEqual(client.uploads, 0)
                client.promote_release.assert_not_called()

    def test_manifest_direct_call_rejects_beta_without_requests(self):
        client = module.Mirror('fixture', 'fixture')
        with patch.object(client, 'request', side_effect=AssertionError('request')):
            with self.assertRaisesRegex(module.MirrorError, 'master/lynkco-update.json'):
                client.publish_stable_manifest('v0.3.7-beta.1', ({'prerelease': True}, {}, {}))


class ParallelUploadTests(unittest.TestCase):
    def test_worker_bounds(self):
        with patch.dict(module.os.environ, {}, clear=True):
            self.assertEqual(module.upload_worker_count(), 2)
        for value, expected in (("0", 1), ("-9", 1), ("1", 1), ("4", 4), ("6", 6), ("8", 8), ("9", 9), ("10", 9), ("99", 9)):
            with patch.dict(module.os.environ, {"UPLOAD_WORKERS": value}):
                self.assertEqual(module.upload_worker_count(), expected)
        with self.assertRaises(module.MirrorError):
            module.upload_worker_count("invalid")

    def test_workers_have_independent_openers(self):
        client = module.Mirror("fixture-gh", "fixture-gitee")
        workers = [client.upload_client() for _ in range(9)]
        self.assertEqual(len({id(worker.opener) for worker in [client] + workers}), 10)

    def test_parallel_and_failure_waits_without_promotion_or_raw(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                client = FakeClient()
                barrier = threading.Barrier(len(module.EXPECTED)-1, timeout=5)
                lock = threading.Lock()
                started, finished, clients, check_dirs = [], [], [], []
                failed_name = sorted(module.EXPECTED)[0]
                upload = client.upload

                def transfer(release_id, name, path):
                    with lock:
                        started.append(name)
                        check_dirs.append(path.parent)
                    if name != module.MANIFEST:
                        barrier.wait()
                    else:
                        self.assertEqual(set(finished), module.EXPECTED - {module.MANIFEST})
                    try:
                        if fail and name == failed_name:
                            raise module.MirrorError("synthetic upload failure")
                        upload(release_id, name, path)
                    finally:
                        with lock:
                            finished.append(name)

                def new_client():
                    # Distinct facade over the synthetic server's shared state.
                    worker = FakeClient.__new__(FakeClient)
                    worker.__dict__ = client.__dict__
                    clients.append(worker)
                    return worker

                client.upload = transfer
                client.require_master = lambda: None
                from unittest.mock import Mock
                client.publish_stable_manifest = Mock()
                with patch.object(client, "upload_client", side_effect=new_client), \
                     patch.object(module, "Mirror", return_value=client), \
                     patch.dict(module.os.environ, {'UPLOAD_WORKERS': '8'}):
                    if fail:
                        with self.assertRaisesRegex(module.MirrorError, "Parallel asset uploads failed"):
                            module.mirror_targets("fixture", "fixture", client.tag, TEST_TARGETS[:1])
                        self.assertEqual(client.promotions, 0)
                        self.assertTrue(client.gitee["prerelease"])
                        client.publish_stable_manifest.assert_not_called()
                    else:
                        module.mirror_targets("fixture", "fixture", client.tag, TEST_TARGETS[:1])
                        self.assertEqual(client.promotions, 1)
                        client.publish_stable_manifest.assert_called_once()
                expected = module.EXPECTED - {module.MANIFEST} if fail else module.EXPECTED
                self.assertEqual(set(started), expected)
                self.assertEqual(set(finished), expected)
                self.assertEqual(len(set(check_dirs)), len(expected))
                self.assertEqual(len({id(worker) for worker in clients}), 8 + len(expected))


class ParallelDownloadTests(unittest.TestCase):
    def test_all_download_stages_overlap_and_fail_closed(self):
        from unittest.mock import Mock
        for stage in ('source', 'preflight', 'final'):
            for fail in (False, True):
                with self.subTest(stage=stage, fail=fail):
                    client = FakeClient()
                    if stage != 'source':
                        client.create_release(client.tag, client.source)
                        client.attachments = dict(client.bytes)
                    if stage == 'final':
                        lookup = client.gitee_release
                        calls = [0]

                        def changed_lookup(tag):
                            result = lookup(tag)
                            calls[0] += 1
                            if calls[0] > 1:
                                for asset in result['assets']:
                                    asset['id'] += 1000
                            return result

                        client.gitee_release = changed_lookup
                    barrier = threading.Barrier(len(module.EXPECTED), timeout=5)
                    lock = threading.Lock()
                    started, finished, workers = [], [], []
                    download = client.download
                    failed_name = sorted(module.EXPECTED)[0]

                    class Worker:
                        def __getattr__(self, name):
                            return getattr(client, name)

                        def download(self, url, path):
                            current = ('source' if 'github.com' in url else
                                       'preflight' if str(path).endswith('.gitee') else 'final')
                            if current != stage:
                                return download(url, path)
                            if getattr(self, '_checked', False):
                                raise module.MirrorError('synthetic preflight failure')
                            self._checked = True
                            name = url.rsplit('/', 1)[-1]
                            with lock:
                                started.append(name)
                                workers.append(self)
                            barrier.wait()
                            try:
                                if fail and name == failed_name:
                                    if stage == 'preflight':
                                        raise module.MirrorError('synthetic preflight failure')
                                    Path(path).write_bytes(b'checksum mismatch')
                                else:
                                    download(url, path)
                            finally:
                                with lock:
                                    finished.append(name)

                    client.upload_client = Worker
                    client.require_master = lambda: None
                    client.publish_stable_manifest = Mock()
                    with patch.object(module, 'Mirror', return_value=client), \
                         patch.object(module.time, 'sleep'), \
                         patch.dict(module.os.environ, {'UPLOAD_WORKERS': '8'}):
                        if fail:
                            with self.assertRaises(module.MirrorError):
                                module.mirror_targets('fixture', 'fixture', client.tag, module.DEFAULT_TARGETS)
                            self.assertEqual(client.promotions, 0)
                            self.assertEqual(client.uploads, 0)
                            self.assertEqual(client.deletions, [])
                            client.publish_stable_manifest.assert_not_called()
                        else:
                            module.mirror_targets('fixture', 'fixture', client.tag, module.DEFAULT_TARGETS)
                            self.assertEqual(client.promotions, 1)
                            client.publish_stable_manifest.assert_called_once()
                    self.assertEqual(set(started), module.EXPECTED)
                    self.assertEqual(set(finished), module.EXPECTED)
                    self.assertEqual(len({id(worker) for worker in workers}), len(module.EXPECTED))

    def test_mirror_reuses_preflight_without_redownloading_old_bytes(self):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        client.attachments = {name: b'old-' + name.encode() for name in module.EXPECTED}
        old_downloads = []
        download = client.download

        def tracked(url, path):
            name = url.rsplit('/', 1)[-1]
            if 'gitee.test' in url and client.attachments[name].startswith(b'old-'):
                old_downloads.append((name, Path(path).suffix))
            download(url, path)

        with patch.object(client, 'download', side_effect=tracked):
            module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(sorted(old_downloads), [(name, '.gitee') for name in sorted(module.EXPECTED)])
        self.assertEqual(client.attachments, client.bytes)
        self.assertEqual(len(client.deletions), 8)

    def test_replacement_cache_identity_fallback_and_standalone_compatibility(self):
        name = 'lynkco-update.json'
        for mode in ('reuse', 'id_changed', 'url_changed', 'no_cache', 'missing_backup'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                current = client.create_release(client.tag, client.source)
                client.attachments[name] = b'current old bytes'
                current = client.gitee_release(client.tag)
                asset = current['assets'][0]
                path = Path(directory) / name
                path.write_bytes(client.bytes[name])
                cached = Path(directory) / 'preflight'
                cached.write_bytes(b'current old bytes' if mode == 'reuse' else b'stale old bytes')
                cache = (asset['id'] + (1 if mode == 'id_changed' else 0),
                         asset['browser_download_url'] + ('?stale' if mode == 'url_changed' else ''),
                         cached, module.sha256(cached))
                if mode == 'missing_backup':
                    cached.unlink()
                download = client.download
                old_downloads = []

                def tracked(url, target):
                    if Path(target).name == 'backup':
                        old_downloads.append(url)
                    download(url, target)

                # Force recovery too: it must restore the cached or freshly read old bytes.
                upload = client.upload

                def reject_new(release_id, filename, target):
                    if Path(target).read_bytes() == client.bytes[name]:
                        raise module.MirrorError('synthetic rejection')
                    upload(release_id, filename, target)

                with patch.object(client, 'download', side_effect=tracked), \
                     patch.object(client, 'upload', side_effect=reject_new):
                    args = (client, client.tag, 42, name, path, module.sha256(path), Path(directory) / 'backup')
                    with self.assertRaisesRegex(module.MirrorError, 'previous bytes restored'):
                        if mode == 'no_cache':
                            module.replace_attachment(*args)
                        else:
                            module.replace_attachment(*args, preflight=cache)
                self.assertEqual(len(old_downloads), 0 if mode == 'reuse' else 1)
                self.assertEqual(client.attachments[name], b'current old bytes')


class MirrorTests(unittest.TestCase):
    def test_replace_existing_removes_retired_windows_zip(self):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        client.attachments['lynkco-gui-windows-amd64.zip'] = b'retired'
        module.mirror(client, client.tag, replace_existing=True)
        self.assertNotIn('lynkco-gui-windows-amd64.zip', client.attachments)
        self.assertEqual(set(client.attachments), module.EXPECTED)
        self.assertEqual(len(client.deletions), 1)

    def test_macos_installers_are_dmg_and_updates_remain_zip(self):
        self.assertEqual(len(module.EXPECTED), 8)
        for arch in ("arm64", "amd64"):
            self.assertIn(f"lynkco-gui-darwin-{arch}.dmg", module.EXPECTED)
            self.assertNotIn(f"lynkco-gui-darwin-{arch}.zip", module.EXPECTED)
            self.assertIn(f"lynkco-update-darwin-{arch}.zip", module.EXPECTED)
        client = FakeClient()
        old_assets = client.source["assets"]
        for asset in old_assets:
            asset["name"] = asset["name"].replace(".dmg", ".zip")
        with self.assertRaisesRegex(module.MirrorError, "8 expected"):
            module.github_assets(client.source)

    def test_release_asset_formats_by_tag(self):
        for tag, installer, count in (
            ("v0.3.8", module.WINDOWS_EXE, 9),
            ("v0.3.9", module.WINDOWS_EXE, 8),
            ("v0.3.10", module.WINDOWS_EXE, 8),
            ("v0.3.11", module.WINDOWS_EXE, 8),
            ("v0.3.12", module.WINDOWS_MSI, 8),
            ("v0.3.13", module.WINDOWS_MSI, 8),
            ("v1.0.0", module.WINDOWS_MSI, 8),
        ):
            with self.subTest(tag=tag):
                client = FakeClient(tag)
                self.assertEqual(len(client.expected), count)
                self.assertIn(installer, client.expected)
                self.assertEqual(len(module.parse_sums(client.bytes["SHA256SUMS.txt"], client.expected)), count - 1)
                self.assertEqual(module.mirror(client, tag), 42)
                self.assertEqual(set(client.attachments), client.expected)
                self.assertEqual(client.uploads, count)
                self.assertEqual(module.mirror(client, tag), 42)
                self.assertEqual(client.uploads, count)
                self.assertEqual(client.promotions, 1)

    def test_msi_rejects_legacy_exe_and_extra_user_zip(self):
        client = FakeClient("v0.3.12")
        msi = next(asset for asset in client.source["assets"] if asset["name"] == module.WINDOWS_MSI)
        msi["name"] = module.WINDOWS_EXE
        with self.assertRaisesRegex(module.MirrorError, "8 expected"):
            module.github_assets(client.source)
        old_sums = FakeClient("v0.3.11").bytes["SHA256SUMS.txt"]
        with self.assertRaisesRegex(module.MirrorError, "expected 7 files"):
            module.parse_sums(old_sums, client.expected)
        client = FakeClient("v0.3.12")
        client.create_release(client.tag, client.source)
        client.attachments[module.WINDOWS_EXE] = b"retired"
        with self.assertRaisesRegex(module.MirrorError, "retired attachments"):
            module.mirror(client, client.tag)
        self.assertEqual(client.uploads, 0)
        module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(set(client.attachments), client.expected)

    def test_complete_then_idempotent(self):
        client = FakeClient()
        self.assertEqual(module.mirror(client, client.tag), 42)
        self.assertEqual(client.uploads, 8)
        self.assertEqual(client.promotions, 1)
        self.assertEqual(module.mirror(client, client.tag), 42)
        self.assertEqual(client.uploads, 8)
        self.assertEqual(client.promotions, 1)

    def test_reconciles_upload_timeout_before_retrying(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                client = FakeClient()
                upload = client.upload
                attempts = []

                def flaky(release_id, name, path):
                    if name == "lynkco-update.json":
                        attempts.append(name)
                        if len(attempts) == 1:
                            if accepted:
                                upload(release_id, name, path)
                            raise module.RetryableUpload("TimeoutError")
                    upload(release_id, name, path)

                client.upload = flaky
                with patch.object(module.time, "sleep"):
                    self.assertEqual(module.mirror(client, client.tag), 42)
                self.assertEqual(len(attempts), 1 if accepted else 2)
                self.assertEqual(client.uploads, 8)

    def test_existing_mismatch_is_never_clobbered(self):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        client.attachments["lynkco-update.json"] = b"tampered"
        with self.assertRaisesRegex(module.MirrorError, "different bytes"):
            module.mirror(client, client.tag)
        self.assertEqual(client.attachments["lynkco-update.json"], b"tampered")
        self.assertEqual(client.promotions, 0)

    def test_bad_source_hash_blocks_release_creation(self):
        client = FakeClient()
        client.bytes["lynkco-update.json"] = b"changed"
        with self.assertRaisesRegex(module.MirrorError, "metadata mismatch"):
            module.mirror(client, client.tag)
        self.assertIsNone(client.gitee)

    def test_incomplete_published_release_is_repaired(self):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        client.gitee["prerelease"] = False
        module.mirror(client, client.tag)
        self.assertEqual(client.uploads, 8)
        self.assertEqual(client.promotions, 0)

    def test_tag_and_sum_validation(self):
        client = FakeClient()
        for tag in ("v1.2.3-rc1", "V1.2.3", "v01.2.3", "v1.2.3\n"):
            with self.assertRaisesRegex(module.MirrorError, "canonical"):
                module.mirror(client, tag)
        with self.assertRaisesRegex(module.MirrorError, "duplicate"):
            module.parse_sums(b"0" * 64 + b"  same\n" + b"0" * 64 + b"  same\n", module.EXPECTED)


class ReplacementTests(unittest.TestCase):
    def complete(self):
        client = FakeClient()
        module.mirror(client, client.tag)
        client.uploads = 0
        return client

    def test_replace_only_conflict_preserves_unmanaged_and_idempotent(self):
        client = self.complete()
        client.attachments['lynkco-update.json'] = b'old'
        client.attachments['notes.txt'] = b'unrelated'
        module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(client.attachments['lynkco-update.json'], client.bytes['lynkco-update.json'])
        self.assertEqual(client.attachments['notes.txt'], b'unrelated')
        self.assertEqual(client.uploads, 1)
        self.assertEqual(len(client.deletions), 1)
        module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(client.uploads, 1)
        self.assertEqual(len(client.deletions), 1)

    def test_failed_upload_restores_old_then_rerun_converges(self):
        client = self.complete()
        name = 'lynkco-update.json'
        client.attachments[name] = b'old'
        upload = client.upload
        def fail_new(release_id, filename, path):
            if Path(path).read_bytes() == client.bytes[name]:
                raise module.MirrorError('synthetic rejection')
            upload(release_id, filename, path)
        with patch.object(client, 'upload', side_effect=fail_new):
            with self.assertRaisesRegex(module.MirrorError, 'previous bytes restored'):
                module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(client.attachments[name], b'old')
        module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(client.attachments[name], client.bytes[name])

    def test_failed_recovery_leaves_missing_repairable_on_rerun(self):
        client = self.complete()
        client.attachments['lynkco-update.json'] = b'old'
        with patch.object(client, 'upload', side_effect=module.MirrorError('synthetic outage')):
            with self.assertRaisesRegex(module.MirrorError, 'recovery failed'):
                module.mirror(client, client.tag, replace_existing=True)
        self.assertNotIn('lynkco-update.json', client.attachments)
        module.mirror(client, client.tag, replace_existing=True)
        self.assertEqual(client.attachments, client.bytes)

    def test_replacement_and_delete_lost_responses_are_reconciled(self):
        for phase in ('delete', 'upload'):
            client = self.complete()
            client.attachments['lynkco-update.json'] = b'old'
            method = client.delete_attachment if phase == 'delete' else client.upload
            def lost(*args):
                method(*args)
                raise module.MirrorError('lost response')
            with patch.object(client, 'delete_attachment' if phase == 'delete' else 'upload', side_effect=lost):
                if phase == 'delete':
                    with self.assertRaisesRegex(module.MirrorError, 'previous bytes restored'):
                        module.mirror(client, client.tag, replace_existing=True)
                    self.assertEqual(client.attachments['lynkco-update.json'], b'old')
                else:
                    module.mirror(client, client.tag, replace_existing=True)
                    self.assertEqual(client.attachments['lynkco-update.json'], client.bytes['lynkco-update.json'])
            module.mirror(client, client.tag, replace_existing=True)
            self.assertEqual(client.attachments, client.bytes)

    def test_dry_run_performs_zero_writes_for_new_and_conflicting_releases(self):
        for exists in (False, True):
            client = self.complete() if exists else FakeClient()
            if exists:
                client.attachments['lynkco-update.json'] = b'old'
            before = dict(client.attachments)
            with patch.object(client, 'upload', side_effect=AssertionError('write')), \
                 patch.object(client, 'delete_attachment', side_effect=AssertionError('write')), \
                 patch.object(client, 'create_release', side_effect=AssertionError('write')), \
                 patch.object(client, 'promote_release', side_effect=AssertionError('write')):
                module.mirror(client, client.tag, replace_existing=True, dry_run=True)
            self.assertEqual(client.attachments, before)

    def test_incomplete_or_uploading_source_has_zero_writes(self):
        for mode in ('missing', 'uploading', 'sums'):
            client = FakeClient()
            if mode == 'missing':
                client.source['assets'].pop()
            elif mode == 'uploading':
                client.source['assets'][0]['state'] = 'starter'
            else:
                client.bytes['SHA256SUMS.txt'] = b'bad sums'
                for asset in client.source['assets']:
                    if asset['name'] == 'SHA256SUMS.txt':
                        asset['digest'] = 'sha256:' + hashlib.sha256(b'bad sums').hexdigest()
            with self.assertRaises(module.MirrorError):
                module.mirror(client, client.tag, replace_existing=True)
            self.assertIsNone(client.gitee)
            self.assertEqual(client.deletions, [])

    def test_source_changed_after_download_blocks_writes(self):
        import copy
        client = FakeClient()
        source = copy.deepcopy(client.source)
        with patch.object(client, 'github_release', side_effect=[source, {**source, 'updated_at': 'changed'}]):
            with self.assertRaisesRegex(module.MirrorError, 'changed during'):
                module.mirror(client, client.tag, replace_existing=True)
        self.assertIsNone(client.gitee)

    def test_download_count_change_does_not_invalidate_snapshot(self):
        import copy
        client = FakeClient()
        source = copy.deepcopy(client.source)
        client.source['assets'][0]['download_count'] = 123
        module.ensure_source_unchanged(client, client.tag, source)


class TransportInterruptionTests(unittest.TestCase):
    class BrokenResponse:
        status = 200

        def __init__(self, error):
            self.error = error

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            raise self.error

    def interrupted_replacement(self, accepted, unknown=False):
        import contextlib
        import io
        import socket
        output = io.StringIO()
        secret = 'SYNTHETIC-NOT-A-REAL-TOKEN'
        wire = module.Mirror(secret, secret)
        clients = [FakeClient(), FakeClient()]
        raws = []
        attempts = []
        name = 'lynkco-update.json'
        with contextlib.redirect_stdout(output):
            for client in clients:
                module.mirror(client, client.tag)
                client.uploads = 0
                client.require_master = lambda: None
                client.publish_stable_manifest = lambda *args, **kwargs: raws.append(args[0])
        first = clients[0]
        first.attachments[name] = b'old'
        upload = first.upload
        lookup = first.gitee_release
        def interrupted(release_id, filename, path):
            attempts.append(Path(path).read_bytes())
            if len(attempts) == 1:
                if accepted:
                    upload(release_id, filename, path)
                # Lost curl response after the server may have committed bytes.
                from unittest.mock import MagicMock
                process = MagicMock()
                process.__enter__.return_value = process
                process.communicate.return_value = (secret.encode(), secret.encode())
                process.returncode = 18  # CURLE_PARTIAL_FILE
                with patch.object(module.subprocess, 'Popen', return_value=process):
                    return wire.upload(release_id, filename, path)
            return upload(release_id, filename, path)
        def uncertain_lookup(tag):
            if attempts and unknown:
                # Real API response boundary must normalize read failure too.
                error = module.http.client.IncompleteRead(secret.encode(), 100)
                with patch.object(wire.opener, 'open', return_value=self.BrokenResponse(error)):
                    return wire.request('https://gitee.test/list')
            return lookup(tag)
        first.upload = interrupted
        first.gitee_release = uncertain_lookup
        failure = None
        # Explicitly forbid network, including accidental unmocked calls.
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
             patch.object(module.time, 'sleep'), patch.object(module, 'Mirror', side_effect=clients):
            try:
                module.mirror_targets(secret, secret, first.tag, TEST_TARGETS,
                                      replace_existing=True)
            except module.MirrorError as error:
                failure = error
        self.assertNotIn(secret, output.getvalue() + str(failure))
        self.assertEqual(len(first.deletions), 1)
        if unknown:
            self.assertIsNotNone(failure)
            self.assertIn('recovery failed', str(failure))
            self.assertEqual(len(attempts), 1)
            self.assertEqual(raws, [])
        elif accepted:
            self.assertIsNone(failure)
            self.assertEqual(attempts, [first.bytes[name]])
            self.assertEqual(first.attachments[name], first.bytes[name])
            self.assertEqual(len(raws), 2)
        else:
            self.assertIsNone(failure)
            self.assertEqual(attempts, [first.bytes[name], first.bytes[name]])
            self.assertEqual(first.attachments[name], first.bytes[name])
            self.assertEqual(len(raws), 2)
        # With transport restored, all outcomes converge safely on rerun.
        first.upload = upload
        first.gitee_release = lookup
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')), \
             contextlib.redirect_stdout(output), patch.object(module, 'Mirror', side_effect=clients):
            module.mirror_targets(secret, secret, first.tag, TEST_TARGETS,
                                  replace_existing=True)
        self.assertEqual(first.attachments, first.bytes)
        self.assertEqual(first.uploads, 1)
        self.assertNotIn(secret, output.getvalue())

    def test_interrupted_response_after_acceptance_does_not_repeat_or_restore(self):
        self.interrupted_replacement(accepted=True)

    def test_interrupted_response_without_acceptance_retries_new_bytes(self):
        self.interrupted_replacement(accepted=False)

    def test_interrupted_response_with_unknown_state_never_blindly_writes(self):
        self.interrupted_replacement(accepted=False, unknown=True)

    def test_transport_boundaries_normalize_related_response_errors_without_details(self):
        secret = 'SYNTHETIC-NOT-A-REAL-TOKEN'
        client = module.Mirror(secret, secret)
        for error in (module.http.client.IncompleteRead(secret.encode(), 100),
                      module.http.client.BadStatusLine(secret), OSError(secret)):
            for operation in ('request', 'download'):
                with self.subTest(error=type(error).__name__, operation=operation), \
                     tempfile.TemporaryDirectory() as directory, \
                     patch.object(client.opener, 'open', return_value=self.BrokenResponse(error)):
                    path = Path(directory) / 'asset'
                    path.write_bytes(b'synthetic')
                    with self.assertRaises(module.MirrorError) as raised:
                        if operation == 'request':
                            client.request('https://gitee.test/api')
                        elif operation == 'download':
                            client.download('https://gitee.test/asset', path)
                    self.assertNotIn(secret, str(raised.exception))
                    self.assertIn(type(error).__name__, str(raised.exception))


class BoundedUploadTests(unittest.TestCase):
    def test_curl_stream_progress_is_collected_without_per_update_logs(self):
        import contextlib
        import io
        real_popen = module.subprocess.Popen

        def synthetic_transfer(command, **kwargs):
            # Exercise real buffered pipes without curl or any network access.
            return real_popen([sys.executable, '-c',
                "import sys; sys.stdin.buffer.read(); "
                "sys.stderr.write(''.join(f'{n}%\\r' for n in range(101))); "
                "sys.stderr.flush(); sys.stdout.write('\\n201')"], **kwargs)

        output = io.StringIO()
        client = module.Mirror('fixture-gh', 'fixture-gitee')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(module.subprocess, 'Popen', side_effect=synthetic_transfer), \
             contextlib.redirect_stdout(output):
            path = Path(directory) / 'asset'
            path.write_bytes(b'synthetic')
            client.upload(42, 'lynkco-update.json', path)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('lynkco-update.json: bytes=9', lines[0])
        self.assertIn('HTTP 201', lines[1])
        self.assertNotIn('Upload progress', output.getvalue())

    def test_progress_format_uses_measured_bytes_and_unknown_total(self):
        line = module.format_upload_progress("owner/repo asset.bin", 512, 1024, 2, 0.0, 2.0)
        self.assertIn("50.0%", line)
        self.assertIn("rate=256.0 B/s", line)
        self.assertNotIn("elapsed=", line)
        self.assertNotIn("attempt=", line)
        unknown = module.format_upload_progress("owner/repo asset.bin", 512, None, 1, 0.0, 2.0)
        self.assertIn("unknown", unknown)
        self.assertNotIn("%", unknown.split("unknown", 1)[1].split("rate", 1)[0])

    def test_progress_parser_never_fabricates_unknown_total(self):
        self.assertEqual(module.parse_curl_progress(" 42.5%", 200), 85)
        self.assertIsNone(module.parse_curl_progress(" 42.5%", None))

    def test_upload_process_failure_is_nonzero_and_safe(self):
        failure, process, output = self.wire([
            (b"response-secret\n", b"Authorization: Bearer response-secret")], code=7)
        self.assertIsInstance(failure, module.RetryableUpload)
        self.assertIn("curl exit 7", str(failure))
        self.assertNotIn("response-secret", output)
        process.kill.assert_not_called()

    def wire(self, outcomes, code=0, clock=None, alive=False):
        import contextlib
        import io
        from unittest.mock import MagicMock
        process = MagicMock()
        process.__enter__.return_value = process
        process.communicate.side_effect = outcomes
        process.returncode = code
        process.poll.return_value = None if alive else code
        secret = 'SYNTHETIC-SECRET-NOT-REAL'
        client = module.Mirror(secret, secret)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(module.subprocess, 'Popen', return_value=process) as start, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
             patch.object(module.time, 'monotonic', side_effect=clock) if clock else contextlib.nullcontext():
            path = Path(directory) / 'asset'
            path.write_bytes(b'synthetic')
            failure = None
            try:
                client.upload(42, 'lynkco-update.json', path)
            except module.MirrorError as error:
                failure = error
            args = start.call_args.args[0]
            self.assertNotIn(secret, str(args))
            self.assertNotIn(secret, output.getvalue() + str(failure))
            self.assertIn('--connect-timeout', args)
            self.assertEqual(module.UPLOAD_TOTAL_SECONDS, 3600)
            self.assertEqual(module.UPLOAD_WATCHDOG_SECONDS, 3605)
            for flag, value in (('--max-time', '3600'), ('--speed-limit', '5120'), ('--speed-time', '120')):
                self.assertEqual(args[args.index(flag) + 1], value)
            self.assertIn('--http1.1', args)
            self.assertIn('Expect:', args)
            self.assertIn('--max-time', args)
            self.assertIn('--http1.1', args)
            self.assertTrue(any(args[i:i + 2] == ['--header', 'Expect:']
                                for i in range(len(args) - 1)))
            self.assertEqual(args[1], '--disable')
            self.assertIn(secret.encode(), process.communicate.call_args_list[0].kwargs['input'])
            self.assertNotIn('--location', args)
        return failure, process, output.getvalue()

    def test_curl_codes_and_http_statuses_never_leak_bodies_or_errors(self):
        for code in (18, 28, 55, 56):
            failure, _, _ = self.wire([(b'SYNTHETIC-SECRET-NOT-REAL\n000', b'SYNTHETIC-SECRET-NOT-REAL')], code)
            self.assertIsInstance(failure, module.RetryableUpload)
        for status in (b'409', b'429', b'503'):
            failure, _, _ = self.wire([(b'body\n' + status, b'')])
            self.assertIsInstance(failure, module.RetryableUpload)
        for status in (b'401', b'403', b'garbage'):
            failure, _, _ = self.wire([(b'body\n' + status, b'')])
            self.assertIsInstance(failure, module.MirrorError)
            self.assertNotIsInstance(failure, module.RetryableUpload)
        failure, _, _ = self.wire([(b'invalid-json-but-reconcile-required\n201', b'')])
        self.assertIsNone(failure)

    def test_heartbeat_and_watchdog_kill_process(self):
        self.assertEqual(module.UPLOAD_HEARTBEAT_SECONDS, 30)
        failure, process, output = self.wire([
            module.subprocess.TimeoutExpired('curl', 30), (b'\n201', b'')],
            clock=[0, 0, 30, 30, 30])
        self.assertIsNone(failure)
        self.assertEqual(output.count('Upload progress'), 1)
        self.assertEqual(process.communicate.call_args_list[0].kwargs['timeout'], 30)
        self.assertIsNone(process.communicate.call_args_list[1].kwargs['input'])
        process.kill.assert_not_called()
        failure, process, _ = self.wire([
            module.subprocess.TimeoutExpired('curl', 30), (b'', b'')],
            clock=[0, 0, 3606, 3606], alive=True)
        self.assertIsInstance(failure, module.RetryableUpload)
        process.kill.assert_called_once()
        self.assertEqual(process.communicate.call_count, 2)

    def reconcile_fixture(self, upload):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        name = 'lynkco-update.json'
        with tempfile.TemporaryDirectory() as directory, patch.object(module.time, 'sleep'):
            path = Path(directory) / name
            path.write_bytes(client.bytes[name])
            digest = module.sha256(path)
            upload(client, name, path, digest)

    def test_success_without_persistence_exhausts_and_blocks_promotion(self):
        client = FakeClient()
        with patch.object(client, 'upload') as upload, patch.object(module.time, 'sleep'):
            with self.assertRaisesRegex(module.MirrorError, 'remained incomplete'):
                module.mirror(client, client.tag)
        self.assertEqual(upload.call_count, module.UPLOAD_ATTEMPTS * (len(module.EXPECTED)-1))
        self.assertEqual(client.promotions, 0)

    def test_retry_missing_and_lost_response_reconcile_before_resend(self):
        def check(client, name, path, digest):
            real_upload = client.upload
            calls = []
            def upload(*args):
                calls.append(1)
                if len(calls) == 1:
                    raise module.RetryableUpload('curl exit 28')
                real_upload(*args)
                raise module.RetryableUpload('curl exit 18')
            with patch.object(client, 'upload', side_effect=upload):
                module.upload_with_retry(client, client.tag, 42, name, path, digest)
                module.upload_with_retry(client, client.tag, 42, name, path, digest)
            self.assertEqual(len(calls), 2)
        self.reconcile_fixture(check)

    def test_matching_skip_conflict_and_unknown_state_fail_closed(self):
        def check(client, name, path, digest):
            client.attachments[name] = client.bytes[name]
            with patch.object(client, 'upload') as upload:
                module.upload_with_retry(client, client.tag, 42, name, path, digest)
                client.attachments[name] = b'conflict'
                with self.assertRaisesRegex(module.MirrorError, 'different bytes'):
                    module.upload_with_retry(client, client.tag, 42, name, path, digest)
                with patch.object(client, 'gitee_release', side_effect=module.MirrorError('unknown')):
                    with self.assertRaisesRegex(module.MirrorError, 'unknown'):
                        module.upload_with_retry(client, client.tag, 42, name, path, digest)
                upload.assert_not_called()
        self.reconcile_fixture(check)

    def test_single_asset_failure_still_checks_other_target_and_blocks_both_feeds(self):
        clients = [FakeClient(), FakeClient()]
        for client in clients:
            client.require_master = lambda: None
            client.publish_stable_manifest = lambda *a, **kw: self.fail('raw feed advanced')
        with patch.object(clients[0], 'upload', side_effect=module.MirrorError('one asset rejected')), \
             patch.object(module, 'Mirror', side_effect=clients):
            with self.assertRaisesRegex(module.MirrorError, 'one asset rejected'):
                module.mirror_targets('synthetic', 'synthetic', clients[0].tag, TEST_TARGETS)
        self.assertEqual(clients[0].promotions, 0)
        self.assertEqual(clients[1].uploads, 8)
        self.assertEqual(clients[1].promotions, 1)

    def test_partial_run_keeps_completed_assets_and_rerun_only_uploads_missing(self):
        client = FakeClient()
        original = client.upload
        name = sorted(module.EXPECTED)[3]
        def fail(release_id, filename, path):
            if filename == name:
                raise module.MirrorError('synthetic one-asset failure')
            original(release_id, filename, path)
        with patch.object(client, 'upload', side_effect=fail):
            with self.assertRaisesRegex(module.MirrorError, 'one-asset failure'):
                module.mirror(client, client.tag)
        completed = len(client.attachments)
        self.assertGreater(completed, 0)
        self.assertEqual(client.promotions, 0)
        module.mirror(client, client.tag)
        self.assertEqual(client.uploads, len(module.EXPECTED))
        self.assertEqual(client.attachments, client.bytes)


class ApiTests(unittest.TestCase):
    def test_attachment_pagination_uses_ids_and_preserves_unmanaged(self):
        client = module.Mirror('gh', 'synthetic')
        batch = [{'id': i, 'name': f'note-{i}'} for i in range(100)]
        expected = {'id': 123, 'name': 'lynkco-update.json', 'browser_download_url': 'https://gitee.test/feed'}
        with patch.object(client, 'request', side_effect=[{'id': 42}, batch, [expected]]) as request:
            release = client.gitee_release('v1.2.3')
        self.assertEqual(len(release['assets']), 101)
        self.assertEqual(release['assets'][-1], expected)
        self.assertIn('per_page=100&page=2', request.call_args.args[0])

    def test_delete_only_exact_attachment_and_accept_204(self):
        client = module.Mirror('gh', 'synthetic')
        with patch.object(client, 'request') as request:
            for invalid in (None, True, '123', -1):
                with self.assertRaises(module.MirrorError):
                    client.delete_attachment(42, invalid)
            request.assert_not_called()
            client.delete_attachment(42, 123)
            self.assertIn('/releases/42/attach_files/123?', request.call_args.args[0])
            self.assertEqual(request.call_args.kwargs['method'], 'DELETE')
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.status = 204
        with patch.object(client.opener, 'open', return_value=response):
            self.assertTrue(client.request('https://gitee.test/attachment', method='DELETE'))

    def test_latest_race_blocks_raw_write_and_dry_run_has_no_writes(self):
        source = FakeClient()
        client = module.Mirror('gh', 'synthetic')
        with tempfile.TemporaryDirectory() as directory:
            prepared = module.prepare_source(source, source.tag, directory)
            with patch.object(client, 'request', side_effect=[source.source, source.source, None, {'tag_name': 'v9.0.0'}]) as request:
                with self.assertRaisesRegex(module.MirrorError, 'latest changed before'):
                    client.publish_stable_manifest(source.tag, prepared)
                self.assertTrue(all(call.kwargs.get('method', 'GET') == 'GET' for call in request.call_args_list))
            with patch.object(client, 'request', side_effect=[source.source, source.source, None]) as request, \
                 patch.object(client, 'download', side_effect=lambda url, path: Path(path).write_bytes(b'stale')):
                client.publish_stable_manifest(source.tag, prepared, dry_run=True)
                self.assertTrue(all(call.kwargs.get('method', 'GET') == 'GET' for call in request.call_args_list))

    def test_raw_noop_still_requires_download_hash_verification(self):
        source = FakeClient()
        client = module.Mirror('gh', 'synthetic')
        encoded = module.base64.b64encode(source.bytes['lynkco-update.json']).decode()
        with tempfile.TemporaryDirectory() as directory:
            prepared = module.prepare_source(source, source.tag, directory)
            with patch.object(client, 'request', side_effect=[source.source, source.source, {'content': encoded}]), \
                 patch.object(client, 'download', side_effect=lambda url, path: Path(path).write_bytes(b'stale')), \
                 patch.object(module.time, 'sleep'):
                with self.assertRaisesRegex(module.MirrorError, 'stable manifest checksum mismatch'):
                    client.publish_stable_manifest(source.tag, prepared)


class BranchDiagnosticsTests(unittest.TestCase):
    def test_branch_404_is_explicit_but_optional_resource_lookup_still_returns_none(self):
        import urllib.error
        secret = 'SYNTHETIC-SECRET-NOT-REAL'
        client = module.Mirror(secret, secret)
        error = urllib.error.HTTPError('https://gitee.test/?access_token=' + secret,
                                       404, secret, {}, None)
        with patch.object(client.opener, 'open', side_effect=error) as opened:
            self.assertIsNone(client.request('https://gitee.test/optional-resource'))
            with self.assertRaises(module.MirrorError) as raised:
                client.require_master()
        message = str(raised.exception)
        self.assertIn('shovelshit/lynkco-extractor', message)
        self.assertIn('HTTP 404', message)
        self.assertIn('cannot distinguish', message)
        self.assertIn('no release or manifest was written', message)
        self.assertNotIn(secret, message)
        self.assertTrue(all(call.args[0].method == 'GET' for call in opened.call_args_list))

    def test_auth_transient_and_empty_responses_remain_distinct_and_fail_closed(self):
        import urllib.error
        secret = 'SYNTHETIC-SECRET-NOT-REAL'
        client = module.Mirror(secret, secret)
        for code in (401, 403, 429, 503):
            with self.subTest(code=code), patch.object(client.opener, 'open', side_effect=
                    urllib.error.HTTPError('https://gitee.test/?access_token=' + secret,
                                           code, secret, {}, None)):
                with self.assertRaisesRegex(module.MirrorError, f'HTTP {code}') as raised:
                    client.require_master()
                self.assertNotIn(secret, str(raised.exception))
        error = module.http.client.IncompleteRead(secret.encode(), 100)
        with patch.object(client.opener, 'open', return_value=TransportInterruptionTests.BrokenResponse(error)):
            with self.assertRaisesRegex(module.MirrorError, 'IncompleteRead') as raised:
                client.require_master()
            self.assertNotIn(secret, str(raised.exception))
        with patch.object(client, 'request', return_value=None) as request:
            with self.assertRaisesRegex(module.MirrorError, 'master branch check returned an empty response') as raised:
                client.require_master()
            self.assertNotIn('HTTP 404', str(raised.exception))
            self.assertFalse(request.call_args.kwargs['not_found_ok'])

    def test_failed_branch_check_never_reaches_release_or_manifest_and_other_target_still_checked(self):
        import urllib.error
        wire = module.Mirror('synthetic', 'synthetic')
        clients = [FakeClient(), FakeClient()]
        for client in clients:
            client.require_master = wire.require_master
            client.publish_stable_manifest = lambda *args, **kwargs: self.fail('manifest reached')
            client.gitee_release = lambda tag: self.fail('release lookup reached')
        with patch.object(wire.opener, 'open', side_effect=
                urllib.error.HTTPError('https://gitee.test/branch', 404, 'not found', {}, None)) as opened, \
             patch.object(module, 'Mirror', side_effect=clients):
            with self.assertRaises(module.MirrorError) as raised:
                module.mirror_targets('synthetic', 'synthetic', clients[0].tag,
                                      TEST_TARGETS, replace_existing=True, dry_run=False)
        self.assertIn('shovelshit/lynkco-extractor', str(raised.exception))
        self.assertIn('test-team/mirror-fixture', str(raised.exception))
        self.assertEqual(opened.call_count, 2)
        self.assertTrue(all(call.args[0].method == 'GET' for call in opened.call_args_list))
        for client in clients:
            self.assertEqual(client.uploads, 0)
            self.assertEqual(client.deletions, [])
            self.assertEqual(client.promotions, 0)


class MultiTargetTests(unittest.TestCase):
    def test_defaults_override_and_reject_invalid_targets(self):
        self.assertEqual(module.DEFAULT_TARGETS, (('shovelshit', 'lynkco-extractor'),))
        self.assertEqual(module.parse_targets(), module.DEFAULT_TARGETS)
        self.assertEqual(module.parse_targets(' team/new , user/old '),
                         (('team', 'new'), ('user', 'old')))
        for value in ('', 'a/b,', 'a/b,a/b', 'https://gitee.com/a/b', '../b', 'a/..', 'a/.', 'a/b?token=x'):
            with self.subTest(value=value), self.assertRaises(module.MirrorError):
                module.parse_targets(value)

    def test_default_target_receives_eight_assets_and_stable_manifest(self):
        clients = []
        def factory(gh, token, target):
            client = FakeClient()
            client.require_master = lambda: None
            client.manifests = []
            client.publish_stable_manifest = lambda tag, prepared, **kwargs: client.manifests.append(tag)
            clients.append((target, client))
            return client
        with patch.object(module, 'Mirror', side_effect=factory):
            results = module.mirror_targets('gh', 'token', 'v0.2.6', module.DEFAULT_TARGETS)
        self.assertEqual([target for target, _ in results], list(module.DEFAULT_TARGETS))
        self.assertEqual(len(clients), 1)
        for target, client in clients:
            self.assertEqual(set(client.attachments), module.EXPECTED)
            self.assertEqual(client.uploads, 8)
            self.assertEqual(client.promotions, 1)
            self.assertEqual(client.manifests, ['v0.2.6'])

    def test_first_failure_still_attempts_other_target_and_exits_unsuccessfully(self):
        clients = []
        def factory(gh, token, target):
            client = FakeClient()
            def require_master():
                if target == TEST_TARGETS[0]:
                    raise module.MirrorError('initialize master')
            client.require_master = require_master
            client.publish_stable_manifest = lambda tag, prepared, **kwargs: None
            clients.append(client)
            return client
        with patch.object(module, 'Mirror', side_effect=factory):
            with self.assertRaisesRegex(module.MirrorError, 'shovelshit/lynkco-extractor: initialize master'):
                module.mirror_targets('gh', 'token', 'v0.2.6', TEST_TARGETS)
        self.assertEqual(clients[0].uploads, 0)
        self.assertEqual(clients[1].uploads, 8)

    def test_raw_phase_waits_for_both_releases_and_skips_on_failure(self):
        for fail in (False, True):
            clients = []
            events = []
            def factory(gh, token, target):
                client = FakeClient()
                client.require_master = lambda: None
                promote = client.promote_release
                def promotion(*args):
                    events.append('release:' + target[0])
                    if fail and target == TEST_TARGETS[1]:
                        raise module.MirrorError('synthetic second failure')
                    promote(*args)
                client.promote_release = promotion
                client.publish_stable_manifest = lambda *args, **kwargs: events.append('raw:' + target[0])
                clients.append(client)
                return client
            with patch.object(module, 'Mirror', side_effect=factory):
                if fail:
                    with self.assertRaisesRegex(module.MirrorError, 'synthetic second failure'):
                        module.mirror_targets('gh', 'synthetic', 'v0.2.6', TEST_TARGETS)
                    self.assertTrue(all(not event.startswith('raw:') for event in events))
                else:
                    module.mirror_targets('gh', 'synthetic', 'v0.2.6', TEST_TARGETS)
                    self.assertEqual(events, ['release:shovelshit', 'release:test-team',
                                              'raw:shovelshit', 'raw:test-team'])

    def test_urls_are_scoped_to_each_target(self):
        for target in TEST_TARGETS:
            client = module.Mirror('gh', 'token', target)
            self.assertEqual(client.gitee_url(''),
                'https://gitee.com/api/v5/repos/' + '/'.join(target) + '/releases')

    def test_missing_master_has_actionable_error_and_no_writes(self):
        client = module.Mirror('gh', 'token')
        with patch.object(client, 'request', return_value=None) as request:
            with self.assertRaisesRegex(module.MirrorError, 'empty response.*no release or manifest'):
                client.require_master()
        self.assertEqual(request.call_count, 1)
        self.assertIn('/shovelshit/lynkco-extractor/branches/master?', request.call_args.args[0])
        self.assertNotIn('method', request.call_args.kwargs)

    def test_stable_manifest_create_update_and_noop_for_each_target(self):
        for target in TEST_TARGETS:
            for state in ('absent', 'different', 'same'):
                with self.subTest(target=target, state=state):
                    client = module.Mirror('gh', 'token', target)
                    source = FakeClient()
                    encoded = module.base64.b64encode(source.bytes['lynkco-update.json']).decode()
                    existing = None if state == 'absent' else {
                        'sha': 'old-sha', 'content': encoded if state == 'same' else 'old'}
                    responses = [source.source, source.source, existing] + ([] if state == 'same' else [source.source, {'content': {}}])
                    def download(url, path):
                        Path(path).write_bytes(source.bytes['lynkco-update.json'])
                    with tempfile.TemporaryDirectory() as directory:
                        prepared = module.prepare_source(source, source.tag, directory)
                        self._check_manifest(client, source, prepared, responses, download, target, state, encoded)

    def _check_manifest(self, client, source, prepared, responses, download, target, state, encoded):
        with patch.object(client, 'request', side_effect=responses) as request, \
             patch.object(client, 'download', side_effect=download) as get:
            client.publish_stable_manifest(source.tag, prepared)
        self.assertIn('/' + '/'.join(target) + '/contents/lynkco-update.json?',
                      request.call_args_list[2].args[0])
        if state == 'same':
            self.assertEqual(request.call_count, 3)
            self.assertEqual(get.call_args.args[0], 'https://gitee.com/' + '/'.join(target) + '/raw/master/lynkco-update.json')
            return
        write = request.call_args_list[4]
        self.assertEqual(write.kwargs['method'], 'POST' if state == 'absent' else 'PUT')
        self.assertEqual(write.kwargs['fields']['branch'], 'master')
        self.assertEqual(write.kwargs['fields']['content'], encoded)
        self.assertEqual(write.kwargs['fields'].get('sha'), None if state == 'absent' else 'old-sha')
        self.assertEqual(get.call_args.args[0],
            'https://gitee.com/' + '/'.join(target) + '/raw/master/lynkco-update.json')

    def test_old_tag_does_not_replace_latest_manifest(self):
        client = module.Mirror('gh', 'token')
        with patch.object(module, 'ensure_source_unchanged'), patch.object(client, 'request', return_value={'tag_name': 'v1.0.0'}) as request:
            client.publish_stable_manifest('v0.2.6', ({'prerelease': False}, {}, {}))
        self.assertEqual(request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
