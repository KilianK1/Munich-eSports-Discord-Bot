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
from utils.match_results import PublicationPage, ResultsSettings, focus_page, match_page, page_marker, weekly_pages


logger = logging.getLogger("munich_esports_bot.match_publication")
SYNC_ERRORS = (OSError, SQLiteError, ValueError, discord.DiscordException)


class DiscordCalendar:
    def __init__(self, bot: commands.Bot, settings: ResultsSettings, store: MatchStore):
        self.bot = bot
        self.settings = settings
        self.store = store

    async def channel(self, channel_id: int) -> discord.TextChannel:
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.settings.guild_id:
            raise discord.ClientException(f"Results channel {channel_id} is not a text channel in this guild.")
        return channel

    async def _tracked_message(
        self, channel: discord.TextChannel, page: dict, marker: str,
    ) -> discord.Message | discord.PartialMessage | None:
        if page["message_id"] is not None:
            return channel.get_partial_message(page["message_id"])
        since = datetime.fromisoformat(page["started_at"]) - timedelta(seconds=10)
        async for message in channel.history(after=since, limit=None):
            if message.author.id == self.bot.user.id and (
                message.content == marker or message.content.endswith("\n\n" + marker)
            ):
                return message
        return None

    async def _write_page(
        self, channel: discord.TextChannel, key: str, post: dict, index: int, publication: PublicationPage,
    ) -> None:
        pages = post["pages"]
        page = pages[index] if index < len(pages) else None
        payload = publication.message_options()
        if page is not None:
            message = await self._tracked_message(channel, page, page_marker(key, index))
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
                message = await self._tracked_message(channel, pages[-1], page_marker(key, len(pages) - 1))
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

    async def _publish(self, key: str, revision: int, focus: PublicationPage | None, preview: str) -> None:
        kind, identifier = key.split(":", 1)
        channel_id = self.settings.output_channel_id
        if kind == "week":
            contents = weekly_pages(identifier, self.store.list_matches(week=identifier))
        elif kind == "focus":
            contents = [focus] if focus else []
        else:
            match = self.store.get_match(int(identifier))
            channel_id = match.channel_id if match else None
            contents = [match_page(match)] if match else []

        post = self.store.post(key)
        if post and (not contents or post["channel_id"] != channel_id):
            await self._remove_post(key, post)
            post = None
        if contents:
            await self._sync_pages(key, post or {"channel_id": channel_id, "pages": []}, contents)
        self.store.acknowledge(key, revision, focus_preview=preview if key == FOCUS_KEY else None)

    async def _flush(
        self, jobs: dict[str, int], focus: PublicationPage | None, preview: str, *, ordered: bool = False,
    ) -> None:
        for key, revision in jobs.items():
            try:
                await self._publish(key, revision, focus, preview)
            except SYNC_ERRORS:
                logger.exception("Match publication %s is still pending.", key)
                if ordered:
                    break

    async def publish_pending(self, now: datetime) -> None:
        # Capture the revision before building the focus text. If a match changes
        # during a Discord request, acknowledging the old revision leaves new work queued.
        jobs = self.store.jobs()
        focus = focus_page(self.store.list_matches(scheduled_only=True), now)
        preview = json.dumps(focus.embeds[0].to_dict(), sort_keys=True) if focus else ""
        if FOCUS_KEY not in jobs and preview != (self.store.metadata("focus_preview") or ""):
            self.store.queue(FOCUS_KEY)
            jobs = self.store.jobs()
        rebuild = self.store.metadata("rebuild")
        if rebuild == "remove":
            try:
                for key in self.store.post_keys():
                    if key.startswith("week:"):
                        await self._remove_post(key, self.store.post(key))
                self.store.set_rebuild("publish")
            except SYNC_ERRORS:
                logger.exception("Could not finish removing old calendar weeks. The rebuild remains queued.")
                await self._flush({key: version for key, version in jobs.items() if not key.startswith("week:")}, focus, preview)
                return
        if rebuild:
            weeks = {key: revision for key, revision in jobs.items() if key.startswith("week:")}
            await self._flush(weeks, focus, preview, ordered=True)
            if not any(key.startswith("week:") for key in self.store.jobs()):
                self.store.set_rebuild(None)
            jobs = {key: revision for key, revision in jobs.items() if key not in weeks}
        await self._flush(jobs, focus, preview)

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
