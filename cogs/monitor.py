"""Cog principale: connessione vocale, analisi periodica ed enforcement (avviso -> grace -> disconnessione)."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import discord
from discord.ext import commands, voice_recv

from config import Config
from utils.audio_analysis import FRAME_SECONDS, AnalysisParams, WindowMetrics, analyze_window
from utils.logging_setup import kv
from utils.voice_sink import DrainedWindow, NoiseAnalysisSink

log = logging.getLogger("nrbot.monitor")


@dataclass
class UserState:
    bad_windows: int = 0
    warned_at: float | None = None
    cooldown_until: float = 0.0
    last_metrics: WindowMetrics | None = None
    last_metrics_at: float = 0.0


@dataclass
class VoiceSession:
    client: voice_recv.VoiceRecvClient
    sink: NoiseAnalysisSink
    joined_at: float


@dataclass
class StatusSnapshot:
    channel_name: str | None
    monitored: int
    warned: int
    in_cooldown: int


class MonitorCog(commands.Cog):
    def __init__(self, bot: commands.Bot, config: Config) -> None:
        self.bot = bot
        self.config = config
        self.session: VoiceSession | None = None
        self.states: dict[int, UserState] = {}
        self._reconcile_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._rejoin_not_before = 0.0
        self._notified: set[str] = set()
        self._audio_warned = False

    # ------------------------------------------------------------------ lifecycle
    async def cog_load(self) -> None:
        try:
            import davey  # noqa: F401
        except ImportError:
            log.error("Pacchetto 'davey' non installato: le chiamate E2EE (DAVE) non funzioneranno")
        self._tasks = [
            asyncio.create_task(self._supervisor_loop(), name="nr-supervisor"),
            asyncio.create_task(self._analyzer_loop(), name="nr-analyzer"),
        ]

    async def cog_unload(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._leave("unload")

    def request_reconcile(self) -> None:
        self._wake.set()

    # ------------------------------------------------------------------ helpers
    def _params(self) -> AnalysisParams:
        c = self.config
        return AnalysisParams(
            noise_floor_threshold_db=c.noise_floor_threshold_db,
            min_speech_seconds=c.min_speech_seconds,
            min_noise_seconds=c.min_noise_seconds,
            snr_max_db=c.snr_max_db,
            flatness_min=c.flatness_min,
            stationarity_max_std_db=c.stationarity_max_std_db,
        )

    def exempt_reason(self, member: discord.Member) -> str | None:
        c = self.config
        if member.bot:
            return "bot"
        if member.guild_permissions.administrator:
            return "admin"
        if member.id in c.whitelist_users:
            return "utente in whitelist"
        if any(role.id in c.whitelist_roles for role in member.roles):
            return "ruolo in whitelist"
        if member.voice and member.voice.channel and member.voice.channel.id in c.whitelist_channels:
            return "canale in whitelist"
        return None

    def _eligible(self, channel: discord.VoiceChannel) -> list[discord.Member]:
        return [m for m in channel.members if self.exempt_reason(m) is None]

    def _current_channel_id(self) -> int | None:
        sess = self.session
        if sess is None:
            return None
        vc = sess.client
        if not vc.is_connected() or vc.channel is None:
            return None
        return vc.channel.id

    async def _notify_once(self, key: str, text: str) -> None:
        if key in self._notified:
            return
        self._notified.add(key)
        log.warning(text)
        await self._send_log(f"⚠️ {text}")

    async def _send_log(self, text: str, *, mention: discord.Member | None = None) -> bool:
        channel_id = self.config.log_channel_id
        if channel_id is None:
            return False
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            log.warning("LOG_CHANNEL_ID non è un canale testuale raggiungibile")
            return False
        allowed = discord.AllowedMentions(users=[mention]) if mention else discord.AllowedMentions.none()
        try:
            await channel.send(text, allowed_mentions=allowed)
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning("Impossibile scrivere nel canale log: %s", exc)
            return False

    async def _try_dm(self, member: discord.Member, text: str) -> bool:
        try:
            await member.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    # ------------------------------------------------------------------ supervisor (connessione)
    async def _supervisor_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            try:
                await self._reconcile()
            except Exception:
                log.exception("reconcile_error")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                await asyncio.sleep(1.0)  # debounce di eventi ravvicinati
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def _candidate_channels(self, guild: discord.Guild) -> list[discord.VoiceChannel]:
        me = guild.me
        if not self.config.dry_run and not me.guild_permissions.move_members:
            await self._notify_once(
                "move_members",
                "Mi manca il permesso Move Members: non potrò disconnettere nessuno (DRY_RUN è off).",
            )
        out: list[discord.VoiceChannel] = []
        for channel in guild.voice_channels:  # solo VoiceChannel, niente Stage
            if channel.id in self.config.whitelist_channels or not self._eligible(channel):
                continue
            perms = channel.permissions_for(me)
            if not (perms.view_channel and perms.connect):
                await self._notify_once(
                    f"perm:{channel.id}",
                    f"Non posso entrare in #{channel.name}: servono View Channel e Connect.",
                )
                continue
            out.append(channel)
        return sorted(out, key=lambda c: c.id)

    def _pick_channel(self, candidates: list[discord.VoiceChannel]) -> discord.VoiceChannel | None:
        if not candidates:
            return None
        current_id = self._current_channel_id()
        current = next((c for c in candidates if c.id == current_id), None)
        if current is None:
            return max(candidates, key=lambda c: (len(self._eligible(c)), -c.id))
        if len(candidates) == 1 or self.session is None:
            return current
        if time.monotonic() - self.session.joined_at < self.config.rotation_seconds:
            return current
        return candidates[(candidates.index(current) + 1) % len(candidates)]

    def _refresh_tracked(self) -> None:
        sess = self.session
        if sess is None or sess.client.channel is None:
            return
        channel = sess.client.channel
        sess.sink.set_tracked({m.id for m in channel.members if self.exempt_reason(m) is None})

    async def _reconcile(self) -> None:
        guild = self.bot.get_guild(self.config.guild_id)
        if guild is None:
            return
        async with self._reconcile_lock:
            candidates = await self._candidate_channels(guild)
            target = self._pick_channel(candidates)
            self._refresh_tracked()
            if target is None:
                if self.session is not None:
                    await self._leave("nessun utente da monitorare")
                return
            if self._current_channel_id() == target.id:
                await self._check_audio_health()
                return
            if time.monotonic() < self._rejoin_not_before:
                return
            await self._leave("cambio canale")
            await self._join(target)

    async def _join(self, channel: discord.VoiceChannel) -> None:
        stale = channel.guild.voice_client
        if stale is not None:
            await stale.disconnect(force=True)
        sink = NoiseAnalysisSink(m.id for m in self._eligible(channel))
        try:
            vc = await channel.connect(
                cls=voice_recv.VoiceRecvClient, timeout=20.0, reconnect=True, self_deaf=False
            )
        except discord.ConnectionClosed as exc:
            log.error(kv("join_failed", channel=channel.id, close_code=exc.code,
                         hint="possibile DAVE non supportato: vedi README"))
            self._rejoin_not_before = time.monotonic() + 30.0
            return
        except (asyncio.TimeoutError, discord.ClientException, discord.HTTPException) as exc:
            log.error(kv("join_failed", channel=channel.id, error=repr(exc)))
            self._rejoin_not_before = time.monotonic() + 15.0
            return
        vc.listen(sink)
        self.session = VoiceSession(client=vc, sink=sink, joined_at=time.monotonic())
        self._audio_warned = False
        log.info(kv("voice_join", channel=channel.id, name=channel.name))

    async def _leave(self, reason: str) -> None:
        sess, self.session = self.session, None
        if sess is None:
            return
        try:
            sess.client.stop_listening()
        except Exception:
            log.debug("stop_listening fallito", exc_info=True)
        try:
            await sess.client.disconnect(force=True)
        except Exception:
            log.exception("disconnect_error")
        sess.sink.cleanup()
        log.info(kv("voice_leave", reason=reason))

    async def _check_audio_health(self) -> None:
        sess = self.session
        if sess is None or self._audio_warned or sess.sink.frames_received > 0:
            return
        if time.monotonic() - sess.joined_at < 90.0 or sess.client.channel is None:
            return
        speakers = [
            m for m in self._eligible(sess.client.channel)
            if m.voice and not (m.voice.self_mute or m.voice.mute)
        ]
        if speakers:
            self._audio_warned = True
            await self._notify_once(
                f"no_audio:{sess.joined_at}",
                "Nessun audio ricevuto da oltre 90 s pur con utenti non mutati. Se il canale è E2EE (DAVE), "
                "verifica che la tua versione di discord-ext-voice-recv decifri DAVE (vedi README).",
            )

    # ------------------------------------------------------------------ analisi
    async def _analyzer_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            await asyncio.sleep(1.0)
            try:
                await self._analyze_ready()
            except Exception:
                log.exception("analyzer_error")

    async def _analyze_ready(self) -> None:
        sess = self.session
        guild = self.bot.get_guild(self.config.guild_id)
        if sess is None or guild is None:
            return
        windows = sess.sink.drain_ready(self.config.analysis_seconds)
        if not windows:
            return
        params = self._params()
        results = await asyncio.gather(
            *(asyncio.to_thread(analyze_window, w.frames, params) for w in windows)
        )  # l'audio viene scartato qui: dopo l'analisi restano solo le metriche
        for window, metrics in zip(windows, results):
            await self._handle_metrics(guild, window, metrics)

    async def measure_user(self, member: discord.Member) -> tuple[WindowMetrics | None, float, WindowMetrics | None, float]:
        """(ultima finestra completa, secondi fa, finestra in corso, secondi di audio) per /nr_test."""
        state = self.states.get(member.id)
        last = state.last_metrics if state else None
        age = time.monotonic() - state.last_metrics_at if state and state.last_metrics else 0.0
        live: WindowMetrics | None = None
        seconds = 0.0
        if self.session is not None:
            snap = self.session.sink.snapshot(member.id)
            if snap is not None:
                seconds = len(snap.frames) * FRAME_SECONDS
                live = await asyncio.to_thread(analyze_window, snap.frames, self._params())
        return last, age, live, seconds

    def status(self) -> StatusSnapshot:
        guild = self.bot.get_guild(self.config.guild_id)
        channel_id = self._current_channel_id()
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        monitored = len(self._eligible(channel)) if isinstance(channel, discord.VoiceChannel) else 0
        now = time.monotonic()
        return StatusSnapshot(
            channel_name=channel.name if channel else None,
            monitored=monitored,
            warned=sum(1 for s in self.states.values() if s.warned_at is not None),
            in_cooldown=sum(1 for s in self.states.values() if s.cooldown_until > now),
        )

    # ------------------------------------------------------------------ enforcement
    async def _handle_metrics(self, guild: discord.Guild, window: DrainedWindow, metrics: WindowMetrics) -> None:
        member = guild.get_member(window.user_id)
        if member is None or member.voice is None or member.voice.channel is None:
            return
        if self.exempt_reason(member) is not None:
            return
        cfg = self.config
        now = time.monotonic()
        state = self.states.setdefault(member.id, UserState())
        state.last_metrics = metrics
        state.last_metrics_at = now
        log.info(kv(
            "window", user=member.id, status=metrics.status, floor_db=metrics.noise_floor_db,
            snr_db=metrics.snr_db, flatness=metrics.flatness,
            speech_s=metrics.speech_frames * FRAME_SECONDS, bad_windows=state.bad_windows,
        ))

        if metrics.status == "insufficient":
            return  # dati insufficienti: mai agire

        if not metrics.is_noisy:
            if state.warned_at is not None:
                await self._send_log(f"✅ {member.mention}: il rumore di fondo ora è nella norma, avviso annullato.")
            state.bad_windows = 0
            state.warned_at = None
            return

        state.bad_windows += 1
        if state.bad_windows < cfg.consecutive_windows or now < state.cooldown_until:
            return

        if state.warned_at is None:
            state.warned_at = now
            await self._warn(member, metrics)
            return

        # la finestra deve contenere solo audio successivo all'avviso e coprire il grace period
        if window.started_at >= state.warned_at and window.ended_at >= state.warned_at + cfg.grace_seconds:
            await self._enforce(member, metrics, state)

    async def _warn(self, member: discord.Member, metrics: WindowMetrics) -> None:
        cfg = self.config
        grace = int(cfg.grace_seconds)
        prefix = "🧪 [TEST, DRY RUN] " if cfg.dry_run else ""
        body = (
            f"{prefix}Il tuo microfono sembra **senza riduzione del rumore** (rumore di fondo costante). "
            f"Attivala nelle impostazioni Voce e video entro {grace} secondi"
            + ("." if cfg.dry_run else ", altrimenti verrai disconnesso dal canale vocale.")
        )
        sent = False
        if cfg.warn_mode == "dm":
            sent = await self._try_dm(member, body)
        if not sent:
            sent = await self._send_log(f"{member.mention} {body}", mention=member)
        log.info(kv("warned", user=member.id, via="dm_or_channel", delivered=sent, floor_db=metrics.noise_floor_db))
        await self._send_log(
            f"⚠️ {prefix}avviso a {member.mention} (noise floor {metrics.noise_floor_db:.1f} dBFS, "
            f"SNR {metrics.snr_db:.1f} dB)."
        )

    async def _enforce(self, member: discord.Member, metrics: WindowMetrics, state: UserState) -> None:
        cfg = self.config
        now = time.monotonic()
        reason = f"NoiseGuard: riduzione del rumore assente (noise floor {metrics.noise_floor_db:.1f} dBFS)"
        state.cooldown_until = now + cfg.cooldown_seconds
        state.warned_at = None
        state.bad_windows = 0

        if cfg.dry_run:
            log.info(kv("dry_run_would_disconnect", user=member.id))
            await self._send_log(f"🧪 [DRY RUN] avrei disconnesso {member.mention}. {reason}")
            return
        if member.voice is None or member.voice.channel is None:
            return
        try:
            await member.move_to(None, reason=reason[:480])
        except discord.Forbidden:
            log.error(kv("disconnect_forbidden", user=member.id))
            await self._send_log(f"❌ Non riesco a disconnettere {member.mention}: manca Move Members.")
            return
        except discord.HTTPException as exc:
            log.error(kv("disconnect_failed", user=member.id, error=repr(exc)))
            return
        log.info(kv("disconnected", user=member.id))
        await self._send_log(f"🔇 {member.mention} disconnesso. {reason}")
        await self._try_dm(
            member,
            "Sei stato disconnesso dal canale vocale perché la riduzione del rumore sembra disattivata. "
            "Attivala e rientra pure.",
        )

    # ------------------------------------------------------------------ eventi
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if member.guild.id != self.config.guild_id:
            return
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None and self.session is not None:
                log.warning("Il bot è stato disconnesso dall'esterno: riprovo tra 30 s")
                sess, self.session = self.session, None
                try:
                    sess.client.stop_listening()
                except Exception:
                    log.debug("stop_listening fallito", exc_info=True)
                sess.sink.cleanup()
                self._rejoin_not_before = time.monotonic() + 30.0
            self._wake.set()
            return
        if member.bot:
            return
        if before.channel != after.channel:
            state = self.states.get(member.id)
            if state is not None:
                state.bad_windows = 0
                state.warned_at = None  # il cooldown resta
            if self.session is not None:
                self.session.sink.forget(member.id)
            self._wake.set()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MonitorCog(bot, bot.config))  # type: ignore[attr-defined]
