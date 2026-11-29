from datetime import datetime, timezone
from math import isfinite
from typing import Literal
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


class TransactionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_id: str = Field(default_factory=lambda: f"txn_{uuid4().hex[:12]}", min_length=4, max_length=64)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sender_id: str = Field(min_length=2, max_length=64)
    receiver_id: str = Field(min_length=2, max_length=64)
    amount: float = Field(gt=0, le=1_000_000_000, allow_inf_nan=False)
    payment_currency: str = Field(default="USD", min_length=3, max_length=3)
    received_currency: str = Field(default="USD", min_length=3, max_length=3)
    sender_location: str = Field(default="US", min_length=2, max_length=8)
    receiver_location: str = Field(default="US", min_length=2, max_length=8)
    payment_type: str = Field(default="Transfer", min_length=1, max_length=32)
    description: str = Field(default="Synthetic demo transfer", max_length=500)
    source: Literal["simulator", "manual", "replay"] = "manual"

    @field_validator("description")
    @classmethod
    def strip_description(cls, value: str) -> str:
        return value.strip()

    @field_validator("sender_id", "receiver_id", "sender_location", "receiver_location", "payment_type", mode="before")
    @classmethod
    def trim_categories(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    @field_validator("payment_currency", "received_currency")
    @classmethod
    def uppercase_currency(cls, value: str) -> str:
        value = value.strip().upper()
        if not value.isalpha():
            raise ValueError("currency must contain three letters")
        return value


class ManualTransactionCreate(TransactionCreate):
    """External ingestion contract: never invent model-required fields for manual records."""
    timestamp: datetime
    payment_currency: str = Field(min_length=3, max_length=3)
    received_currency: str = Field(min_length=3, max_length=3)
    sender_location: str = Field(min_length=2, max_length=8)
    receiver_location: str = Field(min_length=2, max_length=8)
    payment_type: str = Field(min_length=1, max_length=32)
    source: Literal["manual"] = "manual"
    description: str = Field(default="", max_length=500)


class TransactionView(TransactionCreate):
    created_at: datetime
    simulated: bool = True


class InvestigationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_id: str = Field(min_length=4, max_length=64)
    false_positive_cost: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    missed_event_cost: float = Field(default=100.0, ge=0, allow_inf_nan=False, validation_alias=AliasChoices("missed_event_cost", "missed_fraud_cost"))
    manual_review_cost: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    review_effectiveness: float = Field(default=0.8, ge=0, le=1, allow_inf_nan=False)
    review_threshold: float | None = Field(default=None, gt=0, lt=1, allow_inf_nan=False)


class EvidenceItem(BaseModel):
    evidence_id: str
    tool: str
    statement: str
    numeric_value: float | int | None = None
    source_transaction_ids: list[str] = Field(default_factory=list)
    tool_call_id: str | None = None
    source_call_id: str | None = None
    claim_key: str | None = None


class Contribution(BaseModel):
    feature: str
    contribution: float
    direction: Literal["risk_increasing", "risk_decreasing"]


class InvestigationReport(BaseModel):
    investigation_id: str
    transaction_id: str
    created_at: datetime
    data_mode: Literal["synthetic_demo", "replay", "manual"]
    model_version: str | None = None
    model_risk_probability: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    model_risk_score: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False, description="Demo display score (calibrated probability multiplied by 100); not an operational risk score.")
    risk_classification: Literal["low", "medium", "high", "critical", "unavailable"]
    contributions: list[Contribution] | None = None
    explanation_status: Literal["available", "unavailable", "not_requested"]
    evidence: list[EvidenceItem]
    supporting_indicators: list[str]
    counter_evidence: list[str]
    applied_policy: dict[str, float | str | int]
    unresolved_uncertainties: list[str]
    missing_information: list[str]
    recommended_action: Literal["allow_simulated", "request_verification", "manual_review", "simulated_hold", "insufficient_evidence"]
    rationale: str
    narrative_summary: str | None = None
    cited_evidence_ids: list[str] = Field(default_factory=list)
    llm_provider: str | None = None
    llm_latency_ms: float | None = None
    llm_token_usage: int | None = None
    llm_estimated_cost: float | None = None
    status: Literal["open", "reviewed"] = "open"
    human_review_required: bool = True
    review_decision: Literal["accepted", "dismissed", "escalated"] | None = None
    analyst_note: str = ""
    reviewed_at: datetime | None = None
    review_history: list[dict[str, str]] = Field(default_factory=list)
    tool_calls: int = 0
    latency_ms: float = 0
    report_mode: Literal["deterministic_template", "llm_assisted"] = "deterministic_template"


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "dismissed", "escalated"]
    analyst_note: str = Field(default="", max_length=1000)

    @field_validator("analyst_note")
    @classmethod
    def trim_note(cls, value: str) -> str:
        return value.strip()


class TransactionScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_id: str = Field(min_length=4, max_length=64)


class InvestigationAssistantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["explain_concern", "challenge_alert", "identify_missing_information"]


class PolicySimulationRequest(BaseModel):
    probabilities: list[float] = Field(min_length=1, max_length=10000)
    alert_budget: float = Field(default=0.005, gt=0, le=1, allow_inf_nan=False)
    false_positive_cost: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    missed_event_cost: float = Field(default=100.0, ge=0, allow_inf_nan=False, validation_alias=AliasChoices("missed_event_cost", "missed_fraud_cost"))
    manual_review_cost: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    review_effectiveness: float = Field(default=0.8, ge=0, le=1, allow_inf_nan=False)

    @field_validator("probabilities", mode="before")
    @classmethod
    def require_json_numbers(cls, values):
        if not isinstance(values, list):
            raise ValueError("probabilities must be a JSON array of numbers")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
            raise ValueError("probabilities must contain JSON numbers, not strings or booleans")
        return values

    @field_validator("probabilities")
    @classmethod
    def validate_probabilities(cls, values: list[float]) -> list[float]:
        if any(not isfinite(value) or value < 0 or value > 1 for value in values):
            raise ValueError("probabilities must be between 0 and 1")
        return values
