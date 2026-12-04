"""DSP: stima euristica della presenza di riduzione del rumore da frame PCM 48 kHz (20 ms)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 48_000
FRAME_SAMPLES = 960                      # 20 ms a 48 kHz
FRAME_SECONDS = FRAME_SAMPLES / SAMPLE_RATE
MIN_FRAMES = 50                          # sotto 1 s di audio non analizziamo nulla

_EPS = 1e-10
_DB_FLOOR = -100.0
_SPEECH_GUARD_FRAMES = 3                 # esclude 60 ms attorno al parlato dalle "pause"
_FLATNESS_LO_BIN = 2                     # 100 Hz (50 Hz per bin)
_FLATNESS_HI_BIN = 160                   # 8 kHz
_MAX_FLATNESS_FRAMES = 400
_DIGITAL_SILENCE_DB = -90.0
_HANN = np.hanning(FRAME_SAMPLES).astype(np.float32)


@dataclass(frozen=True, slots=True)
class AnalysisParams:
    noise_floor_threshold_db: float = -55.0
    min_speech_seconds: float = 3.0
    min_noise_seconds: float = 1.0
    snr_max_db: float = 40.0
    flatness_min: float = 0.08
    stationarity_max_std_db: float = 5.0
    vad_margin_db: float = 12.0       # il parlato deve stare >= floor provvisorio + margine
    vad_min_speech_db: float = -50.0  # ...e comunque sopra questo livello assoluto
    noise_percentile: float = 20.0


@dataclass(frozen=True, slots=True)
class WindowMetrics:
    status: str                        # "ok" | "noisy" | "insufficient"
    reason: str
    total_frames: int
    speech_frames: int
    noise_frames: int
    speech_level_db: float | None = None
    noise_floor_db: float | None = None
    snr_db: float | None = None
    flatness: float | None = None
    noise_std_db: float | None = None

    @property
    def is_noisy(self) -> bool:
        return self.status == "noisy"

    def summary(self) -> str:
        counts = (
            f"frame: {self.total_frames} (parlato {self.speech_frames * FRAME_SECONDS:.1f} s, "
            f"pause {self.noise_frames * FRAME_SECONDS:.1f} s)"
        )
        if self.status == "insufficient":
            return f"dati insufficienti, nessuna azione ({self.reason}); {counts}"
        verdict = "SENZA riduzione del rumore (probabile)" if self.is_noisy else "ok"
        return (
            f"**{verdict}**: {self.reason}\n"
            f"• noise floor: {self.noise_floor_db:.1f} dBFS\n"
            f"• livello parlato: {self.speech_level_db:.1f} dBFS\n"
            f"• SNR stimato: {self.snr_db:.1f} dB\n"
            f"• flatness pause: {self.flatness:.3f}\n"
            f"• dev. std energia pause: {self.noise_std_db:.1f} dB\n"
            f"• {counts}"
        )


def pcm_stereo_to_mono(pcm: bytes) -> np.ndarray | None:
    """PCM int16 stereo interleaved -> mono int16."""
    if len(pcm) < 4:
        return None
    arr = np.frombuffer(pcm, dtype=np.int16)
    if arr.size % 2:
        arr = arr[:-1]
    stereo = arr.reshape(-1, 2).astype(np.int32)
    return ((stereo[:, 0] + stereo[:, 1]) // 2).astype(np.int16)


def _insufficient(total: int, speech: int, noise: int, reason: str) -> WindowMetrics:
    return WindowMetrics("insufficient", reason, total, speech, noise)


def _median_flatness(noise_frames: np.ndarray, noise_db: np.ndarray) -> float:
    """Flatness spettrale mediana (100 Hz-8 kHz) delle pause. Ignora il silenzio digitale."""
    valid = noise_frames[noise_db > -90.0]
    if valid.shape[0] == 0:
        return 0.0
    if valid.shape[0] > _MAX_FLATNESS_FRAMES:
        idx = np.linspace(0, valid.shape[0] - 1, _MAX_FLATNESS_FRAMES).astype(int)
        valid = valid[idx]
    spectrum = np.abs(np.fft.rfft(valid * _HANN, axis=1)[:, _FLATNESS_LO_BIN:_FLATNESS_HI_BIN]) ** 2
    spectrum = spectrum.astype(np.float64) + 1e-12
    geometric = np.exp(np.mean(np.log(spectrum), axis=1))
    arithmetic = np.mean(spectrum, axis=1)
    return float(np.median(geometric / arithmetic))


def analyze_window(frames: list[np.ndarray] | np.ndarray, params: AnalysisParams) -> WindowMetrics:
    """Analizza una finestra di frame (n, 960) int16 mono. Funzione CPU-bound: chiamala in un thread."""
    if isinstance(frames, list):
        if not frames:
            return _insufficient(0, 0, 0, "nessun frame")
        matrix = np.stack(frames)
    else:
        matrix = frames
    total = int(matrix.shape[0])
    if total < MIN_FRAMES:
        return _insufficient(total, 0, 0, f"meno di {MIN_FRAMES * FRAME_SECONDS:.0f} s di audio")

    x = matrix.astype(np.float32) / 32768.0
    rms = np.sqrt(np.mean(x * x, axis=1))
    rms_db = np.maximum(20.0 * np.log10(rms + _EPS), _DB_FLOOR)

    # VAD a energia: soglia adattiva sul percentile basso, con minimo assoluto
    provisional_floor = float(np.percentile(rms_db, 10.0))
    speech_threshold = max(provisional_floor + params.vad_margin_db, params.vad_min_speech_db)
    speech_mask = rms_db > speech_threshold
    kernel = np.ones(2 * _SPEECH_GUARD_FRAMES + 1, dtype=np.int32)
    near_speech = np.convolve(speech_mask.astype(np.int32), kernel, mode="same") > 0
    noise_mask = ~near_speech

    speech_n = int(speech_mask.sum())
    noise_n = int(noise_mask.sum())
    if speech_n * FRAME_SECONDS < params.min_speech_seconds:
        return _insufficient(
            total, speech_n, noise_n,
            f"parlato {speech_n * FRAME_SECONDS:.1f} s < {params.min_speech_seconds:.1f} s",
        )
    if noise_n * FRAME_SECONDS < params.min_noise_seconds:
        return _insufficient(
            total, speech_n, noise_n,
            f"pause {noise_n * FRAME_SECONDS:.1f} s < {params.min_noise_seconds:.1f} s",
        )

    speech_level = float(10.0 * np.log10(np.mean(rms[speech_mask] ** 2) + _EPS))
    # Silenzio digitale (< -90 dBFS): gate/soppressione totale o frame ricostruiti dal decoder.
    # Non dice nulla sul rumore di fondo reale, quindi non lo usiamo per il noise floor.
    informative = noise_mask & (rms_db > _DIGITAL_SILENCE_DB)
    if int(informative.sum()) * FRAME_SECONDS < params.min_noise_seconds:
        return WindowMetrics(
            status="ok",
            reason="pause in silenzio digitale: nessun rumore di fondo misurabile",
            total_frames=total,
            speech_frames=speech_n,
            noise_frames=noise_n,
            speech_level_db=speech_level,
            noise_floor_db=_DB_FLOOR,
            snr_db=speech_level - _DB_FLOOR,
            flatness=0.0,
            noise_std_db=0.0,
        )
    noise_db = rms_db[informative]
    noise_floor = float(np.percentile(noise_db, params.noise_percentile))
    noise_std = float(np.std(noise_db))
    snr = speech_level - noise_floor
    flatness = _median_flatness(x[informative], noise_db)

    floor_ok = noise_floor > params.noise_floor_threshold_db
    snr_ok = snr < params.snr_max_db
    stationary = flatness >= params.flatness_min or noise_std <= params.stationarity_max_std_db
    noisy = floor_ok and snr_ok and stationary

    if noisy:
        reason = (
            f"noise floor {noise_floor:.1f} > soglia {params.noise_floor_threshold_db:.1f} dBFS, "
            f"SNR {snr:.1f} dB, rumore stazionario"
        )
    else:
        failed = []
        if not floor_ok:
            failed.append(f"noise floor {noise_floor:.1f} <= soglia {params.noise_floor_threshold_db:.1f} dBFS")
        if not snr_ok:
            failed.append(f"SNR {snr:.1f} >= {params.snr_max_db:.1f} dB")
        if not stationary:
            failed.append("rumore non stazionario")
        reason = "; ".join(failed)

    return WindowMetrics(
        status="noisy" if noisy else "ok",
        reason=reason,
        total_frames=total,
        speech_frames=speech_n,
        noise_frames=noise_n,
        speech_level_db=speech_level,
        noise_floor_db=noise_floor,
        snr_db=snr,
        flatness=flatness,
        noise_std_db=noise_std,
    )
