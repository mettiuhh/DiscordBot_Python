"""Entry point di NoiseGuard."""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import Config
from utils.logging_setup import setup_logging

log = logging.getLogger("nrbot")
EXTENSIONS = ("cogs.log_forwarder", "cogs.monitor", "cogs.admin")


async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        msg = "Ti serve il permesso **Manage Server** per questo comando."
    elif isinstance(error, app_commands.NoPrivateMessage):
        msg = "Usa questo comando in un server."
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Piano: riprova tra {error.retry_after:.0f} s."
    elif isinstance(error, app_commands.CheckFailure):
        msg = "Non puoi usare questo comando."
    else:
        log.error("Errore in app command", exc_info=error)
        msg = "Errore interno: controlla i log del bot."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


class NoiseGuardBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True       # privilegiato: abilitalo nel Developer Portal
        intents.voice_states = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.config = config
        self.tree.error(on_app_command_error)

    async def setup_hook(self) -> None:
        for ext in EXTENSIONS:
            await self.load_extension(ext)
        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        log.info("Sincronizzati %d comandi slash sul guild %d", len(synced), self.config.guild_id)

    async def on_ready(self) -> None:
        log.info("Connesso come %s | DRY_RUN=%s", self.user, self.config.dry_run)


def main() -> None:
    config = Config.load()
    setup_logging(config.log_level)
    bot = NoiseGuardBot(config)
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
