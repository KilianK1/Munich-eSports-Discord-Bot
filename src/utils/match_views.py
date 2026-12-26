"""Match post controls, private confirmation and match list."""

from datetime import datetime
from re import Match as RegexMatch
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from matches.models import Match
from utils.match_results import LIVE_LABEL, display_game, team_pair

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


class MatchAction(discord.ui.DynamicItem[discord.ui.Button], template=r"match:(?P<id>[1-9][0-9]{0,18}):(?P<action>edit|links|cancel|result)"):
    def __init__(self, match_id: int, action: str, button: discord.ui.Button):
        super().__init__(button)
        self.match_id = match_id
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: RegexMatch[str]):
        return cls(int(match["id"]), match["action"], item)

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("MatchResultsCog")
        if cog is None:
            await interaction.response.send_message("Die Matchverwaltung ist gerade nicht verfügbar.", ephemeral=True)
            return
        await cog.open_match_action(interaction, self.match_id, self.action)


def match_actions(match: Match, now: datetime) -> discord.ui.ActionRow | None:
    if match.status != "scheduled":
        return None
    row = discord.ui.ActionRow()
    for action, label, style in (
        ("edit", "Bearbeiten", discord.ButtonStyle.secondary),
        ("cancel", "Absagen", discord.ButtonStyle.danger),
        ("result", "Ergebnis eintragen", discord.ButtonStyle.primary),
    ):
        button = discord.ui.Button(label=label, style=style, custom_id=f"match:{match.id}:{action}",
                                   disabled=action == "result" and match.scheduled_at > now)
        row.add_item(MatchAction(match.id, action, button))
    return row


class CancelMatchView(CaptainView):
    def __init__(self, cog: "MatchResultsCog", author_id: int, match: Match):
        super().__init__(cog, author_id)
        self.match = match

    @discord.ui.button(label="Absage bestätigen", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._change(
            interaction, str(self.match.id), action="cancel", expected_update=self.match.updated_at,
        )


class MatchListView(CaptainView):
    PAGE_SIZE = 10

    def __init__(self, cog: "MatchResultsCog", author_id: int, matches: list[Match], page: int):
        super().__init__(cog, author_id)
        self.matches = matches
        self.pages = (len(matches) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
        self.page = min(page, self.pages)

    def render(self, now: datetime) -> discord.Embed:
        start = (self.page - 1) * self.PAGE_SIZE
        matches = self.matches[start:start + self.PAGE_SIZE]
        self.previous.disabled = self.page == 1
        self.next_page.disabled = self.page == self.pages
        labels = {"scheduled": "Geplant", "live": LIVE_LABEL, "awaiting_result": "Ergebnis offen",
                  "completed": "Abgeschlossen", "cancelled": "Abgesagt"}
        title = f"Deine Matches · Seite {self.page}/{self.pages}" if self.pages > 1 else "Deine Matches"
        embed = discord.Embed(title=title)
        for match in matches:
            game = display_game(self.cog.settings.with_current_icon(match))
            post = self.cog.store.post(f"match:{match.id}")
            link = "Matchpost wird veröffentlicht"
            if post and post["pages"] and (message_id := post["pages"][0]["message_id"]):
                link = f"[Matchpost öffnen](https://discord.com/channels/{self.cog.settings.guild_id}/{post['channel_id']}/{message_id})"
            embed.add_field(
                name=f"#{match.id} · {game} · {labels[match.status_at(now)]}",
                value=f"{match.local_start:%d.%m.%Y um %H:%M} Uhr · {team_pair(match, show_result=True)}\n{link}", inline=False,
            )
        return embed

    @discord.ui.button(label="Zurück", row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn_page(interaction, -1)

    @discord.ui.button(label="Weiter", row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn_page(interaction, 1)

    async def _turn_page(self, interaction: discord.Interaction, step: int) -> None:
        self.page = max(1, min(self.pages, self.page + step))
        await interaction.response.edit_message(embed=self.render(self.cog.now()), view=self)


class MatchSuggestionSelect(discord.ui.Select):
    def __init__(self, field: str, label: str, choices: list[app_commands.Choice[str]], row: int):
        super().__init__(placeholder=label, min_values=0, row=row, options=[
            discord.SelectOption(label=choice.name, value=choice.value) for choice in choices
        ])
        self.field = field

    async def callback(self, interaction: discord.Interaction) -> None:
        for option in self.options:
            option.default = option.value in self.values
        await interaction.response.edit_message(view=self.view)


class MatchSuggestionsView(CaptainView):
    def __init__(
        self, cog: "MatchResultsCog", author_id: int, team: str,
        suggestions: dict[str, tuple[str, list[app_commands.Choice[str]]]],
    ):
        super().__init__(cog, author_id)
        self.team = team
        for row, (field, (label, choices)) in enumerate(suggestions.items()):
            if choices:
                self.add_item(MatchSuggestionSelect(field, label, choices, row))

    @discord.ui.button(label="Formular öffnen", style=discord.ButtonStyle.primary, row=4)
    async def open_form(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        fields = {
            item.field: option.value
            for item in self.children if isinstance(item, MatchSuggestionSelect)
            for option in item.options if option.default
        }
        await interaction.response.send_modal(MatchForm(self.cog, team=self.team, prefill=fields))


class MatchForm(discord.ui.Modal):
    def __init__(
        self, cog: "MatchResultsCog", match: Match | None = None, *, team: str | None = None,
        prefill: dict[str, str] | None = None,
    ):
        super().__init__(title="Match bearbeiten" if match else "Match eintragen", timeout=300)
        self.cog = cog
        self.match = match
        self.team = team
        prefill = prefill or {}
        suggested_kickoff = " ".join(prefill[field] for field in ("datum", "uhrzeit") if field in prefill)
        self.opponent = discord.ui.TextInput(default=match.opponent if match else prefill.get("gegner_team"), max_length=80)
        self.kickoff = discord.ui.TextInput(default=f"{match.local_start:%d.%m.%Y %H:%M}" if match else suggested_kickoff, max_length=40)
        self.league = discord.ui.TextInput(default=match.league if match else prefill.get("liga"), max_length=80)
        self.series = discord.ui.TextInput(default=match.format if match else None, required=False, max_length=24)
        links = None
        if match and (match.stream_url or match.match_page_url):
            links = f"{match.stream_url or '-'}\n{match.match_page_url or '-'}"
        self.links = discord.ui.TextInput(default=links, required=False, style=discord.TextStyle.paragraph, max_length=610)
        self.add_item(discord.ui.Label(text="Gegner", component=self.opponent))
        self.add_item(discord.ui.Label(text="Datum und Uhrzeit", component=self.kickoff, description="Zum Beispiel morgen 20:30"))
        self.add_item(discord.ui.Label(text="Liga oder Turnier", component=self.league))
        self.add_item(discord.ui.Label(text="Serienformat", component=self.series, description="Zum Beispiel BO3"))
        self.add_item(discord.ui.Label(
            text="Öffentliche Links", component=self.links,
            description="Erste Zeile Stream, zweite Zeile Matchseite. - überspringt oder entfernt den Link.",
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
        if self.match is None:
            await self.cog._change(interaction, None, fields | {"mein_team": self.team}, action="add")
        else:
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
