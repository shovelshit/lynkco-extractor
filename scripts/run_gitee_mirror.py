#!/usr/bin/env python3
"""Run a mirror job at the exact Gitee Go trigger commit."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from mirror_gitee_release import TAG, DRILL_TAG, Mirror, MirrorError, mirror_targets
from trigger_gitee_go import PRODUCTION_BRANCH, DRILL_BRANCH, JOB_PATH, RESULT_PATH, get_content, put_content


def main():
    root = Path(__file__).resolve().parents[1]
    # Only the commit that introduces mirror-job.json may start a mirror.
    # Runner setup, result publication, and branch maintenance are no-ops.
    commit_message = subprocess.check_output(["git", "log", "-1", "--format=%s"],
                                             cwd=root, text=True).strip()
    if not commit_message.startswith("Submit mirror "):
        print("No newly submitted mirror job", flush=True)
        return
    job = json.loads((root / JOB_PATH).read_text())
    tag = job["tag"]
    drill = job["drill"]
    if type(drill) is not bool or (drill and tag != DRILL_TAG) or (not drill and not TAG.fullmatch(tag)):
        raise MirrorError("Invalid mirror job")
    if any(type(job[k]) is not bool for k in ("replace_existing", "dry_run")):
        raise MirrorError("Invalid mirror job flags")
    run_id = job["run_id"]
    if not re.fullmatch(r"[0-9]+-[0-9]+", run_id):
        raise MirrorError("Invalid mirror request identity")
    if commit_message != f"Submit mirror {tag} ({run_id})":
        raise MirrorError("Mirror job does not match the triggering commit")
    branch = DRILL_BRANCH if drill else PRODUCTION_BRANCH
    token = os.environ.get("MIRROR_RELEASE_TOKEN", "")
    if not token:
        raise MirrorError("Mirror token is unavailable")
    client = Mirror("", token)
    current = get_content(client, branch, JOB_PATH)
    from trigger_gitee_go import content_bytes
    if json.loads(content_bytes(current)) != job:
        raise MirrorError("Mirror job superseded; refusing stale writes")
    previous = get_content(client, branch, RESULT_PATH)
    if previous and json.loads(content_bytes(previous)).get("run_id") == run_id:
        print("Mirror job already completed", flush=True)
        return
    os.environ["GITHUB_ASSET_PROXY"] = "true"
    os.environ["MIRROR_DRILL"] = "true" if drill else "false"
    started = time.monotonic()
    result = {"tag":tag, "run_id":run_id, "status":"failed"}
    try:
        result["releases"] = mirror_targets("", token, tag, (("shovelshit","lynkco-extractor"),),
                                           job["replace_existing"], job["dry_run"])
        result["status"] = "success"
    except BaseException as error:
        detail = str(error) if isinstance(error, MirrorError) else type(error).__name__
        result["error"] = detail[:500]
        raise
    finally:
        result["elapsed_s"] = round(time.monotonic()-started,3)
        result["build_id"] = os.environ.get("AGILE_PIPELINE_BUILD_ID","")
        put_content(client, branch, RESULT_PATH, json.dumps(result, sort_keys=True).encode()+b"\n",
                    f"Record mirror result {run_id}")
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except MirrorError as error:
        print(f"Mirror failed: {error}", file=sys.stderr)
        sys.exit(1)
