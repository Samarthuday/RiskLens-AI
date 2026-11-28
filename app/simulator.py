"""Seeded synthetic payment stream. No ground-truth fraud label is generated or exposed."""

import hashlib
import random
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.schemas import TransactionCreate


class Simulator:
    def __init__(self, seed: int = 41):
        self.seed = seed
        self.rng = random.Random(seed)
        self.index = 0
        self.running = False
        self.scenario: Literal["routine", "burst", "explainable", "insufficient_history"] = "burst"
        self.base_time = datetime(2025, 1, 15, 8, tzinfo=timezone.utc)

    def reset(self, scenario: Literal["routine", "burst", "explainable", "insufficient_history"] = "burst", count: int = 36) -> list[TransactionCreate]:
        self.rng = random.Random(self.seed)
        self.index = 0
        self.running = False
        self.scenario = scenario
        return self.next_batch(count)

    def start(self) -> dict[str, int | bool | str]:
        self.running = True
        return self.status()

    def pause(self) -> dict[str, int | bool | str]:
        self.running = False
        return self.status()

    def status(self) -> dict[str, int | bool | str]:
        return {"running": self.running, "scenario": self.scenario, "generated_count": self.index, "seed": self.seed}

    def snapshot(self) -> dict[str, object]:
        return {
            "seed": self.seed,
            "scenario": self.scenario,
            "generated_count": self.index,
            "running": self.running,
            "rng_state": self.rng.getstate(),
        }

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, object], default_seed: int = 41) -> "Simulator":
        simulator = cls(int(snapshot.get("seed", default_seed)))
        scenario = snapshot.get("scenario", "burst")
        if scenario not in {"routine", "burst", "explainable", "insufficient_history"}:
            scenario = "burst"
        simulator.scenario = scenario
        simulator.index = max(0, int(snapshot.get("generated_count", 0)))
        simulator.running = bool(snapshot.get("running", False))
        random_state = snapshot.get("rng_state")
        if random_state is not None:
            def as_tuple(value):
                return tuple(as_tuple(item) for item in value) if isinstance(value, list) else value

            simulator.rng.setstate(as_tuple(random_state))
        return simulator

    def next_batch(self, count: int = 5) -> list[TransactionCreate]:
        records = []
        accounts = [f"acct_{number:03d}" for number in range(12)]
        for _ in range(count):
            index = self.index
            burst = self.scenario == "burst" and 24 <= index < 31
            explainable = self.scenario == "explainable"
            cold_start = self.scenario == "insufficient_history" and index == 35
            sender = "acct_003" if burst or explainable else "acct_new_035" if cold_start else self.rng.choice(accounts)
            receiver = "merchant_01" if explainable else f"merchant_{self.rng.randrange(8):02d}" if burst else self.rng.choice(accounts)
            timestamp = self.base_time + timedelta(minutes=index * 17 if not burst else 500 + (index - 24) * 3)
            amount = round(self.rng.uniform(90, 110), 2) if explainable else round(self.rng.lognormvariate(4.0, 0.9), 2)
            if burst:
                amount = round(self.rng.uniform(4500, 12500), 2)
            currency = "USD" if explainable or burst else self.rng.choice(["USD", "EUR", "GBP"])
            receive_currency = currency if explainable or self.rng.random() > 0.12 else self.rng.choice(["USD", "EUR", "GBP"])
            sender_location = "US" if explainable else self.rng.choice(["US", "GB", "DE", "IN"])
            receiver_location = sender_location if explainable or self.rng.random() > 0.14 else self.rng.choice(["US", "GB", "DE", "IN"])
            records.append(TransactionCreate(
                transaction_id=f"sim_{self.seed}_{index:05d}", timestamp=timestamp,
                sender_id=sender, receiver_id=receiver, amount=amount, payment_currency=currency,
                received_currency=receive_currency, sender_location=sender_location,
                receiver_location=receiver_location, payment_type="Card" if explainable else self.rng.choice(["Transfer", "Card", "Wallet"]),
                description="Synthetic generated payment event", source="simulator",
            ))
            self.index += 1
        return records


class SimulatorPool:
    """Give each signed browser session its own in-memory demonstration stream."""

    def __init__(self, seed: int = 41, max_sessions: int = 500):
        self.seed = seed
        self.max_sessions = max_sessions
        self._instances: OrderedDict[str, Simulator] = OrderedDict()
        self._default = Simulator(seed)

    def for_session(self, session_id: str | None) -> Simulator:
        if session_id is None:
            return self._default
        if session_id not in self._instances:
            if len(self._instances) >= self.max_sessions:
                self._instances.popitem(last=False)
            self._instances[session_id] = Simulator(self.seed)
        else:
            self._instances.move_to_end(session_id)
        return self._instances[session_id]

    def remove_sessions(self, session_hashes: list[str]) -> None:
        """Drop simulator state whenever its matching persisted session was evicted."""
        removed = set(session_hashes)
        for session_id in list(self._instances):
            if hashlib.sha256(session_id.encode()).hexdigest() in removed:
                self._instances.pop(session_id, None)
