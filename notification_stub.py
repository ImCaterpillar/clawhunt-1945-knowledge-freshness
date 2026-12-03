"""Local owner-notification adapter with stable idempotency keys."""

from dataclasses import asdict
import json
from uuid import UUID

from freshness import Notice


class NotificationStub:
    def __init__(self):
        self.receipts: dict[UUID, Notice] = {}

    def __call__(self, notice: Notice) -> None:
        self.receipts.setdefault(notice.id, notice)


def json_notice(notice: Notice) -> None:
    print(json.dumps({"notice": asdict(notice)}, default=str), flush=True)
