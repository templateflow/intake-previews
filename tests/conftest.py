"""Shared fixtures."""

import pytest

from intake import fetch


@pytest.fixture(autouse=True)
def _fresh_hosts():
    """Each test starts without hosts given up on."""
    fetch.reset_hosts()
    yield
    fetch.reset_hosts()
