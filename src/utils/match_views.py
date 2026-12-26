"""Private Discord controls for a captain's matches."""

from datetime import datetime
from typing import TYPE_CHECKING

import discord

from matches.models import Match
from utils.match_results import display_game, team_pair

if TYPE_CHECKING:
    from cogs.match_results import MatchResultsCog


class CaptainView(discord.ui.View):
    def __init__(self, cog: "MatchResultsCog", author_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message("Diese Ansicht gehört einem anderen Nutzer.", ephemeral=True)
        return False


class MatchActionsView(CaptainView):
    def __init__(self, cog: "MatchResultsCog", author_id: int, match: Match, now: datetime):
        super().__init__(cog, author_id)
        self.match = match
        self.confirming_cancel = False
        closed = match.status != "scheduled"
        self.edit.disabled = self.cancel.disabled = closed
        self.result.disabled = closed or match.scheduled_at > now

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if (self.cog._input_game(interaction) == self.match.game
                and interaction.channel_id == self.match.channel_id
                and self.cog._is_team_captain(interaction.user, self.match.team_role_id)):
            return True
        await interaction.response.send_message("Dir fehlt der Zugriff auf dieses Match.", ephemeral=True)
        return False

    @discord.ui.button(label="Bearbeiten")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(MatchEditModal(self.cog, self.match))

    @discord.ui.button(label="Absagen", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.confirming_cancel:
            self.confirming_cancel = True
            button.label = "Absage bestätigen"
            await interaction.response.edit_message(view=self)
            return
        await self.cog._change(
            interaction, str(self.match.id), action="cancel", expected_update=self.match.updated_at,
        )

    @discord.ui.button(label="Ergebnis eintragen", style=discord.ButtonStyle.primary)
    async def result(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(MatchResultModal(self.cog, self.match))


class MatchListView(CaptainView):
    PAGE_SIZE = 10

    def __init__(self, cog: "MatchResultsCog", author_id: int, matches: list[Match], page: int):
        super().__init__(cog, author_id)
        self.matches = matches
        self.pages = (len(matches) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
        self.page = min(page, self.pages)
        if self.pages == 1:
            self.remove_item(self.previous)
            self.remove_item(self.next_page)

    def render(self, now: datetime) -> discord.Embed:
        start = (self.page - 1) * self.PAGE_SIZE
        matches = self.matches[start:start + self.PAGE_SIZE]
        self.select.options = [
            discord.SelectOption(label=f"#{match.id} · {match.local_start:%d.%m. %H:%M} · {match.opponent}"[:100], value=str(match.id))
            for match in matches
        ]
        self.previous.disabled = self.page == 1
        self.next_page.disabled = self.page == self.pages
        labels = {"scheduled": "Geplant", "live": "Voraussichtlich live", "awaiting_result": "Ergebnis offen",
                  "completed": "Abgeschlossen", "cancelled": "Abgesagt"}
        title = f"Deine Matches · Seite {self.page}/{self.pages}" if self.pages > 1 else "Deine Matches"
        embed = discord.Embed(title=title)
        for match in matches:
            game = display_game(self.cog.settings.with_current_icon(match))
            embed.add_field(
                name=f"#{match.id} · {game} · {labels[match.status_at(now)]}",
                value=f"{match.local_start:%d.%m.%Y um %H:%M} Uhr · {team_pair(match, show_result=True)}", inline=False,
            )
        return embed

    @discord.ui.select(placeholder="Match auswählen")
    async def select(self, interaction: discord.Interaction, selection: discord.ui.Select) -> None:
        await self.cog.open_list_match(interaction, int(selection.values[0]))

    @discord.ui.button(label="Zurück", row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn_page(interaction, -1)

    @discord.ui.button(label="Weiter", row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn_page(interaction, 1)

    async def _turn_page(self, interaction: discord.Interaction, step: int) -> None:
        self.page = max(1, min(self.pages, self.page + step))
        await interaction.response.edit_message(embed=self.render(self.cog.now()), view=self)


class MatchEditModal(discord.ui.Modal, title="Match bearbeiten"):
    def __init__(self, cog: "MatchResultsCog", match: Match):
        super().__init__(timeout=300)
        self.cog = cog
        self.match = match
        self.opponent = discord.ui.TextInput(default=match.opponent, max_length=80)
        self.kickoff = discord.ui.TextInput(default=f"{match.local_start:%d.%m.%Y %H:%M}", max_length=40)
        self.league = discord.ui.TextInput(default=match.league, max_length=80)
        self.series = discord.ui.TextInput(default=match.format, required=False, max_length=24)
        self.links = discord.ui.TextInput(
            default=f"{match.stream_url or '-'}\n{match.match_page_url or '-'}",
            required=False, style=discord.TextStyle.paragraph, max_length=610,
        )
        self.add_item(discord.ui.Label(text="Gegner", component=self.opponent))
        self.add_item(discord.ui.Label(text="Datum und Uhrzeit", component=self.kickoff, description="Zum Beispiel morgen 20:30"))
        self.add_item(discord.ui.Label(text="Liga oder Turnier", component=self.league))
        self.add_item(discord.ui.Label(text="Serienformat", component=self.series, description="Zum Beispiel BO3"))
        self.add_item(discord.ui.Label(
            text="Öffentliche Links", component=self.links,
            description="Erste Zeile Stream, zweite Zeile Matchseite. - entfernt den jeweiligen Link.",
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parts = self.kickoff.value.split()
        if len(parts) != 2:
            await interaction.response.send_message("Gib Datum und Uhrzeit an, zum Beispiel `morgen 20:30`.", ephemeral=True)
            return
        day, start_time = parts
        stream, _, match_page = self.links.value.partition("\n")
        fields = dict(gegner_team=self.opponent.value, datum=day, uhrzeit=start_time, liga=self.league.value,
                      format=self.series.value, stream_link=stream, match_link=match_page)
        await self.cog._change(interaction, str(self.match.id), fields, action="edit", expected_update=self.match.updated_at)


class MatchResultModal(discord.ui.Modal, title="Matchergebnis eintragen"):
    own_score = discord.ui.TextInput(label="Eigene Punkte", max_length=3)
    opponent_score = discord.ui.TextInput(label="Punkte des Gegners", max_length=3)

    def __init__(self, cog: "MatchResultsCog", match: Match):
        super().__init__(timeout=300)
        self.cog = cog
        self.match = match

    async def on_submit(self, interaction: discord.Interaction) -> None:
        scores = (self.own_score.value.strip(), self.opponent_score.value.strip())
        if not all(score.isascii() and score.isdecimal() and len(score) <= 3 for score in scores):
            await interaction.response.send_message("Gib zwei ganze Punktzahlen zwischen 0 und 999 ein.", ephemeral=True)
            return
        await self.cog.record_score(interaction, str(self.match.id), int(scores[0]), int(scores[1]), self.match.updated_at)
