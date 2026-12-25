import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from matches.models import Match, berlin_time
from matches.storage import MatchNotFound, MatchStore


def make_match(store, start):
    store.save_team("789", dict(role=789, name="Main", department="CS", voice=10, texts=[11]))
    return Match(None, "CS", "", "Gegner", "Liga", "BO3", start, 42, 42, 456, 789)


def test_calendar_read_model_filters_utc_and_excludes_internal_data(tmp_path):
    store = MatchStore(tmp_path / "club.sqlite", 123)
    start = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)
    match = make_match(store, start)
    inserted = store.change_match(None, 42, "add", lambda _: match)
    completed = store.change_match(inserted.id, 42, "result", lambda old: replace(old, status="completed", own_score=2, opponent_score=1))
    entries = store.calendar_entries(start, start + timedelta(days=1), game="CS", team_role_id=789)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["id"] == inserted.id and entry["score_text"] == "2:1" and entry["own_score"] == 2
    assert datetime.fromisoformat(entry["starts_at"]) == start
    assert completed.local_start.day == 1 and completed.calendar_week == "2026-W53"
    assert {"created_by", "owner_id", "channel_id", "team_role_id"}.isdisjoint(entry)
    assert not store.calendar_entries(start - timedelta(days=1), start)
    with pytest.raises(ValueError, match="anderen Discord-Server"):
        MatchStore(store.path, 999).list_matches()


def test_registered_team_cannot_be_removed_from_match_history(tmp_path):
    store = MatchStore(tmp_path / "club.sqlite", 123)
    new_match = make_match(store, datetime.now(timezone.utc))
    entry = store.change_match(None, 42, "add", lambda _: new_match)
    with pytest.raises(ValueError, match=f"#{entry.id}"):
        store.change_match(None, 42, "add", lambda _: replace(new_match, opponent="gegner"))
    store.retire_team("789")
    with store.session(write=True) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM teams WHERE role = 789")
    assert store.get_match(entry.id).team_display_name == "Main"
    with pytest.raises(ValueError, match="registriertes Team"):
        store.change_match(None, 42, "add", lambda _: new_match)


def test_match_event_and_publication_write_roll_back_together(tmp_path):
    store = MatchStore(tmp_path / "club.sqlite", 123)
    match = make_match(store, datetime.now(timezone.utc))
    with store.session(write=True) as db:
        db.execute("""CREATE TRIGGER reject_job BEFORE INSERT ON discord_jobs
                    BEGIN SELECT RAISE(ABORT, 'queue failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="queue failed"):
        store.change_match(None, 42, "add", lambda _: match)
    assert not store.list_matches() and not store.events() and not store.jobs()
    with pytest.raises(MatchNotFound):
        store.change_match(99, 42, "edit", lambda _: match)
    assert not store.list_matches()


@pytest.mark.parametrize("local", [datetime(2026, 3, 29, 2, 30), datetime(2026, 10, 25, 2, 30)])
def test_berlin_input_rejects_nonexistent_and_ambiguous_time(local):
    with pytest.raises(ValueError, match="Zeitumstellung"):
        berlin_time(local)
