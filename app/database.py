import hashlib
import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.simulator import Simulator

ACTIVE_SESSION_ID: ContextVar[str | None] = ContextVar("risklens_session_id", default=None)


class SimulationPausedError(RuntimeError):
    """Raised when a step is requested while a workspace's stream is paused."""


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or get_settings().database_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized_paths: set[Path] = set()
        self._initialize()

    def session_path(self, session_id: str) -> Path:
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        return self.path.parent / "sessions" / f"{digest}.sqlite3"

    @staticmethod
    @contextmanager
    def base_scope():
        token = ACTIVE_SESSION_ID.set(None)
        try:
            yield
        finally:
            ACTIVE_SESSION_ID.reset(token)

    def prune_expired_sessions(self, max_age_seconds: int = 30 * 24 * 60 * 60,
                               max_sessions: int = 500, preserve_session_id: str | None = None,
                               protected_session_ids: set[str] | None = None) -> list[str]:
        directory = self.path.parent / "sessions"
        if not directory.exists():
            return []
        cutoff = datetime.now(timezone.utc).timestamp() - max_age_seconds
        removed_ids: list[str] = []
        preserve = self.session_path(preserve_session_id) if preserve_session_id else None
        protected = {self.session_path(item) for item in (protected_session_ids or set())}
        if preserve is not None:
            protected.add(preserve)

        def discard(candidate: Path) -> None:
            candidate.unlink(missing_ok=True)
            candidate.with_name(candidate.name + "-wal").unlink(missing_ok=True)
            candidate.with_name(candidate.name + "-shm").unlink(missing_ok=True)
            self._initialized_paths.discard(candidate)
            removed_ids.append(candidate.stem)

        files = list(directory.glob("*.sqlite3"))
        for candidate in files:
            try:
                if candidate not in protected and candidate.stat().st_mtime < cutoff:
                    discard(candidate)
            except OSError:
                continue
        files = sorted(directory.glob("*.sqlite3"), key=lambda item: item.stat().st_mtime)
        while len(files) > max_sessions:
            candidate = next((item for item in files if item not in protected), None)
            if candidate is None:
                break
            try:
                discard(candidate)
                files.remove(candidate)
            except OSError:
                break
        return removed_ids

    def connect(self) -> sqlite3.Connection:
        session_id = ACTIVE_SESSION_ID.get()
        target = self.session_path(session_id) if session_id else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        was_missing = not target.exists()
        db = sqlite3.connect(target, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if was_missing or target not in self._initialized_paths:
            self._initialize_connection(db)
            self._initialized_paths.add(target)
        return db

    def _initialize(self) -> None:
        with self.connect():
            pass

    def _initialize_connection(self, db: sqlite3.Connection) -> None:
        db.executescript("""
                CREATE TABLE IF NOT EXISTS transactions (
                    transaction_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, sender_id TEXT NOT NULL,
                    receiver_id TEXT NOT NULL, amount REAL NOT NULL CHECK(amount > 0),
                    payment_currency TEXT NOT NULL, received_currency TEXT NOT NULL,
                    sender_location TEXT NOT NULL, receiver_location TEXT NOT NULL,
                    payment_type TEXT NOT NULL, description TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_transactions_sender_time ON transactions(sender_id, timestamp);
                CREATE INDEX IF NOT EXISTS ix_transactions_receiver_time ON transactions(receiver_id, timestamp);
                CREATE TABLE IF NOT EXISTS investigations (
                    investigation_id TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL REFERENCES transactions(transaction_id),
                    created_at TEXT NOT NULL, report_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_investigations_transaction ON investigations(transaction_id, created_at);
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, investigation_id TEXT,
                    transaction_id TEXT, event_type TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_audit_events_created_at ON audit_events(created_at);
                CREATE TABLE IF NOT EXISTS predictions (
                    prediction_id INTEGER PRIMARY KEY AUTOINCREMENT, transaction_id TEXT NOT NULL,
                    model_version TEXT NOT NULL, probability REAL NOT NULL, inference_ms REAL NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_predictions_transaction ON predictions(transaction_id, prediction_id);
                CREATE TABLE IF NOT EXISTS request_observations (
                    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    route TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    duration_ms REAL NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_request_observations_created_at ON request_observations(created_at);
                CREATE TABLE IF NOT EXISTS simulator_state (
                    state_key TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS razorpay_events (
                    provider_event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    payment_id TEXT NOT NULL,
                    order_id TEXT,
                    amount_subunits INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    payment_method TEXT,
                    payment_status TEXT NOT NULL,
                    event_created_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    processing_outcome TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE INDEX IF NOT EXISTS ix_razorpay_events_payment ON razorpay_events(payment_id, event_created_at);
                CREATE INDEX IF NOT EXISTS ix_razorpay_events_received ON razorpay_events(received_at);
                CREATE TABLE IF NOT EXISTS razorpay_deliveries (
                    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_event_id TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    outcome TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_razorpay_deliveries_event ON razorpay_deliveries(provider_event_id);
                CREATE INDEX IF NOT EXISTS ix_razorpay_deliveries_received ON razorpay_deliveries(received_at);
                CREATE TABLE IF NOT EXISTS razorpay_payments (
                    payment_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    amount_subunits INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    payment_method TEXT,
                    payment_status TEXT NOT NULL,
                    latest_event_created_at TEXT NOT NULL,
                    latest_received_at TEXT NOT NULL,
                    latest_provider_event_id TEXT NOT NULL DEFAULT '',
                    event_count INTEGER NOT NULL
                );
        """)
        event_columns = {row[1] for row in db.execute("PRAGMA table_info(razorpay_events)")}
        if "processing_outcome" not in event_columns:
            db.execute("ALTER TABLE razorpay_events ADD COLUMN processing_outcome TEXT NOT NULL DEFAULT 'pending'")
        payment_columns = {row[1] for row in db.execute("PRAGMA table_info(razorpay_payments)")}
        if "latest_provider_event_id" not in payment_columns:
            db.execute("ALTER TABLE razorpay_payments ADD COLUMN latest_provider_event_id TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _iso(value: datetime | None = None) -> str:
        return (value or datetime.now(timezone.utc)).isoformat()

    @staticmethod
    def _retention_cutoff(days: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    @staticmethod
    def _prune_audit(db: sqlite3.Connection) -> None:
        cutoff = Store._retention_cutoff(get_settings().audit_retention_days)
        db.execute("DELETE FROM audit_events WHERE created_at < ?", (cutoff,))

    @staticmethod
    def _simulator_state_key() -> str:
        session_id = ACTIVE_SESSION_ID.get()
        return hashlib.sha256(session_id.encode()).hexdigest() if session_id else "default"

    def _load_simulator(self, db: sqlite3.Connection, seed: int) -> Simulator:
        row = db.execute("SELECT state_json FROM simulator_state WHERE state_key=?",
                         (self._simulator_state_key(),)).fetchone()
        if row is None:
            return Simulator(seed)
        return Simulator.from_snapshot(json.loads(row[0]), default_seed=seed)

    def _save_simulator(self, db: sqlite3.Connection, simulator: Simulator) -> None:
        db.execute("""INSERT INTO simulator_state (state_key,state_json,updated_at) VALUES (?,?,?)
            ON CONFLICT(state_key) DO UPDATE SET state_json=excluded.state_json,updated_at=excluded.updated_at""",
                   (self._simulator_state_key(), json.dumps(simulator.snapshot()), self._iso()))

    @staticmethod
    def _insert_simulated_transaction(db: sqlite3.Connection, record: dict[str, Any]) -> dict[str, Any]:
        row = dict(record)
        timestamp = row["timestamp"]
        row["timestamp"] = timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp
        row["created_at"] = Store._iso()
        db.execute("""INSERT INTO transactions (transaction_id,timestamp,sender_id,receiver_id,amount,
            payment_currency,received_currency,sender_location,receiver_location,payment_type,description,source,created_at)
            VALUES (:transaction_id,:timestamp,:sender_id,:receiver_id,:amount,:payment_currency,:received_currency,
            :sender_location,:receiver_location,:payment_type,:description,:source,:created_at)""", row)
        return row

    def simulation_status(self, seed: int) -> dict[str, Any]:
        with self.connect() as db:
            return self._load_simulator(db, seed).status()

    def set_simulation_running(self, seed: int, running: bool) -> dict[str, Any]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            simulator = self._load_simulator(db, seed)
            status = simulator.start() if running else simulator.pause()
            self._save_simulator(db, simulator)
            return status

    def reset_simulation(self, seed: int, scenario: str, count: int) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old_ids = [row[0] for row in db.execute("SELECT transaction_id FROM transactions WHERE source='simulator'")]
            if old_ids:
                marks = ",".join("?" for _ in old_ids)
                db.execute(f"DELETE FROM investigations WHERE transaction_id IN ({marks})", old_ids)
                db.execute(f"DELETE FROM predictions WHERE transaction_id IN ({marks})", old_ids)
                db.execute(f"DELETE FROM transactions WHERE transaction_id IN ({marks})", old_ids)
            simulator = Simulator(seed)
            records = simulator.reset(scenario, count)
            inserted = [self._insert_simulated_transaction(db, row.model_dump(mode="python")) for row in records]
            self._save_simulator(db, simulator)
            db.execute("INSERT INTO audit_events (event_type,details_json,created_at) VALUES (?,?,?)",
                       ("demo_simulation_seeded", json.dumps({"scenario": scenario, "count": len(inserted), "seed": seed,
                                                              "removed": len(old_ids)}), self._iso()))
            self._prune_audit(db)
            return inserted, simulator.status(), len(old_ids)

    def advance_simulation(self, seed: int, count: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            simulator = self._load_simulator(db, seed)
            if not simulator.running:
                raise SimulationPausedError("simulation is paused")
            records = simulator.next_batch(count)
            inserted = [self._insert_simulated_transaction(db, row.model_dump(mode="python")) for row in records]
            self._save_simulator(db, simulator)
            db.execute("INSERT INTO audit_events (event_type,details_json,created_at) VALUES (?,?,?)",
                       ("demo_simulation_step", json.dumps({"count": len(inserted), "seed": seed}), self._iso()))
            self._prune_audit(db)
            return inserted, simulator.status()

    def add_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        row = dict(payload)
        row["timestamp"] = self._iso(row["timestamp"] if isinstance(row["timestamp"], datetime) else datetime.fromisoformat(row["timestamp"]))
        row["created_at"] = self._iso()
        with self.connect() as db:
            db.execute("""INSERT INTO transactions VALUES (:transaction_id,:timestamp,:sender_id,:receiver_id,:amount,
                :payment_currency,:received_currency,:sender_location,:receiver_location,:payment_type,:description,:source,:created_at)""", row)
        return row

    def get_transaction(self, transaction_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM transactions WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else None

    def transactions_by_ids(self, transaction_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch many transactions in one query, keyed by id, for evidence validation."""
        unique_ids = sorted(set(transaction_ids))
        if not unique_ids:
            return {}
        marks = ",".join("?" for _ in unique_ids)
        with self.connect() as db:
            rows = db.execute(f"SELECT * FROM transactions WHERE transaction_id IN ({marks})", unique_ids).fetchall()
        return {row["transaction_id"]: dict(row) for row in rows}

    def list_transactions(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("""
                SELECT t.*, p.probability AS model_probability, p.model_version AS scored_model_version,
                       p.created_at AS scored_at, i.investigation_id,
                       i.created_at AS case_created_at,
                       json_extract(i.report_json, '$.status') AS case_status,
                       json_extract(i.report_json, '$.review_decision') AS review_decision,
                       json_extract(i.report_json, '$.recommended_action') AS recommended_action,
                       p.probability AS latest_probability
                FROM transactions t
                LEFT JOIN predictions p ON p.prediction_id = (
                    SELECT prediction_id FROM predictions WHERE transaction_id=t.transaction_id
                    ORDER BY prediction_id DESC LIMIT 1
                )
                LEFT JOIN investigations i ON i.investigation_id = (
                    SELECT investigation_id FROM investigations WHERE transaction_id=t.transaction_id
                    ORDER BY created_at DESC, investigation_id DESC LIMIT 1
                )
                ORDER BY t.timestamp DESC, t.transaction_id DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(row) for row in rows]

    def search_transactions(self, limit: int = 100, offset: int = 0, query: str | None = None,
                            status: str = "all", model_band: str = "all", disposition: str = "all",
                            currency: str | None = None, payment_type: str | None = None,
                            sort: str = "timestamp", direction: str = "desc") -> tuple[list[dict[str, Any]], int]:
        """Apply queue search and filters against the full store before stable server-side sorting and paging."""
        predicates: list[str] = []
        params: list[Any] = []
        if query and query.strip():
            pattern = f"%{query.strip()}%"
            predicates.append("(t.transaction_id LIKE ? OR t.sender_id LIKE ? OR t.receiver_id LIKE ? OR t.payment_type LIKE ?)")
            params.extend((pattern, pattern, pattern, pattern))
        status_predicates = {
            "uninvestigated": "i.investigation_id IS NULL",
            "open": "json_extract(i.report_json, '$.status')='open'",
            "reviewed": "json_extract(i.report_json, '$.status')='reviewed'",
            "escalated": "json_extract(i.report_json, '$.review_decision')='escalated'",
            "insufficient_evidence": "json_extract(i.report_json, '$.recommended_action')='insufficient_evidence'",
        }
        if status in status_predicates:
            predicates.append(status_predicates[status])
        disposition_predicates = {
            "unreviewed": "json_extract(i.report_json, '$.review_decision') IS NULL",
            "accepted": "json_extract(i.report_json, '$.review_decision')='accepted'",
            "dismissed": "json_extract(i.report_json, '$.review_decision')='dismissed'",
            "escalated": "json_extract(i.report_json, '$.review_decision')='escalated'",
        }
        if disposition in disposition_predicates:
            predicates.append(disposition_predicates[disposition])
        band_predicates = {
            "unscored": "p.probability IS NULL",
            "low": "p.probability >= 0 AND p.probability < 0.05",
            "medium": "p.probability >= 0.05 AND p.probability < 0.2",
            "high": "p.probability >= 0.2 AND p.probability < 0.5",
            "critical": "p.probability >= 0.5",
        }
        if model_band in band_predicates:
            predicates.append(band_predicates[model_band])
        if currency:
            predicates.append("t.payment_currency=?")
            params.append(currency.upper())
        if payment_type:
            predicates.append("t.payment_type=?")
            params.append(payment_type)
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        joins = """
            FROM transactions t
            LEFT JOIN predictions p ON p.prediction_id=(SELECT prediction_id FROM predictions WHERE transaction_id=t.transaction_id ORDER BY prediction_id DESC LIMIT 1)
            LEFT JOIN investigations i ON i.investigation_id=(SELECT investigation_id FROM investigations WHERE transaction_id=t.transaction_id ORDER BY created_at DESC, investigation_id DESC LIMIT 1)
        """
        order_by = {
            "timestamp": "t.timestamp",
            "amount": "t.amount",
            "risk": "p.probability",
            "case_age": "i.created_at",
            "review_state": "CASE WHEN json_extract(i.report_json, '$.review_decision')='escalated' THEN 3 WHEN json_extract(i.report_json, '$.status')='open' THEN 2 WHEN json_extract(i.report_json, '$.status')='reviewed' THEN 1 ELSE 0 END",
        }[sort]
        order = "ASC" if direction == "asc" else "DESC"
        nulls_last = "(p.probability IS NULL) ASC," if sort == "risk" else "(i.created_at IS NULL) ASC," if sort == "case_age" else ""
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) " + joins + where, params).fetchone()[0]
            rows = db.execute("""
                SELECT t.*, p.probability AS model_probability, p.model_version AS scored_model_version,
                       p.created_at AS scored_at, i.investigation_id,
                       i.created_at AS case_created_at,
                       json_extract(i.report_json, '$.status') AS case_status,
                       json_extract(i.report_json, '$.review_decision') AS review_decision,
                       json_extract(i.report_json, '$.recommended_action') AS recommended_action,
                       p.probability AS latest_probability
            """ + joins + where + f" ORDER BY {nulls_last}{order_by} {order},t.transaction_id ASC LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
        return [dict(row) for row in rows], total

    def transaction_facets(self) -> dict[str, list[str]]:
        with self.connect() as db:
            currencies = [row[0] for row in db.execute("SELECT DISTINCT payment_currency FROM transactions ORDER BY payment_currency")]
            payment_types = [row[0] for row in db.execute("SELECT DISTINCT payment_type FROM transactions ORDER BY payment_type")]
        return {"currencies": currencies, "payment_types": payment_types}

    def transaction_history(self, transaction: dict[str, Any], limit: int) -> tuple[list[dict[str, Any]], int]:
        """Return bounded, strictly earlier activity for either party."""
        before = transaction["timestamp"]
        with self.connect() as db:
            rows = db.execute("""
                SELECT * FROM transactions
                WHERE timestamp < ? AND (sender_id = ? OR receiver_id = ?)
                ORDER BY timestamp DESC, transaction_id DESC LIMIT ?
            """, (before, transaction["sender_id"], transaction["receiver_id"], limit)).fetchall()
            total = db.execute("""
                SELECT COUNT(*) FROM transactions
                WHERE timestamp < ? AND (sender_id = ? OR receiver_id = ?)
            """, (before, transaction["sender_id"], transaction["receiver_id"])).fetchone()[0]
        return [dict(row) for row in rows], total

    def history(self, *, before: str, sender_id: str | None = None, receiver_id: str | None = None) -> list[dict[str, Any]]:
        column, identity = ("sender_id", sender_id) if sender_id is not None else ("receiver_id", receiver_id)
        with self.connect() as db:
            rows = db.execute(f"SELECT * FROM transactions WHERE {column}=? AND timestamp<? ORDER BY timestamp", (identity, before)).fetchall()
        return [dict(row) for row in rows]

    def sender_history_before(self, transaction: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        """Return a bounded, event-time-bounded account history for a known transaction."""
        with self.connect() as db:
            rows = db.execute("""SELECT * FROM transactions
                WHERE sender_id=? AND timestamp<? ORDER BY timestamp DESC, transaction_id DESC LIMIT ?""",
                (transaction["sender_id"], transaction["timestamp"], limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def feature_history(self, transaction: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch only the event's sender and receiver histories using indexed lookups."""
        before = transaction["timestamp"]
        with self.connect() as db:
            sender_rows = db.execute(
                "SELECT * FROM transactions WHERE sender_id=? AND timestamp<? ORDER BY timestamp",
                (transaction["sender_id"], before),
            ).fetchall()
            receiver_rows = db.execute(
                "SELECT * FROM transactions WHERE receiver_id=? AND timestamp<? ORDER BY timestamp",
                (transaction["receiver_id"], before),
            ).fetchall()
        unique = {row["transaction_id"]: dict(row) for row in [*sender_rows, *receiver_rows]}
        return sorted(unique.values(), key=lambda row: row["timestamp"])

    def save_investigation(self, report: dict[str, Any]) -> None:
        created_at = self._iso(datetime.fromisoformat(report["created_at"]) if isinstance(report["created_at"], str) else report["created_at"])
        with self.connect() as db:
            db.execute("INSERT INTO investigations VALUES (?,?,?,?)", (report["investigation_id"], report["transaction_id"], created_at, json.dumps(report)))
        self.audit(report["investigation_id"], report["transaction_id"], "investigation_created", {"status": report["status"], "risk_classification": report["risk_classification"]})

    def get_investigation(self, investigation_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT report_json FROM investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
        return json.loads(row["report_json"]) if row else None

    def list_investigations(self, limit: int = 100, transaction_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as db:
            if transaction_id:
                rows = db.execute("SELECT report_json FROM investigations WHERE transaction_id=? ORDER BY created_at DESC LIMIT ?", (transaction_id, limit)).fetchall()
            else:
                rows = db.execute("SELECT report_json FROM investigations ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(row["report_json"]) for row in rows]

    def count_investigations(self, transaction_id: str | None = None) -> int:
        with self.connect() as db:
            if transaction_id:
                return int(db.execute("SELECT COUNT(*) FROM investigations WHERE transaction_id=?", (transaction_id,)).fetchone()[0])
            return int(db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0])

    def search_investigations(self, limit: int = 100, offset: int = 0, query: str | None = None,
                              status: str = "all", transaction_id: str | None = None) -> tuple[list[dict[str, Any]], int]:
        predicates: list[str] = []
        params: list[Any] = []
        if transaction_id:
            predicates.append("i.transaction_id=?")
            params.append(transaction_id)
        if query and query.strip():
            pattern = f"%{query.strip()}%"
            predicates.append("(i.investigation_id LIKE ? OR i.transaction_id LIKE ? OR t.sender_id LIKE ? OR t.receiver_id LIKE ? OR json_extract(i.report_json,'$.analyst_note') LIKE ?)")
            params.extend((pattern, pattern, pattern, pattern, pattern))
        status_predicates = {
            "open": "json_extract(i.report_json,'$.status')='open'",
            "reviewed": "json_extract(i.report_json,'$.status')='reviewed'",
            "escalated": "json_extract(i.report_json,'$.review_decision')='escalated'",
        }
        if status in status_predicates:
            predicates.append(status_predicates[status])
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        joins = "FROM investigations i JOIN transactions t ON t.transaction_id=i.transaction_id"
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) " + joins + where, params).fetchone()[0]
            rows = db.execute("SELECT i.report_json " + joins + where +
                              " ORDER BY i.created_at DESC,i.investigation_id DESC LIMIT ? OFFSET ?",
                              (*params, limit, offset)).fetchall()
        return [json.loads(row["report_json"]) for row in rows], int(total)

    def investigation_trace(self, investigation_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT event_id,event_type,details_json,created_at FROM audit_events WHERE investigation_id=? ORDER BY event_id", (investigation_id,)).fetchall()
        return [{"event_id": row["event_id"], "event_type": row["event_type"], "details": json.loads(row["details_json"]), "created_at": row["created_at"]} for row in rows]

    def record_review(self, investigation_id: str, decision: str, analyst_note: str) -> dict[str, Any] | None:
        """Commit a disposition, its note, and the audit event together."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT report_json FROM investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
            if row is None:
                return None
            report = json.loads(row["report_json"])
            reviewed_at = self._iso()
            review = {"decision": decision, "analyst_note": analyst_note, "reviewed_at": reviewed_at}
            report.update(status="reviewed", review_decision=decision, analyst_note=analyst_note, reviewed_at=reviewed_at)
            report.setdefault("review_history", []).append(review)
            db.execute("UPDATE investigations SET report_json=? WHERE investigation_id=?", (json.dumps(report), investigation_id))
            db.execute("INSERT INTO audit_events (investigation_id,transaction_id,event_type,details_json,created_at) VALUES (?,?,?,?,?)",
                       (investigation_id, report["transaction_id"], "human_review_recorded", json.dumps(review), reviewed_at))
            self._prune_audit(db)
        return report

    def update_investigation(self, report: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute("UPDATE investigations SET report_json=? WHERE investigation_id=?", (json.dumps(report), report["investigation_id"]))

    def audit(self, investigation_id: str | None, transaction_id: str | None, event_type: str, details: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO audit_events (investigation_id,transaction_id,event_type,details_json,created_at) VALUES (?,?,?,?,?)", (investigation_id, transaction_id, event_type, json.dumps(details), self._iso()))
            self._prune_audit(db)

    def record_prediction(self, transaction_id: str, model_version: str, probability: float, inference_ms: float) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO predictions (transaction_id,model_version,probability,inference_ms,created_at) VALUES (?,?,?,?,?)", (transaction_id, model_version, probability, inference_ms, self._iso()))

    def record_request(self, route: str, status_code: int, duration_ms: float) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO request_observations (route,status_code,duration_ms,created_at) VALUES (?,?,?,?)",
                       (route, status_code, duration_ms, self._iso()))
            cutoff = self._retention_cutoff(get_settings().request_observation_retention_days)
            db.execute("DELETE FROM request_observations WHERE created_at < ?", (cutoff,))

    def accept_razorpay_event(self, event: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        """Atomically deduplicate a verified provider event and advance its payment view."""
        event_created_at = datetime.fromtimestamp(event["event_created_at"], timezone.utc).isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            event_cutoff = self._retention_cutoff(get_settings().razorpay_event_retention_days)
            db.execute("DELETE FROM razorpay_deliveries WHERE received_at < ?", (event_cutoff,))
            db.execute("DELETE FROM razorpay_events WHERE received_at < ?", (event_cutoff,))
            snapshot_cutoff = self._retention_cutoff(get_settings().razorpay_snapshot_retention_days)
            db.execute("DELETE FROM razorpay_payments WHERE latest_received_at < ?", (snapshot_cutoff,))
            previous = db.execute("SELECT * FROM razorpay_events WHERE provider_event_id=?",
                                  (event["provider_event_id"],)).fetchone()
            if previous:
                duplicate_outcome = (
                    "duplicate_delivery" if previous["payload_sha256"] == event["payload_sha256"]
                    else "conflicting_duplicate_event"
                )
                db.execute("INSERT INTO razorpay_deliveries (provider_event_id,received_at,payload_sha256,outcome) VALUES (?,?,?,?)",
                           (event["provider_event_id"], event["received_at"], event["payload_sha256"], duplicate_outcome))
                snapshot = db.execute("SELECT * FROM razorpay_payments WHERE payment_id=?",
                                      (event["payment_id"],)).fetchone()
                return False, ({**dict(snapshot), "_processing_outcome": duplicate_outcome}
                               if snapshot else {"payment_id": event["payment_id"], "_processing_outcome": duplicate_outcome})
            existing = db.execute("SELECT * FROM razorpay_payments WHERE payment_id=?",
                                  (event["payment_id"],)).fetchone()
            outcome = event.get("processing_outcome", "pending")
            if existing and (existing["amount_subunits"] != event["amount_subunits"]
                             or existing["currency"] != event["currency"]
                             or (existing["payment_method"] and event["payment_method"] and existing["payment_method"] != event["payment_method"])
                             or (existing["order_id"] and event["order_id"] and existing["order_id"] != event["order_id"])):
                outcome = "inconsistent_payment_fields"
            db.execute("""INSERT INTO razorpay_events
                (provider_event_id,event_type,payment_id,order_id,amount_subunits,currency,payment_method,
                 payment_status,event_created_at,received_at,payload_sha256,processing_outcome)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (
                event["provider_event_id"], event["event_type"], event["payment_id"], event["order_id"],
                event["amount_subunits"], event["currency"], event["payment_method"], event["payment_status"],
                event_created_at, event["received_at"], event["payload_sha256"], outcome,
            ))
            should_process = outcome == "pending"
            should_advance = existing is None and should_process
            if existing and should_process:
                current_time = datetime.fromisoformat(existing["latest_event_created_at"])
                incoming_time = datetime.fromisoformat(event_created_at)
                current_status = existing["payment_status"]
                incoming_status = event["payment_status"]
                current_rank = {"created": 0, "attempted": 1, "failed": 2, "authorized": 3, "captured": 4}.get(current_status, 0)
                incoming_rank = {"created": 0, "attempted": 1, "failed": 2, "authorized": 3, "captured": 4}.get(incoming_status, 0)
                is_captured_terminal = current_status == "captured" and incoming_status != "captured"
                current_event_id = existing["latest_provider_event_id"] or ""
                should_advance = not is_captured_terminal and (
                    (incoming_time > current_time and incoming_rank >= current_rank)
                    or (incoming_time == current_time and (
                        incoming_rank > current_rank
                        or (incoming_rank == current_rank and event["provider_event_id"] > current_event_id)
                    ))
                )
            if should_advance:
                if existing is None:
                    db.execute("""INSERT INTO razorpay_payments
                        (payment_id,order_id,amount_subunits,currency,payment_method,payment_status,
                         latest_event_created_at,latest_received_at,latest_provider_event_id,event_count)
                        VALUES (?,?,?,?,?,?,?,?,?,1)""", (
                        event["payment_id"], event["order_id"], event["amount_subunits"], event["currency"],
                        event["payment_method"], event["payment_status"], event_created_at,
                        event["received_at"], event["provider_event_id"],
                    ))
                else:
                    db.execute("""UPDATE razorpay_payments SET order_id=?,payment_method=?,payment_status=?,
                        latest_event_created_at=?,latest_received_at=?,latest_provider_event_id=?,event_count=event_count+1
                        WHERE payment_id=?""", (
                        event["order_id"], event["payment_method"], event["payment_status"], event_created_at,
                        event["received_at"], event["provider_event_id"], event["payment_id"],
                    ))
            elif existing and should_process:
                db.execute("UPDATE razorpay_payments SET event_count=event_count+1 WHERE payment_id=?",
                           (event["payment_id"],))
            snapshot = db.execute("SELECT * FROM razorpay_payments WHERE payment_id=?",
                                  (event["payment_id"],)).fetchone()
            final_outcome = outcome if outcome != "pending" else ("processed" if should_advance else "stale_event_ignored")
            db.execute("UPDATE razorpay_events SET processing_outcome=? WHERE provider_event_id=?",
                       (final_outcome, event["provider_event_id"]))
            db.execute("INSERT INTO razorpay_deliveries (provider_event_id,received_at,payload_sha256,outcome) VALUES (?,?,?,?)",
                       (event["provider_event_id"], event["received_at"], event["payload_sha256"], final_outcome))
        return True, ({**dict(snapshot), "_processing_outcome": final_outcome}
                      if snapshot else {"payment_id": event["payment_id"], "_processing_outcome": final_outcome})

    def list_razorpay_payments(self, limit: int = 100, status: str | None = None,
                               currency: str | None = None, method: str | None = None,
                               query: str | None = None) -> tuple[list[dict[str, Any]], int]:
        where, params = [], []
        if status:
            where.append("payment_status=?")
            params.append(status)
        if currency:
            where.append("currency=?")
            params.append(currency.upper())
        if method:
            where.append("payment_method=?")
            params.append(method)
        if query:
            where.append("(payment_id LIKE ? OR order_id LIKE ?)")
            params.extend((f"%{query}%", f"%{query}%"))
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) FROM razorpay_payments" + clause, params).fetchone()[0]
            rows = db.execute("SELECT p.*, (SELECT COUNT(*) FROM razorpay_deliveries d JOIN razorpay_events e ON e.provider_event_id=d.provider_event_id WHERE e.payment_id=p.payment_id) AS delivery_attempt_count FROM razorpay_payments p" + clause +
                              " ORDER BY latest_event_created_at DESC, payment_id DESC LIMIT ?",
                              (*params, limit)).fetchall()
        return [dict(row) for row in rows], total

    def list_razorpay_events(self, payment_id: str | None = None, limit: int = 100,
                             outcome: str | None = None) -> list[dict[str, Any]]:
        predicates, params = [], []
        if payment_id:
            predicates.append("payment_id=?")
            params.append(payment_id)
        if outcome:
            predicates.append("processing_outcome=?")
            params.append(outcome)
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        with self.connect() as db:
            rows = db.execute("""SELECT provider_event_id,event_type,payment_id,order_id,amount_subunits,currency,
                payment_method,payment_status,event_created_at,received_at,processing_outcome FROM razorpay_events"""
                + where + " ORDER BY event_created_at DESC, provider_event_id DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(row) for row in rows]

    def list_razorpay_event_receipts(self, limit: int = 100,
                                     outcome: str | None = None) -> list[dict[str, Any]]:
        predicates = ["d.outcome != 'processed'"]
        params: list[Any] = []
        if outcome:
            predicates.append("d.outcome=?")
            params.append(outcome)
        with self.connect() as db:
            rows = db.execute("""SELECT d.delivery_id,d.provider_event_id,e.event_type,e.payment_id,e.order_id,
                e.amount_subunits,e.currency,e.payment_method,e.payment_status,e.event_created_at,
                d.received_at,d.outcome AS processing_outcome
                FROM razorpay_deliveries d LEFT JOIN razorpay_events e ON e.provider_event_id=d.provider_event_id
                WHERE """ + " AND ".join(predicates)
                + " ORDER BY d.delivery_id DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(row) for row in rows]

    def monitoring_summary(self) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*) AS count, AVG(inference_ms) AS mean_ms, MAX(inference_ms) AS max_ms FROM predictions").fetchone()
            unique_scored = db.execute("SELECT COUNT(DISTINCT transaction_id) FROM predictions").fetchone()[0]
            total = db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            cases = db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0]
            reviewed_cases = db.execute("SELECT COUNT(*) FROM investigations WHERE json_extract(report_json,'$.status')='reviewed'").fetchone()[0]
            open_cases = db.execute("SELECT COUNT(*) FROM investigations WHERE json_extract(report_json,'$.status')='open'").fetchone()[0]
            escalated_cases = db.execute("SELECT COUNT(*) FROM investigations WHERE json_extract(report_json,'$.review_decision')='escalated'").fetchone()[0]
            investigation_latencies = [row[0] for row in db.execute("SELECT CAST(json_extract(report_json,'$.latency_ms') AS REAL) FROM investigations ORDER BY CAST(json_extract(report_json,'$.latency_ms') AS REAL)") if row[0] is not None]
            events = db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
            tool_failures = db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='tool_invocation' AND json_extract(details_json,'$.success')=0").fetchone()[0]
            llm_fallbacks = db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type IN ('llm_fallback','assistant_fallback')").fetchone()[0]
            assistant_stats = db.execute("""SELECT COUNT(*) AS call_count,
                SUM(CASE WHEN json_type(details_json,'$.token_usage') IN ('integer','real') THEN CAST(json_extract(details_json,'$.token_usage') AS INTEGER) ELSE 0 END) AS tokens,
                SUM(CASE WHEN json_type(details_json,'$.token_usage') IN ('integer','real') THEN 1 ELSE 0 END) AS known_token_count,
                SUM(CASE WHEN json_type(details_json,'$.estimated_cost') IN ('integer','real') THEN CAST(json_extract(details_json,'$.estimated_cost') AS REAL) ELSE 0 END) AS known_cost_sum,
                SUM(CASE WHEN json_type(details_json,'$.estimated_cost') IN ('integer','real') THEN 1 ELSE 0 END) AS known_cost_count
                FROM audit_events WHERE event_type='assistant_response'""").fetchone()
            abstentions = db.execute("SELECT COUNT(*) FROM investigations WHERE json_extract(report_json,'$.model_risk_probability') IS NULL").fetchone()[0]
            request_row = db.execute("SELECT COUNT(*) AS count, SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END) AS failures FROM request_observations").fetchone()
            request_latencies = [row[0] for row in db.execute("SELECT duration_ms FROM request_observations WHERE route='/api/v1/investigations' ORDER BY duration_ms")]
        p95_index = min(len(investigation_latencies) - 1, int(len(investigation_latencies) * 0.95)) if investigation_latencies else None
        request_count = request_row["count"]
        request_failures = request_row["failures"] or 0
        full_flow_p95_index = min(len(request_latencies) - 1, int(len(request_latencies) * 0.95)) if request_latencies else None
        full_flow_p50_index = int((len(request_latencies) - 1) * 0.5) if request_latencies else None
        call_count = assistant_stats["call_count"] or 0
        attempt_count = call_count + llm_fallbacks
        token_known = assistant_stats["known_token_count"] or 0
        cost_known = assistant_stats["known_cost_count"] or 0
        return {"predictions_recorded": row["count"], "unique_scored_transactions": unique_scored, "unique_transactions_scored": unique_scored, "transaction_count": total, "investigation_count": cases, "reviewed_case_count": reviewed_cases, "reviewed_cases": reviewed_cases, "open_case_count": open_cases, "open_cases": open_cases, "escalated_cases": escalated_cases, "abstention_count": abstentions, "investigation_latency_p95_ms": investigation_latencies[p95_index] if p95_index is not None else None, "full_flow_investigation_p50_ms": request_latencies[full_flow_p50_index] if full_flow_p50_index is not None else None, "full_flow_investigation_p95_ms": request_latencies[full_flow_p95_index] if full_flow_p95_index is not None else None, "request_count": request_count, "request_failure_count": request_failures, "request_failure_rate": request_failures / request_count if request_count else None, "tool_failure_count": tool_failures, "llm_attempt_count": attempt_count, "llm_call_count": call_count, "llm_fallback_count": llm_fallbacks, "llm_token_usage": assistant_stats["tokens"] if token_known else None, "llm_token_usage_status": "not_measured" if not attempt_count else "measured" if token_known == attempt_count else "partial_or_unknown", "llm_estimated_cost": assistant_stats["known_cost_sum"] if attempt_count and cost_known == attempt_count else None, "llm_cost_status": "not_measured" if not attempt_count else "measured" if cost_known == attempt_count else "unknown_or_partial", "audit_event_count": events, "mean_inference_ms": row["mean_ms"], "max_inference_ms": row["max_ms"], "label_monitoring": "unavailable: no adjudicated outcome labels recorded"}

    def reset_simulated_transactions(self) -> int:
        with self.connect() as db:
            ids = [row[0] for row in db.execute("SELECT transaction_id FROM transactions WHERE source='simulator'")]
            if ids:
                marks = ",".join("?" for _ in ids)
                investigation_ids = [row[0] for row in db.execute(
                    f"SELECT investigation_id FROM investigations WHERE transaction_id IN ({marks})", ids)]
                db.execute(f"DELETE FROM investigations WHERE transaction_id IN ({marks})", ids)
                db.execute(f"DELETE FROM predictions WHERE transaction_id IN ({marks})", ids)
                db.execute(f"DELETE FROM transactions WHERE transaction_id IN ({marks})", ids)
                # Demo resets must also clear the audit trail for the rows they remove,
                # otherwise monitoring counters keep counting deleted cases and tools.
                db.execute(f"DELETE FROM audit_events WHERE transaction_id IN ({marks})", ids)
                if investigation_ids:
                    inv_marks = ",".join("?" for _ in investigation_ids)
                    db.execute(f"DELETE FROM audit_events WHERE investigation_id IN ({inv_marks})", investigation_ids)
        self.audit(None, None, "demo_transactions_reset", {"removed_transactions": len(ids)})
        return len(ids)
