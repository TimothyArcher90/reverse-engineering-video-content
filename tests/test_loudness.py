"""Loudness meter against published known results.

EBU Tech 3341 (2023) Table 1 and EBU Tech 3342 (2023) Table 1 minimum-requirement signals, synthesized here
exactly as the tables describe them, and the ITU-R BS.1770-5 reference point (0 dBFS 997 Hz sine in one
channel = -3.01 LKFS). Tolerances are the published ones.
"""

import json
import os
import struct
import subprocess
import wave

import numpy as np
import pytest

from revideo import cli, loudness
from revideo.compare import compare

FS = 48000


def sine(dbfs=None, sec=1.0, f=1000.0, phase=0.0, amp=None, fs=FS):
    a = 10 ** (dbfs / 20) if amp is None else amp
    t = np.arange(int(round(sec * fs))) / fs
    return a * np.sin(2 * np.pi * f * t + phase)


def stereo(*parts):
    x = np.concatenate(parts)
    return np.stack([x, x], axis=1)


def write_wav(path, x, fs=FS, bits=16, float32=False):
    x = np.atleast_2d(x.T).T
    if float32:  # IEEE float WAV (format tag 3), written by hand: the wave module only writes PCM
        data = x.astype("<f4").tobytes()
        ch = x.shape[1]
        fmt = struct.pack("<HHIIHH", 3, ch, fs, fs * ch * 4, ch * 4, 32)
        with open(path, "wb") as f:
            f.write(b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE")
            f.write(b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data)
        return path
    with wave.open(path, "wb") as w:
        w.setnchannels(x.shape[1])
        w.setsampwidth(bits // 8)
        w.setframerate(fs)
        if bits == 24:
            v = (np.clip(x, -1, 1 - 2**-23) * 2**23).astype("<i4").reshape(-1)
            w.writeframes(np.stack([v & 255, (v >> 8) & 255, (v >> 16) & 255], 1).astype(np.uint8).tobytes())
        else:
            w.writeframes((np.clip(x, -1, 1 - 2**-15) * 32767).astype("<i2").tobytes())
    return path


def test_k_weighting_design_reproduces_the_itu_table():
    for (b, a), (rb, ra) in zip(loudness._design(48000), loudness.ITU_48K, strict=True):
        assert np.allclose(b, rb, atol=1e-9) and np.allclose(a, ra, atol=1e-9)


def test_bs1770_reference_point_mono_997hz_full_scale():
    assert loudness.measure(sine(0, 10, f=997), FS)["integrated_lufs"] == pytest.approx(-3.01, abs=0.05)


@pytest.mark.parametrize(
    "parts, expected",
    [
        ((sine(-23, 20),), -23.0),  # Tech 3341 case 1
        ((sine(-33, 20),), -33.0),  # case 2
        ((sine(-36, 10), sine(-23, 60), sine(-36, 10)), -23.0),  # case 3: relative gate
        ((sine(-72, 10), sine(-36, 10), sine(-23, 60), sine(-36, 10), sine(-72, 10)), -23.0),  # case 4: absolute gate
        ((sine(-26, 20), sine(-20, 20.1), sine(-26, 20)), -23.0),  # case 5
    ],
)
def test_tech3341_integrated_loudness(parts, expected):
    m = loudness.measure(stereo(*parts), FS)
    assert m["integrated_lufs"] == pytest.approx(expected, abs=0.1)


def test_tech3341_case1_momentary_and_short_term():
    m = loudness.measure(stereo(sine(-23, 20)), FS)
    assert m["momentary_max_lufs"] == pytest.approx(-23.0, abs=0.1)
    assert m["short_term_max_lufs"] == pytest.approx(-23.0, abs=0.1)


@pytest.mark.parametrize(
    "levels, expected",
    [((-20, -30), 10), ((-20, -15), 5), ((-40, -20), 20), ((-50, -35, -20, -35, -50), 15)],  # Tech 3342 cases 1-4
)
def test_tech3342_loudness_range(levels, expected):
    m = loudness.measure(stereo(*(sine(v, 20) for v in levels)), FS)
    assert m["loudness_range_lu"] == pytest.approx(expected, abs=1.0)


@pytest.mark.parametrize(
    "freq, phase_deg, amp, expected",
    [
        (FS / 4, 0.0, 0.50, -6.0),  # Tech 3341 case 15
        (FS / 4, 45.0, 0.50, -6.0),  # case 16: samples sit 3 dB under the true peak
        (FS / 6, 60.0, 0.50, -6.0),  # case 17
        (FS / 8, 67.5, 0.50, -6.0),  # case 18
        (FS / 4, 45.0, 1.41, 3.0),  # case 19: inter-sample over above full scale
    ],
)
def test_tech3341_true_peak(freq, phase_deg, amp, expected):
    m = loudness.measure(stereo(sine(sec=2, f=freq, phase=np.deg2rad(phase_deg), amp=amp)), FS)
    assert expected - 0.4 <= m["true_peak_dbtp"] <= expected + 0.2
    if phase_deg == 45.0:
        assert m["sample_peak_dbfs"] < m["true_peak_dbtp"] - 2.5  # sample peak misses it, true peak does not


def test_other_sample_rate_and_wav_encodings(tmp_path):
    fs = 44100
    x = stereo(sine(-23, 20, fs=fs))
    for name, kw in (("i16", {"bits": 16}), ("i24", {"bits": 24}), ("f32", {"float32": True})):
        m = loudness.measure_file(write_wav(str(tmp_path / f"{name}.wav"), x, fs=fs, **kw))
        assert m["sample_rate"] == fs and m["channels"] == 2
        assert m["integrated_lufs"] == pytest.approx(-23.0, abs=0.1), name


def test_silence_and_very_short_input_do_not_crash():
    m = loudness.measure(np.zeros((FS * 2, 2)), FS)
    assert m["integrated_lufs"] is None and m["loudness_range_lu"] is None
    m = loudness.measure(stereo(sine(-20, 0.2)), FS)  # shorter than one 400 ms block
    assert m["integrated_lufs"] is None


def test_tech3341_case6_five_channel():
    x = np.stack([sine(v, 20) for v in (-28, -28, -24, -30, -30)], axis=1)  # L R C Ls Rs
    assert loudness.measure(x, FS)["integrated_lufs"] == pytest.approx(-23.0, abs=0.1)


def test_surround_weights_exclude_lfe():
    x = np.zeros((FS * 10, 6))
    x[:, 3] = sine(-10, 10)  # LFE only → nothing to measure
    assert loudness.measure(x, FS)["integrated_lufs"] is None
    x = np.zeros((FS * 10, 6))
    x[:, 4] = sine(-23, 10)  # one surround channel: +1.5 dB weighting (G = 1.41)
    assert loudness.measure(x, FS)["integrated_lufs"] == pytest.approx(-23 - 3.01 + 1.49, abs=0.1)


def test_assess_reports_gain_and_unpublished_platform_targets():
    m = {"integrated_lufs": -14.0, "true_peak_dbtp": -0.5}
    lines = loudness.assess(m, reference={"integrated_lufs": -9.0})
    r128 = next(x for x in lines if "EBU R 128" in x)
    assert "apply -9.0 dB gain" in r128 and "limit true peak to -1.0 dBTP" in r128
    assert any("TikTok" in x and "no loudness target" in x for x in lines)
    assert lines[-1].endswith("apply +5.0 dB gain")
    ok = loudness.assess({"integrated_lufs": -23.2, "true_peak_dbtp": -2.0})
    assert "within spec" in next(x for x in ok if "EBU R 128" in x)


def test_targets_file_cites_official_sources():
    t = loudness.targets()
    for item in t["targets"]:
        assert item["source"].startswith("https://") and item["checked"]
        assert any(d in item["source"] for d in ("ebu.ch", "facebook.com", "tiktok.com"))


def test_cli_loudness_and_audio_analysis(tmp_path, capsys):
    wav = write_wav(str(tmp_path / "prog.wav"), stereo(sine(-20, 20), sine(-30, 20)))
    assert cli.main(["loudness", wav, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["loudness"]["loudness_range_lu"] == pytest.approx(10, abs=1)

    run = tmp_path / "run"
    assert cli.main(["analyze", wav, "-o", str(run), "--quiet"]) == 0
    r = json.loads((run / "analysis.json").read_text(encoding="utf-8"))
    assert r["audio"]["loudness"]["integrated_lufs"] is not None
    assert "LUFS" in (run / "replication_plan.md").read_text(encoding="utf-8")
    assert not (run / "loudness.wav").exists()  # temporary decode is removed

    quieter = write_wav(str(tmp_path / "quiet.wav"), stereo(sine(-26, 20), sine(-36, 20)))
    run2 = tmp_path / "run2"
    cli.main(["analyze", quieter, "-o", str(run2), "--quiet"])
    res = compare(str(run), str(run2))
    assert res["components"]["loudness"]["gain_to_match_db"] == pytest.approx(6.0, abs=0.1)
    assert res["components"]["loudness"]["score"] < 100


@pytest.mark.skipif(not loudness.find_ffmpeg(), reason="needs ffmpeg")
def test_matches_ffmpeg_ebur128_on_a_programme(tmp_path):
    """Independent implementation check on a non-stationary programme, through an AAC encode."""
    rng = np.random.default_rng(1)
    t = np.arange(FS * 30) / FS
    env = np.interp(t, [0, 5, 10, 15, 20, 25, 30], [0.05, 0.3, 0.1, 0.5, 0.02, 0.4, 0.2])
    left = env * (0.6 * np.sin(2 * np.pi * 220 * t) + 0.2 * rng.standard_normal(len(t)))
    right = env * (0.6 * np.sin(2 * np.pi * 330 * t) + 0.2 * rng.standard_normal(len(t)))
    wav = write_wav(str(tmp_path / "prog.wav"), np.stack([left, right], 1))
    ff = loudness.find_ffmpeg()
    m4a = str(tmp_path / "prog.m4a")
    subprocess.run([ff, "-y", "-v", "error", "-i", wav, "-c:a", "aac", "-b:a", "128k", m4a], check=True)
    for src in (wav, m4a):
        cmd = [ff, "-nostats", "-i", src, "-af", "ebur128=peak=true", "-f", "null", "-"]
        log = subprocess.run(cmd, capture_output=True, text=True)
        summary = log.stderr[log.stderr.rfind("Summary:") :]
        if "Summary:" not in log.stderr:
            pytest.skip("ffmpeg build without the ebur128 filter")
        ref_i = float(summary.split("I:")[1].split("LUFS")[0])
        ref_lra = float(summary.split("LRA:")[1].split("LU")[0])
        m = loudness.analyze_source(src, str(tmp_path))
        assert m["integrated_lufs"] == pytest.approx(ref_i, abs=0.2), src
        assert m["loudness_range_lu"] == pytest.approx(ref_lra, abs=0.5), src


def test_skill_bundle_ships_targets():
    here = os.path.dirname(__file__)
    assert os.path.isfile(os.path.join(here, "..", "src", "revideo", "data", "loudness_targets.json"))
