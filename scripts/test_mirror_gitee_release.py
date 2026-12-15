import hashlib
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mirror_gitee_release as module


class FakeClient:
    def __init__(self):
        self.tag = "v0.2.6"
        self.bytes = {name: name.encode() for name in module.EXPECTED - {"SHA256SUMS.txt"}}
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

    def github_url(self, name):
        return f"https://github.com/{module.SOURCE}/releases/download/{self.tag}/{name}"

    def github_release(self, tag):
        return self.source if tag == self.tag else None

    def gitee_release(self, tag):
        if self.gitee is None:
            return None
        return {**self.gitee, "assets": [
            {"name": name, "browser_download_url": "https://gitee.test/" + name}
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

    def download(self, url, path):
        name = url.rsplit("/", 1)[-1]
        Path(path).write_bytes(self.attachments[name] if "gitee.test" in url else self.bytes[name])


class MirrorTests(unittest.TestCase):
    def test_macos_installers_are_dmg_and_updates_remain_zip(self):
        self.assertEqual(len(module.EXPECTED), 9)
        for arch in ("arm64", "amd64"):
            self.assertIn(f"lynkco-gui-darwin-{arch}.dmg", module.EXPECTED)
            self.assertNotIn(f"lynkco-gui-darwin-{arch}.zip", module.EXPECTED)
            self.assertIn(f"lynkco-update-darwin-{arch}.zip", module.EXPECTED)
        client = FakeClient()
        old_assets = client.source["assets"]
        for asset in old_assets:
            asset["name"] = asset["name"].replace(".dmg", ".zip")
        with self.assertRaisesRegex(module.MirrorError, "nine expected"):
            module.github_assets(client.source)

    def test_complete_then_idempotent(self):
        client = FakeClient()
        self.assertEqual(module.mirror(client, client.tag), 42)
        self.assertEqual(client.uploads, 9)
        self.assertEqual(client.promotions, 1)
        self.assertEqual(module.mirror(client, client.tag), 42)
        self.assertEqual(client.uploads, 9)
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
                self.assertEqual(client.uploads, 9)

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

    def test_incomplete_published_release_is_rejected(self):
        client = FakeClient()
        client.create_release(client.tag, client.source)
        client.gitee["prerelease"] = False
        with self.assertRaisesRegex(module.MirrorError, "missing attachment"):
            module.mirror(client, client.tag)
        self.assertEqual(client.uploads, 0)

    def test_tag_and_sum_validation(self):
        client = FakeClient()
        for tag in ("v1.2.3-rc1", "V1.2.3", "v01.2.3", "v1.2.3\n"):
            with self.assertRaisesRegex(module.MirrorError, "canonical"):
                module.mirror(client, tag)
        with self.assertRaisesRegex(module.MirrorError, "duplicate"):
            module.parse_sums(b"0" * 64 + b"  same\n" + b"0" * 64 + b"  same\n")


class MultiTargetTests(unittest.TestCase):
    def test_defaults_override_and_reject_invalid_targets(self):
        self.assertEqual(module.parse_targets(), (
            ('shovelshit', 'lynkco-extractor'), ('aka-ljf', 'lynkco-extractor-releases')))
        self.assertEqual(module.parse_targets(' team/new , user/old '),
                         (('team', 'new'), ('user', 'old')))
        for value in ('', 'a/b,', 'a/b,a/b', 'https://gitee.com/a/b', '../b', 'a/..', 'a/.', 'a/b?token=x'):
            with self.subTest(value=value), self.assertRaises(module.MirrorError):
                module.parse_targets(value)

    def test_both_targets_receive_nine_assets_and_stable_manifest(self):
        clients = []
        def factory(gh, token, target):
            client = FakeClient()
            client.require_master = lambda: None
            client.manifests = []
            client.publish_stable_manifest = client.manifests.append
            clients.append((target, client))
            return client
        with patch.object(module, 'Mirror', side_effect=factory):
            results = module.mirror_targets('gh', 'token', 'v0.2.6', module.DEFAULT_TARGETS)
        self.assertEqual([target for target, _ in results], list(module.DEFAULT_TARGETS))
        for target, client in clients:
            self.assertEqual(set(client.attachments), module.EXPECTED)
            self.assertEqual(client.uploads, 9)
            self.assertEqual(client.promotions, 1)
            self.assertEqual(client.manifests, ['v0.2.6'])

    def test_first_failure_still_attempts_legacy_and_exits_unsuccessfully(self):
        clients = []
        def factory(gh, token, target):
            client = FakeClient()
            def require_master():
                if target == module.DEFAULT_TARGETS[0]:
                    raise module.MirrorError('initialize master')
            client.require_master = require_master
            client.publish_stable_manifest = lambda tag: None
            clients.append(client)
            return client
        with patch.object(module, 'Mirror', side_effect=factory):
            with self.assertRaisesRegex(module.MirrorError, 'shovelshit/lynkco-extractor: initialize master'):
                module.mirror_targets('gh', 'token', 'v0.2.6', module.DEFAULT_TARGETS)
        self.assertEqual(clients[0].uploads, 0)
        self.assertEqual(clients[1].uploads, 9)

    def test_urls_are_scoped_to_each_target(self):
        for target in module.DEFAULT_TARGETS:
            client = module.Mirror('gh', 'token', target)
            self.assertEqual(client.gitee_url(''),
                'https://gitee.com/api/v5/repos/' + '/'.join(target) + '/releases')

    def test_missing_master_has_actionable_error_and_no_writes(self):
        client = module.Mirror('gh', 'token')
        with patch.object(client, 'request', return_value=None) as request:
            with self.assertRaisesRegex(module.MirrorError, 'initialize master.*no release or manifest'):
                client.require_master()
        self.assertEqual(request.call_count, 1)
        self.assertIn('/shovelshit/lynkco-extractor/branches/master?', request.call_args.args[0])
        self.assertNotIn('method', request.call_args.kwargs)

    def test_stable_manifest_create_update_and_noop_for_each_target(self):
        for target in module.DEFAULT_TARGETS:
            for state in ('absent', 'different', 'same'):
                with self.subTest(target=target, state=state):
                    client = module.Mirror('gh', 'token', target)
                    source = FakeClient()
                    encoded = module.base64.b64encode(source.bytes['lynkco-update.json']).decode()
                    existing = None if state == 'absent' else {
                        'sha': 'old-sha', 'content': encoded if state == 'same' else 'old'}
                    responses = [source.source, existing] + ([] if state == 'same' else [{'content': {}}])
                    def download(url, path):
                        Path(path).write_bytes(source.bytes['lynkco-update.json'])
                    with patch.object(client, 'request', side_effect=responses) as request, \
                         patch.object(client, 'download', side_effect=download) as get:
                        client.publish_stable_manifest(source.tag)
                    self.assertIn('/' + '/'.join(target) + '/contents/lynkco-update.json?',
                                  request.call_args_list[1].args[0])
                    if state == 'same':
                        self.assertEqual(request.call_count, 2)
                        continue
                    write = request.call_args_list[2]
                    self.assertEqual(write.kwargs['method'], 'POST' if state == 'absent' else 'PUT')
                    self.assertEqual(write.kwargs['fields']['branch'], 'master')
                    self.assertEqual(write.kwargs['fields']['content'], encoded)
                    self.assertEqual(write.kwargs['fields'].get('sha'), None if state == 'absent' else 'old-sha')
                    self.assertEqual(get.call_args.args[0],
                        'https://gitee.com/' + '/'.join(target) + '/raw/master/lynkco-update.json')

    def test_old_tag_does_not_replace_latest_manifest(self):
        client = module.Mirror('gh', 'token')
        with patch.object(client, 'request', return_value={'tag_name': 'v1.0.0'}) as request:
            client.publish_stable_manifest('v0.2.6')
        self.assertEqual(request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
