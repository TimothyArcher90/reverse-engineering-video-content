"""Programme loudness to ITU-R BS.1770-5 / EBU R 128, numpy only, streamed from disk.

Measures integrated loudness (LUFS), momentary and short-term maxima, Loudness Range (LRA, EBU Tech 3342)
and true peak (dBTP, BS.1770 Annex 2). Validated against the EBU Tech 3341/3342 minimum-requirement signals
(see tests/test_loudness.py and docs/VALIDATION.md).

Sources (checked 2026-12-01):
- ITU-R BS.1770-5 (11/2023): https://www.itu.int/rec/R-REC-BS.1770-5-202311-I
- EBU Tech 3341 (meter, test signals): https://tech.ebu.ch/docs/tech/tech3341.pdf
- EBU Tech 3342 (LRA): https://tech.ebu.ch/docs/tech/tech3342.pdf
- EBU R 128 (target -23.0 LUFS, max true peak -1 dBTP): https://tech.ebu.ch/docs/r/r128-2014.pdf
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import struct
import subprocess
from importlib import resources

import numpy as np

from .video import find_ffmpeg

FS = 48000  # BS.1770 coefficients are specified at 48 kHz; extraction resamples to it
SEG_SEC = 0.1  # 100 ms: 400 ms blocks with 75 % overlap, short-term at 10 Hz
ABS_GATE = -70.0
REL_GATE_I = -10.0
REL_GATE_LRA = -20.0
_IR_LEN = 8192  # K-weighting impulse response length; the slowest pole decays below 1e-17 by then
_CHUNK = 1 << 20

# ITU-R BS.1770-5, Tables 1 and 2 (48 kHz)
ITU_48K = (
    ([1.53512485958697, -2.69169618940638, 1.19839281085285], [1.0, -1.69065929318241, 0.73248077421585]),
    ([1.0, -2.0, 1.0], [1.0, -1.99004745483398, 0.99007225036621]),
)


# ---------------------------------------------------------------- reading audio


def extract_wav(source: str, out_path: str) -> str | None:
    """Decode to 48 kHz float WAV keeping every channel (32-bit float keeps inter-sample overs above 0 dBFS)."""
    exe = find_ffmpeg()
    if not exe:
        return None
    cmd = [exe, "-y", "-v", "error", "-i", source, "-vn", "-map", "0:a:0", "-ar", str(FS), "-c:a", "pcm_f32le", out_path]
    r = subprocess.run(cmd, capture_output=True)
    return out_path if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000 else None


def read_wav(path: str) -> tuple[np.ndarray, int]:
    """Memory-mapped WAV reader: PCM 16/24/32-bit and IEEE float 32/64, plain or WAVE_FORMAT_EXTENSIBLE.

    Returns (frames × channels array, sample rate). 16/32-bit and float data stay memory-mapped, so long
    films are streamed rather than loaded.
    """
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
            raise ValueError("not a RIFF/WAVE file")
        fmt = None
        while True:
            ck = f.read(8)
            if len(ck) < 8:
                raise ValueError("WAV has no data chunk")
            cid, size = ck[:4], struct.unpack("<I", ck[4:])[0]
            if cid == b"fmt ":
                body = f.read(size)
                tag, ch, sr, _, _, bits = struct.unpack("<HHIIHH", body[:16])
                if tag == 0xFFFE and len(body) >= 26:  # extensible: real format in the sub-format GUID
                    tag = struct.unpack("<H", body[24:26])[0]
                fmt = (tag, ch, sr, bits)
                f.seek(size % 2, 1)
            elif cid == b"data":
                offset = f.tell()
                if size in (0, 0xFFFFFFFF):  # streamed / RF64 without ds64 handling: use the rest of the file
                    size = os.path.getsize(path) - offset
                break
            else:
                f.seek(size + size % 2, 1)
    if fmt is None:
        raise ValueError("WAV has no fmt chunk")
    tag, ch, sr, bits = fmt
    width = bits // 8
    n = size // (width * ch)
    if tag == 3 and bits in (32, 64):
        x = np.memmap(path, dtype="<f4" if bits == 32 else "<f8", mode="r", offset=offset, shape=(n, ch))
    elif tag == 1 and bits in (16, 32):
        dt = "<i2" if bits == 16 else "<i4"
        x = np.memmap(path, dtype=dt, mode="r", offset=offset, shape=(n, ch))
        x = _Scaled(x, 1.0 / float(2 ** (bits - 1)))
    elif tag == 1 and bits == 24:
        raw = np.fromfile(path, dtype=np.uint8, count=n * ch * 3, offset=offset).reshape(-1, 3).astype(np.int32)
        v = raw[:, 0] | (raw[:, 1] << 8) | (raw[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        x = (v.astype(np.float32) / float(1 << 23)).reshape(n, ch)
    else:
        raise ValueError(f"unsupported WAV encoding (format tag {tag}, {bits} bit)")
    return x, sr


class _Scaled:
    """Lazy integer→float view so chunks are converted only when read."""

    def __init__(self, a: np.ndarray, k: float):
        self.a, self.k, self.shape = a, k, a.shape

    def __getitem__(self, idx):
        return np.asarray(self.a[idx], dtype=np.float64) * self.k

    def __len__(self):
        return len(self.a)


# ---------------------------------------------------------------- K-weighting


def k_coefficients(fs: int) -> tuple[tuple[list, list], tuple[list, list]]:
    """Two K-weighting biquads at `fs`. 48 kHz returns the ITU table values; other rates use the analog
    prototype (shelf f0 1681.97 Hz, G 4.0 dB, Q 0.7072; high-pass f0 38.135 Hz, Q 0.5003) through the
    bilinear transform, which reproduces the ITU table at 48 kHz (asserted in the tests)."""
    if fs == FS:
        return ITU_48K
    return _design(fs)


def _design(fs: int):
    f0, g, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * f0 / fs)
    vh = 10 ** (g / 20)
    vb = vh**0.4996667741545416
    a0 = 1 + k / q + k * k
    shelf = (
        [(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0],
        [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0],
    )
    f0, q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * f0 / fs)
    a0 = 1 + k / q + k * k
    hp = ([1.0, -2.0, 1.0], [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])
    return shelf, hp


def _impulse_response(fs: int, n: int = _IR_LEN) -> np.ndarray:
    x = np.zeros(n)
    x[0] = 1.0
    for b, a in k_coefficients(fs):
        y = np.zeros(n)
        x1 = x2 = y1 = y2 = 0.0
        b0, b1, b2 = b
        _, a1, a2 = a
        for i in range(n):
            xi = x[i]
            yi = b0 * xi + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            y[i] = yi
            x2, x1, y2, y1 = x1, xi, y1, yi
        x = y
    return x


# ---------------------------------------------------------------- measurement


def _channel_weights(ch: int) -> list[float]:
    """BS.1770 Table 3 in FFmpeg/WAV order. 5.1 (FL FR FC LFE BL BR): LFE excluded, surrounds 1.41;
    5.0 (FL FR FC BL BR): surrounds 1.41. Other layouts: every channel 1.0."""
    if ch == 6:
        return [1.0, 1.0, 1.0, 0.0, 1.41, 1.41]
    if ch == 5:
        return [1.0, 1.0, 1.0, 1.41, 1.41]
    return [1.0] * ch


def _segment_energy(x, fs: int, h: np.ndarray, seg: int) -> np.ndarray:
    """Sum of squared K-weighted samples per 100 ms segment, per channel (streamed overlap-add FIR)."""
    n, ch = x.shape
    nseg = n // seg
    out = np.zeros((nseg, ch))
    m = len(h)
    nfft = 1 << int(math.ceil(math.log2(_CHUNK + m)))
    hf = np.fft.rfft(h, nfft)
    step = (_CHUNK // seg) * seg
    for c in range(ch):
        carry = np.zeros(m - 1)
        for s in range(0, nseg * seg, step):
            e = min(s + step, nseg * seg)
            xc = np.asarray(x[s:e, c], dtype=np.float64)
            yfull = np.fft.irfft(np.fft.rfft(xc, nfft) * hf, nfft)[: len(xc) + m - 1]
            yfull[: m - 1] += carry
            carry = yfull[len(xc) :].copy()
            y = yfull[: len(xc)]
            out[s // seg : e // seg, c] = (y * y).reshape(-1, seg).sum(axis=1)
    return out


def _window_loudness(seg_e: np.ndarray, weights: list[float], nseg_win: int, seg: int) -> tuple[np.ndarray, np.ndarray]:
    """Loudness and weighted power of every window of `nseg_win` segments, hop one segment (100 ms)."""
    if len(seg_e) < nseg_win:
        return np.zeros(0), np.zeros(0)
    c = np.vstack([np.zeros((1, seg_e.shape[1])), np.cumsum(seg_e, axis=0)])
    z = (c[nseg_win:] - c[:-nseg_win]) / (nseg_win * seg)  # mean square per channel
    p = z @ np.asarray(weights)
    with np.errstate(divide="ignore"):
        return -0.691 + 10 * np.log10(p), p


def _gated_mean(loud: np.ndarray, power: np.ndarray, rel: float) -> float | None:
    keep = loud >= ABS_GATE
    if not keep.any():
        return None
    thr = -0.691 + 10 * math.log10(power[keep].mean()) + rel
    keep &= loud >= thr
    return float(-0.691 + 10 * math.log10(power[keep].mean())) if keep.any() else None


def loudness_range(short_term: np.ndarray) -> float | None:
    """EBU Tech 3342 (MATLAB reference, section 5): gates -70 LUFS and -20 LU, then P95 - P10."""
    st = short_term[short_term >= ABS_GATE]
    if len(st) == 0:
        return None
    integ = 10 * math.log10(np.mean(10 ** (st / 10)))
    st = np.sort(st[st >= integ + REL_GATE_LRA])
    n = len(st)
    lo = st[int(math.floor((n - 1) * 0.10 + 0.5))]
    hi = st[int(math.floor((n - 1) * 0.95 + 0.5))]
    return float(hi - lo)


def _oversampling_filter(factor: int, taps_per_phase: int = 32, beta: float = 8.0) -> np.ndarray:
    n = np.arange(factor * taps_per_phase) - (factor * taps_per_phase - 1) / 2
    h = np.sinc(n / factor) * np.kaiser(len(n), beta)
    return h * factor / h.sum()


def true_peak(x, fs: int) -> tuple[float, float]:
    """(true peak dBTP, sample peak dBFS). BS.1770 Annex 2: oversample to >= 192 kHz, low-pass, absolute max.

    Only fully supported output samples are kept (no zero padding at the file edges: an artificial step
    there would ring and overshoot); the edge samples still count through the sample peak. Chunks quieter
    than half the sample peak (-6 dB) are skipped: in practice their inter-sample peaks do not reach it."""
    n, ch = x.shape
    sample_peak = 0.0
    for s in range(0, n, _CHUNK):
        sample_peak = max(sample_peak, float(np.max(np.abs(np.asarray(x[s : s + _CHUNK], dtype=np.float64)), initial=0.0)))
    if sample_peak == 0:
        return float("-inf"), float("-inf")
    factor = max(1, math.ceil(192000 / fs))
    if factor == 1:
        tp = sample_peak
    else:
        h = _oversampling_filter(factor)
        phases = [h[k::factor] for k in range(factor)]
        p = len(phases[0])
        tp = sample_peak
        for c in range(ch):
            tail = np.zeros(0)
            for s in range(0, n, _CHUNK):
                xc = np.asarray(x[s : s + _CHUNK, c], dtype=np.float64)
                ext = np.concatenate([tail, xc])
                tail = ext[-(p - 1) :]
                if len(ext) < p or np.max(np.abs(xc), initial=0.0) < 0.5 * sample_peak:
                    continue
                for hk in phases:
                    tp = max(tp, float(np.max(np.abs(np.convolve(ext, hk, mode="valid")))))
    return 20 * math.log10(tp), 20 * math.log10(sample_peak)


def _r(v, d=1):
    return None if v is None or not math.isfinite(v) else round(float(v), d)


def measure(x, fs: int) -> dict:
    """Full BS.1770 / EBU R 128 measurement of a (frames × channels) array."""
    if getattr(x, "ndim", len(getattr(x, "shape", (0,)))) == 1:
        x = np.asarray(x).reshape(-1, 1)
    n, ch = x.shape
    seg = int(round(fs * SEG_SEC))
    weights = _channel_weights(ch)
    seg_e = _segment_energy(x, fs, _impulse_response(fs), seg)
    mom, mom_p = _window_loudness(seg_e, weights, 4, seg)
    st, _ = _window_loudness(seg_e, weights, 30, seg)
    integrated = _gated_mean(mom, mom_p, REL_GATE_I) if len(mom) else None
    tp, spk = true_peak(x, fs)
    st_fin = st[np.isfinite(st)]
    return {
        "standard": "ITU-R BS.1770-5 / EBU R 128 (Tech 3341, 3342)",
        "sample_rate": fs,
        "channels": ch,
        "channel_weights": weights,
        "integrated_lufs": _r(integrated),
        "momentary_max_lufs": _r(float(mom[np.isfinite(mom)].max()) if np.isfinite(mom).any() else None),
        "short_term_max_lufs": _r(float(st_fin.max()) if len(st_fin) else None),
        "loudness_range_lu": _r(loudness_range(st)) if len(st) else None,
        "true_peak_dbtp": _r(tp),
        "sample_peak_dbfs": _r(spk),
        "short_term_curve_1s_lufs": [_r(v) for v in st[::10]][:3600],
        "note": "LRA needs >= 3 s of audio; programmes shorter than 0.4 s have no integrated loudness",
    }


def measure_file(path: str) -> dict:
    x, fs = read_wav(path)
    return measure(x, fs)


def analyze_source(source: str, out_dir: str) -> dict | None:
    """Decode `source` (any container) to 48 kHz float and measure; WAV files are read directly without ffmpeg."""
    wav = extract_wav(source, os.path.join(out_dir, "loudness.wav"))
    try:
        if wav:
            return measure_file(wav)
        if source.lower().endswith(".wav"):
            return measure_file(source)
        return None
    finally:
        if wav and os.path.exists(wav):
            # 48 kHz float stereo is ~23 MB per minute; the measurement is what we keep.
            # Windows keeps a memory-mapped file locked until it is collected, so a failed delete is not an error.
            with contextlib.suppress(OSError):
                os.remove(wav)


# ---------------------------------------------------------------- targets


def targets() -> dict:
    return json.loads(resources.files("revideo").joinpath("data/loudness_targets.json").read_text(encoding="utf-8"))


def assess(m: dict | None, reference: dict | None = None) -> list[str]:
    """Plain-language guidance: published targets (only those with an official source) and gain to match a reference."""
    if not m or m.get("integrated_lufs") is None:
        return []
    out = []
    i, tp = m["integrated_lufs"], m.get("true_peak_dbtp")
    for t in targets()["targets"]:
        if t.get("integrated_lufs") is None:
            out.append(f"- {t['name']}: {t['note']} ({t['source']}, checked {t['checked']})")
            continue
        d = round(t["integrated_lufs"] - i, 1)
        tp_ok = tp is None or t.get("max_true_peak_dbtp") is None or tp <= t["max_true_peak_dbtp"]
        ok = abs(d) <= t.get("tolerance_lu", 0.5) and tp_ok
        verdict = "within spec" if ok else f"apply {d:+.1f} dB gain"
        if not tp_ok:
            verdict += f", limit true peak to {t['max_true_peak_dbtp']} dBTP"
        spec = f"target {t['integrated_lufs']} LUFS ±{t.get('tolerance_lu')} LU, max {t.get('max_true_peak_dbtp')} dBTP"
        out.append(f"- {t['name']}: {spec} → {verdict} ({t['source']}, checked {t['checked']})")
    if reference and reference.get("integrated_lufs") is not None:
        d = round(reference["integrated_lufs"] - i, 1)
        out.append(f"- To match the reference ({reference['integrated_lufs']} LUFS): apply {d:+.1f} dB gain")
    return out
