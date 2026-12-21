#!/usr/bin/env python3
"""Submit one immutable mirror job to the Gitee Go trigger branch.

The GitHub job waits for a result committed by the Gitee worker before it exits.
The public job payload contains only a tag, flags and the calling run identity.
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mirror_gitee_release import TAG, DRILL_TAG, MirrorError, Mirror, env_flag

ROOT = Path(__file__).resolve().parents[1]
REPO = "shovelshit/lynkco-extractor"
PRODUCTION_BRANCH = "gitee-mirror-trigger"
DRILL_BRANCH = "test-gitee-go-mirror-drill-20261221"
WORKFLOW_PATH = ".workflow/release-mirror.yml"
JOB_PATH = "mirror-job.json"
RESULT_PATH = "mirror-result.json"


def yaml_workflow(branch):
    return f'''version: "1.0"
name: release-mirror
displayName: release-mirror
triggers:
  push:
    branches:
      prefix:
      - {branch}
stages:
- name: mirror
  displayName: mirror
  strategy: naturally
  trigger: auto
  steps:
  - step: build@python
    name: assets
    displayName: assets
    pythonVersion: "3.9"
    commands:
    - |
      set +x
      python3 -u scripts/run_gitee_mirror.py
    strategy:
      retry: "0"
      resource:
        cpu: "2"
        memory: "4"
strategy:
  blocking: true
ref_variable:
- MIRROR_RELEASE_TOKEN
'''


def get_content(client, branch, path):
    query = urllib.parse.urlencode({"access_token": client.gitee_token, "ref": branch})
    return client.request(f"https://gitee.com/api/v5/repos/{REPO}/contents/{path}?{query}")


def content_bytes(record):
    if not record or record.get("type") != "file":
        return None
    return base64.b64decode(record["content"])


def put_content(client, branch, path, data, message):
    url = f"https://gitee.com/api/v5/repos/{REPO}/contents/{path}"
    record = get_content(client, branch, path)
    if content_bytes(record) == data:
        return
    fields = {"access_token": client.gitee_token, "branch": branch,
              "content": base64.b64encode(data).decode("ascii"), "message": message}
    if record:
        fields["sha"] = record["sha"]
    if not client.request(url, method="PUT" if record else "POST", fields=fields):
        raise MirrorError("Gitee trigger commit was not confirmed")


def ensure_branch(client, branch):
    base = f"https://gitee.com/api/v5/repos/{REPO}/branches"
    query = urllib.parse.urlencode({"access_token": client.gitee_token})
    if not client.request(f"{base}/{branch}?{query}"):
        if not client.request(base, method="POST", fields={"access_token": client.gitee_token,
                              "refs": "master", "branch_name": branch}):
            raise MirrorError("Failed to create isolated mirror trigger branch")


def main():
    tag = os.environ.get("RELEASE_TAG", "")
    drill = env_flag("MIRROR_DRILL")
    branch = DRILL_BRANCH if drill else PRODUCTION_BRANCH
    if (drill and tag != DRILL_TAG) or (not drill and not TAG.fullmatch(tag)):
        raise MirrorError("Invalid release tag for trigger mode")
    token = os.environ.get("GITEE_MIRROR_TOKEN", "")
    if not token:
        raise MirrorError("Gitee trigger token is missing")
    run_id = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[0-9]+-[0-9]+", run_id):
        raise MirrorError("Invalid GitHub run identity")
    replace = env_flag("REPLACE_EXISTING")
    dry = env_flag("DRY_RUN")
    job = {"tag": tag, "run_id": run_id, "replace_existing": replace, "dry_run": dry, "drill": drill}
    client = Mirror("", token)
    ensure_branch(client, branch)
    # The runner loads these files at the triggering commit. Updating a file
    # before job submission can also trigger a run; the runner rejects a stale
    # or missing payload and never executes the previous completed request.
    for filename in ("mirror_gitee_release.py", "run_gitee_mirror.py", "trigger_gitee_go.py"):
        put_content(client, branch, "scripts/" + filename,
                    (ROOT / "scripts" / filename).read_bytes(), "Prepare mirror runner")
    put_content(client, branch, WORKFLOW_PATH, yaml_workflow(branch).encode(), "Prepare Gitee Go workflow")
    put_content(client, branch, JOB_PATH, json.dumps(job, sort_keys=True).encode() + b"\n",
                f"Submit mirror {tag} ({run_id})")
    print(f"Submitted mirror {tag} on {branch}, run {run_id}", flush=True)
    deadline = time.monotonic() + 40 * 60
    while time.monotonic() < deadline:
        record = get_content(client, branch, RESULT_PATH)
        if record:
            result = json.loads(content_bytes(record))
            if result.get("run_id") == run_id and result.get("tag") == tag:
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if result.get("status") != "success":
                    raise MirrorError("Gitee Go mirror did not succeed")
                return
        time.sleep(10)
    raise MirrorError("Gitee Go result was not received before deadline")


if __name__ == "__main__":
    try:
        main()
    except MirrorError as error:
        print(f"Mirror trigger failed: {error}", file=sys.stderr)
        sys.exit(1)
