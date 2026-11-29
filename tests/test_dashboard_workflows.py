import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import RequestGuard, create_app
from app.schemas import TransactionCreate


def workspace(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "workspace.sqlite3")
    return app, TestClient(app)


def test_review_note_and_revisions_survive_reopen_and_appear_in_trace(tmp_path):
    app, client = workspace(tmp_path)
    client.post("/api/v1/simulation/reset?count=36")
    transaction = client.get("/api/v1/transactions").json()["items"][0]
    case = client.post("/api/v1/investigations", json={"transaction_id": transaction["transaction_id"]}).json()
    path = f"/api/v1/cases/{case['investigation_id']}/review"
    first = client.post(path, json={"decision": "escalated", "analyst_note": "  Confirm merchant activity.  "})
    assert first.status_code == 200
    assert first.json()["analyst_note"] == "Confirm merchant activity."
    client.post(path, json={"decision": "dismissed", "analyst_note": "Merchant activity verified."})
    reopened = TestClient(create_app(tmp_path / "missing.joblib", app.state.store.path))
    saved = reopened.get(f"/api/v1/investigations/{case['investigation_id']}").json()
    assert saved["review_decision"] == "dismissed"
    assert saved["reviewed_at"]
    assert [row["analyst_note"] for row in saved["review_history"]] == [
        "Confirm merchant activity.", "Merchant activity verified."
    ]
    trace = reopened.get(f"/api/v1/investigations/{case['investigation_id']}/trace").json()["events"]
    reviews = [e for e in trace if e["event_type"] == "human_review_recorded"]
    assert len(reviews) == 2
    assert reviews[0]["details"]["analyst_note"] == "Confirm merchant activity."
    assert reviews[0]["event_id"] < reviews[1]["event_id"]
    metrics = reopened.get("/api/v1/monitoring/metrics").json()
    assert metrics["reviewed_cases"] == 1
    assert metrics["open_cases"] == 0
    assert metrics["escalated_cases"] == 0


def test_transaction_queue_retains_latest_prediction_and_case_after_reload(tmp_path):
    app, client = workspace(tmp_path)
    client.post("/api/v1/simulation/reset?count=4")
    transaction = client.get("/api/v1/transactions").json()["items"][0]
    transaction_id = transaction["transaction_id"]
    # Persist test observations directly: this verifies storage behavior, not model accuracy.
    app.state.store.record_prediction(transaction_id, "test-observation-v1", .1, 2.0)
    app.state.store.record_prediction(transaction_id, "test-observation-v2", .2, 3.0)
    case = client.post("/api/v1/investigations", json={"transaction_id": transaction_id}).json()
    client.post(f"/api/v1/cases/{case['investigation_id']}/review", json={"decision": "escalated", "analyst_note": "Needs context."})
    listing = client.get("/api/v1/transactions?limit=1").json()
    assert listing["total"] == 4
    assert listing["count"] == 1
    latest = listing["items"][0]
    assert latest["model_probability"] == .2
    assert latest["scored_model_version"] == "test-observation-v2"
    assert latest["investigation_id"] == case["investigation_id"]
    assert latest["case_status"] == "reviewed"
    assert latest["review_decision"] == "escalated"
    metrics = client.get("/api/v1/monitoring/metrics").json()
    assert metrics["predictions_recorded"] == 2
    assert metrics["unique_transactions_scored"] == 1


def test_account_history_excludes_current_future_and_unrelated_records(tmp_path):
    app, client = workspace(tmp_path)
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)
    records = [
        ("history_early", -2, "sender_a", "other_receiver"),
        ("history_receiver", -1, "other_sender", "receiver_a"),
        ("current_event", 0, "sender_a", "receiver_a"),
        ("future_event", 1, "sender_a", "receiver_a"),
        ("unrelated_event", -1, "unrelated_sender", "unrelated_receiver"),
        ("tied_event", 0, "sender_a", "receiver_a"),
    ]
    for transaction_id, hour, sender, receiver in records:
        record = TransactionCreate(transaction_id=transaction_id, timestamp=base + timedelta(hours=hour),
                                   sender_id=sender, receiver_id=receiver, amount=10)
        app.state.store.add_transaction(record.model_dump(mode="python"))
    history = client.get("/api/v1/transactions/current_event/history?limit=1").json()
    assert history["total"] == 2
    assert [r["transaction_id"] for r in history["items"]] == ["history_receiver"]
    anchor = app.state.store.get_transaction("current_event")
    bounded = app.state.store.sender_history_before(anchor, 50)
    assert [r["transaction_id"] for r in bounded] == ["history_early"]
    assert client.get("/api/v1/transactions/nonexistent/history").status_code == 404
    assert client.get("/api/v1/transactions/current_event/history?limit=101").status_code == 422


def test_dashboard_assets_are_served_and_missing_review_does_not_create_audit(tmp_path):
    app, client = workspace(tmp_path)
    for path, marker in [("/", "Risk overview"), ("/app.js", "renderOverview"), ("/styles.css", ".sidebar")]:
        response = client.get(path)
        assert response.status_code == 200
        if path != "/":
            assert marker in response.text
    before = app.state.store.monitoring_summary()["audit_event_count"]
    assert client.post("/api/v1/cases/missing/review", json={"decision": "dismissed"}).status_code == 404
    assert app.state.store.monitoring_summary()["audit_event_count"] == before


def test_rate_guard_uses_forwarded_client_only_through_configured_proxy():
    guard = RequestGuard(lambda *_args: None, trusted_proxy_cidrs=("10.0.0.0/8",))
    assert guard.client_identity("198.51.100.4", "203.0.113.8") == "198.51.100.4"
    assert guard.client_identity("10.2.3.4", "203.0.113.8, 10.1.2.3") == "203.0.113.8"


def test_browser_sessions_isolate_storage_resets_and_simulator_state(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "shared.sqlite3", session_isolation=True)
    first = TestClient(app)
    second = TestClient(app)
    initial = first.post("/api/v1/simulation/reset?count=4")
    assert initial.status_code == 200
    assert first.get("/api/v1/monitoring/metrics").json()["transaction_count"] == 4
    assert second.get("/api/v1/monitoring/metrics").json()["transaction_count"] == 0
    first.post("/api/v1/simulation/start")
    assert first.get("/api/v1/simulation/status").json()["running"] is True
    assert second.get("/api/v1/simulation/status").json()["running"] is False
    cookie = initial.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert first.post("/api/v1/simulation/reset?count=2").status_code == 200
    assert first.get("/api/v1/monitoring/metrics").json()["transaction_count"] == 2
    assert second.get("/api/v1/monitoring/metrics").json()["transaction_count"] == 0


def test_evicted_session_cookie_reinitializes_its_database(tmp_path, monkeypatch):
    import app.main as main_module
    from app.config import Settings

    settings = Settings()
    settings.max_demo_sessions = 1
    settings.session_secret = "test-session-secret-with-enough-entropy-for-signer"
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    app = main_module.create_app(tmp_path / "missing.joblib", tmp_path / "shared.sqlite3", session_isolation=True)
    first, second, third = (TestClient(app) for _ in range(3))

    assert first.get("/api/v1/monitoring/metrics").status_code == 200
    session_files = list((tmp_path / "sessions").glob("*.sqlite3"))
    assert len(session_files) == 1
    first_database = session_files[0]
    os.utime(first_database, (1, 1))

    assert second.get("/api/v1/monitoring/metrics").status_code == 200
    assert third.get("/api/v1/monitoring/metrics").status_code == 200
    assert not first_database.exists()

    returned = first.get("/api/v1/monitoring/metrics")
    assert returned.status_code == 200
    assert returned.json()["transaction_count"] == 0


def test_razorpay_test_webhook_signature_dedup_and_out_of_order_events(tmp_path, monkeypatch):
    import app.main as main_module
    from app.config import Settings

    settings = Settings()
    settings.razorpay_mode = "test"
    settings.razorpay_test_webhook_secret = "test-only-hook-secret"
    settings.razorpay_test_read_token = "owner-read-token"
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    app = main_module.create_app(tmp_path / "missing.joblib", tmp_path / "payments.sqlite3")
    client = TestClient(app)

    def send(event_id, event_type, status, created_at, amount=12999, payment_id="pay_demo123"):
        body = json.dumps({
            "event": event_type, "created_at": created_at,
            "payload": {"payment": {"entity": {
                "entity": "payment", "id": payment_id, "order_id": f"order_{payment_id}",
                "amount": amount, "currency": "INR", "method": "card", "status": status,
                "email": "must-not-be-stored@example.test", "contact": "+910000000000",
            }}},
        }, separators=(",", ":")).encode()
        signature = hmac.new(settings.razorpay_test_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        return client.post("/api/v1/webhooks/razorpay", content=body, headers={
            "content-type": "application/json", "x-razorpay-signature": signature,
            "x-razorpay-event-id": event_id,
        })

    bad = client.post("/api/v1/webhooks/razorpay", content=b"{}", headers={
        "x-razorpay-signature": "0" * 64, "x-razorpay-event-id": "evt_bad",
    })
    assert bad.status_code == 401
    wrong_owner = client.post("/api/v1/payments/session", json={"token": "wrong-token"})
    assert wrong_owner.status_code == 403
    owner = client.post("/api/v1/payments/session", json={"token": "owner-read-token"})
    assert owner.status_code == 200
    assert "httponly" in owner.headers.get("set-cookie", "").lower()
    assert client.get("/api/v1/payments/session").json()["authenticated"] is True
    authorized = send("evt_authorize", "payment.authorized", "authorized", 100)
    assert authorized.status_code == 202 and authorized.json()["accepted"] is True
    captured = send("evt_capture", "payment.captured", "captured", 200)
    assert captured.status_code == 202 and captured.json()["accepted"] is True
    duplicate = send("evt_capture", "payment.captured", "captured", 200)
    assert duplicate.status_code == 202 and duplicate.json()["duplicate"] is True
    stale_authorization = send("evt_authorize_stale", "payment.authorized", "authorized", 150)
    assert stale_authorization.status_code == 202
    unsupported = send("evt_unknown", "payment.not_a_supported_event", "captured", 201)
    assert unsupported.status_code == 202
    assert unsupported.json()["processing"] == "ignored_unsupported_event"
    conflict = send("evt_conflict", "payment.authorized", "authorized", 202, amount=13000)
    assert conflict.status_code == 202
    assert conflict.json()["processing"] == "inconsistent_payment_fields"
    inconsistent = send("evt_mismatch", "payment.captured", "authorized", 202)
    assert inconsistent.status_code == 422
    assert client.get("/api/v1/payments").status_code == 200
    listing = client.get("/api/v1/payments", headers={"authorization": "Bearer owner-read-token"}).json()
    assert listing["total"] == 1
    payment = listing["items"][0]
    assert payment["payment_status"] == "captured"
    assert payment["amount_subunits"] == 12999
    assert payment["currency"] == "INR"
    assert payment["event_count"] == 3
    assert payment["delivery_attempt_count"] == 6
    assert "email" not in payment and "contact" not in payment
    timeline = client.get("/api/v1/payments/pay_demo123/events", headers={
        "authorization": "Bearer owner-read-token",
    }).json()
    assert timeline["count"] == 5
    assert "ignored_unsupported_event" in {item["processing_outcome"] for item in timeline["items"]}
    assert "inconsistent_payment_fields" in {item["processing_outcome"] for item in timeline["items"]}
    inbox = client.get("/api/v1/payments/events?limit=20").json()
    assert any(item["processing_outcome"] == "stale_event_ignored" for item in inbox["items"])

    # A repeated provider ID with different signed content is not an ordinary retry.
    conflicting_retry = send("evt_capture", "payment.captured", "captured", 200, amount=14000)
    assert conflicting_retry.status_code == 202
    assert conflicting_retry.json()["processing"] == "conflicting_duplicate_event"
    inbox = client.get("/api/v1/payments/events?limit=20").json()
    assert any(item["processing_outcome"] == "conflicting_duplicate_event" for item in inbox["items"])
    listing = client.get("/api/v1/payments", headers={"authorization": "Bearer owner-read-token"}).json()
    assert listing["items"][0]["payment_status"] == "captured"
    assert listing["items"][0]["amount_subunits"] == 12999
    assert listing["items"][0]["delivery_attempt_count"] == 7

    # Explicit transition policy: a later authorization may recover a failed attempt.
    assert send("evt_late_fail", "payment.failed", "failed", 500, payment_id="pay_late").status_code == 202
    assert send("evt_late_auth", "payment.authorized", "authorized", 501, payment_id="pay_late").status_code == 202
    assert send("evt_regressive_fail", "payment.failed", "failed", 502, payment_id="pay_late").status_code == 202
    # At equal event time, the status rank wins independently of receipt order.
    assert send("evt_same_auth", "payment.authorized", "authorized", 600, payment_id="pay_same").status_code == 202
    assert send("evt_same_fail", "payment.failed", "failed", 600, payment_id="pay_same").status_code == 202
    listing = client.get("/api/v1/payments", headers={"authorization": "Bearer owner-read-token"}).json()
    by_id = {item["payment_id"]: item for item in listing["items"]}
    assert by_id["pay_late"]["payment_status"] == "authorized"
    assert by_id["pay_same"]["payment_status"] == "authorized"


def test_reset_removes_audit_events_for_deleted_demo_cases(tmp_path):
    app, client = workspace(tmp_path)
    client.post("/api/v1/simulation/reset?count=4")
    transaction = client.get("/api/v1/transactions").json()["items"][0]
    case = client.post("/api/v1/investigations", json={"transaction_id": transaction["transaction_id"]}).json()
    with app.state.store.connect() as db:
        before = db.execute("SELECT COUNT(*) FROM audit_events WHERE investigation_id=?", (case["investigation_id"],)).fetchone()[0]
    assert before > 0
    client.post("/api/v1/simulation/reset?count=4")
    with app.state.store.connect() as db:
        after = db.execute("SELECT COUNT(*) FROM audit_events WHERE investigation_id=?", (case["investigation_id"],)).fetchone()[0]
    assert after == 0
