"""The match data shared by the bot and future calendar or reporting clients."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo


BERLIN = ZoneInfo("Europe/Berlin")
MatchState = Literal["scheduled", "completed", "cancelled", "deleted"]


class CalendarEntry(TypedDict):
    id: int
    game: str
    team: str
    opponent: str
    league: str
    format: str
    starts_at: str
    status: MatchState
    own_score: int | None
    opponent_score: int | None
    score_text: str
    stream_url: str
    match_page_url: str


def berlin_time(value: datetime) -> datetime:
    """Resolve a newly entered local time to an unambiguous UTC instant."""
    candidates = {value.replace(tzinfo=BERLIN, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
    valid = [time for time in candidates if time.astimezone(BERLIN).replace(tzinfo=None) == value]
    if len(valid) != 1:
        raise ValueError("Diese Uhrzeit ist wegen der Zeitumstellung nicht eindeutig oder existiert nicht.")
    return valid[0]


def utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timestamp needs a timezone.")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class Match:
    id: int | None
    game: str
    team_display_name: str
    opponent: str
    league: str
    format: str
    scheduled_at: datetime
    created_by: int
    owner_id: int
    channel_id: int
    team_role_id: int
    status: MatchState = "scheduled"
    own_score: int | None = None
    opponent_score: int | None = None
    stream_url: str = ""
    match_page_url: str = ""
    game_icon: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def local_start(self) -> datetime:
        return self.scheduled_at.astimezone(BERLIN)

    @property
    def calendar_week(self) -> str:
        year, week, _ = self.local_start.isocalendar()
        return f"{year:04d}-W{week:02d}"

    @property
    def score_text(self) -> str:
        if self.own_score is not None:
            return f"{self.own_score}:{self.opponent_score}"
        return ""

    def status_at(self, now: datetime) -> str:
        if self.status != "scheduled":
            return self.status
        if now < self.scheduled_at:
            return "scheduled"
        if now < self.scheduled_at + timedelta(hours=2):
            return "live"
        return "awaiting_result"

    def calendar_entry(self) -> CalendarEntry:
        """Public fields suitable for a calendar feed or a match summary."""
        if self.id is None:
            raise ValueError("A calendar entry needs a saved match ID.")
        return {
            "id": self.id, "game": self.game, "team": self.team_display_name, "opponent": self.opponent,
            "league": self.league, "format": self.format, "starts_at": utc_text(self.scheduled_at),
            "status": self.status, "own_score": self.own_score, "opponent_score": self.opponent_score,
            "score_text": self.score_text, "stream_url": self.stream_url, "match_page_url": self.match_page_url,
        }
