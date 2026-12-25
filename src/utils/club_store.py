"""SQLite storage shared by team management and the match calendar."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path


TEAM_SCHEMA = (
    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE teams (
        key TEXT NOT NULL, role INTEGER UNIQUE, department TEXT NOT NULL,
        name TEXT NOT NULL, texts TEXT NOT NULL, voice INTEGER, separator INTEGER,
        deleted_at TEXT
    )""",
    "CREATE UNIQUE INDEX active_team_key ON teams(key) WHERE deleted_at IS NULL",
)
SCHEMAS = (TEAM_SCHEMA,)


class ClubStore:
    def __init__(self, path: Path, guild_id: int, legacy_teams: Path | None = None):
        self.path = path
        self.guild_id = str(guild_id)
        self.legacy_teams = legacy_teams
        self.initialized = False

    @contextmanager
    def _connect(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self):
        if self.initialized:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= len(SCHEMAS):
                raise ValueError(f"Nicht unterstützte Datenbankversion {version}.")
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' LIMIT 1").fetchone():
                    raise ValueError("Unbekannte Vereinsdatenbank.")
                for statement in TEAM_SCHEMA:
                    db.execute(statement)
                db.execute("INSERT INTO metadata VALUES ('guild_id', ?)", (self.guild_id,))
                self._import_teams(db)
                version = 1
            guild = db.execute("SELECT value FROM metadata WHERE key = 'guild_id'").fetchone()
            if guild is None or guild[0] != self.guild_id:
                raise ValueError("Die Vereinsdatenbank gehört zu einem anderen Discord-Server.")
            for schema in SCHEMAS[version:]:
                for statement in schema:
                    db.execute(statement)
            db.execute(f"PRAGMA user_version = {len(SCHEMAS)}")
        self.initialized = True

    @contextmanager
    def session(self, *, write=False):
        self.initialize()
        with self._connect(write=write) as db:
            yield db

    def _import_teams(self, db):
        if self.legacy_teams is None:
            return
        try:
            records = json.loads(self.legacy_teams.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        if not isinstance(records, dict):
            raise ValueError("Das bisherige Teamregister ist ungültig.")
        for key, record in records.items():
            if (
                not isinstance(record, dict)
                or not all(isinstance(record.get(field), str) and record[field] for field in ("department", "name"))
                or not {"role", "voice"}.issubset(record)
                or not all(record.get(field) is None or type(record[field]) is int and record[field] > 0
                           for field in ("role", "voice", "separator"))
                or not isinstance(record.get("texts"), list)
                or not all(type(channel) is int and channel > 0 for channel in record["texts"])
            ):
                raise ValueError("Das bisherige Teamregister enthält einen ungültigen Eintrag.")
            self._save_team(db, key, record)

    @staticmethod
    def _save_team(db, key, record):
        db.execute(
            """INSERT INTO teams (key, role, department, name, texts, voice, separator)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(key) WHERE deleted_at IS NULL DO UPDATE SET
                   role = excluded.role, department = excluded.department, name = excluded.name,
                   texts = excluded.texts, voice = excluded.voice, separator = excluded.separator""",
            (key, record["role"], record["department"], record["name"],
             json.dumps(record["texts"]), record["voice"], record.get("separator")),
        )

    def teams(self):
        with self.session() as db:
            records = {}
            for row in db.execute("SELECT * FROM teams WHERE deleted_at IS NULL"):
                record = dict(row)
                key = record.pop("key")
                del record["deleted_at"]
                record["texts"] = json.loads(record["texts"])
                if record["department"] != "VAL":
                    del record["separator"]
                records[key] = record
            return records

    def save_team(self, key, record, *, previous_key=None):
        with self.session(write=True) as db:
            if previous_key is not None:
                db.execute("UPDATE teams SET key = ? WHERE key = ? AND deleted_at IS NULL", (key, previous_key))
            self._save_team(db, key, record)

    def retire_team(self, key):
        with self.session(write=True) as db:
            db.execute(
                "UPDATE teams SET deleted_at = ? WHERE key = ? AND deleted_at IS NULL",
                (datetime.now(timezone.utc).isoformat(), key),
            )
