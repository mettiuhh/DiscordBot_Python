"""Comandi slash di amministrazione (richiedono Manage Server)."""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.monitor import MonitorCog
from config import Config

log = logging.getLogger("nrbot.admin")

ON_OFF = [app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")]
ADD_REMOVE = [app_commands.Choice(name="add", value="add"), app_commands.Choice(name="remove", value="remove")]


class AdminCog(commands.Cog):
    def __init__(self, bot: commands.Bot, config: Config) -> None:
        self.bot = bot
        self.config = config

    def _monitor(self) -> MonitorCog | None:
        cog = self.bot.get_cog("MonitorCog")
        return cog if isinstance(cog, MonitorCog) else None

    @app_commands.command(name="nr_status", description="Stato del monitoraggio riduzione rumore")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def nr_status(self, interaction: discord.Interaction) -> None:
        monitor = self._monitor()
        if monitor is None:
            await interaction.response.send_message("Modulo di monitoraggio non caricato.", ephemeral=True)
            return
        s, c = monitor.status(), self.config
        embed = discord.Embed(
            title="NoiseGuard: stato",
            colour=discord.Colour.orange() if c.dry_run else discord.Colour.red(),
        )
        embed.add_field(name="Modalità", value="🧪 DRY RUN (nessuna disconnessione)" if c.dry_run else "🔴 ATTIVA", inline=False)
        embed.add_field(name="Canale monitorato", value=s.channel_name or "nessuno", inline=True)
        embed.add_field(name="Utenti monitorati", value=str(s.monitored), inline=True)
        embed.add_field(name="Avvisati / in cooldown", value=f"{s.warned} / {s.in_cooldown}", inline=True)
        embed.add_field(
            name="Soglie",
            value=(
                f"noise floor > {c.noise_floor_threshold_db:.1f} dBFS\n"
                f"finestra {c.analysis_seconds:.0f} s × {c.consecutive_windows} consecutive\n"
                f"grace {c.grace_seconds:.0f} s, cooldown {c.cooldown_seconds / 60:.0f} min"
            ),
            inline=False,
        )
        embed.add_field(
            name="Whitelist",
            value=f"utenti {len(c.whitelist_users)}, ruoli {len(c.whitelist_roles)}, canali {len(c.whitelist_channels)}",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="nr_dryrun", description="Attiva/disattiva la modalità DRY RUN")
    @app_commands.describe(stato="on = solo log e avvisi; off = disconnette davvero")
    @app_commands.choices(stato=ON_OFF)
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def nr_dryrun(self, interaction: discord.Interaction, stato: app_commands.Choice[str]) -> None:
        self.config.dry_run = stato.value == "on"
        await self.config.save_runtime_async()
        msg = "🧪 DRY RUN **attivo**: solo log e avvisi."
        if not self.config.dry_run:
            msg = "🔴 DRY RUN **disattivato**: gli utenti verranno disconnessi dopo il grace period."
            guild = interaction.guild
            if guild is not None and not guild.me.guild_permissions.move_members:
                msg += "\n⚠️ Al bot manca il permesso **Move Members**: non potrà disconnettere."
        monitor = self._monitor()
        if monitor:
            monitor.request_reconcile()
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="nr_whitelist", description="Aggiungi/rimuovi utenti, ruoli o canali dalla whitelist")
    @app_commands.describe(azione="add o remove", utente="Utente", ruolo="Ruolo", canale="Canale vocale")
    @app_commands.choices(azione=ADD_REMOVE)
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def nr_whitelist(
        self,
        interaction: discord.Interaction,
        azione: app_commands.Choice[str],
        utente: Optional[discord.Member] = None,
        ruolo: Optional[discord.Role] = None,
        canale: Optional[discord.VoiceChannel] = None,
    ) -> None:
        targets = [(utente, self.config.whitelist_users, "utente"),
                   (ruolo, self.config.whitelist_roles, "ruolo"),
                   (canale, self.config.whitelist_channels, "canale")]
        chosen = [t for t in targets if t[0] is not None]
        if len(chosen) != 1:
            await interaction.response.send_message("Specifica **esattamente uno** tra utente, ruolo, canale.", ephemeral=True)
            return
        obj, target_set, label = chosen[0]
        assert obj is not None
        if azione.value == "add":
            target_set.add(obj.id)
            msg = f"✅ {label} **{obj}** aggiunto alla whitelist."
        else:
            target_set.discard(obj.id)
            msg = f"✅ {label} **{obj}** rimosso dalla whitelist."
        await self.config.save_runtime_async()
        monitor = self._monitor()
        if monitor:
            monitor.request_reconcile()
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="nr_soglia", description="Imposta la soglia del noise floor (dBFS)")
    @app_commands.describe(dbfs="Es. -55: sopra questo valore le pause sono considerate 'rumorose'")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def nr_soglia(self, interaction: discord.Interaction, dbfs: app_commands.Range[float, -100.0, -10.0]) -> None:
        self.config.noise_floor_threshold_db = float(dbfs)
        await self.config.save_runtime_async()
        await interaction.response.send_message(f"✅ Soglia noise floor impostata a **{dbfs:.1f} dBFS**.", ephemeral=True)

    @app_commands.command(name="nr_test", description="Mostra le metriche audio misurate per un utente")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 3.0)
    async def nr_test(self, interaction: discord.Interaction, utente: discord.Member) -> None:
        monitor = self._monitor()
        if monitor is None:
            await interaction.response.send_message("Modulo di monitoraggio non caricato.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        lines = [f"**Metriche per {utente.mention}**"]
        reason = monitor.exempt_reason(utente)
        if reason:
            lines.append(f"Esente dal monitoraggio: {reason}.")
        last, age, live, seconds = await monitor.measure_user(utente)
        lines.append(f"\n**Ultima finestra completa**" + (f" ({age:.0f} s fa)" if last else ""))
        lines.append(last.summary() if last else "nessuna misura ancora disponibile")
        lines.append(f"\n**Finestra in corso** ({seconds:.1f} s di audio)")
        lines.append(live.summary() if live else "nessun audio in buffer (utente non in ascolto, mutato o non parla)")
        await interaction.followup.send("\n".join(lines)[:1990], ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot, bot.config))  # type: ignore[attr-defined]
