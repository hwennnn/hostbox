"""A row whose machines the disk budget has no room for is skipped, as doctor says."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_attacks
from test_attacks import contained

from hostbox.isolation.lab import NoRoom

SPENT = "the disk budget is spent: disks and snapshots hold 5 GiB of 5 GiB"


def test_a_row_the_budget_has_no_room_for_is_skipped_and_not_failed(monkeypatch):
    # The room counted up front saw enough; the create found the budget spent.
    monkeypatch.setattr(test_attacks, "crowd_room", lambda *_: None)
    client = Mock(host=Mock(return_value={"runtime": {"kind": "docker"}}))
    lab = SimpleNamespace(client=client, crowd=4, disk_limit=True,
                          contain=Mock(side_effect=NoRoom(SPENT)))  # fmt: skip
    with pytest.raises(pytest.skip.Exception) as skipped:
        contained(lab, "cpu_spin")
    assert str(skipped.value) == f"no room for its machines: {SPENT}"
