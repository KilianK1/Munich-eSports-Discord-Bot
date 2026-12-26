"""Project match data onto Discord messages, with restart-safe retries."""

import json
import logging
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from sqlite3 import Error as SQLiteError
from uuid import uuid4

import discord
from discord.ext import commands

from matches.storage import FOCUS_KEY, MatchStore
from utils.match_results import (
    PublicationPage, ResultsSettings, focus_page, match_component_ids, match_page, page_marker, week_heading, weekly_pages,
)
from utils.match_views import match_actions


logger = logging.getLogger("munich_esports_bot.match_publication")
SYNC_ERRORS = (OSError, SQLiteError, ValueError, discord.DiscordException)
DISPLAY_VERSION = "5"


class DiscordCalendar:
    def __init__(self, bot: commands.Bot, settings: ResultsSettings, store: MatchStore):
        self.bot = bot
        self.settings = settings
        self.store = store

    def _has_team_role(self, role_id: int) -> bool:
        guild = self.bot.get_guild(self.settings.guild_id)
        return guild is not None and guild.get_role(role_id) is not None

    async def channel(self, channel_id: int) -> discord.TextChannel:
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.settings.guild_id:
            raise discord.ClientException(f"Results channel {channel_id} is not a text channel in this guild.")
        return channel

    async def _tracked_message(
        self, channel: discord.TextChannel, page: dict, key: str, index: int,
    ) -> discord.Message | discord.PartialMessage | None:
        if page["message_id"] is not None:
            return channel.get_partial_message(page["message_id"])
        since = datetime.fromisoformat(page["started_at"]) - timedelta(seconds=10)
        marker = page_marker(key, index)
        heading = week_heading(key.removeprefix("week:")) if key.startswith("week:") else None
        component_ids = match_component_ids(int(key.removeprefix("match:"))) if key.startswith("match:") else None
        async for message in channel.history(after=since, limit=None):
            if message.author.id != self.bot.user.id:
                continue
            content = message.content or ""
            if content == marker or content.endswith("\n\n" + marker):
                return message
            if key == FOCUS_KEY and content == "-# Matchkalender · Live und demnächst":
                return message
            if component_ids and message.components and isinstance(card := message.components[0], discord.Container):
                if (card.id, *(item.id for item in card.children[:2])) == component_ids:
                    return message
            if heading is not None and (
                (index == 0 and content == heading) or content.startswith(f"{heading}\n\n-# Seite {index + 1}/")
            ):
                return message
        return None

    async def _write_page(
        self, channel: discord.TextChannel, key: str, post: dict, index: int, publication: PublicationPage,
    ) -> None:
        pages = post["pages"]
        page = pages[index] if index < len(pages) else None
        payload = publication.message_options()
        notify = publication.notify_role if page is None or page["message_id"] is None else None
        if page is not None:
            message = await self._tracked_message(channel, page, key, index)
            if message is not None:
                try:
                    await message.edit(**payload)
                except discord.NotFound:
                    page = None
                else:
                    if page["message_id"] is None:
                        page["message_id"] = message.id
                        self.store.save_post(key, post)
                    return
        if page is None:
            # Keep the attempt on disk so a restart can find an accepted send.
            page = {"message_id": None, "nonce": uuid4().hex[:24], "started_at": datetime.now(timezone.utc).isoformat()}
            pages[index:index + 1] = [page]
            self.store.save_post(key, post)
        if notify is not None:
            payload["allowed_mentions"] = discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(id=notify)], replied_user=False,
            )
        message = await channel.send(**payload, nonce=page["nonce"])
        page["message_id"] = message.id
        self.store.save_post(key, post)

    async def _sync_pages(self, key: str, post: dict, contents: list[PublicationPage]) -> None:
        pages = post["pages"]
        if not pages and not contents:
            return
        channel = await self.channel(post["channel_id"])
        for index, content in enumerate(contents):
            await self._write_page(channel, key, post, index, content)
        while len(pages) > len(contents):
            with suppress(discord.NotFound):
                message = await self._tracked_message(channel, pages[-1], key, len(pages) - 1)
                if message is not None:
                    await message.delete()
            pages.pop()
            self.store.save_post(key, post)

        ordered_pages = sorted(pages, key=lambda page: page["message_id"])
        if ordered_pages != pages:
            # Reuse the messages in channel order after recreating a missing page.
            pages[:] = ordered_pages
            self.store.save_post(key, post)
            for page, publication in zip(pages, contents):
                await channel.get_partial_message(page["message_id"]).edit(**publication.message_options())

    async def _remove_post(self, key: str, post: dict) -> None:
        if post["channel_id"] == self.settings.output_channel_id or post["channel_id"] in self.settings.input_channels:
            with suppress(discord.NotFound):
                await self._sync_pages(key, post, [])
        self.store.save_post(key, None)

    async def _sync_post(
        self, key: str, channel_id: int | None, contents: list[PublicationPage], *, repost: bool = False,
    ) -> None:
        post = self.store.post(key)
        if post and (repost or not contents or post["channel_id"] != channel_id):
            await self._remove_post(key, post)
            post = None
        if contents:
            await self._sync_pages(key, post or {"channel_id": channel_id, "pages": []}, contents)

    async def _publish(self, key: str, revision: int, live_ids: set[int], now: datetime) -> None:
        kind, identifier = key.split(":", 1)
        channel_id = self.settings.output_channel_id
        if kind == "week":
            matches = [self.settings.with_current_icon(match) for match in self.store.list_matches(week=identifier)]
            contents = weekly_pages(identifier, matches, live_ids=live_ids)
        else:
            match = self.store.get_match(int(identifier))
            channel_id = match.channel_id if match else None
            contents = []
            if match is not None:
                mention_team = match.status == "scheduled" and match.scheduled_at > now and self._has_team_role(match.team_role_id)
                notify = mention_team and self.store.metadata(f"notify:{key}") == str(match.team_role_id)
                contents.append(match_page(
                    self.settings.with_current_icon(match), live=match.status_at(now) == "live", mention_team=mention_team,
                    actions=match_actions(match, now), notify_role=match.team_role_id if notify else None,
                ))

        await self._sync_post(key, channel_id, contents)
        self.store.acknowledge(key, revision)

    async def _flush(self, jobs: dict[str, int], live_ids: set[int], now: datetime, *, ordered: bool = False) -> None:
        for key, revision in jobs.items():
            try:
                await self._publish(key, revision, live_ids, now)
            except SYNC_ERRORS:
                logger.exception("Match publication %s is still pending.", key)
                if ordered:
                    break

    def _calendar_reorder_start(self) -> str | None:
        last_message_id = 0
        for week, messages in self.store.week_message_ids(self.settings.output_channel_id).items():
            if any(message_id is None for message_id in messages):
                return None
            ids = [message_id for message_id in messages if message_id is not None]
            if not ids:
                continue
            # Keep the longest chronological prefix and re-create later weeks at the end.
            if min(ids) < last_message_id:
                return week
            last_message_id = max(ids)
        return None

    async def _rebuild_weeks(self, live_ids: set[int], now: datetime) -> None:
        if self.store.metadata("rebuild") == "remove":
            first_week = self.store.metadata("rebuild_from") or ""
            try:
                for key in self.store.post_keys(channel_id=self.settings.output_channel_id):
                    if key.startswith("week:") and key.removeprefix("week:") >= first_week:
                        post = self.store.post(key)
                        if post:
                            await self._remove_post(key, post)
                self.store.set_rebuild("publish")
            except SYNC_ERRORS:
                logger.exception("Could not finish removing old calendar weeks. The rebuild remains queued.")
                return
        weeks = {key: revision for key, revision in self.store.jobs().items() if key.startswith("week:")}
        await self._flush(weeks, live_ids, now, ordered=True)
        if not any(key.startswith("week:") for key in self.store.jobs()):
            self.store.set_rebuild(None)

    def _focus_before_weeks(self, channel_id: int) -> bool:
        post = self.store.post(FOCUS_KEY)
        if not post or post["channel_id"] != channel_id or not post["pages"]:
            return False
        focus_id = post["pages"][0]["message_id"]
        return focus_id is not None and any(
            message_id is not None and message_id > focus_id
            for pages in self.store.week_message_ids(channel_id).values()
            for message_id in pages
        )

    async def _publish_focus(self, now: datetime) -> None:
        revision = self.store.jobs().get(FOCUS_KEY)
        matches = self.store.list_matches(scheduled_only=True)
        focus = focus_page([self.settings.with_current_icon(match) for match in matches], now)
        preview = json.dumps([focus.content, [embed.to_dict() for embed in focus.embeds]], sort_keys=True) if focus else ""
        channel_id = self.settings.output_channel_id
        repost = focus is not None and self._focus_before_weeks(channel_id)
        if revision is None:
            if not repost and preview == (self.store.metadata("focus_preview") or ""):
                return
            self.store.queue(FOCUS_KEY)
            revision = self.store.jobs()[FOCUS_KEY]
        try:
            await self._sync_post(FOCUS_KEY, channel_id, [focus] if focus else [], repost=repost)
            self.store.acknowledge(FOCUS_KEY, revision, focus_preview=preview)
        except SYNC_ERRORS:
            logger.exception("Calendar focus publication is still pending.")

    async def publish_pending(self, now: datetime) -> None:
        matches = self.store.list_matches(scheduled_only=True)
        live = {match.id: match.calendar_week for match in matches
                if match.id is not None and match.status_at(now) == "live"}
        live_ids = set(live)
        match_states = {
            str(match.id): "started" if match.scheduled_at <= now else "role_mention"
            for match in matches if match.scheduled_at <= now or self._has_team_role(match.team_role_id)
        }
        self.store.refresh_calendar_display(
            self.settings.game_icons or {}, {str(match_id): week for match_id, week in live.items()}, match_states, DISPLAY_VERSION,
        )
        jobs = {key: revision for key, revision in self.store.jobs().items() if key != FOCUS_KEY}
        if self.store.metadata("rebuild"):
            await self._rebuild_weeks(live_ids, now)
            jobs = {key: revision for key, revision in jobs.items() if not key.startswith("week:")}
        await self._flush(jobs, live_ids, now)
        if not self.store.metadata("rebuild") and not any(key.startswith("week:") for key in self.store.jobs()):
            first_week = self._calendar_reorder_start()
            if first_week is not None:
                self.store.request_calendar_reorder(first_week)
                await self._rebuild_weeks(live_ids, now)
        await self._publish_focus(now)

    def message_deleted(self, payload: discord.RawMessageDeleteEvent) -> bool:
        if payload.guild_id != self.settings.guild_id or (
            payload.channel_id != self.settings.output_channel_id and payload.channel_id not in self.settings.input_channels
        ):
            return False
        keys = [
            key for key in self.store.post_keys(channel_id=payload.channel_id)
            if any(page["message_id"] == payload.message_id for page in self.store.post(key)["pages"])
        ]
        if keys:
            self.store.queue(*keys)
        return bool(keys)
