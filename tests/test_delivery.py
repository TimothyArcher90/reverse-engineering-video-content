"""Delivery check against the official Reels / TikTok upload specs, on files whose properties we set."""

import json
import os
import re
import struct
import subprocess
import wave

import cv2
import numpy as np
import pytest

from revideo import delivery
from revideo.cli import main
from revideo.video import find_ffmpeg

FFMPEG = find_ffmpeg()
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")


def _raw(path, w, h, fps, seconds):
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    for i in range(int(fps * seconds)):
        f = np.full((h, w, 3), (40 + i % 200, 90, 160), np.uint8)
        cv2.circle(f, (w // 2 + (i * 7) % (w // 3), h // 2), max(8, w // 10), (255, 255, 255), -1)
        vw.write(f)
    vw.release()
    return path


def _tone(path, rate, channels, seconds):
    t = np.arange(int(rate * seconds)) / rate
    x = (0.3 * np.sin(2 * np.pi * 440 * t) * 32767).astype(np.int16)
    x = np.repeat(x[:, None], channels, axis=1)
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(x.tobytes())
    return path


def _encode(d, name, w, h, fps, seconds, pix="yuv420p", rate=48000, channels=2, faststart=True, editlist=False):
    raw = _raw(str(d / f"{name}_raw.mp4"), w, h, fps, seconds)
    wav = _tone(str(d / f"{name}.wav"), rate, channels, seconds)
    out = str(d / f"{name}.mp4")
    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", raw, "-i", wav, "-c:v", "libx264", "-preset", "ultrafast"]
    cmd += ["-pix_fmt", pix, "-c:a", "aac", "-b:a", "128k", "-shortest"]
    cmd += (["-movflags", "+faststart"] if faststart else []) + ([] if editlist else ["-use_editlist", "0"]) + [out]
    subprocess.run(cmd, check=True)
    return out


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    if not FFMPEG:
        pytest.skip("ffmpeg not available")
    d = tmp_path_factory.mktemp("delivery")
    return {
        "good": _encode(d, "good", 540, 960, 30, 4),
        # Typical "it plays everywhere" export that the Reels API spec still rejects.
        "bad": _encode(d, "bad", 540, 960, 30, 4, pix="yuv422p", rate=44100, channels=1, faststart=False, editlist=True),
        "wide_slow": _encode(d, "wide", 2048, 1152, 20, 3.5),
        "mp4v": _raw(str(d / "opencv.mp4"), 540, 960, 30, 4),
        "six": _encode(d, "six", 540, 960, 30, 6),
    }


@needs_ffmpeg
def test_probe_reads_what_was_encoded(files):
    p = delivery.probe(files["good"])
    v, a = p["video"], p["audio"]
    assert p["container"] == "mp4" and p["moov_before_mdat"] is True
    assert (v["codec"], v["width"], v["height"], v["chroma"]) == ("h264", 540, 960, "4:2:0")
    assert v["fps"] == pytest.approx(30, abs=0.01)
    assert v["edit_list_entries"] == 0 and a["edit_list_entries"] == 0
    assert (a["codec"], a["sample_rate"], a["channels"]) == ("aac", 48000, 2)
    assert p["duration_sec"] == pytest.approx(4, abs=0.1)
    assert 100 <= a["bitrate_kbps"] <= 140


@needs_ffmpeg
def test_compliant_file_passes(files):
    res = delivery.check_all(files["good"], ["reels", "tiktok", "tiktok-ads"])
    for name, r in res.items():
        assert r["ok"], (name, r["fails"])
        assert r["fix"] is None
    assert any(x["status"] == "unchecked" for x in res["reels"]["rules"])  # closed GOP / progressive: said, not guessed


@needs_ffmpeg
def test_reels_rejects_exactly_the_known_defects_and_fix_repairs_them(files, tmp_path):
    r = delivery.check(files["bad"], "reels")
    assert set(r["fails"]) == {"chroma subsampling", "moov atom at the front", "no edit lists"}
    assert delivery.check(files["bad"], "tiktok")["ok"]  # TikTok's API spec has none of these rules
    out = str(tmp_path / "fixed.mp4")
    cmd = delivery.fix_command(files["bad"], "reels", out=out, ffmpeg=FFMPEG)
    cmd[cmd.index("-preset") + 1] = "ultrafast"
    subprocess.run(cmd, check=True, capture_output=True)
    again = delivery.check(out, "reels")
    assert again["ok"], again["fails"]
    assert (again["probe"]["audio"]["sample_rate"], again["probe"]["audio"]["channels"]) == (48000, 2)


@needs_ffmpeg
def test_width_and_frame_rate_limits(files, tmp_path):
    r = delivery.check(files["wide_slow"], "reels")
    assert set(r["fails"]) == {"frame rate", "width (columns)"}
    assert "aspect ratio (recommended)" in r["warnings"]  # 16:9 is allowed, 9:16 recommended
    out = str(tmp_path / "wide_fixed.mp4")
    cmd = delivery.fix_command(files["wide_slow"], "reels", out=out, ffmpeg=FFMPEG)
    cmd[cmd.index("-preset") + 1] = "ultrafast"
    subprocess.run(cmd, check=True, capture_output=True)
    p = delivery.probe(out)
    assert p["video"]["width"] == 1920 and p["video"]["fps"] == pytest.approx(30, abs=0.01)
    assert delivery.check(out, "reels")["ok"]


@needs_ffmpeg
def test_codec_and_duration_rules(files):
    assert "video codec" in delivery.check(files["mp4v"], "reels")["fails"]  # OpenCV's MPEG-4 Part 2
    assert "video codec" in delivery.check(files["mp4v"], "tiktok")["fails"]
    top = delivery.check(files["good"], "tiktok-topview")
    assert set(top["fails"]) == {"duration", "bitrate"}  # 4 s < 5 s minimum; a flat test pattern encodes far under 2,500 kbps
    assert "-minrate" in top["fix"] and "nal-hrd=cbr:force-cfr=1" in top["fix"]
    assert "re-encoding cannot fix" in delivery.to_markdown({"tiktok-topview": top})


@needs_ffmpeg
def test_topview_fix_reaches_minimum_bitrate(files, tmp_path):
    before = delivery.check(files["six"], "tiktok-topview")
    assert before["fails"] == ["bitrate"]
    out = str(tmp_path / "six_topview.mp4")
    cmd = delivery.fix_command(files["six"], "tiktok-topview", out=out, ffmpeg=FFMPEG)
    subprocess.run(cmd, check=True, capture_output=True)
    after = delivery.check(out, "tiktok-topview")
    assert after["ok"], after["fails"]
    assert after["probe"]["total_bitrate_kbps"] >= 2500


@needs_ffmpeg
def test_cli_exit_code(files, capsys):
    assert main(["check", files["good"], "--platform", "reels"]) == 0
    capsys.readouterr()
    assert main(["check", files["bad"], "--platform", "reels", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["reels"]["ok"] is False and out["reels"]["fix"][-1].endswith("_reels.mp4")


@needs_ffmpeg
def test_cli_fix_exits_zero_when_the_fixed_file_passes(files, tmp_path, capsys):
    import shutil

    src = str(tmp_path / "bad_copy.mp4")
    shutil.copy(files["bad"], src)
    assert main(["check", src, "--platform", "reels", "--fix"]) == 0
    assert "PASS" in capsys.readouterr().out
    assert delivery.check(str(tmp_path / "bad_copy_reels.mp4"), "reels")["ok"]


# ------------------------------------------------------------ hand-built boxes (no ffmpeg)


def _box(t, payload):
    return struct.pack(">I4s", 8 + len(payload), t) + payload


def _full(t, payload, v=0):
    return _box(t, bytes([v, 0, 0, 0]) + payload)


def _mp4(rotate=False, moov_first=True, coded=(1920, 1080)):
    w, h = coded
    a, b, c, d = (0, 1, -1, 0) if rotate else (1, 0, 0, 1)
    matrix = struct.pack(">9i", a << 16, b << 16, 0, c << 16, d << 16, 0, 0, 0, 1 << 30)
    tkhd = _full(
        b"tkhd", struct.pack(">IIIII", 0, 0, 1, 0, 3000) + b"\0" * 8 + b"\0" * 8 + matrix + struct.pack(">II", w << 16, h << 16)
    )
    mdhd = _full(b"mdhd", struct.pack(">IIII", 0, 0, 30000, 120000) + b"\0" * 4)
    hdlr = _full(b"hdlr", b"\0" * 4 + b"vide" + b"\0" * 12 + b"\0")
    avcc = _box(b"avcC", bytes([1, 100, 0, 40, 0xFF, 0xE0, 0, 0xFD, 0xF8, 0xF8, 0]))
    entry = b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16 + struct.pack(">HH", w, h) + b"\0" * 50 + avcc
    stsd = _full(b"stsd", struct.pack(">I", 1) + _box(b"avc1", entry))
    stts = _full(b"stts", struct.pack(">III", 1, 120, 1000))
    stsz = _full(b"stsz", struct.pack(">II", 1000, 120))
    stbl = _box(b"stbl", stsd + stts + stsz)
    trak = _box(b"trak", tkhd + _box(b"mdia", mdhd + hdlr + _box(b"minf", stbl)))
    mvhd = _full(b"mvhd", struct.pack(">IIII", 0, 0, 1000, 4000) + b"\0" * 80)
    moov = _box(b"moov", mvhd + trak)
    mdat = _box(b"mdat", b"\0" * 120000)
    ftyp = _box(b"ftyp", b"isom\0\0\x02\0isomiso2avc1mp41")
    return ftyp + (moov + mdat if moov_first else mdat + moov)


def test_rotation_matrix_swaps_display_size(tmp_path):
    p = tmp_path / "rot.mp4"
    p.write_bytes(_mp4(rotate=True))
    v = delivery.probe(str(p))["video"]
    assert (v["width"], v["height"], v["rotation"]) == (1080, 1920, 90)
    assert v["fps"] == pytest.approx(30) and v["chroma"] == "4:2:0"
    r = delivery.check(str(p), "reels")
    assert "width (columns)" not in r["fails"] and "aspect ratio (recommended)" not in r["warnings"]


def test_moov_after_mdat_is_flagged(tmp_path):
    p = tmp_path / "late.mp4"
    p.write_bytes(_mp4(moov_first=False))
    info = delivery.probe(str(p))
    assert info["moov_before_mdat"] is False
    assert "moov atom at the front" in delivery.check(str(p), "reels", info)["fails"]


def test_non_mp4_containers(tmp_path):
    p = tmp_path / "x.webm"
    p.write_bytes(b"\x1a\x45\xdf\xa3" + b"\0" * 64)
    assert "container" not in delivery.check(str(p), "tiktok")["fails"]  # WebM is allowed; the rest is unchecked
    assert "container" in delivery.check(str(p), "reels")["fails"]


def test_specs_cite_official_pages_and_no_prices():
    specs = delivery.load_specs()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", specs["checked"])
    official = ("developers.facebook.com", "developers.tiktok.com", "ads.tiktok.com")
    for name, s in specs["profiles"].items():
        assert s["source"].startswith("https://") and any(h in s["source"] for h in official), name
    raw = json.dumps(specs)
    assert not re.search(r"[$€£]\s?\d", raw)


def test_analyze_records_delivery(edit_video, tmp_path):
    from revideo.pipeline import analyze

    out = str(tmp_path / "run")
    analyze(edit_video, out, no_audio=True, no_motion=True, quiet=True)
    with open(os.path.join(out, "analysis.json"), encoding="utf-8") as f:
        r = json.load(f)
    reels = r["delivery"]["reels"]
    assert reels["ok"] is False and "video codec" in reels["fails"]  # the fixture is OpenCV mp4v
    from revideo.advise import plan

    assert "## Deliver" in plan(r)
