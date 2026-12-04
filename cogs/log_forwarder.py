"""Inoltra i log del bot (logger 'nrbot.*') nel canale log di Discord, raggruppati a blocchi."""
from __future__ import annotations

import asyncio
import logging
import os

import discord
from discord.ext import commands

from config import Config

fwd_log = logging.getLogger("nrbot.logfwd")
MAX_CHUNK = 1800


class _ForwardHandler(logging.Handler):
    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str], level: int) -> None:
        super().__init__(level)
        self._loop = loop
        self._queue = queue
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("nrbot.logfwd"):
            return  # evita loop: gli errori del forwarder non vengono reinoltrati
        try:
            text = self.format(record).replace("```", "'''")
            self._loop.call_soon_threadsafe(self._put, text)
        except Exception:
            pass  # un handler di logging non deve mai sollevare eccezioni

    def _put(self, text: str) -> None:
        try:
            self._queue.put_nowait(text)
        except asyncio.QueueFull:
            pass


def _chunks(entries: list[str]) -> list[str]:
    physical: list[str] = []
    for entry in entries:
        for line in entry.split("\n"):
            while len(line) > MAX_CHUNK:
                physical.append(line[:MAX_CHUNK])
                line = line[MAX_CHUNK:]
            physical.append(line)
    out: list[str] = []
    current = ""
    for line in physical:
        if current and len(current) + len(line) + 1 > MAX_CHUNK:
            out.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        out.append(current)
    return out


class LogForwarderCog(commands.Cog):
    def __init__(self, bot: commands.Bot, config: Config) -> None:
        self.bot = bot
        self.config = config
        self._queue: asyncio.Queue[str] | None = None
        self._handler: _ForwardHandler | None = None
        self._task: asyncio.Task[None] | None = None

    async def cog_load(self) -> None:
        if self.config.log_channel_id is None:
            fwd_log.warning("LOG_CHANNEL_ID non impostato: log non inoltrati su Discord")
            return
        level_name = os.getenv("DISCORD_LOG_LEVEL", "INFO").strip().upper()
        level = getattr(logging, level_name, logging.INFO)
        self._queue = asyncio.Queue(maxsize=500)
        self._handler = _ForwardHandler(asyncio.get_running_loop(), self._queue, level)
        logging.getLogger("nrbot").addHandler(self._handler)
        self._task = asyncio.create_task(self._run(), name="nr-log-forwarder")

    async def cog_unload(self) -> None:
        if self._handler is not None:
            logging.getLogger("nrbot").removeHandler(self._handler)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        assert self._queue is not None
        await self.bot.wait_until_ready()
        while True:
            entries = [await self._queue.get()]
            await asyncio.sleep(3.0)  # raggruppa i messaggi ravvicinati
            while not self._queue.empty() and len(entries) < 300:
                entries.append(self._queue.get_nowait())
            await self._send(entries)

    async def _send(self, entries: list[str]) -> None:
        channel = self.bot.get_channel(self.config.log_channel_id or 0)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            fwd_log.warning("Canale log non raggiungibile: batch di log scartato")
            return
        for chunk in _chunks(entries):
            try:
                await channel.send(f"```text\n{chunk}\n```", allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException) as exc:
                fwd_log.warning("Invio log su Discord fallito: %s", exc)
                return


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LogForwarderCog(bot, bot.config))  # type: ignore[attr-defined]
