import hashlib
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import mirror_gitee_release as mirror
import trigger_gitee_go as trigger
import run_gitee_mirror as runner


class TriggerTests(unittest.TestCase):
    def test_workflow_has_isolated_push_trigger_and_secret_reference(self):
        for branch in (trigger.PRODUCTION_BRANCH, trigger.DRILL_BRANCH):
            workflow = trigger.yaml_workflow(branch)
            self.assertIn("prefix:\n      - " + branch, workflow)
            self.assertIn("ref_variable:\n- MIRROR_RELEASE_TOKEN", workflow)
            self.assertIn("blocking: true", workflow)
            self.assertNotIn("master", workflow)

    def test_same_content_does_not_trigger_a_commit(self):
        client = Mock()
        client.request.return_value = {"type": "file", "content": "YWJj", "sha": "old"}
        trigger.put_content(client, trigger.PRODUCTION_BRANCH, trigger.JOB_PATH, b"abc", "submit")
        self.assertEqual(client.request.call_count, 1)

    def test_changed_content_uses_blob_cas_and_explicit_branch(self):
        client = Mock()
        client.gitee_token = "synthetic"
        client.request.side_effect = [{"type": "file", "content": "YWJj", "sha": "old"}, {"content": {}}]
        trigger.put_content(client, trigger.PRODUCTION_BRANCH, trigger.JOB_PATH, b"def", "submit")
        write = client.request.call_args.kwargs
        self.assertEqual(write["method"], "PUT")
        self.assertEqual(write["fields"]["sha"], "old")
        self.assertEqual(write["fields"]["branch"], trigger.PRODUCTION_BRANCH)

    def test_admin_and_result_commits_never_mirror(self):
        with patch.object(runner.subprocess, "check_output", return_value="Record mirror result 42-1\n"), \
             patch.object(runner, "mirror_targets") as execute:
            runner.main()
            execute.assert_not_called()

    def test_drill_tag_cannot_be_used_without_explicit_opt_in(self):
        with patch.dict(os.environ, {"MIRROR_DRILL":"false"}):
            with self.assertRaises(mirror.MirrorError):
                mirror.expected_assets(mirror.DRILL_TAG)
        with patch.dict(os.environ, {"MIRROR_DRILL":"true"}):
            self.assertEqual(len(mirror.expected_assets(mirror.DRILL_TAG)), 8)
            self.assertTrue(mirror.prerelease_tag(mirror.DRILL_TAG))


class ProxyDownloadTests(unittest.TestCase):
    def test_proxy_bad_bytes_falls_back_to_direct_and_checks_digest(self):
        content = b"expected bytes"
        digest = hashlib.sha256(content).hexdigest()
        url = "https://github.com/shovelshit/lynkco-extractor/releases/download/v0.4.0/test.zip"
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "test.zip"
            attempts = []

            def download(cmd, **kwargs):
                attempts.append(cmd[-1])
                path.write_bytes(b"bad" if len(attempts)==1 else content)
                return Mock(returncode=0)

            with patch.object(mirror.subprocess, "run", side_effect=download):
                mirror.download_source_asset(url, path, digest, "test.zip")
            self.assertEqual(attempts, [mirror.SOURCE_PROXY+url, url])
            self.assertEqual(path.read_bytes(), content)

    def test_failed_routes_leave_no_unverified_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "bad.zip"
            def download(cmd, **kwargs):
                path.write_bytes(b"bad")
                return Mock(returncode=0)
            with patch.object(mirror.subprocess, "run", side_effect=download):
                with self.assertRaises(mirror.MirrorError):
                    mirror.download_source_asset("https://github.com/example", path, "0"*64, "bad.zip")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
