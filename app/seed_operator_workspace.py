"""Populate the explicitly separate local MCP operator workspace with synthetic records."""

from app.database import Store
from app.simulator import Simulator


def main() -> None:
    store = Store()
    records = Simulator().reset("burst", 36)
    inserted = 0
    with store.base_scope():
        for record in records:
            payload = record.model_dump(mode="python")
            existing = store.get_transaction(payload["transaction_id"])
            if existing is None:
                store.add_transaction(payload)
                inserted += 1
    print(f"Operator workspace ready: {len(records)} deterministic synthetic events; {inserted} inserted.")
    print("This workspace is separate from every browser visitor's session database.")


if __name__ == "__main__":
    main()
