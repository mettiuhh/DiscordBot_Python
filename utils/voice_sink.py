"""Sink audio: bufferizza in RAM i frame PCM per utente. Nulla viene scritto su disco."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Iterable

import discord
import numpy as np
from discord.ext import voice_recv

from utils.audio_analysis import FRAME_SAMPLES, pcm_stereo_to_mono

MAX_FRAMES_PER_WINDOW = 3_000  # tetto di sicurezza: 60 s di audio per utente


@dataclass(slots=True)
class _Buffer:
    started_at: float
    frames: list[np.ndarray] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DrainedWindow:
    user_id: int
    started_at: float
    ended_at: float
    frames: list[np.ndarray]


class NoiseAnalysisSink(voice_recv.AudioSink):
    """write() viene chiamato da un thread della libreria, NON dall'event loop: qui solo lavoro leggero."""

    def __init__(self, tracked_ids: Iterable[int] = ()) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._buffers: dict[int, _Buffer] = {}
        self._tracked: frozenset[int] = frozenset(tracked_ids)
        self.frames_received = 0

    def wants_opus(self) -> bool:
        return False  # vogliamo PCM già decodificato

    def write(self, user: discord.abc.User | None, data: voice_recv.VoiceData) -> None:
        if user is None or data.pcm is None:
            return
        user_id = user.id
        if user_id not in self._tracked:
            return
        mono = pcm_stereo_to_mono(data.pcm)
        if mono is None or mono.size != FRAME_SAMPLES:
            return
        now = time.monotonic()
        with self._lock:
            buf = self._buffers.get(user_id)
            if buf is None:
                buf = self._buffers[user_id] = _Buffer(started_at=now)
            if len(buf.frames) < MAX_FRAMES_PER_WINDOW:
                buf.frames.append(mono)
            self.frames_received += 1

    def set_tracked(self, ids: Iterable[int]) -> None:
        new_ids = frozenset(ids)
        with self._lock:
            self._tracked = new_ids
            for user_id in [u for u in self._buffers if u not in new_ids]:
                del self._buffers[user_id]

    def forget(self, user_id: int) -> None:
        with self._lock:
            self._buffers.pop(user_id, None)

    def drain_ready(self, window_seconds: float) -> list[DrainedWindow]:
        """Estrae e scarta i buffer che hanno raggiunto la durata della finestra."""
        now = time.monotonic()
        out: list[DrainedWindow] = []
        with self._lock:
            for user_id in list(self._buffers):
                buf = self._buffers[user_id]
                if now - buf.started_at >= window_seconds:
                    del self._buffers[user_id]
                    if buf.frames:
                        out.append(DrainedWindow(user_id, buf.started_at, now, buf.frames))
        return out

    def snapshot(self, user_id: int) -> DrainedWindow | None:
        """Copia (senza svuotare) la finestra in corso: usata da /nr_test."""
        with self._lock:
            buf = self._buffers.get(user_id)
            if buf is None or not buf.frames:
                return None
            return DrainedWindow(user_id, buf.started_at, time.monotonic(), list(buf.frames))

    def cleanup(self) -> None:
        with self._lock:
            self._buffers.clear()
