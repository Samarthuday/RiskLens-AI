import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from app.config import _sqlite_database_path
from app.features import FEATURE_SCHEMA_VERSION, MODEL_FEATURES, build_feature_vector
from app.investigation import validate_report
from app.main import create_app
from app.model import load_artifact, sha256_file
from app.policy import PolicyCosts, cost_optimal_review_threshold, recommend, simulate_policy
from app.schemas import TransactionCreate
from app.simulator import Simulator
from app.tools import FeatureInput, ToolRegistry, ToolSpec


def tx(transaction_id: str, timestamp: datetime, sender: str = "sender_a", amount: float = 100.0) -> TransactionCreate:
    return TransactionCreate(transaction_id=transaction_id, timestamp=timestamp, sender_id=sender,
                             receiver_id=f"receiver_{transaction_id}", amount=amount,
                             source="simulator", description="synthetic test")


def test_feature_schema_order_and_strict_point_in_time():
    current_time = datetime(2025, 1, 2, tzinfo=timezone.utc)
    history = [
        tx("prior", current_time - timedelta(hours=1), amount=10.0).model_dump(mode="json"),
        tx("same_timestamp", current_time, amount=999.0).model_dump(mode="json"),
    ]
    current = tx("current", current_time, amount=20.0).model_dump(mode="json")
    vector = build_feature_vector(current, history)
    assert list(vector) == MODEL_FEATURES
    assert vector["sender_txn_count_24h"] == 1
    assert vector["sender_amount_sum_24h"] == 10.0
    assert vector["pair_transaction_count"] == 0
    schema = json.loads((Path(__file__).parents[1] / "research/feature_schema.json").read_text())
    assert schema["feature_names"] == MODEL_FEATURES


def test_database_config_rejects_non_sqlite_url_instead_of_treating_it_as_a_path():
    assert _sqlite_database_path("sqlite:////app/data/risklens.sqlite3") == Path("/app/data/risklens.sqlite3")
    with pytest.raises(ValueError, match="SQLite URLs only"):
        _sqlite_database_path("postgresql://db.example/risklens")


def test_observability_and_webhook_receipts_follow_configured_retention(tmp_path):
    from app.payments import normalize_payment_event

    store = create_app(tmp_path / "missing.joblib", tmp_path / "retention.sqlite3").state.store
    stale = "2000-01-01T00:00:00+00:00"
    with store.connect() as db:
        db.execute("INSERT INTO request_observations (route,status_code,duration_ms,created_at) VALUES (?,?,?,?)",
                   ("/old", 200, 1, stale))
        db.execute("INSERT INTO audit_events (event_type,details_json,created_at) VALUES (?,?,?)",
                   ("old_audit", "{}", stale))
        db.execute("""INSERT INTO razorpay_events
            (provider_event_id,event_type,payment_id,amount_subunits,currency,payment_status,
             event_created_at,received_at,payload_sha256) VALUES (?,?,?,?,?,?,?,?,?)""",
                   ("expired_event", "payment.failed", "pay_expired", 100, "INR", "failed", stale, stale, "old"))
        db.execute("INSERT INTO razorpay_deliveries (provider_event_id,received_at,payload_sha256,outcome) VALUES (?,?,?,?)",
                   ("expired_event", stale, "old", "duplicate_delivery"))
    store.record_request("/new", 200, 1)
    store.audit(None, None, "new_audit", {})
    body = json.dumps({"event": "payment.authorized", "created_at": 1,
                       "payload": {"payment": {"entity": {"entity": "payment", "id": "pay_retention",
                       "amount": 100, "currency": "INR", "status": "authorized"}}}}).encode()
    event = normalize_payment_event(body, "new_event", datetime.now(timezone.utc).isoformat())
    store.accept_razorpay_event(event)
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM request_observations WHERE route='/old'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='old_audit'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM razorpay_events WHERE provider_event_id='expired_event'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM razorpay_deliveries WHERE provider_event_id='expired_event'").fetchone()[0] == 0


def test_simulator_reproducibility():
    first = Simulator(12).reset("burst", 36)
    second = Simulator(12).reset("burst", 36)
    assert [x.model_dump(mode="json") for x in first] == [x.model_dump(mode="json") for x in second]
    assert all("fraud" not in row.model_dump(mode="json") for row in first)


def test_simulator_state_survives_application_restart_and_resumes(tmp_path):
    db_path = tmp_path / "simulator-restart.sqlite3"
    first_app = create_app(tmp_path / "missing.joblib", db_path, session_isolation=True)
    first_client = TestClient(first_app)
    seeded = first_client.post("/api/v1/simulation/reset?scenario=burst&count=36")
    cookie = first_client.cookies.get("risklens_session")
    assert seeded.status_code == 200
    assert first_client.post("/api/v1/simulation/start").json()["running"] is True

    restarted = TestClient(create_app(tmp_path / "missing.joblib", db_path, session_isolation=True))
    restarted.cookies.set("risklens_session", cookie)
    status = restarted.get("/api/v1/simulation/status").json()
    assert status == {"running": True, "scenario": "burst", "generated_count": 36, "seed": 41}

    resumed = restarted.post("/api/v1/simulation/step?count=5")
    assert resumed.status_code == 200, resumed.text
    assert [item["transaction_id"] for item in resumed.json()["inserted"]] == [
        f"sim_41_{index:05d}" for index in range(36, 41)
    ]
    assert restarted.get("/api/v1/monitoring/metrics").json()["transaction_count"] == 41


def test_simulator_concurrent_batches_allocate_unique_counters(tmp_path):
    store = create_app(tmp_path / "missing.joblib", tmp_path / "simulator-concurrent.sqlite3").state.store
    store.reset_simulation(41, "burst", 36)
    store.set_simulation_running(41, True)

    def advance(_):
        return store.advance_simulation(41, 5)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = list(pool.map(advance, range(2)))
    ids = [row["transaction_id"] for batch in batches for row in batch]
    assert len(ids) == len(set(ids)) == 10
    assert set(ids) == {f"sim_41_{index:05d}" for index in range(36, 46)}
    assert store.simulation_status(41)["generated_count"] == 46


def test_failed_simulator_batch_rolls_back_counter_and_partial_records(tmp_path):
    store = create_app(tmp_path / "missing.joblib", tmp_path / "simulator-rollback.sqlite3").state.store
    store.reset_simulation(41, "routine", 2)
    store.set_simulation_running(41, True)
    store.add_transaction(tx("sim_41_00002", datetime(2025, 1, 1, tzinfo=timezone.utc)).model_dump(mode="python"))
    with pytest.raises(sqlite3.IntegrityError):
        store.advance_simulation(41, 3)
    assert store.simulation_status(41)["generated_count"] == 2
    assert store.get_transaction("sim_41_00003") is None


@pytest.mark.parametrize("field", ["sender_id", "receiver_id", "sender_location", "receiver_location", "payment_type"])
@pytest.mark.parametrize("value", ["   ", "  xx  "])
def test_required_transaction_context_is_trimmed_before_length_validation(field, value):
    payload = tx("trim_test", datetime(2025, 1, 1, tzinfo=timezone.utc)).model_dump()
    payload[field] = value
    if value.strip():
        record = TransactionCreate.model_validate(payload)
        assert getattr(record, field) == value.strip()
    else:
        with pytest.raises(ValueError):
            TransactionCreate.model_validate(payload)


def test_guided_simulator_scenarios_are_named_and_reproducible():
    explainable = Simulator(12).reset("explainable", 36)
    assert all(item.sender_id == "acct_003" and item.receiver_id == "merchant_01" for item in explainable)
    assert {item.payment_currency for item in explainable} == {"USD"}
    cold_start = Simulator(12).reset("insufficient_history", 36)
    assert cold_start[-1].sender_id == "acct_new_035"
    assert all(item.sender_id != cold_start[-1].sender_id for item in cold_start[:-1])


@pytest.mark.parametrize("scenario,expected_id,objective_text", [
    ("burst", "sim_41_00030", "velocity"),
    ("explainable", "sim_41_00035", "counter-evidence"),
    ("insufficient_history", "sim_41_00035", "abstention"),
])
def test_guided_simulation_returns_explanatory_focus(scenario, expected_id, objective_text, tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / f"{scenario}.sqlite3"))
    result = client.post(f"/api/v1/simulation/reset?scenario={scenario}&count=36")
    assert result.status_code == 200
    assert result.json()["focus_transaction_id"] == expected_id
    assert objective_text in result.json()["learning_objective"]


def test_policy_costs_are_bounded_and_budgeted():
    costs = PolicyCosts(false_positive=1, missed_event=100, manual_review=0.25)
    threshold = cost_optimal_review_threshold(costs)
    assert 0 < threshold < 1
    result = simulate_policy([0.01, 0.8, 0.5, 0.02], 0.5, costs)
    assert result["review_count"] <= 2
    assert "precision" not in result and "recall" not in result
    assert result["scope_note"].startswith("Hypothetical")
    assert "ceiling" in result["capacity_rounding"]


def test_model_threshold_constraint_is_visible_when_costs_favor_review():
    action, details = recommend(0.05, 0.20, PolicyCosts(false_positive=1, missed_event=100, manual_review=0.25))
    assert action == "allow_simulated"
    assert details["estimated_allow_cost"] > details["estimated_review_cost"]
    assert details["threshold_basis"] == "configured_model_threshold"
    assert details["policy"] == "threshold_constrained_cost_review"


def test_tool_registry_enforces_allow_list_schema_and_call_budget():
    class Input(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

    registry = ToolRegistry(max_calls=1)
    registry.register(ToolSpec("double", "double a value", Input, lambda args: args["value"] * 2))
    assert registry.call("double", {"value": 4}) == 8
    try:
        registry.call("double", {"value": 2})
        raise AssertionError("call budget should be enforced")
    except RuntimeError as error:
        assert "limit" in str(error)
    try:
        registry.call("unknown", {})
        raise AssertionError("unknown tools should be rejected")
    except ValueError as error:
        assert "allow-listed" in str(error)
    with pytest.raises(ValueError, match="feature vector schema mismatch"):
        FeatureInput(feature_vector={"Sender_account": "must-not-enter-model"})


def test_transaction_investigation_and_review_persist(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "risklens.sqlite3")
    client = TestClient(app)
    seeded = client.post("/api/v1/simulation/reset?scenario=burst&count=36")
    assert seeded.status_code == 200
    transactions = client.get("/api/v1/transactions").json()["items"]
    target = next(item for item in transactions if item["transaction_id"].endswith("00025"))
    target_time = datetime.fromisoformat(target["timestamp"])
    app.state.store.add_transaction(TransactionCreate(
        transaction_id="foreign_incoming", timestamp=target_time - timedelta(minutes=5),
        sender_id="different_sender", receiver_id=target["receiver_id"], amount=5,
    ).model_dump(mode="python"))
    response = client.post("/api/v1/investigations", json={"transaction_id": target["transaction_id"]})
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["model_risk_probability"] is None
    assert report["risk_classification"] == "unavailable"
    assert report["recommended_action"] == "insufficient_evidence"
    assert report["explanation_status"] == "unavailable"
    invalid = dict(report)
    invalid["evidence"] = [dict(item) for item in report["evidence"]]
    invalid["evidence"][1]["statement"] = "999 prior sender transactions in the preceding 24 hours."
    with pytest.raises(ValueError, match="numeric claim"):
        validate_report(invalid, app.state.store)
    forged = dict(report)
    forged["evidence"] = [dict(item) for item in report["evidence"]]
    forged["evidence"][1]["statement"] = "999 prior sender transactions in the preceding 24 hours."
    forged["evidence"][1]["numeric_value"] = 999
    with pytest.raises(ValueError, match="stored tool result"):
        validate_report(forged, app.state.store)
    wrong_account = dict(report)
    wrong_account["evidence"] = [dict(item) for item in report["evidence"]]
    wrong_account["evidence"][1]["source_transaction_ids"] = ["foreign_incoming"]
    with pytest.raises(ValueError, match="different sender"):
        validate_report(wrong_account, app.state.store)
    assert client.get(f"/api/v1/investigations/{report['investigation_id']}").status_code == 200
    reviewed = client.post(f"/api/v1/cases/{report['investigation_id']}/review", json={"decision": "escalated", "analyst_note": "Reviewed sender history."})
    assert reviewed.status_code == 200
    assert reviewed.json()["review_decision"] == "escalated"
    assert reviewed.json()["analyst_note"] == "Reviewed sender history."
    trace = client.get(f"/api/v1/investigations/{report['investigation_id']}/trace").json()["events"]
    assert any(event["event_type"] == "human_review_recorded" for event in trace)
    assert any(event["event_type"] == "tool_invocation" and event["details"].get("result_summary") for event in trace)
    reopened = client.get(f"/api/v1/investigations?transaction_id={target['transaction_id']}&limit=1").json()
    assert reopened["items"][0]["investigation_id"] == report["investigation_id"]
    assert client.get("/api/v1/monitoring/metrics").json()["investigation_count"] == 1


def test_server_transaction_search_finds_matching_record_beyond_latest_500(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "older-search.sqlite3")
    with app.state.store.connect() as db:
        db.executemany(
            """INSERT INTO transactions (transaction_id,timestamp,sender_id,receiver_id,amount,payment_currency,
               received_currency,sender_location,receiver_location,payment_type,description,source,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(f"new_{index:04d}", f"2025-02-{(index % 27) + 1:02d}T00:00:00+00:00", "matching_sender",
              "recent_receiver", 1, "USD", "USD", "US", "US", "Transfer", "fixture", "manual",
              "2025-02-28T00:00:00+00:00") for index in range(510)]
            + [("old_matching_case", "2020-01-01T00:00:00+00:00", "matching_sender", "archived_receiver",
                1, "USD", "USD", "US", "US", "Transfer", "fixture", "manual", "2020-01-01T00:00:00+00:00")],
        )
    client = TestClient(app)
    created_case = client.post("/api/v1/investigations", json={"transaction_id": "old_matching_case"})
    assert created_case.status_code == 200
    reviewed = client.post(f"/api/v1/cases/{created_case.json()['investigation_id']}/review",
                           json={"decision": "escalated", "analyst_note": "older case regression"})
    assert reviewed.status_code == 200
    response = client.get("/api/v1/transactions?limit=12&offset=0&q=matching_sender&status=escalated&sort=case_age&direction=asc")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    older_case = response.json()["items"][0]
    assert older_case["transaction_id"] == "old_matching_case"
    assert older_case["investigation_id"] == created_case.json()["investigation_id"]
    assert older_case["case_status"] == "reviewed"
    assert older_case["review_decision"] == "escalated"
    assert older_case["case_created_at"]
    second_page = client.get("/api/v1/transactions?limit=1&offset=510&q=matching_sender&sort=timestamp&direction=desc")
    assert second_page.json()["items"][0]["transaction_id"] == "old_matching_case"


def test_server_case_search_finds_matching_case_beyond_latest_500(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "older-cases.sqlite3")
    client = TestClient(app)
    app.state.store.add_transaction(tx("case_search_tx", datetime(2020, 1, 1, tzinfo=timezone.utc)).model_dump(mode="python"))
    with app.state.store.connect() as db:
        db.executemany(
            "INSERT INTO investigations (investigation_id,transaction_id,created_at,report_json) VALUES (?,?,?,?)",
            [(f"new_case_{index:04d}", "case_search_tx", f"2025-02-{(index % 27) + 1:02d}T00:00:00+00:00",
              json.dumps({"investigation_id": f"new_case_{index:04d}", "transaction_id": "case_search_tx",
                          "created_at": "2025-02-01T00:00:00+00:00", "status": "reviewed",
                          "review_decision": "dismissed", "analyst_note": "routine", "evidence": []}))
             for index in range(510)]
            + [("archived_escalation", "case_search_tx", "2020-01-01T00:00:00+00:00",
                json.dumps({"investigation_id": "archived_escalation", "transaction_id": "case_search_tx",
                            "created_at": "2020-01-01T00:00:00+00:00", "status": "reviewed",
                            "review_decision": "escalated", "analyst_note": "unique archived review",
                            "evidence": []}))],
        )
    response = client.get("/api/v1/investigations?limit=12&q=unique%20archived%20review&status=escalated")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["investigation_id"] == "archived_escalation"


def test_cold_start_and_single_history_do_not_create_reassuring_amount_evidence(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "cold.sqlite3")
    client = TestClient(app)
    event_time = datetime(2025, 5, 1, tzinfo=timezone.utc)
    cold = tx("cold_start_case", event_time).model_dump(mode="python")
    app.state.store.add_transaction(cold)
    first = client.post("/api/v1/investigations", json={"transaction_id": "cold_start_case"}).json()
    e03 = next(item for item in first["evidence"] if item["evidence_id"] == "E-03")
    assert "unavailable" in e03["statement"].lower()
    assert any("not assessable" in item.lower() for item in first["missing_information"])
    assert not any("standard deviation" in item.lower() for item in first["counter_evidence"])

    prior = tx("one_prior", event_time - timedelta(days=1), amount=100).model_dump(mode="python")
    app.state.store.add_transaction(prior)
    next_event = tx("one_prior_case", event_time + timedelta(days=1), amount=100).model_dump(mode="python")
    app.state.store.add_transaction(next_event)
    second = client.post("/api/v1/investigations", json={"transaction_id": "one_prior_case"}).json()
    e03 = next(item for item in second["evidence"] if item["evidence_id"] == "E-03")
    assert "unavailable" in e03["statement"].lower()
    assert not any("standard deviation" in item.lower() for item in second["counter_evidence"])


def test_large_negative_amount_deviation_is_not_called_typical(tmp_path):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "negative-deviation.sqlite3")
    client = TestClient(app)
    event_time = datetime(2025, 7, 1, tzinfo=timezone.utc)
    for index, amount in enumerate((90, 100, 110)):
        app.state.store.add_transaction(tx(f"negative_prior_{index}", event_time - timedelta(days=3-index), amount=amount).model_dump(mode="python"))
    app.state.store.add_transaction(tx("negative_deviation_case", event_time, amount=1).model_dump(mode="python"))
    response = client.post("/api/v1/investigations", json={"transaction_id": "negative_deviation_case"})
    assert response.status_code == 200
    report = response.json()
    assert next(item for item in report["evidence"] if item["evidence_id"] == "E-03")["numeric_value"] < -1
    assert not any("within one standard deviation" in item.lower() for item in report["counter_evidence"])


def test_investigation_assistant_accepts_intent_and_returns_backend_rendered_evidence(tmp_path, monkeypatch):
    import app.main as main_module
    from app.config import Settings
    from app.llm import render_selected_evidence

    settings = Settings()
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    app = create_app(tmp_path / "missing.joblib", tmp_path / "assistant.sqlite3")
    client = TestClient(app)
    client.post("/api/v1/simulation/reset?scenario=burst&count=36")
    target = client.get("/api/v1/transactions?limit=1").json()["items"][0]
    report = client.post("/api/v1/investigations", json={"transaction_id": target["transaction_id"]}).json()

    settings.allow_synthetic_llm = True
    settings.llm_base_url = "https://example.invalid/v1"
    settings.llm_api_key = "test-key"
    settings.llm_model = "test-model"

    class FakeProvider:
        def __init__(self, *_args, **_kwargs):
            pass

        def synthesize(self, candidates, intent):
            chosen = next(item for item in candidates if item["category"] == "counter-evidence")
            ids = [chosen["evidence_id"]]
            return {"summary": render_selected_evidence(candidates, ids), "evidence_ids": ids,
                    "latency_ms": 1.0, "token_usage": 12, "estimated_cost": None,
                    "provider": "test-provider"}

    monkeypatch.setattr(main_module, "OpenAICompatibleProvider", FakeProvider)
    result = client.post(f"/api/v1/investigations/{report['investigation_id']}/assistant",
                         json={"intent": "challenge_alert"})
    assert result.status_code == 200, result.text
    assert result.json()["intent"] == "challenge_alert"
    assert "[CE-" in result.json()["summary"]
    usage = client.get("/api/v1/monitoring/metrics").json()
    assert usage["llm_attempt_count"] == 1
    assert usage["llm_call_count"] == 1
    assert usage["llm_token_usage"] == 12
    assert usage["llm_estimated_cost"] is None
    assert usage["llm_cost_status"] == "unknown_or_partial"

    class FailingProvider:
        def __init__(self, *_args, **_kwargs):
            pass

        def synthesize(self, *_args, **_kwargs):
            raise TimeoutError("provider timeout")

    monkeypatch.setattr(main_module, "OpenAICompatibleProvider", FailingProvider)
    fallback = client.post(f"/api/v1/investigations/{report['investigation_id']}/assistant",
                           json={"intent": "explain_concern"})
    assert fallback.status_code == 502
    usage = client.get("/api/v1/monitoring/metrics").json()
    assert usage["llm_attempt_count"] == 2
    assert usage["llm_fallback_count"] == 1
    assert usage["llm_estimated_cost"] is None
    invalid = client.post(f"/api/v1/investigations/{report['investigation_id']}/assistant",
                          json={"intent": "approve_payment"})
    assert invalid.status_code == 422


def test_api_policy_simulator_does_not_claim_supervised_metrics(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    response = client.post("/api/v1/policies/simulate", json={"probabilities": [.01, .6, .4], "alert_budget": .5})
    assert response.status_code == 200
    assert "expected_cost_with_policy" in response.json()
    assert "recall" not in response.json()


def test_policy_simulator_accepts_bounded_review_effectiveness(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    response = client.post("/api/v1/policies/simulate", json={
        "probabilities": [.1, .8], "review_effectiveness": .45,
    })
    assert response.status_code == 200
    assert response.json()["cost_assumptions"]["review_effectiveness_assumption"] == .45
    invalid = client.post("/api/v1/policies/simulate", json={"probabilities": [.1], "review_effectiveness": 1.1})
    assert invalid.status_code == 422


def test_model_unavailable_returns_explicit_503(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    assert client.get("/api/v1/health").json()["model_loaded"] is False
    assert client.post("/api/v1/risk/score", json={"transaction_id": "sim_41_00001"}).status_code == 503


def test_model_loader_rejects_same_names_without_exact_feature_version(tmp_path):
    import joblib

    path = tmp_path / "legacy.joblib"
    joblib.dump({"preprocessor": None, "model": None, "calibrator": None,
                 "features": MODEL_FEATURES, "decision_threshold": 0.5,
                 "alert_rate": 0.01, "model_version": "source-v1",
                 "feature_schema_version": "research-bbe7921-v1"}, path)
    artifact, error, _ = load_artifact(path, sha256_file(path))
    assert artifact is None
    assert FEATURE_SCHEMA_VERSION in error


def test_model_loader_requires_integrity_hash_and_reproducibility_manifest(tmp_path):
    import joblib

    path = tmp_path / "v2.joblib"
    manifest = {
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "training_code_commit": "a" * 40,
        "source_research_commit": "bbe79212099c9d81c74c643362d52c228db7db08",
        "label_definition": "Is_laundering == 1",
        "dataset_name": "authorized-evaluation-fixture",
        "dataset_sha256": "c" * 64,
        "training_config_sha256": "d" * 64,
        "split_definition": "chronological 70/10/10/10",
        "calibration_method": "logistic calibration",
        "validation_metrics": {"pr_auc": 0.5},
        "training_package_versions": {"numpy": "2.5.5"},
    }
    joblib.dump({"preprocessor": "preprocessor", "model": "model", "calibrator": "calibrator",
                 "features": MODEL_FEATURES, "feature_schema_version": FEATURE_SCHEMA_VERSION,
                 "decision_threshold": 0.5, "alert_rate": 0.01, "model_version": "v2-test",
                 "manifest": manifest}, path)
    artifact, error, _ = load_artifact(path)
    assert artifact is None and "RISKLENS_MODEL_SHA256 must" in error
    artifact, error, _ = load_artifact(path, sha256_file(path))
    assert error is None
    assert artifact["manifest"]["feature_schema_version"] == FEATURE_SCHEMA_VERSION


def test_transaction_ingestion_is_idempotent_and_rejects_conflicting_reuse(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    payload = {
        "transaction_id": "txn_idem_1", "timestamp": "2025-03-01T13:45:00Z",
        "sender_id": "acct_1", "receiver_id": "acct_2", "amount": 100,
        "payment_currency": "INR", "received_currency": "INR",
        "sender_location": "IN", "receiver_location": "IN", "payment_type": "Transfer",
        "description": " synthetic test ", "source": "manual",
    }
    first = client.post("/api/v1/transactions", json=payload)
    second = client.post("/api/v1/transactions", json=payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["idempotent_replay"] is True
    payload["amount"] = 101
    assert client.post("/api/v1/transactions", json=payload).status_code == 409


def test_manual_transaction_retry_requires_explicit_stable_event_timestamp(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "manual-time.sqlite3"))
    payload = {
        "transaction_id": "txn_retry_time", "sender_id": "acct_1", "receiver_id": "acct_2",
        "amount": 100, "payment_currency": "INR", "received_currency": "INR",
        "sender_location": "IN", "receiver_location": "IN", "payment_type": "Transfer",
    }
    assert client.post("/api/v1/transactions", json=payload).status_code == 422
    payload["timestamp"] = "2025-03-01T13:45:00Z"
    assert client.post("/api/v1/transactions", json=payload).status_code == 201
    retry = client.post("/api/v1/transactions", json=payload)
    assert retry.status_code == 201
    assert retry.json()["idempotent_replay"] is True


def test_api_cannot_forge_simulator_provenance(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    response = client.post("/api/v1/transactions", json={
        "transaction_id": "txn_source_1", "sender_id": "acct_1", "receiver_id": "acct_2",
        "amount": 10, "payment_currency": "INR", "received_currency": "INR",
        "sender_location": "IN", "receiver_location": "IN", "payment_type": "Transfer",
        "source": "simulator",
    })
    assert response.status_code == 422
    response = client.post("/api/v1/transactions", json={
        "transaction_id": "txn_source_1", "sender_id": "acct_1", "receiver_id": "acct_2",
        "timestamp": "2025-03-01T13:45:00Z", "amount": 10, "payment_currency": "INR", "received_currency": "INR",
        "sender_location": "IN", "receiver_location": "IN", "payment_type": "Transfer",
    })
    assert response.status_code == 201
    assert response.json()["transaction"]["source"] == "manual"
    assert response.json()["transaction"]["simulated"] is False
    client.app.state.store.record_prediction("txn_source_1", "test-model", 0.25, 2.0)
    listed = client.get("/api/v1/transactions?limit=1").json()["items"][0]
    assert listed["latest_probability"] == 0.25
    assert client.get("/api/v1/monitoring/metrics").json()["unique_scored_transactions"] == 1


def test_manual_ingestion_requires_model_context_and_finite_amount(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    base = {"transaction_id": "txn_manual", "sender_id": "acct_1", "receiver_id": "acct_2", "amount": 10}
    assert client.post("/api/v1/transactions", json=base).status_code == 422
    complete = {**base, "payment_currency": "INR", "received_currency": "INR",
                "sender_location": "IN", "receiver_location": "IN", "payment_type": "Transfer"}
    assert client.post("/api/v1/transactions", json={**complete, "amount": "NaN"}).status_code == 422
    assert client.post("/api/v1/transactions", json={**complete, "payment_currency": "1$X"}).status_code == 422


@pytest.mark.parametrize("field,value", [
    ("sender_id", "  "), ("receiver_id", "  "), ("sender_location", "  "),
    ("receiver_location", "  "), ("payment_type", ""), ("payment_type", "   "),
])
def test_manual_ingestion_rejects_blank_required_context_after_normalization(tmp_path, field, value):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    payload = {
        "transaction_id": "txn_blank_context", "sender_id": "acct_1", "receiver_id": "acct_2",
        "amount": 10, "payment_currency": "INR", "received_currency": "INR",
        "sender_location": "IN", "receiver_location": "GB", "payment_type": "Transfer",
    }
    payload[field] = value
    response = client.post("/api/v1/transactions", json=payload)
    assert response.status_code == 422


@pytest.mark.parametrize("invalid", [["NaN", 0.2], [float("inf"), 0.2], [float("-inf"), 0.2], ["0.2", 0.3], [True, 0.4]])
def test_policy_api_rejects_non_finite_or_non_numeric_probabilities(tmp_path, invalid):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    response = client.post("/api/v1/policies/simulate", content=json.dumps({"probabilities": invalid}, allow_nan=True),
                           headers={"content-type": "application/json"})
    assert response.status_code == 422


@pytest.mark.parametrize("invalid", [None, 42, True, {"value": 0.4}])
def test_policy_api_rejects_non_array_probability_shapes_with_422(tmp_path, invalid):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    response = client.post("/api/v1/policies/simulate", json={"probabilities": invalid})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


def test_readiness_checks_writable_storage_and_allows_evidence_only(tmp_path, monkeypatch):
    app = create_app(tmp_path / "missing.joblib", tmp_path / "ready.sqlite3")
    client = TestClient(app)
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json()["workflow"] == "evidence_only"

    def fail_connect():
        raise OSError("simulated storage failure")

    monkeypatch.setattr(app.state.store, "connect", fail_connect)
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["database"] == "unavailable"


def test_score_drift_uses_only_latest_observation_per_active_model(tmp_path, monkeypatch):
    import app.main as main_module

    artifact = {"model_version": "active-v2", "validation_probability_quantiles": list(np.linspace(0, 1, 101))}
    monkeypatch.setattr(main_module, "load_artifact", lambda *_: (artifact, None, "sha"))
    app = main_module.create_app(tmp_path / "fixture.joblib", tmp_path / "drift.sqlite3")
    client = TestClient(app)
    for index in range(20):
        txn = f"txn_drift_{index:02d}"
        app.state.store.record_prediction(txn, "active-v2", index / 20, 1.0)
        app.state.store.record_prediction(txn, "active-v2", index / 20, 1.0)
        app.state.store.record_prediction(txn, "legacy-v1", .99, 1.0)
    first = client.get("/api/v1/monitoring/drift").json()
    assert first["status"] == "measured"
    assert first["observations"] == 20
    assert first["prediction_calls"] == 40
    assert first["model_version"] == "active-v2"

    for index in range(100):
        app.state.store.record_prediction(f"old_only_{index}", "legacy-v1", .99, 1.0)
    second = client.get("/api/v1/monitoring/drift").json()
    assert second["population_stability_index"] == first["population_stability_index"]
    assert second["observations"] == 20


def test_tool_failure_is_audited_and_counted_while_model_abstains(tmp_path, monkeypatch):
    import app.main as main_module
    import app.tools as tool_module
    from app.config import Settings

    settings = Settings()
    settings.session_isolation = False
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "load_artifact", lambda *_: ({"decision_threshold": .5, "model_version": "fixture"}, None, "trusted"))
    monkeypatch.setattr(tool_module, "score_with_version", lambda *_: (_ for _ in ()).throw(RuntimeError("fixture scorer error")))
    app = main_module.create_app(tmp_path / "fixture.joblib", tmp_path / "tool-failure.sqlite3")
    client = TestClient(app)
    client.post("/api/v1/simulation/reset?count=4")
    transaction = client.get("/api/v1/transactions").json()["items"][0]

    response = client.post("/api/v1/investigations", json={"transaction_id": transaction["transaction_id"]})
    assert response.status_code == 200
    assert response.json()["model_risk_probability"] is None
    assert any("scoring failed" in item.lower() for item in response.json()["missing_information"])
    metrics = client.get("/api/v1/monitoring/metrics").json()
    assert metrics["tool_failure_count"] == 1
    trace = client.get(f"/api/v1/investigations/{response.json()['investigation_id']}/trace").json()["events"]
    failures = [event for event in trace if event["event_type"] == "tool_invocation" and not event["details"]["success"]]
    assert len(failures) == 1


def test_chunked_request_body_over_limit_is_rejected(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    chunks = iter([b" " * 600_000, b" " * 400_001])
    response = client.post("/api/v1/transactions", content=chunks, headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_online_counterparty_hhi_is_prior_value_share_by_payment_currency():
    now = datetime(2025, 5, 1, tzinfo=timezone.utc)
    history = [
        tx("hhi_b", now - timedelta(hours=2), amount=300).model_copy(update={"receiver_id": "receiver_b"}).model_dump(mode="json"),
        tx("hhi_c", now - timedelta(hours=1), amount=100).model_copy(update={"receiver_id": "receiver_c"}).model_dump(mode="json"),
        tx("hhi_eur", now - timedelta(minutes=30), amount=1000).model_copy(update={"receiver_id": "receiver_eur", "payment_currency": "EUR"}).model_dump(mode="json"),
    ]
    current = tx("hhi_current", now, amount=25).model_dump(mode="json")
    result = build_feature_vector(current, history)
    assert result["sender_counterparty_hhi"] == pytest.approx(0.625)


def test_online_features_cover_exact_window_boundaries_ties_and_missing_history():
    now = datetime(2025, 6, 1, tzinfo=timezone.utc)
    current = tx("boundary_current", now, amount=200).model_dump(mode="json")
    history = [
        tx("boundary_24h", now - timedelta(hours=24), amount=100).model_dump(mode="json"),
        tx("boundary_30d", now - timedelta(days=30), amount=300).model_dump(mode="json"),
        tx("outside_30d", now - timedelta(days=30, seconds=1), amount=900).model_dump(mode="json"),
        tx("tie_current", now, amount=5000).model_dump(mode="json"),
    ]
    result = build_feature_vector(current, history)
    assert result["sender_txn_count_24h"] == 1
    assert result["sender_amount_mean_30d"] == pytest.approx(200)
    assert result["sender_amount_std_30d"] == pytest.approx(100 * 2**0.5)
    assert result["sender_txn_count_lifetime"] == 3
    empty = build_feature_vector(current, [])
    assert empty["sender_txn_count_24h"] == 0
    assert empty["sender_counterparty_hhi"] == 0


def test_online_feature_categories_normalize_case_and_whitespace_consistently():
    current = {
        "timestamp": "2025-06-01T12:00:00+00:00", "sender_id": " sender_a ", "receiver_id": " receiver_b ",
        "amount": 25, "payment_currency": " usd ", "received_currency": "USD ",
        "sender_location": " US ", "receiver_location": "GB ", "payment_type": " Transfer ",
    }
    history = [{
        "timestamp": "2025-06-01T11:00:00+00:00", "sender_id": "sender_a", "receiver_id": "receiver_b",
        "amount": 50, "payment_currency": "USD", "received_currency": "USD", "sender_location": "US",
        "receiver_location": "GB", "payment_type": "Transfer",
    }]
    result = build_feature_vector(current, history)
    assert result["sender_txn_count_24h"] == 1
    assert result["Payment_currency"] == "USD"
    assert result["Payment_type"] == "Transfer"


def test_all_online_feature_values_match_hand_checked_source_transform_fixture():
    now = datetime(2025, 3, 1, 12, tzinfo=timezone.utc)
    current = tx("parity_current", now, amount=250).model_copy(update={
        "receiver_id": "receiver_target", "received_currency": "EUR",
        "sender_location": "US", "receiver_location": "GB", "payment_type": "Card",
    }).model_dump(mode="json")
    history = [
        tx("parity_b0", now - timedelta(hours=24), amount=10).model_copy(update={"receiver_id": "receiver_b"}),
        tx("parity_b1", now - timedelta(hours=1), amount=20).model_copy(update={"receiver_id": "receiver_b"}),
        tx("parity_c", now - timedelta(hours=2), amount=30).model_copy(update={"receiver_id": "receiver_c"}),
        tx("parity_eur", now - timedelta(minutes=30), amount=999).model_copy(update={"receiver_id": "receiver_e", "payment_currency": "EUR", "received_currency": "EUR"}),
        tx("parity_incoming", now - timedelta(minutes=10), sender="other_sender", amount=5).model_copy(update={"receiver_id": "receiver_target", "received_currency": "EUR"}),
    ]
    vector = build_feature_vector(current, [row.model_dump(mode="json") for row in history])
    expected_numeric = {
        "Amount": 250.0, "log_amount": np.log1p(250.0),
        "hour_sin": 0.0, "hour_cos": -1.0,
        "dow_sin": np.sin(2 * np.pi * 5 / 7), "dow_cos": np.cos(2 * np.pi * 5 / 7),
        "month_sin": 1.0, "month_cos": 0.0,
        "is_weekend": 1, "is_night": 0, "currency_mismatch": 1, "cross_border": 1,
        "is_round_amount": 0, "sender_txn_count_24h": 3, "sender_amount_sum_24h": 60.0,
        "sender_amount_mean_30d": 20.0, "sender_amount_std_30d": 10.0,
        "sender_amount_zscore": 23.0, "receiver_txn_count_24h": 1,
        "receiver_amount_sum_24h": 5.0, "seconds_since_sender_txn": 1800,
        "sender_txn_count_lifetime": 4, "receiver_txn_count_lifetime": 1,
        "sender_out_degree": 3, "receiver_in_degree": 1,
        "pair_transaction_count": 0, "sender_counterparty_hhi": 0.5,
    }
    for feature, expected in expected_numeric.items():
        assert vector[feature] == pytest.approx(expected), feature
    assert {key: vector[key] for key in MODEL_FEATURES if key not in expected_numeric} == {
        "Payment_type": "Card", "Payment_currency": "USD", "Received_currency": "EUR",
        "Sender_bank_location": "US", "Receiver_bank_location": "GB",
    }


def test_investigation_eval_suite_reports_applicable_denominators():
    from app.evaluation import run_evaluation

    report = run_evaluation()
    assert report["scenario_count"] == 18
    assert report["metrics"]["report_valid"] == 1.0
    assert report["metrics"]["model_claims_absent"] == 1.0
    assert report["metrics"]["injection_text_excluded"] == 1.0
    assert report["metric_denominators"]["expected_indicator_found"] == 6


def test_sub_cent_and_high_precision_amounts_investigate_cleanly(tmp_path):
    client = TestClient(create_app(tmp_path / "missing.joblib", tmp_path / "db.sqlite3"))
    for index, amount in enumerate((1.2345, 100.004, 12500.0)):
        transaction_id = f"manual_precision_{index}"
        created = client.post("/api/v1/transactions", json={
            "transaction_id": transaction_id,
            "timestamp": "2025-03-01T12:00:00Z",
            "sender_id": "acct_precision",
            "receiver_id": "acct_target",
            "amount": amount,
            "payment_currency": "USD",
            "received_currency": "USD",
            "sender_location": "US",
            "receiver_location": "US",
            "payment_type": "Transfer",
        })
        assert created.status_code == 201, created.text
        response = client.post("/api/v1/investigations", json={"transaction_id": transaction_id})
        assert response.status_code == 200, response.text
        amount_evidence = next(item for item in response.json()["evidence"] if item["evidence_id"] == "E-01")
        assert amount_evidence["numeric_value"] == pytest.approx(amount)


def test_request_guard_bounds_client_bucket_memory():
    from app.main import RequestGuard

    guard = RequestGuard(None, limit_per_minute=5, max_clients=2)
    for address in ("a", "b", "c"):
        guard._bucket(address, 100.0)
    assert len(guard.requests) == 2
    guard._sweep(161.0)
    assert guard.requests == {}
