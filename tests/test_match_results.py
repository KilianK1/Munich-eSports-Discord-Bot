import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ext import commands

import bot
from cogs.match_results import MatchResultsCog
from config import GUILD_ID, STAFF_ROLE_ID
from utils.match_results import ResultsSettings
from utils.match_views import MatchAction


CAPTAIN = 50
TEAM = 51
RL_TEAM = 53


def http_error(error, status):
    return error(SimpleNamespace(status=status, reason="test response"), "simulated Discord response")


@pytest.fixture
def results(tmp_path, monkeypatch):
    class TestClock(datetime):
        instant = datetime(2026, 12, 25, 16, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr("cogs.match_results.datetime", TestClock)
    guild_roles = {role: SimpleNamespace(id=role, name=str(role), mentionable=True) for role in (TEAM, RL_TEAM)}
    guild = SimpleNamespace(id=GUILD_ID, get_role=guild_roles.get)
    author = SimpleNamespace(id=999)
    next_message_id = iter(range(1000, 10000))

    def make_channel():
        channel = Mock(spec=discord.TextChannel, guild=guild)
        channel.messages = {}
        channel.pings = []
        channel.lose_next_response = False

        async def send(content, **kwargs):
            mentions = kwargs["allowed_mentions"].to_dict()
            message_id = next(next_message_id)
            message = SimpleNamespace(id=message_id, author=author)

            def update(content, embeds, view):
                message.content = content or ""
                message.embeds = embeds
                message.view = view
                message.components = [discord.Container(card, None) for card in view.to_components()] if view else []

            update(content, kwargs.get("embeds", []), kwargs.get("view"))
            assert mentions.pop("parse") == []
            if mentions:
                role, = mentions["roles"]
                assert f"<@&{role}>" in match_card_text(message)
                channel.pings.append((message_id, role))

            async def edit(*, content, allowed_mentions, embeds, view):
                assert allowed_mentions.to_dict() == {"parse": []}
                update(content, embeds, view)

            async def delete():
                channel.messages.pop(message_id)

            message.edit = edit
            message.delete = delete
            channel.messages[message_id] = message
            if channel.lose_next_response:
                channel.lose_next_response = False
                raise http_error(discord.HTTPException, 500)
            return message

        async def missing_message(**kwargs):
            raise http_error(discord.NotFound, 404)

        async def history(**kwargs):
            for message in reversed(list(channel.messages.values())):
                yield message

        missing = SimpleNamespace(edit=missing_message, delete=missing_message)
        channel.send = AsyncMock(side_effect=send)
        channel.get_partial_message.side_effect = lambda message_id: channel.messages.get(message_id, missing)
        channel.history = history
        return channel

    input_channel, other_input, output_channel = make_channel(), make_channel(), make_channel()
    input_channel.mention = "<#10>"
    input_channel.permissions_for.return_value = SimpleNamespace(view_channel=True)
    other_input.permissions_for.return_value = SimpleNamespace(view_channel=False)
    guild.get_channel = {10: input_channel, 11: other_input, 20: output_channel}.get
    client = SimpleNamespace(user=author, get_channel=guild.get_channel,
                             get_guild=lambda guild_id: guild if guild.id == guild_id else None)
    settings = ResultsSettings(GUILD_ID, 20, {10: "VAL", 11: "RL"}, tmp_path / "data" / "results.sqlite",
                               CAPTAIN, frozenset({STAFF_ROLE_ID}))
    cog = MatchResultsCog(client, settings)
    client.get_cog = lambda name: cog if name == "MatchResultsCog" else None
    cog.store.save_team(str(TEAM), dict(department="VAL", name="München", role=TEAM, texts=[81], voice=71))
    cog.store.save_team(str(RL_TEAM), dict(department="RL", name="Main", role=RL_TEAM, texts=[83], voice=73))
    next_interaction_id = iter(range(2000, 3000))

    def interaction(*, user_id=42, channel_id=10, guild_id=GUILD_ID, roles=None, manage_guild=False, command=None, **options):
        if roles is None:
            roles = (CAPTAIN, RL_TEAM if channel_id == 11 else TEAM)
        return SimpleNamespace(
            id=next(next_interaction_id), channel_id=channel_id, guild_id=guild_id,
            guild=guild if guild_id == guild.id else None,
            user=SimpleNamespace(id=user_id, roles=[guild_roles.get(role, SimpleNamespace(id=role, name=str(role), mentionable=True)) for role in roles]),
            permissions=SimpleNamespace(manage_guild=manage_guild),
            app_permissions=SimpleNamespace(mention_everyone=False),
            client=client,
            command=SimpleNamespace(name=command) if command else None, namespace=SimpleNamespace(**options),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

    async def add(ctx=None, *, publish=True, **options):
        ctx = ctx or interaction()
        fields = dict(gegner_team="Gegner", datum="31.12.2026", uhrzeit="19:00", liga="Winterliga")
        await cog.result_add.callback(cog, ctx, **(fields | options))
        if ctx.edit_original_response.await_count and "angelegt" in reply(ctx):
            ctx.match_id = reply(ctx).split("`")[1]
            if publish:
                await cog.retry_publications()
        return ctx

    return SimpleNamespace(cog=cog, client=client, settings=settings, clock=TestClock, input=input_channel, output=output_channel,
                           guild=guild, guild_roles=guild_roles,
                           interaction=interaction, add=add)


def content(channel):
    parts = []
    for message in channel.messages.values():
        parts.append(message.content)
        parts.append(match_card_text(message))
        for embed in message.embeds:
            parts.extend((embed.title or "", embed.description or ""))
            parts.extend(f"{field.name}\n{field.value}" for field in embed.fields)
    return "\n".join(parts)


def match_card_text(message):
    if message.view is None:
        return ""
    return "\n".join(item.content for item in message.view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def match_buttons(message):
    return {item.action: item for item in message.view.walk_children() if isinstance(item, MatchAction)}


def reply(interaction):
    return interaction.edit_original_response.await_args.kwargs["content"]


def match_message(results, match_id):
    message_id = results.cog.store.post(f"match:{match_id}")["pages"][0]["message_id"]
    return results.input.messages[message_id]


def test_result_lifecycle_moves_week_and_preserves_fields(results):
    async def run():
        original = await results.add(stream_link="https://example.com/stream(2)", format="BO3")
        result_id = original.match_id
        old_post = next(iter(results.output.messages))
        input_post = next(iter(results.input.messages))
        assert "KW 53/2026" in content(results.output)
        assert "Geplant" not in content(results.output)
        assert "Ergebnis-ID" not in content(results.input)
        assert "**VALORANT · Geplant**" in match_card_text(results.input.messages[input_post])
        assert "[Stream](https://example.com/stream%282%29)" in content(results.input)
        week_card, = results.output.messages[old_post].embeds
        assert week_card.description.startswith(
            "### Donnerstag, 31.12.\n\n**VALORANT · Winterliga**\n\n"
            "⚔️ **München – Gegner**\n⏰ 19:00 · BO3 · [Stream]"
        )

        edit = results.interaction()
        await results.cog.result_edit.callback(results.cog, edit, result_id, uhrzeit=" 20:30 ")
        results.clock.instant = datetime(2026, 12, 31, 21, tzinfo=timezone.utc)
        await results.cog.match_result.callback(results.cog, results.interaction(), result_id, 2, 1)
        await results.cog.retry_publications()
        assert list(results.output.messages) == [old_post]
        assert "20:30 Uhr" in content(results.input)
        assert "2:1" in content(results.output)
        assert "**München 2:1 Gegner**" in match_card_text(results.input.messages[input_post])
        assert "**VALORANT · Winterliga**\n\n⚔️ **München 2:1 Gegner**\n⏰ 20:30 · BO3" in (
            results.output.messages[old_post].embeds[0].description
        )

        move = results.interaction(roles=[STAFF_ROLE_ID])
        await results.cog.admin_edit.callback(results.cog, move, result_id, datum="04.01.27", stream_link="-")
        await results.cog.retry_publications()
        assert "KW 01/2027" in content(results.output)
        assert "⏰ 20:30" in content(results.output)
        assert "example.com" not in content(results.output)
        assert old_post not in results.output.messages
        assert list(results.input.messages) == [input_post]

        restarted = MatchResultsCog(results.client, results.settings)
        delete = results.interaction(roles=[STAFF_ROLE_ID], user_id=55)
        await restarted.result_delete.callback(restarted, delete, result_id, True)
        await restarted.retry_publications()
        assert not restarted.store.list_matches() and not restarted.store.jobs() and not restarted.store.post_keys()
        assert not results.input.messages and not results.output.messages

    asyncio.run(run())


def test_writes_are_scoped_to_guild_input_channel_and_author_or_staff(results):
    async def run():
        for kwargs in ({"channel_id": 20}, {"guild_id": 123}):
            blocked = await results.add(results.interaction(**kwargs))
            blocked.response.send_message.assert_awaited_once()
            if "channel_id" in kwargs:
                assert "<#10>" in blocked.response.send_message.await_args.args[0]
        assert not results.cog.store.list_matches()

        original = await results.add()
        for intruder in (results.interaction(user_id=99), results.interaction(channel_id=11)):
            await results.cog.match_result.callback(results.cog, intruder, original.match_id, 2, 0)
            assert "aktualisiert" not in reply(intruder)
        await results.cog.result_delete.callback(results.cog, results.interaction(user_id=99), original.match_id, True)
        assert results.cog.store.get_match(int(original.match_id)) is not None
        assert results.cog.store.get_match(int(original.match_id)).status == "scheduled"
        assert "**München – Gegner**" in content(results.output)

    asyncio.run(run())


def test_team_selection_and_archive_survive_rename_and_delete(results):
    async def run():
        store = results.cog.store
        academy = dict(department="VAL", name="Academy", role=52, voice=72, texts=[82])
        store.save_team("52", academy)
        results.guild_roles[52] = SimpleNamespace(id=52, name="Academy", mentionable=True)
        unauthorized = await results.add(results.interaction(roles=[TEAM]))
        assert "Captain-Rolle" in reply(unauthorized)
        ambiguous = await results.add(results.interaction(roles=[CAPTAIN, TEAM, 52]))
        assert "Vorschlagsliste" in reply(ambiguous)
        eligible = results.interaction(roles=[CAPTAIN, TEAM, 52, RL_TEAM], command="add")
        suggestions = await results.cog.team_autocomplete(eligible, "Academy")
        assert [(choice.name, choice.value) for choice in suggestions] == [("Academy", "52")]
        added = await results.add(results.interaction(roles=[CAPTAIN, 52, RL_TEAM]))
        assert store.get_match(int(added.match_id)).team_display_name == "Academy"
        assert results.input.pings == [(match_message(results, added.match_id).id, 52)]

        store.save_team("52", {**academy, "name": "Neuer Teamname"})
        await results.cog.retry_publications()
        assert "Neuer Teamname" in content(results.output)
        assert "<@&52> – Gegner" in content(results.input)
        store.retire_team("52")
        del results.guild_roles[52]
        store.save_team("54", {**academy, "name": "Neuer Teamname", "role": 54})
        store.request_calendar(42, None)
        await results.cog.retry_publications()
        assert "Neuer Teamname – Gegner" in content(results.input)
        assert "<@&52>" not in content(results.input)
        assert "Neuer Teamname" in content(results.output)
        assert not store.list_matches(team_role_id=54)
        assert not await results.cog.team_autocomplete(results.interaction(roles=[CAPTAIN, 52]), "")

    asyncio.run(run())


def test_match_setup_suggests_recent_competitions_and_accepts_new_names(results):
    async def run():
        older = await results.add(publish=False, gegner_team="Stadt Nord", liga="BÖ Cup")
        own = await results.add(publish=False, gegner_team="Stadt Süd", liga="Bö Cup")
        await results.add(results.interaction(channel_id=11), publish=False, liga="Rocket League Open")
        ctx = results.interaction(command="add")

        assert [choice.value for choice in await results.cog.league_autocomplete(ctx, "bö")] == ["Bö Cup"]
        assert [choice.value for choice in await results.cog.opponent_autocomplete(ctx, "stadt")] == ["Stadt Süd", "Stadt Nord"]
        assert not await results.cog.league_autocomplete(ctx, "rocket")
        tomorrow = (await results.cog.date_autocomplete(ctx, "morgen"))[0]
        assert (tomorrow.name, tomorrow.value) == ("Morgen · Samstag · 26.12.2026", "2026-12-26")
        assert [choice.value for choice in await results.cog.time_autocomplete(ctx, "7:")] == ["07:00", "07:15", "07:30", "07:45"]
        assert [choice.value for choice in await results.cog.time_autocomplete(ctx, "20.40")] == ["20:40"]
        assert [choice.value for choice in await results.cog.time_autocomplete(ctx, "2030")] == ["20:30"]
        assert [choice.value for choice in await results.cog.format_autocomplete(ctx, "3")] == ["BO3"]

        new = await results.add(publish=False, liga="Neues Turnier", datum="Übermorgen", uhrzeit="2030")
        match = results.cog.store.get_match(int(new.match_id))
        assert match.league == "Neues Turnier"
        assert match.local_start.strftime("%Y-%m-%d %H:%M") == "2026-12-27 20:30"
        staff_edit = results.interaction(channel_id=20, roles=[STAFF_ROLE_ID], command="admin-edit", ergebnis_id=own.match_id)
        assert [choice.value for choice in await results.cog.league_autocomplete(staff_edit, "bö")] == ["Bö Cup"]
        assert results.cog.store.get_match(int(older.match_id)).league == "BÖ Cup"

    asyncio.run(run())


def test_persistent_match_actions_match_user_permissions(results):
    async def run():
        own = await results.add(gegner_team="Eigener Gegner", datum="25.12.26", uhrzeit="10:00")
        own.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        assert "view" not in own.edit_original_response.await_args.kwargs and "embed" not in own.edit_original_response.await_args.kwargs
        message = match_message(results, own.match_id)
        assert message.view.is_persistent()
        assert [action.item.label for action in match_buttons(message).values()] == ["Bearbeiten", "Absagen", "Ergebnis eintragen"]
        foreign = await results.add(results.interaction(user_id=82), publish=False, gegner_team="Fremder Gegner")
        other_channel = await results.add(results.interaction(channel_id=11), publish=False)
        captain = results.interaction(command="edit")
        choices = await results.cog.match_autocomplete(captain, "gegner")
        assert [choice.value for choice in choices] == [own.match_id]
        assert "Eigener Gegner" in choices[0].name
        forbidden = results.interaction(command="admin-delete")
        assert not await results.cog.match_autocomplete(forbidden, "")
        staff = results.interaction(channel_id=20, roles=[STAFF_ROLE_ID], command="admin-delete")
        assert {choice.value for choice in await results.cog.match_autocomplete(staff, "")} == {own.match_id, foreign.match_id, other_channel.match_id}

        await results.cog.list_matches.callback(results.cog, captain)
        listing = captain.response.send_message.await_args.kwargs
        assert listing["view"] is None
        assert f"https://discord.com/channels/{GUILD_ID}/10/{message.id}" in listing["embed"].fields[0].value
        action = match_buttons(message)["result"]
        for denied in (results.interaction(user_id=82), results.interaction(roles=[CAPTAIN]), results.interaction(guild_id=123)):
            await action.callback(denied)
            denied.response.send_modal.assert_not_called()
            assert denied.response.send_message.await_args.kwargs["ephemeral"]
        restarted = MatchResultsCog(results.client, results.settings)
        captain.client = SimpleNamespace(get_cog=lambda name: restarted)
        await action.callback(captain)
        assert captain.response.send_modal.await_args.args[0].match.id == int(own.match_id)
        assert captain.response.send_modal.await_args.args[0].cog is restarted

    asyncio.run(run())


def test_open_match_list_has_navigation_buttons(results):
    async def run():
        for index in range(11):
            await results.add(publish=False, gegner_team=f"Team {index + 1:02d}")
        ctx = results.interaction(command="list")
        await results.cog.list_matches.callback(results.cog, ctx)
        shown = ctx.response.send_message.await_args.kwargs
        view = shown["view"]
        assert len(shown["embed"].fields) == 10
        assert view.previous.disabled and not view.next_page.disabled
        await view.next_page.callback(ctx)
        page = ctx.response.edit_message.await_args.kwargs["embed"]
        assert page.title.endswith("2/2") and len(page.fields) == 1
        assert view.next_page.disabled and not view.previous.disabled
        await view.previous.callback(ctx)
        assert ctx.response.edit_message.await_args.kwargs["embed"].title.endswith("1/2")

    asyncio.run(run())


def test_match_post_edit_preserves_fields_and_rejects_stale_submissions(results):
    async def run():
        created = await results.add(format="BO3", stream_link="https://example.com/stream",
                                    match_link="https://example.com/match")
        message = match_message(results, created.match_id)
        ctx = results.interaction()
        await match_buttons(message)["edit"].callback(ctx)
        modal = ctx.response.send_modal.await_args.args[0]
        assert modal.kickoff.default == "31.12.2026 19:00"
        assert modal.series.default == "BO3"
        assert modal.links.default == "https://example.com/stream\nhttps://example.com/match"
        modal.kickoff._value = "morgen 2030"
        modal.links._value = "-\nhttps://example.com/match"
        await modal.on_submit(ctx)

        match = results.cog.store.get_match(int(created.match_id))
        assert match.local_start.strftime("%d.%m. %H:%M") == "26.12. 20:30"
        assert match.format == "BO3"
        assert not match.stream_url and match.match_page_url == "https://example.com/match"
        await modal.on_submit(ctx)
        assert "inzwischen geändert" in reply(ctx)

    asyncio.run(run())


def test_add_form_infers_team_and_uses_match_publication(results):
    async def run():
        cog = results.cog
        for denied in (results.interaction(channel_id=20), results.interaction(roles=[TEAM])):
            await cog.result_add_form.callback(cog, denied)
            denial = denied.response.send_message.await_args.kwargs
            assert denial["ephemeral"] and "view" not in denial

        ctx = results.interaction()
        await cog.result_add_form.callback(cog, ctx)
        response = ctx.response.send_message.await_args.kwargs
        assert response["ephemeral"]
        view = response["view"]
        assert {item.field for item in view.children if isinstance(item, discord.ui.Select)} == {"datum", "uhrzeit"}
        opening = results.interaction()
        await view.open_form.callback(opening)
        modal = opening.response.send_modal.await_args.args[0]
        assert modal.title == "Match eintragen" and len(modal.children) == 5
        assert modal.links.default is None and not cog.store.list_matches()

        modal.opponent._value = "Formulargegner"
        modal.kickoff._value = "morgen 20:30"
        modal.league._value = "Winterliga"
        modal.series._value = "BO3"
        modal.links._value = "-\nhttps://example.com/match"
        revoked = results.interaction(roles=[CAPTAIN])
        await modal.on_submit(revoked)
        assert "registrierte Teamrolle" in reply(revoked) and not cog.store.list_matches()

        submitted = results.interaction()
        await modal.on_submit(submitted)
        submitted.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        await cog.retry_publications()
        match, = cog.store.list_matches()
        assert match.team_role_id == TEAM and match.local_start.strftime("%d.%m. %H:%M") == "26.12. 20:30"
        assert match.format == "BO3" and not match.stream_url and match.match_page_url == "https://example.com/match"
        assert "Formulargegner" in content(results.input) and "Formulargegner" in content(results.output)
        assert results.input.pings == [(match_message(results, match.id).id, TEAM)]

    asyncio.run(run())


def test_add_form_prefills_suggestions_for_selected_team(results):
    async def run():
        cog = results.cog
        await results.add(publish=False, gegner_team="Bekannter Gegner", liga="Winterliga")
        cog.store.save_team("52", dict(department="VAL", name="Academy", role=52, texts=[82], voice=72))
        ctx = results.interaction(roles=[CAPTAIN, TEAM, 52])
        await cog.result_add_form.callback(cog, ctx)
        assert "Vorschlagsliste" in ctx.response.send_message.await_args.args[0]
        await cog.result_add_form.callback(cog, ctx, mein_team="52")
        view = ctx.response.send_message.await_args.kwargs["view"]
        assert not await view.interaction_check(results.interaction(user_id=82))
        selects = {item.field: item for item in view.children if isinstance(item, discord.ui.Select)}
        chosen = {"gegner_team": "Bekannter Gegner", "liga": "Winterliga", "datum": "2026-12-26", "uhrzeit": "20:30"}
        for field, value in chosen.items():
            select = selects[field]
            assert value in {option.value for option in select.options}
            select._values = [value]
            await select.callback(ctx)

        await view.open_form.callback(ctx)
        modal = ctx.response.send_modal.await_args.args[0]
        assert modal.team == "52"
        assert modal.opponent.default == "Bekannter Gegner" and modal.league.default == "Winterliga"
        assert modal.kickoff.default == "2026-12-26 20:30"

    asyncio.run(run())


def test_icons_and_week_live_marker_refresh_existing_posts(results):
    async def run():
        added = await results.add(datum="25.12.26", uhrzeit="17:30")
        message = match_message(results, added.match_id)
        assert match_buttons(message)["result"].item.disabled
        offline = await results.add(gegner_team="Offline", datum="25.12.26", uhrzeit="17:45")
        week_id = results.cog.store.post("week:2026-W52")["pages"][0]["message_id"]
        final_settings = replace(results.settings, game_icons={"VAL": "🛡️"})
        restarted = MatchResultsCog(results.client, final_settings)
        results.clock.instant = datetime(2026, 12, 25, 16, 30, tzinfo=timezone.utc)
        await restarted.retry_publications()
        assert "**🛡️ · Winterliga**" in results.output.messages[week_id].embeds[0].description
        assert "⏰ 17:30 · 🔴 LIVE" in results.output.messages[week_id].embeds[0].description
        assert "**🛡️ VALORANT · 🔴 LIVE**" in match_card_text(message)
        assert not match_buttons(message)["result"].item.disabled

        results.clock.instant = datetime(2026, 12, 25, 19, 30, tzinfo=timezone.utc)
        await restarted.retry_publications()
        assert "🔴 LIVE" not in results.output.messages[week_id].embeds[0].description
        assert "🔴 LIVE" not in match_card_text(message)
        assert restarted.store.get_match(int(added.match_id)).status == "scheduled"
        assert not match_buttons(match_message(results, offline.match_id))["result"].item.disabled
        assert not restarted.store.jobs()

    asyncio.run(run())


def test_admin_team_correction_and_completed_list(results):
    async def run():
        added = await results.add(publish=False, datum="25.12.26", uhrzeit="10:00")
        store = results.cog.store
        replacement_role = 52
        store.save_team(str(replacement_role), dict(department="VAL", name="Academy", role=replacement_role, texts=[84], voice=74))
        captain = SimpleNamespace(id=82, bot=False, roles=[SimpleNamespace(id=role) for role in (CAPTAIN, replacement_role, RL_TEAM)])
        admin = results.interaction(channel_id=20, roles=[STAFF_ROLE_ID], ergebnis_id=added.match_id)
        assert [choice.value for choice in await results.cog.correction_team_autocomplete(admin, "")] == [str(replacement_role)]
        await results.cog.admin_edit.callback(results.cog, admin, added.match_id, neues_team=str(RL_TEAM), neuer_captain=captain)
        assert "registriertes Team für dieses Spiel" in reply(admin)
        await results.cog.admin_edit.callback(results.cog, admin, added.match_id, neues_team=str(replacement_role), neuer_captain=captain)
        moved = store.get_match(int(added.match_id))
        assert (moved.team_display_name, moved.team_role_id, moved.created_by, moved.owner_id) == ("Academy", replacement_role, 42, 82)

        ctx = results.interaction(user_id=82, roles=[CAPTAIN, replacement_role])
        await results.cog.match_result.callback(results.cog, ctx, added.match_id, 2, 1)
        await results.cog.list_matches.callback(results.cog, ctx, status="completed", team=str(replacement_role), tage_zurueck=0, limit=1)
        card = ctx.response.send_message.await_args.kwargs
        assert "Academy 2:1 Gegner" in card["embed"].fields[0].value
        assert card["view"] is None

    asyncio.run(run())


@pytest.mark.parametrize("options", [
    {"datum": "31.02.2026"}, {"uhrzeit": "24:05"}, {"mein_team": " "},
    {"stream_link": "ftp://example.com/stream"}, {"liga": "x" * 81},
])
def test_invalid_match_fields_do_not_write_state(results, options):
    interaction = asyncio.run(results.add(**options))
    assert "angelegt" not in reply(interaction)
    assert not results.cog.store.list_matches()
    assert not results.input.messages and not results.output.messages


def test_parallel_adds_are_sorted_and_weekly_pages_shrink(results):
    async def run():
        matches = await asyncio.gather(*(
            results.add(gegner_team=f"Team {hour:02d} " + "🚀" * 60, uhrzeit=f"{hour}:30", liga="Liga " + "x" * 70,
                        stream_link="https://example.com/" + "x" * 270, match_link="https://example.com/" + "y" * 270)
            for hour in reversed(range(10))
        ))
        pages = list(results.output.messages.values())
        assert len(pages) > 1
        assert [page.content.splitlines()[-1] for page in pages] == [
            f"-# Seite {i}/{len(pages)}" for i in range(1, len(pages) + 1)
        ]
        assert all(len(page.embeds) == 1 for page in pages)
        assert all(len(page.embeds[0].description.encode("utf-16-le")) // 2 <= 4096 for page in pages)
        assert all(page.embeds[0].description.startswith("### Donnerstag, 31.12.\n\n**VALORANT · Liga ") for page in pages)
        for hour in range(9):
            assert content(results.output).index(f"Team {hour:02d}") < content(results.output).index(f"Team {hour + 1:02d}")

        for match in matches[:-1]:
            await results.cog.result_delete.callback(results.cog, results.interaction(roles=[STAFF_ROLE_ID]), match.match_id, True)
        await results.cog.retry_publications()
        assert len(results.output.messages) == 1
        assert "Seite" not in next(iter(results.output.messages.values())).content
        assert "Team 00" in content(results.output)

    asyncio.run(run())


def test_weekly_competitions_are_grouped_by_game_and_day(results):
    async def run():
        await results.add(publish=False, gegner_team="Erster Gegner", uhrzeit="18:00")
        await results.add(publish=False, gegner_team="Pokalfinale", uhrzeit="19:00", liga="Stadtpokal")
        await results.add(publish=False, gegner_team="Zweiter Gegner", uhrzeit="20:00", liga="winterliga")
        await results.add(results.interaction(channel_id=11), publish=False, gegner_team="Rocket Finale", uhrzeit="21:00")
        await results.add(publish=False, gegner_team="Nächster Tag", datum="01.01.27", uhrzeit="18:00")
        await results.cog.retry_publications()

        post, = results.output.messages.values()
        card, = post.embeds
        assert card.description.count("**VALORANT · Winterliga**\n\n") == 2
        assert card.description.count("**Rocket League · Winterliga**\n\n") == 1
        assert card.description.index("Erster Gegner") < card.description.index("Zweiter Gegner")
        assert card.description.index("Zweiter Gegner") < card.description.index("Pokalfinale")
        assert "**VALORANT · Stadtpokal**\n\n⚔️ **München – Pokalfinale**" in card.description
        assert "### Freitag, 01.01.\n\n**VALORANT · Winterliga**\n\n⚔️ **München – Nächster Tag**" in card.description

    asyncio.run(run())


def test_restart_recovers_accepted_send_and_rebuilds_deleted_messages(results):
    async def run():
        results.output.lose_next_response = True
        original = await results.add()
        assert "Hintergrund" in reply(original)
        assert len(results.output.messages) == 1
        assert set(results.cog.store.jobs()) == {"week:2026-W53"}

        restarted = MatchResultsCog(results.client, results.settings)
        await restarted.retry_publications()
        assert len(results.output.messages) == 1
        assert not restarted.store.jobs()
        results.output.send.assert_awaited_once()
        assert "Seite" not in next(iter(results.output.messages.values())).content

        missing = next(iter(results.output.messages))
        del results.output.messages[missing]
        sync = results.interaction(roles=[STAFF_ROLE_ID], user_id=55)
        await restarted.result_sync.callback(restarted, sync, "2026-W53")
        await restarted.retry_publications()
        assert not restarted.store.jobs()
        assert len(results.output.messages) == 1 and missing not in results.output.messages

    asyncio.run(run())


def test_match_post_recovers_after_accepted_send_without_pinging_twice(results):
    async def run():
        results.input.lose_next_response = True
        added = await results.add()
        key = f"match:{added.match_id}"
        message_id, = results.input.messages
        assert results.input.pings == [(message_id, TEAM)]
        assert results.cog.store.post(key)["pages"][0]["message_id"] is None

        restarted = MatchResultsCog(results.client, results.settings)
        ctx = results.interaction()
        await restarted.result_edit.callback(restarted, ctx, added.match_id, gegner_team="Neuer Gegner")
        await restarted.retry_publications()
        assert list(results.input.messages) == [message_id]
        assert "Neuer Gegner" in match_card_text(results.input.messages[message_id])
        assert restarted.store.metadata(f"notify:{key}") is None

        del results.input.messages[message_id]
        restarted.store.queue(key)
        await restarted.retry_publications()
        assert len(results.input.messages) == 1 and message_id not in results.input.messages
        assert results.input.pings == [(message_id, TEAM)]

    asyncio.run(run())


def test_repair_puts_weekly_pages_back_in_discord_order(results):
    async def run():
        for hour in range(10):
            await results.add(gegner_team=f"Team {hour:02d} " + "🚀" * 60, uhrzeit=f"{hour}:30", liga="x" * 75,
                              stream_link="https://example.com/" + "x" * 270, match_link="https://example.com/" + "y" * 270)
        other = await results.add(datum="04.01.27")
        pages = results.cog.store.post("week:2026-W53")["pages"]
        assert len(pages) > 1
        del results.output.messages[pages[0]["message_id"]]
        other_message_id = results.cog.store.post(f"match:{other.match_id}")["pages"][0]["message_id"]
        other_message = results.input.messages[other_message_id]
        original_edit = other_message.edit
        other_message.edit = AsyncMock(wraps=original_edit)

        ctx = results.interaction(roles=[STAFF_ROLE_ID])
        await results.cog.result_sync.callback(results.cog, ctx, "2026-W53")
        await results.cog.retry_publications()
        fixed = [msg.content for msg in results.output.messages.values() if "KW 53/2026" in msg.content]
        assert [page.splitlines()[-1] for page in fixed] == [f"-# Seite {i}/{len(pages)}" for i in range(1, len(pages) + 1)]
        other_message.edit.assert_not_awaited()

    asyncio.run(run())


def test_empty_edit_and_invalid_record_do_not_change_posts(results):
    async def run():
        added = await results.add()
        ctx = results.interaction()
        await results.cog.result_edit.callback(results.cog, ctx, added.match_id)
        ctx.response.send_message.assert_awaited_once()
        with sqlite3.connect(results.settings.file_path) as db, pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE matches SET scheduled_at = NULL WHERE id = ?", (added.match_id,))
        assert results.cog.store.get_match(int(added.match_id)).local_start.year == 2026
        assert not results.cog.store.jobs()
        assert results.input.send.await_count == 1
        assert len(results.input.pings) == len(results.input.messages) == 1
        match_card = match_card_text(match_message(results, added.match_id))
        assert f"**<@&{TEAM}> – Gegner**" in match_card
        assert match_card.count(f"<@&{TEAM}>") == 1 and "München" not in match_card
        results.output.send.assert_awaited_once()

    asyncio.run(run())


def test_calendar_focus_list_modal_cancel_and_transfer(results):
    async def run():
        icon = "<:valorant_icon:123456789012345678>"
        results.cog.settings = results.cog.calendar.settings = replace(results.settings, game_icons={"VAL": icon})
        live = await results.add(gegner_team="Live Team", datum="25.12.26", uhrzeit="16:30",
                                 stream_link="https://example.com/live")
        soon = await results.add(gegner_team="Soon Team", datum="2026-12-25", uhrzeit="20:00", format="BO3",
                                 match_link="https://example.com/soon")
        awaiting = await results.add(gegner_team="Past Team", datum="25.12.26", uhrzeit="10:00")
        await results.add(results.interaction(user_id=82), gegner_team="Anderes Team", datum="26.12.26", uhrzeit="20:00")

        week_post = results.cog.store.post("week:2026-W52")["pages"][0]
        week_card, = results.output.messages[week_post["message_id"]].embeds
        assert "### Freitag, 25.12." in week_card.description
        assert f"### Samstag, 26.12.\n\n**{icon} · Winterliga**\n\n⚔️ **München – Anderes Team**" in week_card.description
        assert "⚔️ **München – Live Team**\n⏰ 16:30 · 🔴 LIVE" in week_card.description
        assert week_card.description.count(f"**{icon} · Winterliga**\n\n") == 2

        focus_page = results.cog.store.post("focus:calendar")["pages"][0]
        focus_message = results.output.messages[focus_page["message_id"]]
        live_embed, upcoming_embed = focus_message.embeds
        assert focus_message.content == "## Matchkalender - Live und Demnächst"
        assert live_embed.title is None and upcoming_embed.title == "Demnächst"
        assert live_embed.colour != upcoming_embed.colour
        heading = f"**Freitag, 25.12.**\n\n**{icon} · Winterliga**\n\n"
        assert live_embed.description == heading + "**🔴 LIVE**\n⚔️ **München – Live Team**\n⏰ 16:30 · [Stream](https://example.com/live)"
        soon_block = "⚔️ **München – Soon Team**\n⏰ 20:00 · BO3 · [Matchseite](https://example.com/soon)"
        assert upcoming_embed.description == heading + soon_block
        assert soon_block in week_card.description
        del results.output.messages[focus_page["message_id"]]
        await results.cog.on_raw_message_delete(SimpleNamespace(
            guild_id=GUILD_ID, channel_id=20, message_id=focus_page["message_id"],
        ))
        await results.cog.retry_publications()
        restored_id = results.cog.store.post("focus:calendar")["pages"][0]["message_id"]
        assert [embed.to_dict() for embed in results.output.messages[restored_id].embeds] == [live_embed.to_dict(), upcoming_embed.to_dict()]

        ctx = results.interaction()
        await results.cog.list_matches.callback(results.cog, ctx)
        listing = ctx.response.send_message.await_args.kwargs
        assert len(listing["embed"].fields) == 3
        assert listing["ephemeral"] is True
        assert {field.name.split(" · ")[0] for field in listing["embed"].fields} == {
            f"#{match.match_id}" for match in (live, soon, awaiting)
        }

        await match_buttons(match_message(results, awaiting.match_id))["result"].callback(ctx)
        modal = ctx.response.send_modal.await_args.args[0]
        modal.own_score._value = "2"
        modal.opponent_score._value = "0"
        await modal.on_submit(results.interaction())
        soon_message = match_message(results, soon.match_id)
        assert match_buttons(soon_message)["result"].item.disabled
        await match_buttons(soon_message)["cancel"].callback(ctx)
        confirmation = ctx.response.send_message.await_args.kwargs
        assert confirmation["ephemeral"]
        cancel = confirmation["view"]
        assert cancel.confirm.label == "Absage bestätigen"
        assert not await cancel.interaction_check(results.interaction(user_id=82))
        assert results.cog.store.get_match(int(soon.match_id)).status == "scheduled"
        await cancel.confirm.callback(results.interaction())
        await results.cog.retry_publications()
        assert "· Abgesagt**" in match_card_text(soon_message) and not match_buttons(soon_message)
        await results.cog.transfer.callback(
            results.cog, results.interaction(channel_id=20, roles=[STAFF_ROLE_ID]), live.match_id,
            SimpleNamespace(bot=False, id=82, roles=results.interaction().user.roles),
        )
        forbidden = results.interaction()
        await results.cog.match_result.callback(results.cog, forbidden, live.match_id, 2, 1)
        assert "anderen Captain" in reply(forbidden)
        await results.cog.match_result.callback(results.cog, results.interaction(user_id=82), live.match_id, 2, 1)
        await results.cog.retry_publications()
        store = results.cog.store
        assert store.get_match(int(soon.match_id)).status == "cancelled"
        assert store.get_match(int(awaiting.match_id)).score_text == "2:0"
        assert store.get_match(int(live.match_id)).created_by == 42
        assert store.get_match(int(live.match_id)).owner_id == 82
        assert [event["action"] for event in store.events()[-4:]] == ["result", "cancel", "transfer", "result"]
        assert "Abgesagt" in content(results.output)
        assert "🔴 LIVE" not in content(results.output)
        assert not store.post("focus:calendar")

    asyncio.run(run())


def test_focus_groups_matches_and_limits_link_length(results):
    async def run():
        long_url = "https://example.com/" + "(" * 270
        for hour in (20, 21, 22):
            await results.add(publish=False, datum="25.12.26", uhrzeit=f"{hour}:00", gegner_team=f"Team {hour}",
                              stream_link=long_url, match_link=long_url)
        await results.cog.retry_publications()

        focus_id = results.cog.store.post("focus:calendar")["pages"][0]["message_id"]
        embed, = results.output.messages[focus_id].embeds
        description = embed.description
        assert len(description.encode("utf-16-le")) // 2 <= (6000 - len(embed.title)) // 2
        assert description.count("**VALORANT · Winterliga**") == 1
        assert description.count("[Stream]") + description.count("[Matchseite]") == 3
        assert "⏰ 20:00 · [Stream]" in description and "⚔️ **München – Team 21**\n⏰ 21:00" in description
        assert description.endswith("Weitere Matches: 1")

    asyncio.run(run())


def test_focus_refreshes_upcoming_card_when_live_card_is_unchanged(results):
    async def run():
        await results.add(publish=False, datum="25.12.26", uhrzeit="16:30", gegner_team="Live Team")
        await results.add(datum="26.12.26", uhrzeit="17:15", gegner_team="Soon Team")
        focus_id = results.cog.store.post("focus:calendar")["pages"][0]["message_id"]
        message = results.output.messages[focus_id]
        live_embed, = message.embeds

        results.clock.instant = datetime(2026, 12, 25, 16, 15, tzinfo=timezone.utc)
        await results.cog.retry_publications()

        assert results.cog.store.post("focus:calendar")["pages"][0]["message_id"] == focus_id
        live, upcoming = message.embeds
        assert live.to_dict() == live_embed.to_dict()
        assert upcoming.title == "Demnächst" and "Soon Team" in upcoming.description

    asyncio.run(run())


def test_backdated_week_automatically_reorders_only_the_needed_weeks(results):
    async def run():
        await results.add(datum="14.12.26")
        await results.add(datum="04.01.27")
        initial = results.cog.store.week_message_ids(20)
        await results.add(datum="31.12.26")

        final = results.cog.store.week_message_ids(20)
        assert final["2026-W51"] == initial["2026-W51"]
        assert final["2027-W01"] != initial["2027-W01"]
        assert final["2026-W51"][0] < final["2026-W53"][0] < final["2027-W01"][0]
        assert initial["2027-W01"][0] not in results.output.messages
        assert not results.cog.store.jobs() and results.cog.store.metadata("rebuild_from") is None

    asyncio.run(run())


def test_focus_stays_below_appended_and_reordered_week_posts(results):
    async def run():
        await results.add(datum="25.12.26", uhrzeit="20:00")
        store = results.cog.store
        post = store.post("focus:calendar")
        focus_id = post["pages"][0]["message_id"]
        focus_content = results.output.messages[focus_id].embeds[0].to_dict()
        # A previous bot version may have sent the focus post without saving its Discord ID.
        results.output.messages[focus_id].content = "-# Matchkalender · Live und demnächst"
        post["pages"][0]["message_id"] = None
        store.save_post("focus:calendar", post)
        store.queue("focus:calendar")
        await results.cog.retry_publications()
        assert store.post("focus:calendar")["pages"][0]["message_id"] == focus_id
        assert results.output.messages[focus_id].content == "## Matchkalender - Live und Demnächst"

        for date in ("04.01.27", "31.12.26"):
            await results.add(datum=date)
            moved_id = store.post("focus:calendar")["pages"][0]["message_id"]
            assert moved_id > max(message_id for pages in store.week_message_ids(20).values() for message_id in pages)
            assert focus_id not in results.output.messages
            assert results.output.messages[moved_id].embeds[0].to_dict() == focus_content
            focus_id = moved_id

    asyncio.run(run())


def test_rebuild_keeps_week_order_after_restart(results):
    async def run():
        await results.add(datum="04.01.27")
        await results.add(datum="31.12.26")
        original_order = [msg.content.splitlines()[0] for msg in results.output.messages.values()]
        assert "KW 53/2026" in original_order[0]
        results.output.lose_next_response = True

        ctx = results.interaction(channel_id=20, roles=[STAFF_ROLE_ID])
        await results.cog.rebuild.callback(results.cog, ctx, True)
        assert "Hintergrund" in reply(ctx)
        await results.cog.retry_publications()
        assert results.cog.store.metadata("rebuild") == "publish"
        assert len(results.output.messages) == 1

        restarted = MatchResultsCog(results.client, results.settings)
        await restarted.retry_publications()
        assert not restarted.store.jobs() and restarted.store.metadata("rebuild") is None
        assert restarted.store.events()[-1]["action"] == "calendar_rebuild"
        repaired_order = [msg.content.splitlines()[0] for msg in results.output.messages.values()]
        assert repaired_order == original_order

    asyncio.run(run())


def test_result_form_rechecks_roles_and_match_version(results):
    async def run():
        cog = results.cog
        added = await results.add(publish=False, datum="25.12.26", uhrzeit="10:00")
        match = cog.store.get_match(int(added.match_id))
        lost_role = results.interaction(roles=[CAPTAIN])
        await cog.record_score(lost_role, added.match_id, 2, 1, match.updated_at)
        assert "fehlt die Team- oder Captain-Rolle" in reply(lost_role)
        await cog.result_edit.callback(cog, results.interaction(), added.match_id, liga="Finale")
        stale = results.interaction()
        await cog.record_score(stale, added.match_id, 2, 1, match.updated_at)
        assert "inzwischen geändert" in reply(stale)
        assert cog.store.get_match(match.id).status == "scheduled"
        staff_without_role = results.interaction(manage_guild=True, command="admin-edit")
        assert not await cog.match_autocomplete(staff_without_role, "")
        await cog.admin_edit.callback(cog, staff_without_role, added.match_id, eigene_punkte=2, gegner_punkte=1)
        assert "Verwaltung" in staff_without_role.response.send_message.await_args.args[0]
        cog.store.retire_team(str(TEAM))
        staff = results.interaction(roles=[STAFF_ROLE_ID], channel_id=20)
        await cog.admin_edit.callback(cog, staff, added.match_id, eigene_punkte=0, gegner_punkte=0)
        assert cog.store.get_match(match.id).score_text == "0:0"

    asyncio.run(run())


def test_slow_discord_request_does_not_block_or_drop_a_new_result(results):
    async def run():
        added = await results.add(publish=False)
        sending, release = asyncio.Event(), asyncio.Event()
        original_send = results.output.send.side_effect

        async def slow_send(**message):
            sending.set()
            await release.wait()
            return await original_send(**message)

        results.output.send.side_effect = slow_send
        publish = asyncio.create_task(results.cog.retry_publications())
        try:
            await asyncio.wait_for(sending.wait(), timeout=2)
            results.clock.instant = datetime(2026, 12, 31, 21, tzinfo=timezone.utc)
            ctx = results.interaction()
            await asyncio.wait_for(results.cog.match_result.callback(results.cog, ctx, added.match_id, 2, 1), timeout=2)
            assert results.cog.store.get_match(int(added.match_id)).score_text == "2:1"
            assert results.cog.store.jobs()["week:2026-W53"] == 2
        finally:
            release.set()
            await publish
        assert results.cog.store.jobs()["week:2026-W53"] == 2
        await results.cog.retry_publications()
        assert not results.cog.store.jobs()
        assert len(results.output.messages) == 1 and "2:1" in content(results.output)

    asyncio.run(run())


def test_write_failure_or_corrupt_file_never_sends_messages(results, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(results.cog.store, "change_match", Mock(side_effect=sqlite3.OperationalError("simulated disk failure")))
        interaction = asyncio.run(results.add())
        assert "gespeichert werden" in reply(interaction)
    assert not results.input.messages and not results.output.messages
    assert not results.cog.store.list_matches()

    results.settings.file_path.write_bytes(b"not a SQLite database")
    interaction = asyncio.run(results.add())
    assert "gelesen" in reply(interaction)
    assert results.settings.file_path.read_bytes() == b"not a SQLite database"
    assert not results.input.messages and not results.output.messages


def test_results_extension_registers_guild_commands_only_when_configured(monkeypatch):
    monkeypatch.delenv("RESULTS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("RESULTS_INPUT_CHANNELS", raising=False)

    async def run():
        async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as client:
            await client.load_extension("cogs.match_results")
            assert not client.tree.get_commands(guild=discord.Object(id=GUILD_ID))
            monkeypatch.setenv("RESULTS_CHANNEL_ID", "20")
            monkeypatch.setenv("RESULTS_INPUT_CHANNELS", json.dumps({"10": "VAL"}))
            monkeypatch.setenv("RESULTS_CAPTAIN_ROLE_ID", "50")
            await client.reload_extension("cogs.match_results")
            registered = client.tree.get_commands(guild=discord.Object(id=GUILD_ID))
            assert {command.name for command in registered} == {"match", "match-calendar"}
            group = next(command for command in registered if command.name == "match")
            add = group.get_command("add")
            assert {option.name for option in add.parameters if option.autocomplete} == {"mein_team", "gegner_team", "liga", "datum", "uhrzeit", "format"}
            option, = group.get_command("add-form").parameters
            assert option.name == "mein_team" and option.autocomplete and not option.required
            for name in ("add", "edit", "admin-edit"):
                assert "BO3" in group.get_command(name).get_parameter("format").description
            assert group.get_command("result").get_parameter("ergebnis_id").autocomplete
            assert not client.tree.get_commands()

    asyncio.run(run())


@pytest.mark.parametrize("other_commands", [[], [SimpleNamespace(name="team", type=discord.AppCommandType.chat_input)]])
def test_results_only_uses_test_guild_and_preserves_other_commands(monkeypatch, other_commands):
    test_guild = GUILD_ID + 1
    monkeypatch.setenv("RESULTS_TEST_GUILD_ID", str(test_guild))
    monkeypatch.setenv("RESULTS_CHANNEL_ID", "20")
    monkeypatch.setenv("RESULTS_INPUT_CHANNELS", '{"10":"VALORANT"}')
    monkeypatch.setenv("RESULTS_CAPTAIN_ROLE_ID", "50")
    monkeypatch.setattr(bot, "DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(bot, "EV_API_KEY", "")
    monkeypatch.setattr(bot, "configure_logging", Mock())
    initialize = Mock()
    monkeypatch.setattr(bot, "initialize_easyverein_client", initialize)

    async def setup(client):
        async with client:
            client.tree.sync = AsyncMock()
            client.tree.fetch_commands = AsyncMock(return_value=other_commands)
            if other_commands:
                with pytest.raises(discord.ClientException, match="weitere Befehle"):
                    await client.setup_hook()
                client.tree.sync.assert_not_awaited()
                return
            await client.setup_hook()
            client.tree.sync.assert_awaited_once_with(guild=discord.Object(id=test_guild))
            cog = client.get_cog("MatchResultsCog")
            assert cog.settings.guild_id == test_guild
            assert cog.settings.file_path.name == "club_test.sqlite"

    monkeypatch.setattr(commands.Bot, "run", lambda client, token, **kwargs: asyncio.run(setup(client)))
    bot.main(["--results-only"])
    initialize.assert_not_called()

    monkeypatch.setenv("RESULTS_TEST_GUILD_ID", str(GUILD_ID))
    with pytest.raises(SystemExit, match="separaten Discord-Testserver"):
        bot.main(["--results-only"])
