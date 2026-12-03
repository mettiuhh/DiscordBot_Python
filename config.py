"""Configurazione: .env (statico) + data/runtime.json (modificato dai comandi slash)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

log = logging.getLogger("nrbot.config")
RUNTIME_PATH = Path("data/runtime.json")


def _env_str(name: str) -> str:
    return os.getenv(name, "").strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "si", "sì"}


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    return float(raw) if raw else default


def _env_ids(name: str) -> set[int]:
    raw = _env_str(name).replace(";", ",")
    return {int(p) for p in raw.split(",") if p.strip()}


@dataclass
class Config:
    token: str
    guild_id: int
    log_channel_id: int | None
    log_level: str
    dry_run: bool
    noise_floor_threshold_db: float
    analysis_seconds: float
    consecutive_windows: int
    min_speech_seconds: float
    min_noise_seconds: float
    snr_max_db: float
    flatness_min: float
    stationarity_max_std_db: float
    grace_seconds: float
    cooldown_seconds: float
    rotation_seconds: float
    warn_mode: str
    whitelist_roles: set[int]
    whitelist_channels: set[int]
    whitelist_users: set[int]

    @classmethod
    def load(cls) -> "Config":
        load_dotenv()
        token = _env_str("DISCORD_TOKEN")
        if not token:
            raise RuntimeError("DISCORD_TOKEN mancante nel .env")
        if not _env_str("GUILD_ID").isdigit():
            raise RuntimeError("GUILD_ID mancante o non numerico nel .env")
        log_channel = _env_str("LOG_CHANNEL_ID")
        warn_mode = (_env_str("WARN_MODE") or "dm").lower()
        if warn_mode not in {"dm", "channel"}:
            raise RuntimeError("WARN_MODE deve essere 'dm' oppure 'channel'")

        cfg = cls(
            token=token,
            guild_id=int(_env_str("GUILD_ID")),
            log_channel_id=int(log_channel) if log_channel.isdigit() else None,
            log_level=_env_str("LOG_LEVEL") or "INFO",
            dry_run=_env_bool("DRY_RUN", True),
            noise_floor_threshold_db=_env_float("NOISE_FLOOR_THRESHOLD_DB", -55.0),
            analysis_seconds=_env_float("ANALYSIS_SECONDS", 15.0),
            consecutive_windows=int(_env_float("CONSECUTIVE_WINDOWS", 2)),
            min_speech_seconds=_env_float("MIN_SPEECH_SECONDS", 3.0),
            min_noise_seconds=_env_float("MIN_NOISE_SECONDS", 1.0),
            snr_max_db=_env_float("SNR_MAX_DB", 40.0),
            flatness_min=_env_float("FLATNESS_MIN", 0.08),
            stationarity_max_std_db=_env_float("STATIONARITY_MAX_STD_DB", 5.0),
            grace_seconds=_env_float("GRACE_SECONDS", 30.0),
            cooldown_seconds=_env_float("COOLDOWN_MINUTES", 10.0) * 60.0,
            rotation_seconds=_env_float("ROTATION_SECONDS", 60.0),
            warn_mode=warn_mode,
            whitelist_roles=_env_ids("WHITELIST_ROLE_IDS"),
            whitelist_channels=_env_ids("WHITELIST_CHANNEL_IDS"),
            whitelist_users=_env_ids("WHITELIST_USER_IDS"),
        )
        if cfg.analysis_seconds < 5:
            raise RuntimeError("ANALYSIS_SECONDS deve essere >= 5")
        if cfg.consecutive_windows < 1:
            raise RuntimeError("CONSECUTIVE_WINDOWS deve essere >= 1")
        cfg._apply_runtime()
        return cfg

    def _apply_runtime(self) -> None:
        """I valori salvati dai comandi slash hanno la precedenza sul .env."""
        if not RUNTIME_PATH.exists():
            return
        try:
            data = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
            self.dry_run = bool(data.get("dry_run", self.dry_run))
            self.noise_floor_threshold_db = float(
                data.get("noise_floor_threshold_db", self.noise_floor_threshold_db)
            )
            self.whitelist_roles = {int(x) for x in data.get("whitelist_roles", self.whitelist_roles)}
            self.whitelist_channels = {int(x) for x in data.get("whitelist_channels", self.whitelist_channels)}
            self.whitelist_users = {int(x) for x in data.get("whitelist_users", self.whitelist_users)}
        except (OSError, ValueError, TypeError) as exc:
            log.warning("runtime.json non leggibile, ignoro: %s", exc)

    def save_runtime(self) -> None:
        RUNTIME_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "dry_run": self.dry_run,
            "noise_floor_threshold_db": self.noise_floor_threshold_db,
            "whitelist_roles": sorted(self.whitelist_roles),
            "whitelist_channels": sorted(self.whitelist_channels),
            "whitelist_users": sorted(self.whitelist_users),
        }
        tmp = RUNTIME_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(RUNTIME_PATH)

    async def save_runtime_async(self) -> None:
        await asyncio.to_thread(self.save_runtime)
