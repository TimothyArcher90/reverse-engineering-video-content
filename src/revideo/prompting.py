"""Model-aware AI prompt pack: turn measured shots into prompts each video model can actually render.

Every model has hard limits (clip lengths, aspect ratios, prompt length) and its own way of being
prompted. `data/video_models.json` holds the limits copied from official docs, with URL and date.
This module:

- snaps each shot's measured duration to clip lengths the model renders (fewest clips, then least
  footage to trim), so a 12 s shot becomes 8 + 4 s on Veo 3.1 and 6 + 6 s on Runway Gen-4.5;
- maps the measured aspect ratio to the nearest ratio the model accepts and says what to crop
  (2.39:1 scope → generate 16:9, keep the middle 74 % of the height);
- writes the prompt in the model's structure (Veo: one sentence per component, audio in its own
  sentence, negatives as a plain list; Runway: camera + subject + motion, no negatives;
  Seedance: time-ranged shots, so several short shots fit one generation);
- never targets a model whose API is shut down; it lists it as unavailable with the source.
"""

from __future__ import annotations

import itertools
import json
import math
import os
from importlib import resources

PLACEHOLDER = "[subject and action — describe from keyframe {kf}]"

MOVE_WORDS = {  # measured camera type → camera language the models understand
    "pan_right": "slow pan right",
    "pan_left": "slow pan left",
    "tilt_up": "tilt up",
    "tilt_down": "tilt down",
    "push_in/zoom_in": "slow dolly in",
    "pull_out/zoom_out": "slow dolly out",
    "roll": "camera roll",
}


def load_models() -> dict:
    with resources.files("revideo").joinpath("data/video_models.json").open(encoding="utf-8") as f:
        return json.load(f)


def _ratio_value(r: str | float) -> float:
    if isinstance(r, (int, float)):
        return float(r)
    a, b = r.split(":")
    return float(a) / float(b)


def plan_clips(duration: float, durations: dict) -> dict:
    """Clip lengths that cover `duration`: fewest generations first, then the least footage to trim."""
    duration = max(0.0, float(duration))
    if "values" in durations:
        vals = sorted(durations["values"], reverse=True)
        n = max(1, math.ceil(duration / vals[0] - 1e-9))
        best = None
        for combo in itertools.combinations_with_replacement(vals, n):
            over = sum(combo) - duration
            if over >= -1e-9 and (best is None or over < best[0] - 1e-9):
                best = (over, list(combo))
        clips = best[1]
    else:
        lo, hi = durations["min"], durations["max"]
        n = max(1, math.ceil(duration / hi - 1e-9))
        if durations.get("integer"):
            q, rem = divmod(max(math.ceil(duration - 1e-9), lo * n), n)
            clips = [q + 1] * rem + [q] * (n - rem)
        else:
            clips = [max(lo, duration / n)] * n
    clips = sorted(clips, reverse=True)
    return {"clips_sec": clips, "trim_sec": round(sum(clips) - duration, 3)}


def map_ratio(target: float, ratios: list[str]) -> dict:
    """Nearest accepted ratio (log distance) and the crop that turns it into the measured one."""
    chosen = min(ratios, key=lambda r: abs(math.log(_ratio_value(r) / target)))
    c = _ratio_value(chosen)
    out = {"ratio": chosen, "crop": None}
    if abs(math.log(c / target)) > 0.03:
        if target > c:  # wider picture than the render → keep a horizontal band
            out["crop"] = f"crop top/bottom to {target:.2f}:1 (keep the middle {round(c / target * 100)} % of the height)"
        else:
            out["crop"] = f"crop the sides to {target:.2f}:1 (keep the middle {round(target / c * 100)} % of the width)"
    return out


def _camera(cam_type: str) -> str:
    t = cam_type or ""
    if "undetermined" in t:
        return ""
    words = [w for key, w in MOVE_WORDS.items() if key in t]
    if "handheld" in t and "stabilized" not in t:
        words.append("handheld")
    if not words:
        return "locked-off static camera"
    return ", ".join(words) + (", gimbal-smooth" if "stabilized" in t else "")


def shot_spec(shot: dict, fp: dict | None = None) -> dict:
    fp = fp or {}
    kf = (shot.get("keyframes") or {}).get("mid", f"shot {shot.get('index')}")
    dof = ((shot.get("optics") or {}).get("depth_of_field_guess") or "").split(" ")[0]
    return {
        "index": shot.get("index"),
        "duration": float(shot.get("duration_sec") or 0),
        "subject": PLACEHOLDER.format(kf=kf),
        "size": ((shot.get("framing") or {}).get("faces") or {}).get("shot_size_estimate"),
        "camera": _camera((shot.get("camera") or {}).get("type", "")),
        "dof": "" if dof in ("", "undetermined") else dof,
        "hexes": [c["hex"] for c in shot.get("palette", [])][:4],
        "look": (shot.get("grade") or {}).get("look_labels", [])[:3],
        "bpm": fp.get("tempo_bpm_estimate"),
    }


def _upper1(text: str) -> str:
    return text[:1].upper() + text[1:]


def _veo(s: dict, seconds: float) -> tuple[str, str | None]:
    parts = [f"{_upper1(s['size'] or '')} shot of {s['subject']}." if s["size"] else f"{s['subject']}."]
    if s["camera"]:
        parts.append(f"Camera: {s['camera']}.")
    if s["dof"]:
        parts.append(f"Lens: {s['dof']} depth of field.")
    style = ", ".join(s["look"] + ([f"palette {', '.join(s['hexes'])}"] if s["hexes"] else []))
    if style:
        parts.append(f"Style: {style}.")
    parts.append(f"Pacing: one continuous {seconds:g}-second take.")
    if s["bpm"]:
        parts.append(f"Audio: music at about {s['bpm']:g} BPM.")
    return " ".join(parts), "watermark, on-screen text, warped faces, extra fingers, flicker"


def _runway(s: dict, seconds: float) -> tuple[str, None]:
    head = f"{_upper1(s['camera'])}: " if s["camera"] else ""
    body = f"{s['size'] + ' shot of ' if s['size'] else ''}{s['subject']}."
    tail = []
    if s["dof"]:
        tail.append(f"{s['dof']} depth of field")
    tail += s["look"]
    if s["hexes"]:
        tail.append(f"color palette {', '.join(s['hexes'])}")
    return head + body + (f" {_upper1(', '.join(tail))}." if tail else ""), None


def _seedance_line(s: dict, t0: float, t1: float) -> str:
    bits = [f"{t0:g}-{t1:g} seconds:", f"{s['size'] + ' shot,' if s['size'] else ''}", s["subject"] + ","]
    if s["camera"]:
        bits.append(s["camera"] + ",")
    if s["dof"]:
        bits.append(f"{s['dof']} depth of field,")
    if s["look"]:
        bits.append(", ".join(s["look"]) + ",")
    if s["hexes"]:
        bits.append(f"palette {', '.join(s['hexes'])}")
    return " ".join(b for b in bits if b).rstrip(",") + "."


def _seedance(s: dict, seconds: float) -> tuple[str, None]:
    return _seedance_line(s, 0, seconds), None


STYLES = {"veo": _veo, "runway": _runway, "seedance": _seedance}


def _cap(text: str, limit: int | None) -> tuple[str, bool]:
    if not limit or len(text.encode("utf-16-le")) // 2 <= limit:
        return text, False
    while len(text.encode("utf-16-le")) // 2 > limit - 1:
        text = text[: max(0, len(text) - 10)].rsplit(" ", 1)[0]
    return text + "…", True


def _sequences(specs: list[dict], hi: float) -> list[list[dict]]:
    """Group consecutive shots into generations no longer than `hi` (multi-shot models)."""
    groups, cur, total = [], [], 0.0
    for s in specs:
        if cur and total + s["duration"] > hi + 1e-9:
            groups.append(cur)
            cur, total = [], 0.0
        cur.append(s)
        total += s["duration"]
    if cur:
        groups.append(cur)
    return groups


def model_pack(model: dict, specs: list[dict], aspect: float) -> dict:
    ratio = map_ratio(aspect, model["ratios"])
    style = STYLES[model["prompt_style"]]
    shots = []
    for s in specs:
        cl = plan_clips(s["duration"], model["durations"])
        clips = []
        for i, sec in enumerate(cl["clips_sec"]):
            prompt, neg = style(s, sec)
            if len(cl["clips_sec"]) > 1:
                prompt += f" (part {i + 1}/{len(cl['clips_sec'])}" + (", continuous with the previous part)" if i else ")")
            prompt, cut = _cap(prompt, model.get("max_prompt_chars"))
            clips.append(
                {"seconds": sec, "prompt": prompt, "negative": neg if model.get("negative_prompt") else None, "capped": cut}
            )
        shots.append({"shot": s["index"], "measured_sec": s["duration"], "trim_sec": cl["trim_sec"], "clips": clips})
    out = {
        "id": model["id"],
        "name": model["name"],
        "api_model_ids": model.get("api_model_ids", []),
        "ratio": ratio["ratio"],
        "crop": ratio["crop"],
        "native_audio": model.get("native_audio"),
        "generations": sum(len(s["clips"]) for s in shots),
        "shots": shots,
        "sources": model["sources"],
        "notes": model.get("notes", ""),
    }
    if model.get("multi_shot") and "max" in model["durations"]:
        seqs = []
        for g in _sequences(specs, model["durations"]["max"]):
            t, lines = 0.0, []
            for s in g:
                lines.append(_seedance_line(s, round(t, 2), round(t + s["duration"], 2)))
                t += s["duration"]
            cl = plan_clips(t, model["durations"])
            text, cut = _cap(" ".join(lines), model.get("max_prompt_chars"))
            seqs.append(
                {
                    "shots": [s["index"] for s in g],
                    "clips_sec": cl["clips_sec"],
                    "trim_sec": cl["trim_sec"],
                    "prompt": text,
                    "capped": cut,
                }
            )
        out["sequences"] = seqs
        out["generations_as_sequences"] = len(seqs)
    return out


def prompt_pack(analysis: dict, models: list[str] | None = None) -> dict:
    """Per-model prompts for every measured shot of a video analysis."""
    data = load_models()
    fp = analysis.get("fingerprint") or {}
    aspect = fp.get("active_picture_aspect_ratio") or fp.get("delivery_aspect_ratio") or 9 / 16
    specs = [shot_spec(s, fp) for s in analysis.get("shots", [])]
    wanted = set(models) if models else None
    pack = {
        "about": "Per-model AI video prompts built from measured shots. Fill each [subject] from its keyframe. "
        "Limits come from data/video_models.json (official docs, checked on the date given); re-check before a paid run.",
        "limits_checked": data["checked"],
        "measured_aspect_ratio": round(float(aspect), 3),
        "models": [],
        "unavailable": [],
        "not_included": data.get("not_included", []),
    }
    for m in data["models"]:
        if wanted and m["id"] not in wanted:
            continue
        if m.get("status") != "available":
            pack["unavailable"].append(
                {
                    "id": m["id"],
                    "name": m["name"],
                    "status": m["status"],
                    "note": m.get("status_note", ""),
                    "sources": m["sources"],
                }
            )
            continue
        pack["models"].append(model_pack(m, specs, float(aspect)))
    return pack


def to_markdown(pack: dict, max_shots: int = 12) -> list[str]:
    L = [f"Limits from official docs, checked {pack['limits_checked']}. Measured picture {pack['measured_aspect_ratio']}:1."]
    L += ["", "| Model | Ratio | Crop after | Generations | Audio | Source |", "|---|---|---|---|---|---|"]
    for m in pack["models"]:
        gens = f"{m['generations']}" + (f" ({m['generations_as_sequences']} as multi-shot)" if m.get("sequences") else "")
        audio = {True: "native", False: "none", None: "?"}[m["native_audio"]]
        L.append(f"| {m['name']} | {m['ratio']} | {m['crop'] or '–'} | {gens} | {audio} | [docs]({m['sources'][0]['url']}) |")
    for u in pack["unavailable"]:
        L.append(f"| ~~{u['name']}~~ | – | – | – | – | {u['status']}: {u['note']} [source]({u['sources'][0]['url']}) |")
    for n in pack.get("not_included", []):
        L.append(f"| {n['name']} | not included: {n['reason']} | | | | |")
    for m in pack["models"]:
        L += ["", f"**{m['name']}**" + (f" — {m['notes']}" if m["notes"] else "")]
        for s in m["shots"][:max_shots]:
            secs = " + ".join(f"{c['seconds']:g}" for c in s["clips"])
            trim = f", trim {s['trim_sec']:g} s" if s["trim_sec"] > 0.05 else ""
            L.append(f"- Shot {s['shot']} ({s['measured_sec']:g} s → render {secs} s{trim}): `{s['clips'][0]['prompt']}`")
            if s["clips"][0]["negative"]:
                L.append(f"  - negative: `{s['clips'][0]['negative']}`")
        if len(m["shots"]) > max_shots:
            L.append(f"- … {len(m['shots']) - max_shots} more shots in `prompts.json`")
        for q in (m.get("sequences") or [])[:3]:
            secs = " + ".join(f"{c:g}" for c in q["clips_sec"])
            L.append(f"- Multi-shot, shots {q['shots'][0]}–{q['shots'][-1]} in {secs} s: `{q['prompt']}`")
    return L


def write_prompts(analysis_dir: str, models: list[str] | None = None) -> str:
    with open(os.path.join(analysis_dir, "analysis.json"), encoding="utf-8") as f:
        r = json.load(f)
    path = os.path.join(analysis_dir, "prompts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(prompt_pack(r, models), f, ensure_ascii=False, indent=2)
    return path
