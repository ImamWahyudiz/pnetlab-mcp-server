"""The journal quarantines uncertain mutations; caching must never weaken that."""

import json

import pytest

from pnetlab_mcp_server import journal as journal_module
from pnetlab_mcp_server.client import PNetLabClient, UnknownDispatchError
from pnetlab_mcp_server.journal import DispatchJournal


def finished(journal, operation_id):
    journal.record(operation_id, "intent", {})
    journal.record(operation_id, "completed", {})


def test_missing_folder_and_completed_operations_are_clear(tmp_path):
    journal = DispatchJournal(tmp_path / "dispatch")
    assert journal.unresolved() is None
    finished(journal, "a")
    assert journal.unresolved() is None


def test_each_completion_is_parsed_once(tmp_path, monkeypatch):
    journal = DispatchJournal(tmp_path / "dispatch")
    for number in range(50):
        finished(journal, f"op{number}")
    parsed = []
    original = json.loads
    monkeypatch.setattr(journal_module.json, "loads",
                        lambda text: parsed.append(1) or original(text))
    assert journal.unresolved() is None
    assert len(parsed) == 50
    assert journal.unresolved() is None
    assert len(parsed) == 50
    finished(journal, "late")
    assert journal.unresolved() is None
    assert len(parsed) == 51


@pytest.mark.parametrize("damage", ["unknown", "completion_removed"])
def test_verified_operation_is_rechecked_when_its_files_change(tmp_path, damage):
    journal = DispatchJournal(tmp_path / "dispatch")
    finished(journal, "a")
    assert journal.unresolved() is None
    if damage == "unknown":
        journal.record("a", "unknown", {})
    else:
        (tmp_path / "dispatch" / "a.completed.json").unlink()
    assert journal.unresolved() == "a"


@pytest.mark.parametrize("content", ["", "{", "[]", '{"operation_id": "b", "state": "completed"}',
                                     '{"operation_id": "a", "state": "intent"}'])
def test_invalid_completion_stays_quarantined(tmp_path, content):
    journal = DispatchJournal(tmp_path / "dispatch")
    journal.record("a", "intent", {})
    (tmp_path / "dispatch" / "a.completed.json").write_text(content)
    assert journal.unresolved() == "a"


def test_intent_from_another_process_quarantines_this_client(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._assert_mutation_clear()
    DispatchJournal(tmp_path / "dispatch").record("foreign", "intent", {})
    with pytest.raises(UnknownDispatchError, match="foreign"):
        client._assert_mutation_clear()


def test_unreadable_journal_quarantines(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    (tmp_path / "dispatch").write_text("a file where the folder belongs")
    with pytest.raises(UnknownDispatchError, match="unreadable"):
        client._assert_mutation_clear()
