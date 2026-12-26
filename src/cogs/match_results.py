"""Match results and their Discord publications."""

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from sqlite3 import Error as SQLiteError
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from config import CLUB_DB_FILE, GUILD_ID, TEAM_DEPARTMENTS, TEAMS_FILE, TEST_CLUB_DB_FILE, TEST_TEAMS_FILE
from matches.models import BERLIN, Match
from matches.storage import MatchNotFound, MatchStore
from utils.choices import string_choices
from utils.match_publication import SYNC_ERRORS, DiscordCalendar
from utils.match_results import (
    LIVE_LABEL, MATCH_DAY_PRESETS, NO_MENTIONS, ResultsSettings, discord_id, match_fields,
    parse_match_time, parse_week,
)
from utils.match_views import CancelMatchView, MatchAction, MatchForm, MatchListView, MatchResultModal, MatchSuggestionsView
from utils.scheduled import member_has_any_role, weekday_name


logger = logging.getLogger("munich_esports_bot.match_results")
STORAGE_ERROR = "Die Matchdaten konnten nicht gelesen oder gespeichert werden. Bitte informiere den Staff."
MANAGER_REQUIRED = "Dieser Befehl ist für die Verwaltung bestimmt."
INPUT_CHANNEL_REQUIRED = "Nutze diesen Befehl in einem Eingabekanal für Ergebnisse."
MATCH_SELECTION = "Match per Vorschlag auswählen oder Match-ID eingeben"
FORMAT_DESCRIPTION = "Serienformat, z. B. BO3 (zwei Siege nötig)"
LEGACY_COMMANDS = {"result_add", "result_edit", "result_delete", "result_sync"}
STORAGE_ERRORS = (OSError, SQLiteError, ValueError)


class MatchResultsCog(commands.Cog):
    match_group = app_commands.Group(name="match", description="Matches eintragen und verwalten")
    calendar_group = app_commands.Group(name="match-calendar", description="Öffentlichen Matchkalender reparieren")

    def __init__(self, bot: commands.Bot, settings: ResultsSettings):
        self.bot = bot
        self.settings = settings
        self.store = MatchStore(settings.file_path, settings.guild_id, settings.teams_file)
        self.calendar = DiscordCalendar(bot, settings, self.store)
        self.wake_publisher = asyncio.Event()
        self.publisher_lock = asyncio.Lock()
        self.publisher: asyncio.Task | None = None

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(MatchAction)
        self.publisher = asyncio.create_task(self._run_publisher())

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(MatchAction)
        if self.publisher is not None:
            self.publisher.cancel()
            with suppress(asyncio.CancelledError):
                await self.publisher

    async def _run_publisher(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            self.wake_publisher.clear()
            await self.retry_publications()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake_publisher.wait(), timeout=30)

    async def retry_publications(self) -> None:
        async with self.publisher_lock:
            try:
                await self.calendar.publish_pending(datetime.now(BERLIN))
            except SYNC_ERRORS:
                logger.exception("Could not publish pending calendar changes.")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        try:
            if self.calendar.message_deleted(payload):
                self.wake_publisher.set()
        except STORAGE_ERRORS:
            logger.exception("Could not queue a deleted match publication.")

    def _input_game(self, interaction: discord.Interaction) -> str | None:
        if interaction.guild_id != self.settings.guild_id:
            return None
        return self.settings.input_channels.get(interaction.channel_id)

    def _input_channel_hint(self, interaction: discord.Interaction) -> str:
        guild = interaction.guild
        if not guild or guild.id != self.settings.guild_id:
            return INPUT_CHANNEL_REQUIRED
        channels = [
            channel.mention for channel_id in self.settings.input_channels
            if isinstance(channel := guild.get_channel(channel_id), discord.TextChannel)
            and channel.permissions_for(interaction.user).view_channel
        ]
        if channels:
            return "Deine Eingabekanäle sind " + ", ".join(channels[:8]) + "."
        return INPUT_CHANNEL_REQUIRED

    def _is_manager(self, interaction: discord.Interaction) -> bool:
        return interaction.guild_id == self.settings.guild_id and member_has_any_role(
            interaction.user, self.settings.manager_role_ids,
        )

    def _is_team_captain(self, member: discord.Member, role_id: int) -> bool:
        roles = {role.id for role in member.roles}
        return {self.settings.captain_role_id, role_id} <= roles

    def _is_match_captain(self, interaction: discord.Interaction, match: Match) -> bool:
        return match.owner_id == interaction.user.id and self._is_team_captain(interaction.user, match.team_role_id)

    def _eligible_teams(self, interaction: discord.Interaction, game: str) -> dict[int, str]:
        if not member_has_any_role(interaction.user, {self.settings.captain_role_id}):
            return {}
        roles = {role.id for role in interaction.user.roles}
        return {
            team["role"]: team["name"] for team in self.store.teams().values()
            if team["department"] == game and team["role"] in roles
        }

    def _select_team(self, interaction: discord.Interaction, game: str, selection: str | None) -> int:
        teams = self._eligible_teams(interaction, game)
        if selection is None and len(teams) == 1:
            return next(iter(teams))
        selected = (selection or "").strip().casefold()
        matching = [role_id for role_id, name in teams.items() if selected in {str(role_id), name.casefold()}]
        if len(matching) == 1:
            return matching[0]
        if not teams:
            raise ValueError("Du brauchst die Captain-Rolle und eine registrierte Teamrolle für dieses Spiel.")
        raise ValueError("Wähle eines deiner registrierten Teams aus der Vorschlagsliste aus.")

    @staticmethod
    def now() -> datetime:
        return datetime.now(BERLIN)

    async def _change(
        self, interaction: discord.Interaction, result_id: str | None, fields: dict | None = None,
        *, action: str, new_owner: discord.Member | None = None, score: tuple[int, int] | None = None,
        expected_update: datetime | None = None, new_team: str | None = None,
    ) -> None:
        game = self._input_game(interaction)
        admin_action = action in {"admin-edit", "delete", "transfer"}
        manager = self._is_manager(interaction)
        if admin_action and not manager:
            await interaction.response.send_message(MANAGER_REQUIRED, ephemeral=True)
            return
        if not admin_action and game is None:
            await interaction.response.send_message(self._input_channel_hint(interaction), ephemeral=True)
            return
        fields = fields or {}
        if action in {"edit", "admin-edit"} and score is None and new_team is None and all(value is None for value in fields.values()):
            await interaction.response.send_message("Gib mindestens ein Feld an, das du ändern möchtest.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            self.store.initialize()
        except STORAGE_ERRORS:
            logger.exception("Could not open the match database.")
            await interaction.edit_original_response(content=STORAGE_ERROR)
            return

        team_role = None
        notify_at = None
        now = self.now()
        try:
            match_id = None
            if result_id is not None:
                value = result_id.strip().removeprefix("#")
                if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) < 2**63:
                    raise ValueError("Wähle ein Match aus der Vorschlagsliste oder gib eine gültige Match-ID ein.")
                match_id = int(value)
            if action == "add":
                team_role = self._select_team(interaction, game, fields.pop("mein_team"))
                role = next(role for role in interaction.user.roles if role.id == team_role)
                if role.mentionable or interaction.app_permissions.mention_everyone:
                    notify_at = now

            def change(old: Match | None) -> Match:
                if action == "add":
                    return Match(
                        id=None, game=game, created_by=interaction.user.id, owner_id=interaction.user.id,
                        channel_id=interaction.channel_id, team_display_name="", team_role_id=team_role,
                        **match_fields(None, today=now.date(), **fields),
                    )
                if old is None or (not admin_action and old.channel_id != interaction.channel_id):
                    raise ValueError("In diesem Kanal gibt es kein Ergebnis mit dieser ID.")
                if not manager and not self._is_match_captain(interaction, old):
                    raise ValueError("Das Match gehört einem anderen Captain oder dir fehlt die Team- oder Captain-Rolle.")
                if expected_update is not None and old.updated_at != expected_update:
                    raise ValueError("Das Match wurde inzwischen geändert. Öffne die Aktion am Matchpost erneut.")
                if action == "delete":
                    return replace(old, status="deleted")
                if not manager and old.status != "scheduled":
                    raise ValueError("Wende dich bei Änderungen eines abgeschlossenen oder abgesagten Matches an die Verwaltung.")
                if action == "cancel":
                    return replace(old, status="cancelled", own_score=None, opponent_score=None)
                if action == "transfer":
                    if not new_owner or not self._is_team_captain(new_owner, old.team_role_id):
                        raise ValueError("Das Mitglied braucht die Captain-Rolle und die Teamrolle dieses Matches.")
                    return replace(old, owner_id=new_owner.id)
                changes = match_fields(old, today=now.date(), **fields)
                if new_team is not None:
                    role_id = discord_id(new_team.strip())
                    if role_id == old.team_role_id:
                        raise ValueError("Dieses Team ist bereits zugeordnet. Für einen Captain-Wechsel nutze `/match transfer`.")
                    if not new_owner or new_owner.bot or not self._is_team_captain(new_owner, role_id):
                        raise ValueError("Wähle beim Teamwechsel einen Captain mit der Rolle des neuen Teams.")
                    changes.update(team_role_id=role_id, owner_id=new_owner.id)
                if score is not None:
                    if old.status == "cancelled":
                        raise ValueError("Ein abgesagtes Match kann kein Ergebnis erhalten.")
                    if changes.get("scheduled_at", old.scheduled_at) > now:
                        raise ValueError("Ergebnisse können ab dem eingetragenen Spielbeginn erfasst werden.")
                    changes.update(status="completed", own_score=score[0], opponent_score=score[1])
                return replace(old, **changes)

            match = self.store.change_match(match_id, interaction.user.id, action, change, notify_at=notify_at)
        except MatchNotFound:
            await interaction.edit_original_response(content="In diesem Kanal gibt es kein Ergebnis mit dieser ID.")
            return
        except ValueError as exc:
            await interaction.edit_original_response(content=str(exc))
            return
        except (OSError, SQLiteError):
            logger.exception("Could not save a match change.")
            await interaction.edit_original_response(content=STORAGE_ERROR)
            return

        self.wake_publisher.set()
        verb = {"add": "angelegt", "delete": "gelöscht", "cancel": "abgesagt", "transfer": "übertragen"}.get(action, "aktualisiert")
        team = discord.utils.escape_mentions(discord.utils.escape_markdown(match.team_display_name))
        confirmation = f"Match `{match.id}` für **{team}** {verb}." if action == "add" else f"Match `{match.id}` {verb}."
        if team_role is not None and match.scheduled_at > now and notify_at is None:
            confirmation += " Der Bot darf die Teamrolle nicht erwähnen."
        await interaction.edit_original_response(
            content=f"{confirmation} Die Discord-Nachrichten werden im Hintergrund aktualisiert.",
            allowed_mentions=NO_MENTIONS,
        )

    @match_group.command(name="add", description="Trägt ein Match in den Kalender ein")
    @app_commands.describe(
        datum="Tag wählen oder z. B. morgen eingeben", uhrzeit="Uhrzeit wählen oder z. B. 20:30 oder 2030 eingeben",
        liga="Liga oder Turnier auswählen oder einen neuen Namen eingeben",
        gegner_team="Gegner aus früheren Matches oder neuer Name",
        mein_team="Bei genau einem Team automatisch, sonst Team auswählen",
        format=FORMAT_DESCRIPTION,
        stream_link="Öffentlicher Link zum Stream", match_link="Öffentlicher Link zur Matchseite",
    )
    async def result_add(
        self, interaction: discord.Interaction, gegner_team: str, datum: str, uhrzeit: str,
        liga: str, mein_team: str | None = None, format: str = "", stream_link: str = "", match_link: str = "",
    ) -> None:
        await self._change(interaction, None, dict(
            mein_team=mein_team, gegner_team=gegner_team, datum=datum, uhrzeit=uhrzeit,
            liga=liga, format=format, stream_link=stream_link, match_link=match_link,
        ), action="add")

    @match_group.command(name="add-form", description="Öffnet Vorschläge und das Formular für ein neues Match")
    @app_commands.describe(mein_team="Bei genau einem Team automatisch, sonst Team auswählen")
    async def result_add_form(self, interaction: discord.Interaction, mein_team: str | None = None) -> None:
        game = self._input_game(interaction)
        if game is None:
            await interaction.response.send_message(self._input_channel_hint(interaction), ephemeral=True)
            return
        try:
            team_role = self._select_team(interaction, game, mein_team)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except (OSError, SQLiteError):
            logger.exception("Could not look up eligible teams for the add form.")
            await interaction.response.send_message(STORAGE_ERROR, ephemeral=True)
            return
        suggestions = {
            "gegner_team": ("Gegner auswählen", self._history_choices(interaction, "", "opponent")),
            "liga": ("Liga oder Turnier auswählen", self._history_choices(interaction, "", "league")),
            "datum": ("Datum auswählen", await self.date_autocomplete(interaction, "")),
            "uhrzeit": ("Uhrzeit auswählen", await self.time_autocomplete(interaction, "")),
        }
        await interaction.response.send_message(
            "Wähle passende Vorschläge oder öffne das Formular direkt für eigene Angaben.",
            view=MatchSuggestionsView(self, interaction.user.id, str(team_role), suggestions), ephemeral=True,
        )

    @result_add.autocomplete("mein_team")
    @result_add_form.autocomplete("mein_team")
    async def team_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        game = self._input_game(interaction)
        if game is None:
            return []
        try:
            teams = self._eligible_teams(interaction, game)
        except STORAGE_ERRORS:
            return []
        return string_choices(sorted(((name, str(role_id)) for role_id, name in teams.items()), key=lambda team: team[0].casefold()), current)

    @match_group.command(name="edit", description="Ändert die angegebenen Felder eines eigenen Matches")
    @app_commands.describe(ergebnis_id=MATCH_SELECTION, format=f"{FORMAT_DESCRIPTION}. Mit - entfernen.")
    async def result_edit(
        self, interaction: discord.Interaction, ergebnis_id: str,
        gegner_team: str | None = None, datum: str | None = None, uhrzeit: str | None = None,
        liga: str | None = None, format: str | None = None,
        stream_link: str | None = None, match_link: str | None = None,
    ) -> None:
        await self._change(interaction, ergebnis_id, dict(
            gegner_team=gegner_team, datum=datum, uhrzeit=uhrzeit,
            liga=liga, format=format, stream_link=stream_link, match_link=match_link,
        ), action="edit")

    @match_group.command(name="admin-edit", description="Ändert ein Match als Teil der Verwaltung")
    @app_commands.describe(
        ergebnis_id=MATCH_SELECTION, format=f"{FORMAT_DESCRIPTION}. Mit - entfernen.",
        neues_team="Teamzuordnung korrigieren", neuer_captain="Zuständiger Captain des neuen Teams",
    )
    async def admin_edit(
        self, interaction: discord.Interaction, ergebnis_id: str, gegner_team: str | None = None,
        datum: str | None = None, uhrzeit: str | None = None, liga: str | None = None,
        format: str | None = None, stream_link: str | None = None, match_link: str | None = None,
        eigene_punkte: app_commands.Range[int, 0, 999] | None = None,
        gegner_punkte: app_commands.Range[int, 0, 999] | None = None,
        neues_team: str | None = None, neuer_captain: discord.Member | None = None,
    ) -> None:
        if (eigene_punkte is None) != (gegner_punkte is None):
            await interaction.response.send_message("Gib beide Punktzahlen an.", ephemeral=True)
            return
        if neuer_captain is not None and neues_team is None:
            await interaction.response.send_message("Wähle auch das neue Team oder nutze `/match transfer`.", ephemeral=True)
            return
        score = (eigene_punkte, gegner_punkte) if eigene_punkte is not None else None
        await self._change(interaction, ergebnis_id, dict(
            gegner_team=gegner_team, datum=datum, uhrzeit=uhrzeit, liga=liga, format=format,
            stream_link=stream_link, match_link=match_link,
        ), action="admin-edit", score=score, new_team=neues_team, new_owner=neuer_captain)

    @admin_edit.autocomplete("neues_team")
    async def correction_team_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not self._is_manager(interaction):
            return []
        try:
            match_id = int(getattr(interaction.namespace, "ergebnis_id", "").strip().removeprefix("#"))
            match = self.store.get_match(match_id) if 0 < match_id < 2**63 else None
            if match is None:
                return []
            teams = self.store.teams().values()
        except STORAGE_ERRORS:
            return []
        return string_choices(
            ((team["name"], str(team["role"])) for team in teams
             if team["department"] == match.game and team["role"] and team["role"] != match.team_role_id),
            current,
        )

    @match_group.command(name="result", description="Trägt den Punktestand eines Matches ein")
    @app_commands.describe(ergebnis_id=MATCH_SELECTION)
    async def match_result(
        self, interaction: discord.Interaction, ergebnis_id: str,
        eigene_punkte: app_commands.Range[int, 0, 999], gegner_punkte: app_commands.Range[int, 0, 999],
    ) -> None:
        await self.record_score(interaction, ergebnis_id, eigene_punkte, gegner_punkte)

    async def record_score(
        self, interaction: discord.Interaction, match_id: str, own: int, opponent: int,
        expected_update: datetime | None = None,
    ) -> None:
        await self._change(interaction, match_id, action="result", score=(own, opponent), expected_update=expected_update)

    @match_group.command(name="cancel", description="Sagt ein Match ab und lässt es im Kalender sichtbar")
    @app_commands.describe(ergebnis_id=MATCH_SELECTION)
    async def cancel(self, interaction: discord.Interaction, ergebnis_id: str) -> None:
        await self._change(interaction, ergebnis_id, action="cancel")

    @match_group.command(name="transfer", description="Überträgt ein Match an einen Captain desselben Teams")
    @app_commands.describe(ergebnis_id=MATCH_SELECTION)
    async def transfer(self, interaction: discord.Interaction, ergebnis_id: str, neuer_autor: discord.Member) -> None:
        if neuer_autor.bot:
            await interaction.response.send_message("Wähle ein Servermitglied ohne Bot-Konto.", ephemeral=True)
            return
        await self._change(interaction, ergebnis_id, action="transfer", new_owner=neuer_autor)

    @match_group.command(name="list", description="Zeigt deine Matches und ihre Aktionen in diesem Eingabekanal")
    @app_commands.describe(status="Standardmäßig offene Matches", team="Auf ein Team eingrenzen",
                           tage_zurueck="Ältere Termine aus der Liste auslassen", limit="Höchstzahl der Matches",
                           seite="Seite zum Öffnen")
    @app_commands.choices(status=[
        app_commands.Choice(name=label, value=value) for label, value in (
            ("Offene Matches", "open"), ("Ergebnis offen", "awaiting_result"), (LIVE_LABEL, "live"),
            ("Geplant", "scheduled"), ("Abgeschlossen", "completed"), ("Abgesagt", "cancelled"), ("Alle", "all"),
        )
    ])
    async def list_matches(
        self, interaction: discord.Interaction, seite: app_commands.Range[int, 1] = 1, status: str = "open",
        team: str | None = None, tage_zurueck: app_commands.Range[int, 0, 3650] | None = None,
        limit: app_commands.Range[int, 1, 100] | None = None,
    ) -> None:
        game = self._input_game(interaction)
        if game is None:
            await interaction.response.send_message(self._input_channel_hint(interaction), ephemeral=True)
            return
        now = self.now()
        start = None if tage_zurueck is None else datetime.combine(now.date() - timedelta(days=tage_zurueck), datetime.min.time(), BERLIN)
        try:
            role_id = self._select_team(interaction, game, team) if team is not None else None
            matches = self.store.list_matches(
                start=start, team_role_id=role_id, owner_id=interaction.user.id, channel_id=interaction.channel_id,
                scheduled_only=status in {"open", "awaiting_result", "live", "scheduled"},
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except STORAGE_ERRORS:
            await interaction.response.send_message(STORAGE_ERROR, ephemeral=True)
            return
        matches = [match for match in matches if self._is_team_captain(interaction.user, match.team_role_id)
                   and (status in {"open", "all"} or match.status_at(now) == status)]
        if status == "completed":
            matches.reverse()
        matches = matches[:limit]
        if not matches:
            message = ("Du hast in diesem Kanal keine offenen Matches. Mit `/match add` kannst du eines eintragen."
                       if status == "open" and team is None and tage_zurueck is None else "Keine Matches für diese Auswahl.")
            await interaction.response.send_message(message, ephemeral=True)
            return
        view = MatchListView(self, interaction.user.id, matches, page=seite)
        await interaction.response.send_message(
            embed=view.render(now), view=view if view.pages > 1 else None, ephemeral=True, allowed_mentions=NO_MENTIONS,
        )

    @list_matches.autocomplete("team")
    async def list_team_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self.team_autocomplete(interaction, current)

    async def open_match_action(self, interaction: discord.Interaction, match_id: int, action: str) -> None:
        try:
            match = self.store.get_match(match_id)
        except STORAGE_ERRORS:
            await interaction.response.send_message(STORAGE_ERROR, ephemeral=True)
            return
        if (match is None or match.channel_id != interaction.channel_id or self._input_game(interaction) != match.game
                or not (self._is_manager(interaction) or self._is_match_captain(interaction, match))):
            await interaction.response.send_message("Nur der zuständige Captain und die Matchverwaltung können dieses Match ändern.", ephemeral=True)
            return
        if match.status != "scheduled":
            await interaction.response.send_message("Dieses Match ist bereits abgeschlossen oder abgesagt.", ephemeral=True)
            return
        if action in {"edit", "links"}:
            await interaction.response.send_modal(MatchForm(self, match))
        elif action == "cancel":
            await interaction.response.send_message(
                f"Match `#{match.id}` wirklich absagen?", view=CancelMatchView(self, interaction.user.id, match), ephemeral=True,
            )
        elif match.scheduled_at <= self.now():
            await interaction.response.send_modal(MatchResultModal(self, match))
        else:
            await interaction.response.send_message("Ergebnisse können ab dem eingetragenen Spielbeginn erfasst werden.", ephemeral=True)

    @match_group.command(name="admin-delete", description="Löscht ein Match aus dem Kalender")
    @app_commands.describe(ergebnis_id=MATCH_SELECTION)
    async def result_delete(self, interaction: discord.Interaction, ergebnis_id: str, bestaetigen: bool = False) -> None:
        if not self._is_manager(interaction):
            await interaction.response.send_message(MANAGER_REQUIRED, ephemeral=True)
            return
        if not bestaetigen:
            await interaction.response.send_message("Setze `bestaetigen` auf Ja, um das Match auszublenden.", ephemeral=True)
            return
        await self._change(interaction, ergebnis_id, action="delete")

    @result_edit.autocomplete("ergebnis_id")
    @match_result.autocomplete("ergebnis_id")
    @cancel.autocomplete("ergebnis_id")
    @admin_edit.autocomplete("ergebnis_id")
    @result_delete.autocomplete("ergebnis_id")
    @transfer.autocomplete("ergebnis_id")
    async def match_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        command = interaction.command.name if interaction.command else ""
        admin = command in {"admin-edit", "admin-delete", "transfer"}
        manager = self._is_manager(interaction)
        if (admin and not manager) or (not admin and self._input_game(interaction) is None):
            return []
        try:
            matches = self.store.list_matches(
                owner_id=None if manager else interaction.user.id, channel_id=None if admin else interaction.channel_id,
                scheduled_only=not manager or command == "cancel",
            )
        except STORAGE_ERRORS:
            return []
        now = datetime.now(BERLIN)
        matches.sort(key=lambda match: (match.status != "scheduled", abs(match.scheduled_at - now)))
        choices = []
        query = current.strip().casefold()
        for match in matches:
            if not manager and not self._is_team_captain(interaction.user, match.team_role_id):
                continue
            if command == "result" and (match.status == "cancelled" or match.scheduled_at > now):
                continue
            label = f"#{match.id} · {match.local_start:%d.%m. %H:%M} · {match.team_display_name[:26]} – {match.opponent[:32]}"
            search = f"{label} {match.local_start:%Y-%m-%d} {match.team_display_name} {match.opponent} {match.league}"
            if query in search.casefold():
                choices.append((label, str(match.id)))
        return string_choices(choices)

    def _history_choices(
        self, interaction: discord.Interaction, current: str, field: Literal["league", "opponent"],
    ) -> list[app_commands.Choice[str]]:
        game = self._input_game(interaction)
        try:
            if interaction.command and interaction.command.name == "admin-edit":
                if not self._is_manager(interaction):
                    return []
                match_id = getattr(interaction.namespace, "ergebnis_id", "") or ""
                if match_id.isascii() and match_id.isdigit() and 0 < int(match_id) < 2**63:
                    match = self.store.get_match(int(match_id))
                    if match is not None:
                        game = match.game
            names = self.store.recent_names(game, field, current) if game else []
        except STORAGE_ERRORS:
            return []
        return string_choices((name, name) for name in names)

    @result_add.autocomplete("liga")
    @result_edit.autocomplete("liga")
    @admin_edit.autocomplete("liga")
    async def league_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return self._history_choices(interaction, current, "league")

    @result_add.autocomplete("gegner_team")
    @result_edit.autocomplete("gegner_team")
    @admin_edit.autocomplete("gegner_team")
    async def opponent_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return self._history_choices(interaction, current, "opponent")

    @result_add.autocomplete("datum")
    @result_edit.autocomplete("datum")
    @admin_edit.autocomplete("datum")
    async def date_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        today = datetime.now(BERLIN).date()
        days = {today + timedelta(days=offset): f"{label} · " for label, offset in MATCH_DAY_PRESETS.items()}
        days.update((today + timedelta(days=offset), "") for offset in range(3, 14))
        return string_choices(
            ((f"{label}{weekday_name(day)} · {day:%d.%m.%Y}", day.isoformat()) for day, label in days.items()),
            current,
        )

    @result_add.autocomplete("uhrzeit")
    @result_edit.autocomplete("uhrzeit")
    @admin_edit.autocomplete("uhrzeit")
    async def time_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.strip().replace(".", ":")
        hour_text, separator, minutes = current.partition(":")
        if separator and hour_text.isdigit():
            current = f"{hour_text.zfill(2)}:{minutes}"
        minute_options = (0, 15, 30, 45) if current else (0, 30)
        times = (f"{hour:02d}:{minute:02d}" for hour in (*range(18, 24), *range(18)) for minute in minute_options)
        matches = [time for time in times if time.startswith(current) or time.lstrip("0").startswith(current)]
        with suppress(ValueError):
            matches.insert(0, parse_match_time(current).strftime("%H:%M"))
        return string_choices((time, time) for time in dict.fromkeys(matches))

    @result_add.autocomplete("format")
    @result_edit.autocomplete("format")
    @admin_edit.autocomplete("format")
    async def format_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        formats = ("BO1", "BO2", "BO3", "BO5", "BO7")
        return string_choices(((series, series) for series in formats), current)

    @calendar_group.command(name="refresh", description="Stellt die Ergebnisnachrichten einer Kalenderwoche wieder her")
    @app_commands.describe(woche="ISO-Kalenderwoche wie 2027-W01, standardmäßig die aktuelle Woche")
    async def result_sync(self, interaction: discord.Interaction, woche: str | None = None) -> None:
        year, number, _ = datetime.now(BERLIN).isocalendar()
        await self._repair_calendar(interaction, woche if woche is not None else f"{year:04d}-W{number:02d}")

    @result_sync.autocomplete("woche")
    async def week_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not self._is_manager(interaction):
            return []
        year, number, _ = datetime.now(BERLIN).isocalendar()
        this_week = f"{year:04d}-W{number:02d}"
        try:
            weeks = self.store.calendar_weeks()
        except STORAGE_ERRORS:
            return []
        choices = [(f"Aktuelle Woche · {this_week}", this_week)]
        choices.extend((f"KW {week[-2:]} / {week[:4]}", week) for week in weeks if week != this_week)
        return string_choices(choices, current)

    @calendar_group.command(name="rebuild", description="Erstellt den Wochenkalender in chronologischer Reihenfolge neu")
    async def rebuild(self, interaction: discord.Interaction, bestaetigen: bool = False) -> None:
        if not self._is_manager(interaction):
            await interaction.response.send_message(MANAGER_REQUIRED, ephemeral=True)
            return
        if not bestaetigen:
            await interaction.response.send_message(
                "Beim Neuaufbau ändern sich die Links der Wochenposts. Setze `bestaetigen` auf Ja.", ephemeral=True,
            )
            return
        await self._repair_calendar(interaction, None)

    async def _repair_calendar(self, interaction: discord.Interaction, week: str | None) -> None:
        if not self._is_manager(interaction):
            await interaction.response.send_message(MANAGER_REQUIRED, ephemeral=True)
            return
        try:
            week = parse_week(week) if week is not None else None
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            self.store.request_calendar(interaction.user.id, week)
        except STORAGE_ERRORS:
            await interaction.edit_original_response(content=STORAGE_ERROR)
            return
        self.wake_publisher.set()
        message = "Der Kalender wird im Hintergrund neu aufgebaut." if week is None else f"Die Woche {week} wird im Hintergrund synchronisiert."
        await interaction.edit_original_response(content=message)


async def setup(bot: commands.Bot) -> None:
    try:
        settings = ResultsSettings.from_env(GUILD_ID, CLUB_DB_FILE, teams_file=TEAMS_FILE)
    except ValueError as exc:
        logger.error("Match results are disabled: %s", exc)
        return
    if settings is not None:
        if not set(settings.input_channels.values()) <= TEAM_DEPARTMENTS.keys():
            logger.error("Match results need input channels mapped to configured team departments.")
            return
        await bot.add_cog(MatchResultsCog(bot, settings), guild=discord.Object(id=settings.guild_id))


def run_results_only(token: str) -> None:
    """Use a separate test guild and synchronize only the match results cog."""
    try:
        guild_id = discord_id(os.getenv("RESULTS_TEST_GUILD_ID", "").strip())
        if guild_id == GUILD_ID:
            raise ValueError("RESULTS_TEST_GUILD_ID muss auf einen separaten Discord-Testserver zeigen.")
        settings = ResultsSettings.from_env(guild_id, TEST_CLUB_DB_FILE, teams_file=TEST_TEAMS_FILE)
        if not token or settings is None:
            raise ValueError("Setze DISCORD_TOKEN, RESULTS_CHANNEL_ID und RESULTS_INPUT_CHANNELS für die Test-App.")
    except ValueError as exc:
        raise SystemExit(f"Results-Testmodus: {exc}") from exc

    class ResultsTestBot(commands.Bot):
        async def setup_hook(self) -> None:
            guild = discord.Object(id=settings.guild_id)
            await self.add_cog(MatchResultsCog(self, settings), guild=guild)
            expected = {command.name for command in self.tree.get_commands(guild=guild)}
            registered = await self.tree.fetch_commands(guild=guild)
            if any(command.type != discord.AppCommandType.chat_input or command.name not in expected | LEGACY_COMMANDS for command in registered):
                raise discord.ClientException("Die Test-App hat weitere Befehle auf diesem Server. Verwende eine separate Results-Test-App.")
            await self.tree.sync(guild=guild)

    client = ResultsTestBot(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
    client.run(token, log_handler=None)
