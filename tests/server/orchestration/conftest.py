from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from prefect.server.concurrency.lease_storage import get_concurrency_lease_storage


@pytest.fixture
def fail_commit_after_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the first commit after a lease is created."""
    lease_storage = get_concurrency_lease_storage()
    create_lease = lease_storage.create_lease

    def fail(_: Session) -> None:
        raise RuntimeError("commit failed")

    async def create_then_fail(*args: Any, **kwargs: Any):
        lease = await create_lease(*args, **kwargs)
        event.listen(Session, "before_commit", fail, once=True)
        return lease

    monkeypatch.setattr(lease_storage, "create_lease", create_then_fail)
