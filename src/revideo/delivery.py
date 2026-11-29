"""Delivery check: does a file meet the official Instagram Reels / TikTok upload specs?

The MP4/MOV structure is read directly (no ffprobe): box order, codecs, chroma, frame rate,
display size (rotation applied), bitrates from the sample tables, edit lists. Limits come from
`data/delivery_specs.json`, each with the official URL and the date it was read.
"""

from __future__ import annotations

import json
import os
import shlex
import struct

_HERE = os.path.dirname(os.path.abspath(__file__))
_DESCEND = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
VIDEO_CODECS = {
    b"avc1": "h264",
    b"avc3": "h264",
    b"hvc1": "hevc",
    b"hev1": "hevc",
    b"vp08": "vp8",
    b"vp09": "vp9",
    b"av01": "av1",
    b"mp4v": "mpeg4",
    b"apcn": "prores",
    b"apch": "prores",
    b"apcs": "prores",
    b"apco": "prores",
    b"ap4h": "prores",
    b"jpeg": "mjpeg",
}
AUDIO_CODECS = {
    b"mp4a": "aac",
    b"ac-3": "ac3",
    b"ec-3": "eac3",
    b"Opus": "opus",
    b"fLaC": "flac",
    b"lpcm": "pcm",
    b"sowt": "pcm",
    b"twos": "pcm",
    b"alac": "alac",
    b".mp3": "mp3",
}
_H264_CHROMA = {66: "4:2:0", 77: "4:2:0", 88: "4:2:0", 100: "4:2:0", 110: "4:2:0", 122: "4:2:2", 244: "4:4:4"}
_CHROMA_IDC = {0: "4:0:0", 1: "4:2:0", 2: "4:2:2", 3: "4:4:4"}


def load_specs() -> dict:
    with open(os.path.join(_HERE, "data", "delivery_specs.json"), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- MP4 / MOV reader


def _boxes(f, start: int, end: int):
    """Yield (type, payload_offset, payload_size, box_offset) for each box in [start, end)."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        size, typ = struct.unpack(">I4s", head)
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        yield typ, pos + hdr, size - hdr, pos
        pos += size


def _read(f, off: int, n: int) -> bytes:
    f.seek(off)
    return f.read(n)


def _fullbox_version(f, off: int) -> int:
    return _read(f, off, 1)[0]


def _descriptor(buf: bytes, i: int) -> tuple[int, int, int]:
    """MPEG-4 descriptor at i → (tag, length, payload index)."""
    tag = buf[i]
    i += 1
    length = 0
    for _ in range(4):
        b = buf[i]
        i += 1
        length = (length << 7) | (b & 0x7F)
        if not b & 0x80:
            break
    return tag, length, i


def _esds_object_type(buf: bytes) -> int | None:
    try:
        i = 4  # version + flags
        tag, _, i = _descriptor(buf, i)
        if tag != 0x03:
            return None
        flags = buf[i + 2]
        i += 3
        if flags & 0x80:
            i += 2
        if flags & 0x40:
            i += 1 + buf[i]
        if flags & 0x20:
            i += 2
        tag, _, i = _descriptor(buf, i)
        return buf[i] if tag == 0x04 else None
    except IndexError:
        return None


def _avcc(buf: bytes) -> dict:
    out = {"profile_idc": buf[1] if len(buf) > 1 else None}
    try:
        i = 5
        n_sps = buf[i] & 0x1F
        i += 1
        for _ in range(n_sps):
            i += 2 + struct.unpack(">H", buf[i : i + 2])[0]
        n_pps = buf[i]
        i += 1
        for _ in range(n_pps):
            i += 2 + struct.unpack(">H", buf[i : i + 2])[0]
        if out["profile_idc"] not in (66, 77, 88) and i + 3 <= len(buf):
            out["chroma"] = _CHROMA_IDC[buf[i] & 0x03]
            out["bit_depth"] = (buf[i + 1] & 0x07) + 8
    except (IndexError, struct.error, KeyError):
        pass
    if "chroma" not in out:
        out["chroma"] = _H264_CHROMA.get(out["profile_idc"])
    return out


def _hvcc(buf: bytes) -> dict:
    if len(buf) < 19:
        return {}
    return {"profile_idc": buf[1] & 0x1F, "chroma": _CHROMA_IDC[buf[16] & 0x03], "bit_depth": (buf[17] & 0x07) + 8}


def _track(f, off: int, size: int) -> dict:
    t: dict = {"edit_list_entries": 0}

    def walk(o, s):
        for typ, po, ps, _ in _boxes(f, o, o + s):
            if typ in _DESCEND:
                walk(po, ps)
            elif typ == b"tkhd":
                v = _fullbox_version(f, po)
                base = po + (4 + 32 if v == 1 else 4 + 20)
                body = _read(f, base, 60)
                matrix = struct.unpack(">9i", body[16:52])
                w, h = struct.unpack(">II", body[52:60])
                t["width"], t["height"] = w / 65536, h / 65536
                a, b = matrix[0] / 65536, matrix[1] / 65536
                t["rotation"] = 90 if (abs(a) < 1e-3 and abs(b) > 0.5) else 0
            elif typ == b"mdhd":
                v = _fullbox_version(f, po)
                body = _read(f, po + 4, 28 if v == 1 else 16)
                if v == 1:
                    ts, dur = struct.unpack(">IQ", body[16:28])
                else:
                    ts, dur = struct.unpack(">II", body[8:16])
                t["timescale"], t["duration"] = ts, dur
            elif typ == b"hdlr":
                t["handler"] = _read(f, po + 8, 4).decode("latin-1")
            elif typ == b"elst":
                t["edit_list_entries"] += struct.unpack(">I", _read(f, po + 4, 4))[0]
            elif typ == b"stsd":
                for etyp, epo, eps, _ in _boxes(f, po + 8, po + ps):
                    t["fourcc"] = etyp.decode("latin-1")
                    if etyp in VIDEO_CODECS:
                        t["codec"] = VIDEO_CODECS[etyp]
                        t["coded_size"] = struct.unpack(">HH", _read(f, epo + 24, 4))
                        for ctyp, cpo, cps, _ in _boxes(f, epo + 78, epo + eps):
                            if ctyp == b"avcC":
                                t.update(_avcc(_read(f, cpo, cps)))
                            elif ctyp == b"hvcC":
                                t.update(_hvcc(_read(f, cpo, cps)))
                    elif etyp in AUDIO_CODECS:
                        t["codec"] = AUDIO_CODECS[etyp]
                        body = _read(f, epo, 48)
                        ver = struct.unpack(">H", body[8:10])[0]
                        if ver == 2:
                            t["sample_rate"] = round(struct.unpack(">d", body[32:40])[0])
                            t["channels"] = struct.unpack(">I", body[40:44])[0]
                        else:
                            t["channels"] = struct.unpack(">H", body[16:18])[0]
                            t["sample_rate"] = struct.unpack(">I", body[24:28])[0] >> 16
                        child = epo + 28 + (16 if ver == 1 else 36 if ver == 2 else 0)
                        for ctyp, cpo, cps, _ in _boxes(f, child, epo + eps):
                            if ctyp == b"esds":
                                ot = _esds_object_type(_read(f, cpo, cps))
                                if ot in (0x69, 0x6B):
                                    t["codec"] = "mp3"
                                elif ot is not None and ot not in (0x40, 0x66, 0x67, 0x68):
                                    t["codec"] = f"mp4a-0x{ot:02x}"
                    break
            elif typ == b"stts":
                n = struct.unpack(">I", _read(f, po + 4, 4))[0]
                raw = _read(f, po + 8, 8 * n)
                pairs = struct.unpack(f">{2 * n}I", raw[: 8 * n])
                t["samples"] = sum(pairs[0::2])
                t["sample_ticks"] = sum(c * d for c, d in zip(pairs[0::2], pairs[1::2], strict=False))
                runs = list(zip(pairs[0::2], pairs[1::2], strict=False))
                t["dominant_delta"] = max(runs)[1] if runs else None
            elif typ == b"stsz":
                size1, n = struct.unpack(">II", _read(f, po + 4, 8))
                if size1:
                    t["bytes"] = size1 * n
                else:
                    t["bytes"] = sum(struct.unpack(f">{n}I", _read(f, po + 12, 4 * n)))

    walk(off, size)
    return t


def probe(path: str) -> dict:
    """Read the container structure of an MP4/MOV (WebM/other: container type only)."""
    size = os.path.getsize(path)
    out: dict = {"path": path, "file_size_bytes": size, "container": None, "top_level": [], "tracks": []}
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:4] == b"\x1a\x45\xdf\xa3":
            out["container"] = "webm"
            return out
        if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
            out["container"] = "avi"
            return out
        if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
            out["container"] = "mpeg"
            return out
        for typ, po, ps, _ in _boxes(f, 0, size):
            out["top_level"].append(typ.decode("latin-1"))
            if typ == b"ftyp":
                major = _read(f, po, 4)
                out["major_brand"] = major.decode("latin-1")
                out["container"] = "mov" if major == b"qt  " else "3gp" if major.startswith(b"3g") else "mp4"
            elif typ == b"moov":
                out["container"] = out["container"] or "mov"
                for t2, p2, s2, _ in _boxes(f, po, po + ps):
                    if t2 == b"mvhd":
                        v = _fullbox_version(f, p2)
                        body = _read(f, p2 + 4, 28 if v == 1 else 16)
                        ts, dur = struct.unpack(">IQ", body[16:28]) if v == 1 else struct.unpack(">II", body[8:16])
                        out["duration_sec"] = round(dur / ts, 3) if ts else None
                    elif t2 == b"trak":
                        out["tracks"].append(_track(f, p2, s2))
    tl = out["top_level"]
    out["moov_before_mdat"] = ("moov" in tl and "mdat" in tl and tl.index("moov") < tl.index("mdat")) or (
        "moov" in tl and "mdat" not in tl
    )
    v = next((t for t in out["tracks"] if t.get("handler") == "vide"), None)
    a = next((t for t in out["tracks"] if t.get("handler") == "soun"), None)
    if v:
        w, h = round(v.get("width") or v.get("coded_size", (0, 0))[0]), round(v.get("height") or v.get("coded_size", (0, 0))[1])
        if v.get("rotation"):
            w, h = h, w
        secs = v["duration"] / v["timescale"] if v.get("timescale") else None
        avg = v["samples"] / (v["sample_ticks"] / v["timescale"]) if v.get("sample_ticks") and v.get("timescale") else None
        fps = v["timescale"] / v["dominant_delta"] if v.get("dominant_delta") and v.get("timescale") else avg  # like r_frame_rate
        out["video"] = {
            "codec": v.get("codec") or v.get("fourcc"),
            "width": w,
            "height": h,
            "rotation": v.get("rotation", 0),
            "fps": round(fps, 3) if fps else None,
            "avg_fps": round(avg, 3) if avg else None,
            "chroma": v.get("chroma"),
            "bit_depth": v.get("bit_depth"),
            "profile_idc": v.get("profile_idc"),
            "bitrate_kbps": round(v["bytes"] * 8 / secs / 1000) if secs and v.get("bytes") else None,
            "edit_list_entries": v["edit_list_entries"],
        }
    if a:
        secs = a["duration"] / a["timescale"] if a.get("timescale") else None
        out["audio"] = {
            "codec": a.get("codec") or a.get("fourcc"),
            "sample_rate": a.get("sample_rate"),
            "channels": a.get("channels"),
            "bitrate_kbps": round(a["bytes"] * 8 / secs / 1000) if secs and a.get("bytes") else None,
            "edit_list_entries": a["edit_list_entries"],
        }
    if out.get("duration_sec"):
        out["total_bitrate_kbps"] = round(size * 8 / out["duration_sec"] / 1000)
    return out


# ---------------------------------------------------------------- rules


def _aspect_class(w: int, h: int) -> str:
    r = w / h if h else 0
    named = {"9:16": 9 / 16, "16:9": 16 / 9, "1:1": 1.0, "4:5": 0.8}
    best = min(named, key=lambda k: abs(named[k] - r))
    return best if abs(named[best] - r) / named[best] <= 0.02 else f"{w}:{h}"


def check(path: str, platform: str = "reels", info: dict | None = None) -> dict:
    """Check one file against one profile. Status per rule: pass / fail / warn / unchecked."""
    specs = load_specs()
    spec = specs["profiles"][platform]
    info = info or probe(path)
    v, a = info.get("video") or {}, info.get("audio") or {}
    rules: list[dict] = []

    def rule(name, ok, measured, expected, severity="fail"):
        status = "unchecked" if ok is None else "pass" if ok else severity
        rules.append({"rule": name, "status": status, "measured": measured, "expected": expected})

    rule("container", info["container"] in spec["containers"], info["container"], "/".join(spec["containers"]))
    parsed = bool(v)
    if "video_codecs" in spec:
        rule(
            "video codec",
            v.get("codec") in spec["video_codecs"] if parsed else None,
            v.get("codec"),
            "/".join(spec["video_codecs"]),
        )
    if "chroma" in spec:
        rule(
            "chroma subsampling",
            (v.get("chroma") == spec["chroma"]) if v.get("chroma") else None,
            v.get("chroma"),
            spec["chroma"],
        )
    if "fps" in spec:
        lo, hi = spec["fps"]
        fps = v.get("fps")
        rule("frame rate", (lo - 0.01 <= fps <= hi + 0.01) if fps else None, fps, f"{lo}–{hi} fps")
    w, h = v.get("width"), v.get("height")
    if "max_width" in spec:
        rule("width (columns)", (w <= spec["max_width"]) if w else None, w, f"≤ {spec['max_width']} px")
    if "min_side" in spec:
        rule(
            "smallest side", (min(w, h) >= spec["min_side"]) if w else None, min(w, h) if w else None, f"≥ {spec['min_side']} px"
        )
    if "max_side" in spec:
        rule("largest side", (max(w, h) <= spec["max_side"]) if w else None, max(w, h) if w else None, f"≤ {spec['max_side']} px")
    ac = _aspect_class(w, h) if w and h else None
    if "min_resolution" in spec:
        mins = spec["min_resolution"]
        if ac is None:
            rule("resolution", None, None, "")
        elif ac in mins:
            mw, mh = mins[ac]
            rule("resolution", w >= mw and h >= mh, f"{w}×{h}", f"≥ {mw}×{mh} for {ac}")
        else:
            rule("aspect ratio", False, ac, " / ".join(mins), severity="warn")
    if "aspect_required" in spec:
        rule("aspect ratio", (ac == spec["aspect_required"]) if ac else None, ac, spec["aspect_required"])
    elif "aspect_recommended" in spec:
        rule(
            "aspect ratio (recommended)",
            (ac == spec["aspect_recommended"]) if ac else None,
            ac,
            spec["aspect_recommended"],
            "warn",
        )
    if "video_bitrate_max_kbps" in spec:
        b = v.get("bitrate_kbps")
        rule("video bitrate", (b <= spec["video_bitrate_max_kbps"]) if b else None, b, f"≤ {spec['video_bitrate_max_kbps']} kbps")
    if "total_bitrate_min_kbps" in spec:
        b = info.get("total_bitrate_kbps")
        rule("bitrate", (b >= spec["total_bitrate_min_kbps"]) if b else None, b, f"≥ {spec['total_bitrate_min_kbps']} kbps")
    if a and "audio_codecs" in spec:
        rule("audio codec", a.get("codec") in spec["audio_codecs"], a.get("codec"), "/".join(spec["audio_codecs"]))
        sr = a.get("sample_rate")
        rule(
            "audio sample rate",
            (sr <= spec["audio_sample_rate_max"]) if sr else None,
            sr,
            f"≤ {spec['audio_sample_rate_max']} Hz",
        )
        ch = a.get("channels")
        rule("audio channels", (1 <= ch <= spec["audio_channels_max"]) if ch else None, ch, f"1–{spec['audio_channels_max']}")
        ab = a.get("bitrate_kbps")
        target = spec["audio_bitrate_kbps"]
        rule("audio bitrate", (ab <= target * 1.1) if ab else None, ab, f"{target} kbps (as listed)", "warn")
    if "duration_s" in spec:
        lo, hi = spec["duration_s"]
        d = info.get("duration_sec")
        ok = None if d is None else ((lo is None or d >= lo) and (hi is None or d <= hi))
        rule("duration", ok, d, f"{lo if lo is not None else 0}–{hi} s")
    if "file_size_max_mb" in spec:
        mb = round(info["file_size_bytes"] / 1e6, 1)
        rule("file size", mb <= spec["file_size_max_mb"], mb, f"≤ {spec['file_size_max_mb']} MB")
    if spec.get("moov_first"):
        rule(
            "moov atom at the front",
            info.get("moov_before_mdat") if info.get("top_level") else None,
            " > ".join(info["top_level"][:4]),
            "moov before mdat",
        )
    if spec.get("no_edit_lists"):
        n = (v.get("edit_list_entries") or 0) + (a.get("edit_list_entries") or 0)
        rule("no edit lists", n == 0 if parsed else None, f"{n} entries", "0")
    for item in spec.get("unchecked", []):
        rule(item, None, None, "required by the spec, not measured here")

    fails = [r["rule"] for r in rules if r["status"] == "fail"]
    return {
        "platform": platform,
        "label": spec["label"],
        "source": spec["source"],
        "source_updated": spec.get("source_updated"),
        "checked": specs["checked"],
        "scope": spec["scope"],
        "ok": not fails,
        "fails": fails,
        "warnings": [r["rule"] for r in rules if r["status"] == "warn"],
        "rules": rules,
        "probe": info,
        "fix": fix_command(path, platform, info) if fails else None,
    }


def check_all(path: str, platforms: list[str] | None = None) -> dict:
    info = probe(path)
    names = platforms or list(load_specs()["profiles"])
    return {p: check(path, p, info) for p in names}


def summary(path: str) -> dict:
    """Compact per-platform verdicts for analysis.json → delivery."""
    try:
        res = check_all(path)
    except (OSError, struct.error, ValueError) as e:
        return {"error": f"could not read container: {e}"}
    return {
        p: {"ok": r["ok"], "fails": r["fails"], "warnings": r["warnings"], "source": r["source"], "checked": r["checked"]}
        for p, r in res.items()
    }


# ---------------------------------------------------------------- fix


def fix_command(path: str, platform: str, info: dict | None = None, out: str | None = None, ffmpeg: str = "ffmpeg") -> list[str]:
    """One ffmpeg command that re-encodes into the profile (H.264 4:2:0, AAC 48 kHz, moov first, no edit lists)."""
    spec = load_specs()["profiles"][platform]
    info = info or probe(path)
    v = info.get("video") or {}
    root, _ = os.path.splitext(path)
    out = out or f"{root}_{platform}.mp4"
    cmd = [ffmpeg, "-y", "-i", path]
    lo, hi = spec.get("duration_s", [None, None])
    if hi and (info.get("duration_sec") or 0) > hi:
        cmd += ["-t", str(hi)]
    w, h = v.get("width") or 0, v.get("height") or 0
    limit_w = spec.get("max_width")
    limit_side = spec.get("max_side")
    vf = []
    if limit_w and w > limit_w:
        vf.append(f"scale={limit_w}:-2")
    elif limit_side and max(w, h) > limit_side:
        vf.append(f"scale='if(gt(iw,ih),{limit_side},-2)':'if(gt(iw,ih),-2,{limit_side})'")
    mins = (spec.get("min_resolution") or {}).get(_aspect_class(w, h) if w and h else "")
    if mins and (w < mins[0] or h < mins[1]):
        vf.append(f"scale={mins[0]}:{mins[1]}")
    if spec.get("min_side") and w and min(w, h) < spec["min_side"]:
        vf.append(f"scale='if(lt(iw,ih),{spec['min_side']},-2)':'if(lt(iw,ih),-2,{spec['min_side']})'")
    vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    cmd += ["-vf", ",".join(vf)]
    fps_lo, fps_hi = spec.get("fps", [None, None])
    fps = v.get("fps")
    if fps and fps_lo and fps < fps_lo - 0.01:
        cmd += ["-r", "30"]
    elif fps and fps_hi and fps > fps_hi + 0.01:
        cmd += ["-r", str(fps_hi)]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "high"]
    min_kbps = spec.get("total_bitrate_min_kbps")
    if min_kbps:
        kbps = max(4000, 2 * min_kbps)
        cmd += ["-b:v", f"{kbps}k", "-minrate", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k"]
        cmd += ["-x264-params", "nal-hrd=cbr:force-cfr=1"]
    else:
        cmd += ["-crf", "18", "-preset", "medium"]
        if spec.get("video_bitrate_max_kbps"):
            cap = int(spec["video_bitrate_max_kbps"] * 0.8)
            cmd += ["-maxrate", f"{cap}k", "-bufsize", f"{2 * cap}k"]
    if info.get("audio"):
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    cmd += ["-movflags", "+faststart", "-use_editlist", "0", out]
    return cmd


def shell(cmd: list[str]) -> str:
    return " ".join(shlex.quote(c) for c in cmd)


def to_markdown(res: dict) -> str:
    icon = {"pass": "✓", "fail": "✗", "warn": "!", "unchecked": "?"}
    L = []
    for r in res.values():
        verdict = "PASS" if r["ok"] else f"FAIL ({', '.join(r['fails'])})"
        upd = f", page updated {r['source_updated']}" if r.get("source_updated") else ""
        L += [f"## {r['label']} — {verdict}", f"Spec: {r['source']} (read {r['checked']}{upd}). {r['scope']}", ""]
        L += ["| | Rule | Measured | Spec |", "|---|---|---|---|"]
        L += [f"| {icon[x['status']]} | {x['rule']} | {x['measured']} | {x['expected']} |" for x in r["rules"]]
        if r.get("fix"):
            L += ["", "Fix (re-encode):", "```", shell(r["fix"]), "```"]
            d = r["probe"].get("duration_sec")
            lo = (load_specs()["profiles"][r["platform"]].get("duration_s") or [None])[0]
            if lo and d is not None and d < lo:
                L.append(f"Too short ({d} s < {lo} s): re-encoding cannot fix this; extend the edit or loop it.")
            if "aspect ratio" in r["fails"]:
                L.append("Aspect ratio: re-encoding keeps the shape; crop or pad to 9:16 first.")
        L.append("")
    return "\n".join(L)
