import datetime as dt

import pytest
from pydantic import ValidationError

from app.calculators.summary import _is_retryable_mysql_error as summary_retryable
from app.orchestration.event_processor import _is_retryable_mysql_error as processor_retryable
from app.schemas import ActionLogItem


@pytest.mark.parametrize(
    "errno, expected", [(1020, True), (1205, True), (1213, True), (1045, False)]
)
def test_retryable_database_errors(errno: int, expected: bool) -> None:
    error = Exception(errno, "database error")
    assert summary_retryable(error) is expected
    assert processor_retryable(error) is expected


def test_invalid_nonempty_metadata_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ActionLogItem(
            id=1,
            userId=2,
            actionType="TaskCreated",
            entityType="Task",
            entityId=3,
            metadata=[1],
            createdAt=dt.datetime.now(dt.UTC),
        )
