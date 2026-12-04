import os
import tempfile

import pytest

from intentguard.testing import DEFAULT_NOW, Clock, Harness


@pytest.fixture
def clock():
    return Clock(DEFAULT_NOW)


@pytest.fixture
def h(clock, tmp_path):
    harness = Harness(journal_path=str(tmp_path / "failclosed.journal"))
    try:
        yield harness
    finally:
        harness.close()


@pytest.fixture
def hp(h):
    """Harness with the example policy published."""
    h.publish()
    return h
