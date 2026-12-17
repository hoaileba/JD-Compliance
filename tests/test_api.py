"""API + Redis queue + labeler worker + batch DB writer + policy lifecycle, end to end."""
import pytest
from fastapi.testclient import TestClient

from app import services
from app.database import Task, get_store, session_scope
from app.main import app
from app.worker import process_one
from app.writer import flush_once
from tests.conftest import FEE_ANSWER, FEE_POSTING, ProviderError, ScriptedProvider, answer


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def drain(provider):
    """Run outbox relay -> labeler worker -> batch DB writer until idle."""
    while True:
        did_work = False
        with session_scope() as session:
            if services.relay_outbox(session) > 0:
                did_work = True
        while process_one(provider):
            did_work = True
        while flush_once() > 0:
            did_work = True
        if not did_work:
            break


def test_submit_label_and_read_back(client):
    r = client.post("/api/postings", json={"job_id": "demo-1", **FEE_POSTING})
    assert r.status_code == 202
    task_id = r.json()["task_id"]
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "pending"

    drain(ScriptedProvider(FEE_ANSWER))

    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["status"] == "done"
    assert task["decision"]["label"] == "VIOLATING"
    assert task["decision"]["policy_version"] == "v1"
    assert task["decision"]["evidence"][0]["start"] >= 0


def test_resubmission_is_idempotent(client):
    a = client.post("/api/postings", json={"job_id": "demo-1", **FEE_POSTING}).json()
    b = client.post("/api/postings", json={"job_id": "demo-1", **FEE_POSTING}).json()
    assert a["task_id"] == b["task_id"]


def test_batch_progress_including_idempotent_duplicates(client):
    client.post("/api/postings", json={"job_id": "a", "title": "A"})
    r = client.post("/api/batches", json={"postings": [{"job_id": "a", "title": "A"}, {"job_id": "b", "title": "B"}]})
    batch_id = r.json()["batch_id"]
    batch = client.get(f"/api/batches/{batch_id}").json()
    assert batch["total"] == 2
    assert batch["counts"] == {"pending": 2}

    drain(ScriptedProvider(answer(), answer()))
    assert client.get(f"/api/batches/{batch_id}").json()["counts"] == {"done": 2}


def test_worklist_filters(client):
    client.post("/api/postings", json={"job_id": "bad", **FEE_POSTING})
    client.post("/api/postings", json={"job_id": "good", "title": "Engineer"})
    drain(ScriptedProvider(FEE_ANSWER, answer()))

    assert [i["job_id"] for i in client.get("/api/postings?label=VIOLATING").json()["items"]] == ["bad"]
    assert [i["job_id"] for i in client.get("/api/postings?section=§1").json()["items"]] == ["bad"]
    assert client.get("/api/postings?section=§2").json()["total"] == 0
    assert client.get("/api/postings?q=engin").json()["items"][0]["job_id"] == "good"


def test_provider_outage_retries_then_fails_visibly(client):
    task_id = client.post("/api/postings", json={"job_id": "x", "title": "X"}).json()["task_id"]
    drain(ScriptedProvider(ProviderError("down"), ProviderError("down"), ProviderError("down")))
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["status"] == "failed" and task["attempts"] == 3 and task["decision"] is None


def test_policy_lifecycle_relabel_and_rollback(client):
    v1 = client.get("/api/policies/v1").json()
    assert v1["is_active"] and v1["status"] == "published"

    body = {k: v for k, v in v1["body"].items() if k != "version"}
    assert client.patch("/api/policies/v1", json={"body": body}).status_code == 409

    client.post("/api/postings", json={"job_id": "p", **FEE_POSTING})
    drain(ScriptedProvider(answer()))

    assert client.post("/api/policies", json={"version": "v2", "body": body}).status_code == 201
    body["sections"].append({"id": "§6", "title": "New", "text": "New rule"})
    assert client.patch("/api/policies/v2", json={"body": body}).status_code == 200
    assert client.post("/api/policies/v2/publish").json()["is_active"]
    assert not client.get("/api/policies/v1").json()["is_active"]

    latest_before = client.get("/api/postings/p/latest").json()
    assert latest_before["cache"] == "hit"
    assert latest_before["policy_version"] == "v1"
    assert latest_before["stale"] is True

    r = client.post("/api/postings/p/relabel")
    assert r.json()["policy_version"] == "v2"
    drain(ScriptedProvider(answer("VIOLATING", ["§6"], [{"section": "§6", "field": "description",
                                                         "quote": "Contact us on Telegram."}])))
    history = client.get("/api/postings/p").json()["history"]
    assert [h["policy_version"] for h in history] == ["v2", "v1"]
    assert [h["decision"]["label"] for h in history] == ["VIOLATING", "ALLOWED"]

    latest_after = client.get("/api/postings/p/latest").json()
    assert latest_after["policy_version"] == "v2"
    assert latest_after["label"] == "VIOLATING"
    assert latest_after["stale"] is False
    assert latest_after["cache"] == "hit"

    get_store().clear()
    fallback = client.get("/api/postings/p/latest").json()
    assert fallback["cache"] == "miss" and fallback["label"] == "VIOLATING"
    assert client.get("/api/postings/p/latest").json()["cache"] == "hit"

    assert client.post("/api/policies/v1/activate").json()["is_active"]
    assert not client.get("/api/policies/v2").json()["is_active"]
    assert len(client.get("/api/postings/p").json()["history"]) == 2

    worklist = client.get("/api/postings").json()
    assert worklist["total"] == 1 and worklist["items"][0]["policy_version"] == "v2"
    assert client.get("/api/postings?policy_version=v1").json()["items"][0]["label"] == "ALLOWED"


def test_online_queue_runs_before_backfill_queue(client):
    client.post("/api/postings", json={"job_id": "old", "title": "Old"})
    drain(ScriptedProvider(answer()))
    body = {k: v for k, v in client.get("/api/policies/v1").json()["body"].items() if k != "version"}
    client.post("/api/policies", json={"version": "v2", "body": body})
    client.post("/api/policies/v2/publish")
    assert client.post("/api/policies/v2/relabel").json()["queued"] == 1

    live_task_id = client.post("/api/postings", json={"job_id": "live", "title": "Live"}).json()["task_id"]

    provider = ScriptedProvider(answer())
    assert process_one(provider) is True
    assert flush_once() == 1
    assert client.get(f"/api/tasks/{live_task_id}").json()["status"] == "done"
    old_history = client.get("/api/postings/old").json()["history"]
    assert old_history[0]["policy_version"] == "v2"
    assert old_history[0]["status"] == "pending"


def test_inflight_version_pinning(client):
    task_id = client.post("/api/postings", json={"job_id": "pin", "title": "Pin"}).json()["task_id"]
    body = {k: v for k, v in client.get("/api/policies/v1").json()["body"].items() if k != "version"}
    client.post("/api/policies", json={"version": "v2", "body": body})
    client.post("/api/policies/v2/publish")

    drain(ScriptedProvider(answer()))
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["policy_version"] == "v1"
    assert task["decision"]["policy_version"] == "v1"


def test_hot_running_status_in_redis_and_outbox_recovery(client):
    task_id = client.post("/api/postings", json={"job_id": "hot", "title": "Hot"}).json()["task_id"]
    get_store().mark_task_running(task_id, attempt=1)
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "running"

    get_store().clear()
    with session_scope() as session:
        t = session.get(Task, task_id)
        t.enqueued_at = None
    drain(ScriptedProvider(answer()))
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "done"


def test_posting_revision_preserves_history(client):
    client.post("/api/postings", json={"job_id": "rev", "title": "V1 title", "description": "Clean job."})
    drain(ScriptedProvider(answer()))
    client.post("/api/postings", json={"job_id": "rev", **FEE_POSTING})
    drain(ScriptedProvider(FEE_ANSWER))

    data = client.get("/api/postings/rev").json()
    assert len(data["revisions"]) == 2
    assert len(data["history"]) == 2
    assert [h["decision"]["label"] for h in data["history"]] == ["VIOLATING", "ALLOWED"]


def test_admin_bulk_resolve_bulk_relabel_state_tabs_and_retry(client):
    # Submit 3 jobs: 1 violating, 1 allowed, 1 failing
    client.post("/api/postings", json={"job_id": "j1", **FEE_POSTING})
    client.post("/api/postings", json={"job_id": "j2", "title": "Clean Engineer"})
    t3 = client.post("/api/postings", json={"job_id": "j3", "title": "Will Fail"}).json()["task_id"]

    # Before drain: all 3 are in processing state
    assert client.get("/api/postings?state=processing").json()["total"] == 3
    assert client.get("/api/stats").json()["dashboard"]["processing"] == 3

    drain(ScriptedProvider(FEE_ANSWER, answer(), ProviderError("e1"), ProviderError("e2"), ProviderError("e3")))
    assert client.get("/api/postings?state=completed").json()["total"] == 2
    assert client.get("/api/postings?state=failed").json()["total"] == 1

    # Bulk resolve j1 as confirmed_violating and filter by resolution
    res = client.post("/api/postings/bulk-resolve", json={
        "job_ids": ["j1"], "resolution": "confirmed_violating", "note": "Clear fee scam"
    })
    assert res.status_code == 200 and res.json()["updated"] == 1
    assert [i["job_id"] for i in client.get("/api/postings?resolution=confirmed_violating").json()["items"]] == ["j1"]
    assert [i["job_id"] for i in client.get("/api/postings?resolution=unresolved").json()["items"]] == ["j2"]

    # Retry failed task j3 -> succeeds
    assert client.post(f"/api/tasks/{t3}/retry").status_code == 202
    drain(ScriptedProvider(answer()))
    assert client.get(f"/api/tasks/{t3}").json()["status"] == "done"

    # Publish v2 -> stale tab shows all 3, bulk-relabel j1 & j2 under v2
    body = {k: v for k, v in client.get("/api/policies/v1").json()["body"].items() if k != "version"}
    client.post("/api/policies", json={"version": "v2", "body": body})
    client.post("/api/policies/v2/publish")
    assert client.get("/api/postings?state=stale").json()["total"] == 3

    br = client.post("/api/postings/bulk-relabel", json={"job_ids": ["j1", "j2"], "policy_version": "v2"})
    assert br.status_code == 202 and br.json()["queued"] == 2
    drain(ScriptedProvider(FEE_ANSWER, answer()))
    assert client.get("/api/postings?state=stale").json()["total"] == 1


def test_upload_csv_json_jsonl_and_strip_gold_label(client):
    # 1. Multipart CSV with UTF-8 BOM + fraudulent column (must be stripped)
    csv_bytes = (
        "\ufeffjob_id,title,description,fraudulent,telecommuting\n"
        "csv-1,Data Entry,Pay a $50 training fee before hiring.,1,1\n"
        "csv-2,Engineer,Standard software engineering role.,0,\n"
    ).encode("utf-8")
    r = client.post("/api/postings/upload?limit=1", files={"file": ("jobs.csv", csv_bytes, "text/csv")})
    assert r.status_code == 202
    body = r.json()
    assert body["total_imported"] == 1 and body["queued"] == 1
    content = client.get("/api/postings/csv-1").json()["revisions"][0]["content"]
    assert "fraudulent" not in content and content["telecommuting"] == 1

    # 2. Raw JSON array upload
    r2 = client.post(
        "/api/postings/upload?filename=batch.json",
        content='[{"job_id":"j-a","title":"A","fraudulent":1},{"job_id":"j-b","title":"B"}]',
        headers={"Content-Type": "application/json"},
    )
    assert r2.status_code == 202 and r2.json()["total_imported"] == 2
    assert "fraudulent" not in client.get("/api/postings/j-a").json()["revisions"][0]["content"]

    # 3. Raw JSONL upload
    jsonl = '{"job_id":"jl-1","title":"One"}\n{"job_id":"jl-2","title":"Two"}\n'
    r3 = client.post("/api/postings/upload?filename=jobs.jsonl", content=jsonl)
    assert r3.status_code == 202 and r3.json()["total_imported"] == 2

    # 4. Empty upload -> 400
    assert client.post("/api/postings/upload", content=b"").status_code == 400


def _make_docx(paragraphs: list[str]) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape

    body = "".join(f"<w:p><w:r><w:t>{escape(p)}</w:t></w:r></w:p>" for p in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_upload_docx_jd_and_import_docx_policy_and_pdf_hook(client, monkeypatch):
    # 1. Upload a real .docx job posting
    jd_docx = _make_docx([
        "Remote Data Entry Clerk",
        "Pay a $50 training fee before hiring.",
    ])
    r = client.post(
        "/api/postings/upload",
        files={"file": ("job_ad.docx", jd_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r.status_code == 202 and r.json()["total_imported"] == 1
    task_id = r.json()["task_ids"][0]
    job_id = client.get(f"/api/tasks/{task_id}").json()["job_id"]
    content = client.get(f"/api/postings/{job_id}").json()["revisions"][0]["content"]
    assert content["title"] == "Remote Data Entry Clerk"
    assert "Pay a $50 training fee before hiring." in content["description"]

    # 2. Import a real .docx policy document as an editable draft (never auto-published)
    pol_docx = _make_docx([
        "Custom Marketplace Policy",
        "§1 Upfront fees: Applicants must never pay to apply.",
        "§2 Remote software: Do not require remote-access software before interview.",
        "Edge cases:",
        "- Remote work alone is allowed.",
    ])
    r2 = client.post(
        "/api/policies/import?version=v_docx",
        files={"file": ("policy.docx", pol_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r2.status_code == 201
    pol = r2.json()["policy"]
    assert pol["version"] == "v_docx" and pol["status"] == "draft" and not pol["is_active"]
    assert [s["id"] for s in pol["body"]["sections"]] == ["§1", "§2"]
    assert "Remote work alone is allowed." in pol["body"]["edge_cases"]

    # 3. Verify PDF upload path delegates to extract_pdf_text cleanly
    monkeypatch.setattr(services.uploads, "extract_pdf_text", lambda _: "PDF Job Title\nFull job description from PDF.")
    r3 = client.post("/api/postings/upload", files={"file": ("jd.pdf", b"%PDF-1.4 fake", "application/pdf")})
    assert r3.status_code == 202 and r3.json()["total_imported"] == 1


def test_non_retryable_error_goes_straight_to_dlq_and_replay(client):
    task_id = client.post("/api/postings", json={"job_id": "auth-bad", "title": "X"}).json()["task_id"]
    drain(ScriptedProvider(ProviderError("HTTP 401 unauthorized", code="auth_error", retryable=False)))

    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["status"] == "failed" and task["attempts"] == 1
    assert len(task["attempt_logs"]) == 1
    assert task["attempt_logs"][0]["error_code"] == "auth_error"
    assert task["attempt_logs"][0]["retryable"] is False

    dlq = client.get("/api/dlq").json()
    assert dlq["depth"] == 1 and dlq["items"][0]["task_id"] == task_id

    # Replay from DLQ -> task succeeds on attempt #2
    rep = client.post("/api/dlq/replay")
    assert rep.status_code == 202 and rep.json()["requeued"] == 1
    assert client.get("/api/dlq").json()["depth"] == 0
    drain(ScriptedProvider(answer()))
    done_task = client.get(f"/api/tasks/{task_id}").json()
    assert done_task["status"] == "done" and done_task["decision"]["label"] == "ALLOWED"


def test_attempt_logs_preserve_retry_history_across_attempts(client):
    task_id = client.post("/api/postings", json={"job_id": "flaky", "title": "Flaky"}).json()["task_id"]
    drain(ScriptedProvider(
        ProviderError("HTTP 429 rate limit", code="rate_limit", retryable=True),
        answer("ALLOWED"),
    ))
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["status"] == "done" and task["attempts"] == 2
    assert [a["attempt"] for a in task["attempt_logs"]] == [1, 2]
    assert task["attempt_logs"][0]["status"] == "retrying"
    assert task["attempt_logs"][0]["error_code"] == "rate_limit"
    assert task["attempt_logs"][1]["status"] == "succeeded"
    assert task["attempt_logs"][1]["inference_ms"] >= 0


def test_gold_label_is_dropped_on_submit(client):
    client.post("/api/postings", json={"job_id": "g", "title": "T", "fraudulent": 1})
    content = client.get("/api/postings/g").json()["revisions"][0]["content"]
    assert "fraudulent" not in content


def test_outbox_does_not_duplicate_queued_backfill_but_recovers_crashed_claim(client):
    from datetime import timedelta
    from app.database import now

    task_id = client.post("/api/postings", json={"job_id": "ob-1", "title": "Wait"}).json()["task_id"]

    # Enqueued 10 minutes ago, still waiting in Redis (never claimed by a worker) -> outbox must NOT re-push
    with session_scope() as session:
        t = session.get(Task, task_id)
        t.enqueued_at = now() - timedelta(minutes=10)
    with session_scope() as session:
        assert services.relay_outbox(session) == 0

    # Claimed by a worker 10 minutes ago (worker crashed mid-call) -> outbox MUST recover & clear claim
    with session_scope() as session:
        t = session.get(Task, task_id)
        t.claimed_at = now() - timedelta(minutes=10)
    with session_scope() as session:
        assert services.relay_outbox(session) == 1
        assert session.get(Task, task_id).claimed_at is None


def test_duplicate_write_result_for_done_task_is_ignored(client):
    from app.config import Q_WRITE_ONLINE

    task_id = client.post("/api/postings", json={"job_id": "dup-w", "title": "Eng"}).json()["task_id"]
    drain(ScriptedProvider(answer("ALLOWED")))

    # Simulate a duplicate completion item arriving late in write queue
    get_store().push(Q_WRITE_ONLINE, {
        "task_id": task_id,
        "priority": 10,
        "attempt": 2,
        "ok": True,
        "result": {
            "label": "ALLOWED", "policy_sections": [], "evidence": [], "observations": [],
            "rationale": "late duplicate", "confidence": 0.9, "policy_version": "v1",
            "system_generated": False, "validation_notes": [], "model": "scripted",
            "prompt_hash": "abc", "llm_calls": 1, "input_tokens": 10, "output_tokens": 5, "latency_ms": 5,
        },
    })
    flush_once()

    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["attempts"] == 1
    assert len(task["attempt_logs"]) == 1


def test_policy_rollback_reverts_latest_decision_to_active_version(client):
    client.post("/api/postings", json={"job_id": "rb-1", **FEE_POSTING})
    drain(ScriptedProvider(FEE_ANSWER))
    assert client.get("/api/postings/rb-1/latest").json()["label"] == "VIOLATING"

    # Publish v2, re-label same job as ALLOWED under v2
    body = {k: v for k, v in client.get("/api/policies/v1").json()["body"].items() if k != "version"}
    client.post("/api/policies", json={"version": "v2", "body": body})
    client.post("/api/policies/v2/publish")
    client.post("/api/postings/rb-1/relabel")
    drain(ScriptedProvider(answer("ALLOWED")))
    latest_v2 = client.get("/api/postings/rb-1/latest").json()
    assert latest_v2["policy_version"] == "v2" and latest_v2["label"] == "ALLOWED"

    # Rollback active policy to v1 -> /latest must clear cache and immediately serve v1 decision
    assert client.post("/api/policies/v1/activate").status_code == 200
    rolled = client.get("/api/postings/rb-1/latest").json()
    assert rolled["policy_version"] == "v1"
    assert rolled["label"] == "VIOLATING"
    assert rolled["stale"] is False


def test_mark_task_running_does_not_overwrite_done_state(client):
    task_id = client.post("/api/postings", json={"job_id": "done-guard", "title": "Safe"}).json()["task_id"]
    drain(ScriptedProvider(answer("ALLOWED")))

    # Late mark_task_running call must NOT flip Redis cached status from 'done' back to 'running'
    get_store().mark_task_running(task_id, attempt=99)
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "done"


def test_health_stats_and_running_filter_pagination(client):
    h = client.get("/health")
    assert h.status_code == 200 and h.json()["status"] == "ok"

    t1 = client.post("/api/postings", json={"job_id": "run-1", "title": "Running Job"}).json()["task_id"]
    client.post("/api/postings", json={"job_id": "run-2", "title": "Pending Job"})
    get_store().mark_task_running(t1, attempt=1)

    running = client.get("/api/postings?status=running").json()
    assert running["total"] == 1
    assert [i["job_id"] for i in running["items"]] == ["run-1"]

    st = client.get("/api/stats").json()
    assert st["active_policy"] == "v1"
    assert "queues" in st and "dashboard" in st


def test_api_input_bounds_and_validation_errors(client, monkeypatch):
    from dataclasses import replace
    import app.api.policies as api_policies
    import app.api.postings as api_postings
    import app.api.tasks as api_tasks
    from app.config import settings

    # Invalid bulk-resolve value -> 400
    r_bad = client.post("/api/postings/bulk-resolve", json={"job_ids": ["x"], "resolution": "invalid_choice"})
    assert r_bad.status_code == 400

    # Batch size over limit -> 413
    capped = replace(settings, max_batch_size=2, max_upload_bytes=16)
    monkeypatch.setattr(api_tasks, "settings", capped)
    monkeypatch.setattr(api_postings, "settings", capped)
    monkeypatch.setattr(api_policies, "settings", capped)

    r_batch = client.post("/api/batches", json={"postings": [{"title": "1"}, {"title": "2"}, {"title": "3"}]})
    assert r_batch.status_code == 413

    # Upload & policy import over max_upload_bytes -> 413
    r_up = client.post("/api/postings/upload", files={"file": ("big.csv", b"a" * 64, "text/csv")})
    assert r_up.status_code == 413
    r_pol = client.post("/api/policies/import?version=v9", files={"file": ("pol.txt", b"b" * 64, "text/plain")})
    assert r_pol.status_code == 413


def test_writer_nacks_and_requeues_batch_on_db_error(client, monkeypatch):
    import pytest as _pytest
    from app import services
    from app.config import Q_WRITE_ONLINE

    store = get_store()
    msg = {
        "task_id": 1,
        "priority": 10,
        "attempt": 1,
        "ok": True,
        "result": {
            "label": "ALLOWED", "policy_sections": [], "evidence": [], "observations": [],
            "rationale": "ok", "confidence": 0.9, "policy_version": "v1",
            "system_generated": False, "validation_notes": [], "model": "scripted",
            "prompt_hash": "abc", "llm_calls": 1, "input_tokens": 10, "output_tokens": 5, "latency_ms": 5,
        },
    }
    store.push(Q_WRITE_ONLINE, msg)

    def boom(_session, _items):
        raise RuntimeError("postgres down")

    monkeypatch.setattr(services, "apply_write_batch", boom)
    with _pytest.raises(RuntimeError, match="postgres down"):
        flush_once()

    assert store.queue_depths()[Q_WRITE_ONLINE] == 1
    assert store.peek_queue(Q_WRITE_ONLINE)[0]["task_id"] == 1


def test_worker_nacks_on_write_queue_push_failure(client, monkeypatch):
    import pytest as _pytest
    from app.config import Q_LABEL_ONLINE, Q_WRITE_ONLINE
    from app.worker import process_one

    task_id = client.post("/api/postings", json={"job_id": "nack-w", "title": "Eng"}).json()["task_id"]
    store = get_store()
    assert store.queue_depths()[Q_LABEL_ONLINE] == 1

    orig_push = store.push

    def fail_write_push(queue, payload):
        if queue == Q_WRITE_ONLINE:
            raise RuntimeError("broker down")
        return orig_push(queue, payload)

    monkeypatch.setattr(store, "push", fail_write_push)
    with _pytest.raises(RuntimeError, match="broker down"):
        process_one(ScriptedProvider(answer("ALLOWED")), timeout_s=0)

    # Label message was requeued (depth restored to 1) for subsequent recovery
    assert store.queue_depths()[Q_LABEL_ONLINE] == 1
    assert store.peek_queue(Q_LABEL_ONLINE)[0]["task_id"] == task_id


def test_hybrid_store_routes_queues_and_cache_separately():
    from app.config import Q_LABEL_ONLINE
    from app.database import HybridStore, MemoryStore

    dummy_broker = MemoryStore()
    hybrid = HybridStore.__new__(HybridStore)
    hybrid.broker = dummy_broker
    hybrid.cache = MemoryStore()
    hybrid.kind = "rabbitmq+redis"

    hybrid.push(Q_LABEL_ONLINE, {"task_id": 7})
    hybrid.set_latest_decision("job-7", {"label": "ALLOWED"})

    assert dummy_broker.queue_depths()[Q_LABEL_ONLINE] == 1
    assert hybrid.cache.queue_depths()[Q_LABEL_ONLINE] == 0
    assert hybrid.get_latest_decision("job-7") == {"label": "ALLOWED"}
    assert hybrid.health_checks() == {"rabbitmq": True, "memory": True}
    assert hybrid.ping() is True


def test_celery_label_posting_task_runs_and_writes_result(client, monkeypatch):
    import app.celery_app as celery_mod

    tid = client.post("/api/postings", json={"job_id": "cel-1", **FEE_POSTING}).json()["task_id"]
    monkeypatch.setattr(celery_mod, "_get_worker_provider", lambda: ScriptedProvider(FEE_ANSWER))

    ok = celery_mod.label_posting_task.run({"task_id": tid, "priority": 10, "policy_version": "v1"})
    assert ok is True
    assert flush_once() == 1

    res = client.get(f"/api/tasks/{tid}").json()
    assert res["status"] == "done"
    assert res["decision"]["label"] == "VIOLATING"


def test_dispatch_tasks_uses_celery_when_rabbitmq_configured(client, monkeypatch):
    from dataclasses import replace
    import app.celery_app as celery_mod
    import app.services.tasks as svc_tasks
    from app.config import Q_LABEL_ONLINE, settings

    sent = []

    def fake_send_task(name, args=None, queue=None, **_kwargs):
        sent.append((name, args, queue))

    monkeypatch.setattr(svc_tasks, "settings", replace(settings, rabbitmq_url="amqp://test"))
    monkeypatch.setattr(celery_mod.celery_app, "send_task", fake_send_task)

    tid = client.post("/api/postings", json={"job_id": "cel-dispatch", "title": "Eng"}).json()["task_id"]
    assert len(sent) == 1
    name, args, queue = sent[0]
    assert name == "alice.label_posting"
    assert queue == Q_LABEL_ONLINE
    assert args[0]["task_id"] == tid
