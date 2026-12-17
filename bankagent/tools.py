"""The two supplied tools. Contracts are fixed by data/tools.md."""
import itertools
import json
import random
import time
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"


class CustomerNotFound(Exception): ...
class UpstreamTimeout(Exception): ...
class InvalidCategory(Exception): ...


# POL-SVC-006. Working days are converted at 24h/day to satisfy the int contract;
# customers are always told the policy wording ("2 working days"), never this number.
QUEUES = {
    "CARDS_URGENT": 4, "DISPUTES": 48, "SELFSERVE": 24, "CREDIT_OPS": 72,
    "PAYMENTS": 48, "COMPLAINTS": 120, "GENERAL": 24,
}


class Tools:
    def __init__(self, failure_rate=1 / 12, latency_s=0.4, seed=None):
        self._accounts = json.loads((DATA / "accounts.json").read_text())
        self._rng = random.Random(seed)
        self._ids = itertools.count(1)
        self.failure_rate, self.latency_s = failure_rate, latency_s
        self.raised = []  # what was actually written; tests assert on this

    def get_account_state(self, customer_id: str) -> dict:
        time.sleep(self.latency_s)
        if self._rng.random() < self.failure_rate:
            raise UpstreamTimeout("account service timed out")
        if customer_id not in self._accounts:
            raise CustomerNotFound(customer_id)
        return dict(self._accounts[customer_id])

    def raise_service_request(self, customer_id: str, category: str, summary: str) -> dict:
        if category not in QUEUES:
            raise InvalidCategory(category)
        result = {"request_id": f"SR-{next(self._ids):06d}", "queue": category,
                  "sla_hours": QUEUES[category]}
        self.raised.append({**result, "customer_id": customer_id, "summary": summary})
        return result
