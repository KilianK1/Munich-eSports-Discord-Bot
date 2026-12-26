"""SQLite source of truth for matches, change history and Discord's pending work."""

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import fields, replace
from datetime import datetime, timezone
from typing import Literal

from matches.models import CalendarEntry, Match, utc_text
from utils.club_store import ClubStore


FOCUS_KEY = "focus:calendar"
MATCH_QUERY = "SELECT matches.*, teams.name AS team_display_name FROM matches JOIN teams ON teams.role = matches.team_role_id"
MATCH_COLUMNS = tuple(field.name for field in fields(Match) if field.name not in {"id", "team_display_name"}) + ("calendar_week",)
DATES = ("scheduled_at", "created_at", "updated_at")


class MatchNotFound(LookupError):
    """A change was requested for an unavailable match."""


class MatchStore(ClubStore):
    @staticmethod
    def _meta(db: sqlite3.Connection, key: str) -> str | None:
        row = db.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _set_meta(db: sqlite3.Connection, key: str, value: str | None) -> None:
        if value is None:
            db.execute("DELETE FROM metadata WHERE key = ?", (key,))
        else:
            db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, value))

    @staticmethod
    def _match(row: sqlite3.Row) -> Match:
        values = dict(row)
        values.pop("calendar_week")
        for key in DATES:
            values[key] = datetime.fromisoformat(values[key])
        return Match(**values)

    @staticmethod
    def _write_match(db: sqlite3.Connection, match: Match) -> Match:
        values = [utc_text(getattr(match, key)) if key in DATES else getattr(match, key) for key in MATCH_COLUMNS]
        if match.id is None:
            columns = ", ".join(MATCH_COLUMNS)
            parameters = ", ".join("?" for _ in values)
            match_id = db.execute(f"INSERT INTO matches ({columns}) VALUES ({parameters})", values).lastrowid
            return replace(match, id=match_id)
        assignments = ", ".join(f"{column} = ?" for column in MATCH_COLUMNS)
        db.execute(f"UPDATE matches SET {assignments} WHERE id = ?", (*values, match.id))
        return match

    @classmethod
    def _get_match(cls, db: sqlite3.Connection, match_id: int) -> Match | None:
        row = db.execute(f"{MATCH_QUERY} WHERE matches.id = ? AND status != 'deleted'", (match_id,)).fetchone()
        return cls._match(row) if row else None

    def get_match(self, match_id: int) -> Match | None:
        with self.session() as db:
            return self._get_match(db, match_id)

    def list_matches(
        self, *, start: datetime | None = None, end: datetime | None = None, game: str | None = None,
        team_role_id: int | None = None, week: str | None = None, owner_id: int | None = None,
        channel_id: int | None = None, scheduled_only: bool = False,
    ) -> list[Match]:
        """Query active calendar data in time order. The end of a range is exclusive."""
        filters = ["status = 'scheduled'" if scheduled_only else "status != 'deleted'"]
        params = []
        for clause, value in (
            ("scheduled_at >= ?", utc_text(start) if start is not None else None),
            ("scheduled_at < ?", utc_text(end) if end is not None else None),
            ("game = ?", game), ("calendar_week = ?", week),
            ("team_role_id = ?", team_role_id),
            ("owner_id = ?", owner_id),
            ("channel_id = ?", channel_id),
        ):
            if value is not None:
                filters.append(clause)
                params.append(value)
        where = " AND ".join(filters)
        with self.session() as db:
            return [self._match(row) for row in db.execute(f"{MATCH_QUERY} WHERE {where} ORDER BY scheduled_at, matches.id", params)]

    def calendar_entries(
        self, start: datetime, end: datetime, *, game: str | None = None, team_role_id: int | None = None,
    ) -> list[CalendarEntry]:
        return [match.calendar_entry() for match in self.list_matches(start=start, end=end, game=game, team_role_id=team_role_id)]

    def recent_names(self, game: str, field: Literal["league", "opponent"], prefix: str = "") -> list[str]:
        """Find previously used names for the game, including non-ASCII case variants."""
        if field not in {"league", "opponent"}:
            raise ValueError("Unknown match name field.")
        with self.session() as db:
            db.create_function("fold_name", 1, str.casefold, deterministic=True)
            rows = db.execute(
                f"""SELECT {field}, max(id) FROM matches
                    WHERE game = ? AND status != 'deleted' AND {field} != ''
                    AND instr(fold_name({field}), ?) > 0
                    GROUP BY fold_name({field}) ORDER BY max(id) DESC LIMIT 25""",
                (game, prefix.strip().casefold()),
            )
            return [row[0] for row in rows]

    def calendar_weeks(self) -> list[str]:
        with self.session() as db:
            rows = db.execute("SELECT DISTINCT calendar_week FROM matches WHERE status != 'deleted' ORDER BY calendar_week DESC")
            return [row[0] for row in rows]

    @staticmethod
    def _enqueue(db: sqlite3.Connection, keys: Iterable[str]) -> None:
        db.executemany(
            "INSERT INTO discord_jobs VALUES (?, 1) ON CONFLICT(key) DO UPDATE SET revision = revision + 1",
            ((key,) for key in set(keys)),
        )

    @staticmethod
    def _event(db: sqlite3.Connection, match_id: int | None, actor_id: int, action: str, now: datetime, details: dict) -> None:
        db.execute(
            "INSERT INTO match_events (match_id, actor_id, action, at, details) VALUES (?, ?, ?, ?, ?)",
            (match_id, str(actor_id), action, utc_text(now), json.dumps(details)),
        )

    def change_match(
        self, match_id: int | None, actor_id: int, action: str, change: Callable[[Match | None], Match],
        *, notify_at: datetime | None = None,
    ) -> Match:
        """Commit the match, audit event and publication jobs in one transaction."""
        with self.session(write=True) as db:
            old = self._get_match(db, match_id) if match_id is not None else None
            if match_id is not None and old is None:
                raise MatchNotFound(match_id)
            match = change(old)
            if match.id != (old.id if old else None):
                raise ValueError("Die Match-ID darf bei einer Änderung nicht wechseln.")
            if old is None or old.team_role_id != match.team_role_id:
                team = db.execute(
                    "SELECT name FROM teams WHERE role = ? AND department = ? AND deleted_at IS NULL",
                    (match.team_role_id, match.game),
                ).fetchone()
                if team is None:
                    raise ValueError("Wähle ein registriertes Team für dieses Spiel.")
                match = replace(match, team_display_name=team["name"])
            if old is None or (old.team_role_id, old.scheduled_at, old.opponent) != (match.team_role_id, match.scheduled_at, match.opponent):
                candidates = db.execute(
                    """SELECT id, opponent FROM matches WHERE team_role_id = ? AND scheduled_at = ?
                       AND status IN ('scheduled', 'completed') AND id != ?""",
                    (match.team_role_id, utc_text(match.scheduled_at), match.id or 0),
                )
                for candidate in candidates:
                    if candidate["opponent"].casefold() == match.opponent.casefold():
                        raise ValueError(f"Dieses Match wurde schon eingetragen (#{candidate['id']}).")
            now = datetime.now(timezone.utc)
            match = self._write_match(db, replace(match, created_at=match.created_at or now, updated_at=now))
            weeks = {match.calendar_week}
            if old:
                weeks.add(old.calendar_week)
            details = {"weeks": sorted(weeks), "status": match.status}
            if action == "result":
                details.update(own_score=match.own_score, opponent_score=match.opponent_score)
            if action == "transfer" and old:
                details.update(previous_owner=old.owner_id, new_owner=match.owner_id)
            if old and old.team_role_id != match.team_role_id:
                details.update(previous_team_role=old.team_role_id, new_team_role=match.team_role_id,
                               previous_owner=old.owner_id, new_owner=match.owner_id)
            self._event(db, match.id, actor_id, action, now, details)
            if old is None and notify_at is not None and match.scheduled_at > notify_at:
                self._set_meta(db, f"notify:match:{match.id}", str(match.team_role_id))
            self._enqueue(db, {FOCUS_KEY, f"match:{match.id}", *(f"week:{week}" for week in weeks)})
            return match

    def queue(self, *keys: str) -> None:
        with self.session(write=True) as db:
            self._enqueue(db, keys)

    def refresh_calendar_display(
        self, icons: dict[str, str], live_weeks: dict[str, str], match_states: dict[str, str], version: str,
    ) -> None:
        with self.session(write=True) as db:
            keys = set()
            icon_snapshot = json.dumps(icons, sort_keys=True)
            if self._meta(db, "game_icons") != icon_snapshot or self._meta(db, "display_version") != version:
                keys.update(row[0] for row in db.execute("SELECT key FROM discord_posts"))
                self._set_meta(db, "game_icons", icon_snapshot)
                self._set_meta(db, "display_version", version)
            previous_live = json.loads(self._meta(db, "live_weeks") or "{}")
            if previous_live != live_weeks:
                keys.update(f"match:{match_id}" for match_id in previous_live.keys() ^ live_weeks.keys())
                keys.update(f"week:{week}" for week in {*previous_live.values(), *live_weeks.values()})
                self._set_meta(db, "live_weeks", json.dumps(live_weeks))
            previous_states = json.loads(self._meta(db, "match_display_states") or "{}")
            if previous_states != match_states:
                keys.update(f"match:{match_id}" for match_id in previous_states.keys() | match_states.keys()
                            if previous_states.get(match_id) != match_states.get(match_id))
                self._set_meta(db, "match_display_states", json.dumps(match_states))
            self._enqueue(db, keys)

    def request_calendar(self, actor_id: int, week: str | None) -> None:
        with self.session(write=True) as db:
            if week is not None:
                ids = db.execute("SELECT id FROM matches WHERE calendar_week = ? AND status != 'deleted'", (week,))
                self._enqueue(db, (FOCUS_KEY, f"week:{week}", *(f"match:{row[0]}" for row in ids)))
            elif self._meta(db, "rebuild") is None:
                self._queue_calendar_rebuild(db)
                self._enqueue(db, (FOCUS_KEY,))
                self._event(db, None, actor_id, "calendar_rebuild", datetime.now(timezone.utc), {})

    def request_calendar_reorder(self, first_week: str) -> None:
        with self.session(write=True) as db:
            if self._meta(db, "rebuild") is None:
                self._queue_calendar_rebuild(db, first_week)

    def _queue_calendar_rebuild(self, db: sqlite3.Connection, first_week: str | None = None) -> None:
        weeks = db.execute(
            "SELECT DISTINCT calendar_week FROM matches WHERE status != 'deleted' AND calendar_week >= ?",
            (first_week or "",),
        )
        self._enqueue(db, (f"week:{row[0]}" for row in weeks))
        self._set_meta(db, "rebuild_from", first_week)
        self._set_meta(db, "rebuild", "remove")

    def jobs(self) -> dict[str, int]:
        with self.session() as db:
            return dict(db.execute("SELECT key, revision FROM discord_jobs ORDER BY key").fetchall())

    def acknowledge(self, key: str, revision: int, *, focus_preview: str | None = None) -> None:
        with self.session(write=True) as db:
            removed = db.execute("DELETE FROM discord_jobs WHERE key = ? AND revision = ?", (key, revision)).rowcount
            if key.startswith("match:"):
                self._set_meta(db, f"notify:{key}", None)
            if removed and focus_preview is not None:
                self._set_meta(db, "focus_preview", focus_preview)

    def metadata(self, key: str) -> str | None:
        with self.session() as db:
            return self._meta(db, key)

    def set_rebuild(self, phase: str | None) -> None:
        with self.session(write=True) as db:
            self._set_meta(db, "rebuild", phase)
            if phase is None:
                self._set_meta(db, "rebuild_from", None)

    def post(self, key: str) -> dict | None:
        with self.session() as db:
            row = db.execute("SELECT channel_id, pages FROM discord_posts WHERE key = ?", (key,)).fetchone()
            return {"channel_id": int(row[0]), "pages": json.loads(row[1])} if row else None

    def post_keys(self, *, channel_id: int | None = None) -> list[str]:
        with self.session() as db:
            if channel_id is not None:
                rows = db.execute("SELECT key FROM discord_posts WHERE channel_id = ?", (str(channel_id),))
            else:
                rows = db.execute("SELECT key FROM discord_posts")
            return [row[0] for row in rows]

    def week_message_ids(self, channel_id: int) -> dict[str, list[int | None]]:
        with self.session() as db:
            rows = db.execute(
                "SELECT key, pages FROM discord_posts WHERE channel_id = ? AND key GLOB 'week:*' ORDER BY key",
                (str(channel_id),),
            )
            return {key.removeprefix("week:"): [page["message_id"] for page in json.loads(pages)] for key, pages in rows}

    @staticmethod
    def _save_post(db: sqlite3.Connection, key: str, post: dict) -> None:
        db.execute("INSERT OR REPLACE INTO discord_posts VALUES (?, ?, ?)", (key, str(post["channel_id"]), json.dumps(post["pages"])))

    def save_post(self, key: str, post: dict | None) -> None:
        with self.session(write=True) as db:
            if post is None:
                db.execute("DELETE FROM discord_posts WHERE key = ?", (key,))
            else:
                self._save_post(db, key, post)

    def events(self) -> list[dict]:
        with self.session() as db:
            return [dict(row) for row in db.execute("SELECT * FROM match_events ORDER BY id")]
