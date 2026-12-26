"""Configuration, validation and Discord rendering for match results."""

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import discord

from matches.models import Match, berlin_time
from utils.scheduled import WEEKDAYS


TEXT_FIELDS = {"gegner_team": ("opponent", 80), "liga": ("league", 80), "format": ("format", 24)}
REQUIRED_TEXT = {"gegner_team", "liga"}
GAME_LABELS = {"CS": "CS2", "VAL": "VALORANT", "LoL": "League of Legends", "RL": "Rocket League"}
MATCH_DAY_PRESETS = {"Heute": 0, "Morgen": 1, "Übermorgen": 2, "Gestern": -1}
NO_MENTIONS = discord.AllowedMentions.none()
MATCH_STYLES = {
    "scheduled": ("Geplant", 0x3B72C4),
    "completed": ("Ergebnis", 0x278454),
    "cancelled": ("Abgesagt", 0x626B79),
}
CALENDAR_COLOUR = 0x3B72C4
LIVE_LABEL = "🔴 LIVE"
UPCOMING_TITLE = "Demnächst"
# Discord allows 6000 characters across both embeds, including the title.
FOCUS_DESCRIPTION_LIMIT = (6000 - len(UPCOMING_TITLE)) // 2


def discord_id(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) >= 2**64:
        raise ValueError("Discord-IDs müssen positive Ganzzahlen sein.")
    return int(value)


@dataclass(frozen=True)
class ResultsSettings:
    guild_id: int
    output_channel_id: int
    input_channels: dict[int, str]
    file_path: Path
    captain_role_id: int
    manager_role_ids: frozenset[int] = frozenset()
    teams_file: Path | None = None
    game_icons: dict[str, str] | None = None

    def with_current_icon(self, match: Match) -> Match:
        return replace(match, game_icon=(self.game_icons or {}).get(match.game, ""))

    @classmethod
    def from_env(cls, guild_id: int, file_path: Path, *, teams_file: Path | None = None) -> "ResultsSettings | None":
        output = os.getenv("RESULTS_CHANNEL_ID", "").strip()
        inputs = os.getenv("RESULTS_INPUT_CHANNELS", "").strip()
        if not output and not inputs:
            return None
        if not output or not inputs:
            raise ValueError("RESULTS_CHANNEL_ID und RESULTS_INPUT_CHANNELS müssen beide gesetzt sein.")
        output_id = discord_id(output)
        try:
            channels = json.loads(inputs)
        except ValueError as exc:
            raise ValueError("RESULTS_INPUT_CHANNELS muss ein JSON-Objekt aus Kanal-IDs und Spielen sein.") from exc
        if not isinstance(channels, dict) or not channels:
            raise ValueError("RESULTS_INPUT_CHANNELS braucht mindestens einen Eingabekanal.")
        parsed = {}
        for key, game in channels.items():
            if not isinstance(game, str) or not game.strip() or len(game.strip()) > 40 or len(game.splitlines()) != 1:
                raise ValueError("Ein Spielname muss zwischen 1 und 40 Zeichen lang sein und in eine Zeile passen.")
            parsed[discord_id(key)] = game.strip()
        if output_id in parsed:
            raise ValueError("Ausgabekanal und Eingabekanäle müssen verschieden sein.")
        captain = discord_id(os.getenv("RESULTS_CAPTAIN_ROLE_ID", "").strip())
        managers = frozenset(discord_id(value.strip()) for value in os.getenv("RESULTS_MANAGER_ROLE_IDS", "").split(",") if value.strip())
        icons = json.loads(os.getenv("RESULTS_GAME_ICONS", "{}") or "{}")
        if not isinstance(icons, dict) or any(
            not isinstance(icon, str) or not 1 <= len(icon) <= 64 or any(char.isspace() for char in icon)
            for icon in icons.values()
        ):
            raise ValueError("RESULTS_GAME_ICONS muss Spiele auf einzelne Emojis abbilden.")
        return cls(guild_id, output_id, parsed, file_path, captain, managers, teams_file, icons)


def match_url(value: str) -> str:
    url = value.strip()
    if not url or url == "-":
        return ""
    if len(url) <= 300 and not any(char.isspace() or char in "<>\\" for char in url):
        try:
            parts = urlsplit(url)
            _ = parts.port
            if parts.scheme in {"http", "https"} and parts.hostname and parts.username is None:
                return url
        except ValueError:
            pass
    raise ValueError("Links müssen gültige HTTP- oder HTTPS-Adressen sein und dürfen 300 Zeichen nicht überschreiten.")


def match_fields(
    previous: Match | None,
    *,
    today: date,
    datum: str | None = None,
    uhrzeit: str | None = None,
    stream_link: str | None = None,
    match_link: str | None = None,
    **texts: str | None,
) -> dict:
    """Apply supplied fields to a match, keeping omitted fields on edits."""
    fields = {}
    for key, value in texts.items():
        if value is None:
            continue
        text = " ".join(value.split())
        if key in REQUIRED_TEXT and not text:
            raise ValueError(f"{key} darf nicht leer sein.")
        field, limit = TEXT_FIELDS[key]
        if len(text) > limit:
            raise ValueError(f"{key} darf höchstens {limit} Zeichen enthalten.")
        fields[field] = "" if key not in REQUIRED_TEXT and text == "-" else text

    for key, url in (("stream_url", stream_link), ("match_page_url", match_link)):
        if url is not None:
            fields[key] = match_url(url)

    if previous is None and (datum is None or uhrzeit is None):
        raise ValueError("Gib Datum und Uhrzeit für das Match an.")
    if datum is not None or uhrzeit is not None:
        day = parse_match_date(datum.strip(), today) if datum is not None else previous.local_start.date()
        clock = parse_match_time(uhrzeit.strip()) if uhrzeit is not None else previous.local_start.time()
        fields["scheduled_at"] = berlin_time(datetime.combine(day, clock))
    return fields


def parse_match_date(value: str, today: date) -> date:
    offset = MATCH_DAY_PRESETS.get(value.capitalize())
    if offset is not None:
        return today + timedelta(days=offset)
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"[0-9]{1,2}\.[0-9]{1,2}\.([0-9]{2}|[0-9]{4})", value):
            day, month, year = value.split(".")
            return date(int(year) + (2000 if len(year) == 2 else 0), int(month), int(day))
    except ValueError:
        pass
    raise ValueError("Wähle einen Tag aus der Liste oder gib ein Datum wie 27.12.2026 ein.")


def parse_match_time(value: str) -> time:
    match = re.fullmatch(r"([0-9]{1,2})(?:[:.]?([0-9]{2}))?", value)
    if match is None:
        raise ValueError("Wähle eine Uhrzeit aus der Liste oder gib zum Beispiel 20:30 oder 2030 ein.")
    hours, minutes = match.groups()
    try:
        return time(int(hours), int(minutes or "0"))
    except ValueError as exc:
        raise ValueError("Bitte gib eine Uhrzeit zwischen 00:00 und 23:59 an.") from exc


def parse_week(value: str) -> str:
    match = re.fullmatch(r"([0-9]{4})-W([0-9]{2})", value.strip().upper())
    if match:
        year, week = map(int, match.groups())
        try:
            date.fromisocalendar(year, week, 1)
        except ValueError:
            pass
        else:
            return f"{year:04d}-W{week:02d}"
    raise ValueError("Bitte gib eine gültige Kalenderwoche an, zum Beispiel 2027-W01.")


def display_game(match: Match) -> str:
    return f"{match.game_icon} {GAME_LABELS.get(match.game, match.game)}".strip()


def team_pair(match: Match, name_limit: int | None = None, *, show_result: bool = False, mention_team: bool = False) -> str:
    escape = discord.utils.escape_markdown
    own = f"<@&{match.team_role_id}>" if mention_team else escape(match.team_display_name[:name_limit])
    opponent = escape(match.opponent[:name_limit])
    if show_result and match.status == "completed" and match.score_text:
        return f"{own} {match.score_text} {opponent}"
    return f"{own} – {opponent}"


def match_links(match: Match) -> list[str]:
    links = []
    for label, url in (("Stream", match.stream_url), ("Matchseite", match.match_page_url)):
        if url:
            target = url.replace("(", "%28").replace(")", "%29")
            links.append(f"[{label}]({target})")
    return links


def match_block(match: Match, *, live: bool, links: Collection[str], compact: bool) -> str:
    escape = discord.utils.escape_markdown
    timing = [f"⏰ {match.local_start:%H:%M}"]
    badge = ""
    if match.format:
        timing.append(escape(match.format))
    if match.status == "cancelled":
        timing.append("**Abgesagt**")
    elif live and match.status == "scheduled":
        if compact:
            badge = f"**{LIVE_LABEL}**\n"
        else:
            timing.append(LIVE_LABEL)
    timing.extend(links)
    pairing = team_pair(match, name_limit=45 if compact else None, show_result=True)
    return f"{badge}⚔️ **{pairing}**\n{' · '.join(timing)}"


def page_marker(key: str, index: int) -> str:
    kind, identifier = key.split(":", 1)
    if kind == "match":
        return f"-# Ergebnis-ID: `{identifier}`"
    if kind == "focus":
        return "## Matchkalender - Live und Demnächst"
    return f"-# Wochenübersicht {identifier} · Seite {index + 1}"


@dataclass(frozen=True)
class PublicationPage:
    content: str | None
    embeds: tuple[discord.Embed, ...] = ()
    view: discord.ui.LayoutView | None = None
    notify_role: int | None = None

    def message_options(self) -> dict:
        return {"content": self.content, "embeds": list(self.embeds), "allowed_mentions": NO_MENTIONS, "view": self.view}


def match_component_ids(match_id: int) -> tuple[int, int, int]:
    # Three disjoint ranges encode the 63-bit SQLite ID in Discord's 32-bit component IDs.
    base = 1 << 21
    high, remainder = divmod(match_id, base**2)
    middle, low = divmod(remainder, base)
    return base + high, 2 * base + middle, 3 * base + low


def match_page(
    match: Match, *, live: bool, mention_team: bool, actions: discord.ui.ActionRow | None, notify_role: int | None,
) -> PublicationPage:
    status, colour = MATCH_STYLES[match.status]
    if live:
        status = LIVE_LABEL
    start = match.local_start
    escape = discord.utils.escape_markdown
    details = [escape(match.league)]
    if match.format:
        details.append(escape(match.format))
    details.extend(match_links(match))
    container_id, heading_id, details_id = match_component_ids(match.id)
    pairing = team_pair(match, show_result=True, mention_team=mention_team)
    heading = f"**{display_game(match)} · {status}**\n**{pairing}**"
    card = discord.ui.Container(
        discord.ui.TextDisplay(heading, id=heading_id),
        discord.ui.TextDisplay(
            f"{WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y} · **{start:%H:%M} Uhr**\n{' · '.join(details)}",
            id=details_id,
        ),
        accent_colour=colour, id=container_id,
    )
    if actions is not None:
        card.add_item(actions)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(card)
    return PublicationPage(None, view=view, notify_role=notify_role)


def discord_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def week_heading(week: str) -> str:
    year, number = week.split("-W")
    first = date.fromisocalendar(int(year), int(number), 1)
    last = first + timedelta(days=min(6, (date.max - first).days))
    return f"## Matchkalender · KW {number}/{year}\n{first:%d.%m.} – {last:%d.%m.%Y} · Deutsche Ortszeit"


def calendar_bodies(
    matches: list[Match], *, live_ids: Collection[int] = (), compact: bool = False,
    links: dict[int, list[str]] | None = None,
) -> list[str]:
    groups: dict[tuple[date, str, str], list[Match]] = {}
    for match in matches:
        group_key = match.local_start.date(), match.game, match.league.casefold()
        groups.setdefault(group_key, []).append(match)

    bodies = []
    body = ""
    previous_day = None
    escape = discord.utils.escape_markdown
    for entries in groups.values():
        lead_match = entries[0]
        day = lead_match.local_start.date()
        date_label = f"{WEEKDAYS[day.weekday()]}, {day:%d.%m.}"
        day_heading = f"**{date_label}**\n\n" if compact else f"### {date_label}\n\n"
        game = lead_match.game_icon or escape(display_game(lead_match))
        competition_heading = f"**{game} · {escape(lead_match.league)}**\n\n"
        prefix = competition_heading if day == previous_day else day_heading + competition_heading
        for match in entries:
            block = match_block(
                match, live=match.id in live_ids, compact=compact,
                links=match_links(match) if links is None else links.get(match.id, ()),
            )
            section = prefix + block
            description = f"{body}\n\n{section}" if body else section
            if body and discord_length(description) > 4096:
                bodies.append(body)
                description = day_heading + competition_heading + block
            body = description
            prefix = ""
        previous_day = day
    if body:
        bodies.append(body)
    return bodies


def weekly_pages(week: str, matches: list[Match], *, live_ids: Collection[int] = ()) -> list[PublicationPage]:
    bodies = calendar_bodies(matches, live_ids=live_ids)
    heading = week_heading(week)
    total = len(bodies)
    return [
        PublicationPage(
            heading if total == 1 else f"{heading}\n\n-# Seite {index}/{total}",
            (discord.Embed(description=body, colour=CALENDAR_COLOUR),),
        )
        for index, body in enumerate(bodies, start=1)
    ]


def focus_section(matches: list[Match], *, live: bool = False) -> str:
    shown = matches[:2]
    live_ids = {match.id for match in shown} if live else ()
    remaining_count = len(matches) - len(shown)
    suffix = f"\n\nWeitere Matches: {remaining_count}" if remaining_count else ""
    body, = calendar_bodies(shown, compact=True, live_ids=live_ids, links={})
    remaining = FOCUS_DESCRIPTION_LIMIT - discord_length(body + suffix)

    links: dict[int, list[str]] = {}
    for match in shown:
        for link in match_links(match):
            length = discord_length(f" · {link}")
            if length <= remaining:
                links.setdefault(match.id, []).append(link)
                remaining -= length
    body, = calendar_bodies(shown, compact=True, live_ids=live_ids, links=links)
    return body + suffix


def focus_page(matches: list[Match], now: datetime) -> PublicationPage | None:
    groups = {"live": [], "scheduled": []}
    horizon = now.astimezone(timezone.utc) + timedelta(hours=24)
    for match in matches:
        status = match.status_at(now)
        if status in groups and (status != "scheduled" or match.scheduled_at <= horizon):
            groups[status].append(match)

    embeds = []
    if groups["live"]:
        embeds.append(discord.Embed(description=focus_section(groups["live"], live=True), colour=discord.Colour.red()))
    if groups["scheduled"]:
        embeds.append(discord.Embed(
            title=UPCOMING_TITLE, description=focus_section(groups["scheduled"]), colour=CALENDAR_COLOUR,
        ))
    return PublicationPage(page_marker("focus:calendar", 0), tuple(embeds)) if embeds else None
