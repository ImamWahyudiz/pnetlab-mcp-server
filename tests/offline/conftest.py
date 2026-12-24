"""Shared isolation for the offline suite."""

import pytest


@pytest.fixture(autouse=True)
def isolated_working_directory(monkeypatch, tmp_path):
    """Default evidence paths are relative; never let a test write beside real evidence."""
    monkeypatch.chdir(tmp_path)
