"""Policy-change demo through the running API (no code change between versions).

  python -m utils.policy_demo [--api http://localhost:8000]
"""
import argparse
import json
import time

import httpx

from app.config import ROOT_DIR


def wait_for(client: httpx.Client, task_id: int, timeout_s: float = 180) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        task = client.get(f"/api/tasks/{task_id}").json()
        if task["status"] in ("done", "failed"):
            return task
        time.sleep(1)
    raise TimeoutError(f"task {task_id} not finished; are worker and writer running?")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8000")
    args = parser.parse_args()
    client = httpx.Client(base_url=args.api, timeout=30)

    posting = json.loads((ROOT_DIR / "data" / "demo_posting.json").read_text())
    job_id = posting["job_id"]
    r = client.post("/api/postings", json=posting)
    r.raise_for_status()
    wait_for(client, r.json()["task_id"])

    v2 = json.loads((ROOT_DIR / "policies" / "v2.json").read_text())
    version = v2.pop("version")
    existing = {p["version"]: p for p in client.get("/api/policies").json()}
    if version not in existing:
        client.post("/api/policies", json={"version": version, "body": v2}).raise_for_status()
        print(f"created draft {version}")
    if existing.get(version, {}).get("status") != "published":
        client.post(f"/api/policies/{version}/publish").raise_for_status()
        print(f"published {version} (now active)")

    for v in ("v1", version):
        r = client.post(f"/api/postings/{job_id}/relabel", params={"policy_version": v})
        r.raise_for_status()
        task = wait_for(client, r.json()["task_id"])
        d = task["decision"] or {}
        print(f"\n=== {job_id} under {v}: status={task['status']} label={d.get('label')}"
              f" sections={d.get('policy_sections')} confidence={d.get('confidence')}")
        for span in d.get("evidence", []):
            print(f"    {span['section']} [{span['field']} {span['start']}:{span['end']}] {span['quote']!r}")
        print(f"    rationale: {d.get('rationale') or task.get('error')}")

    print(f"\nFull history: GET {args.api}/api/postings/{job_id}  |  UI: {args.api}/#/posting/{job_id}")


if __name__ == "__main__":
    main()
