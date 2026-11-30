"""Model-aware prompt pack: known clip splits, ratio mappings and prompt shapes."""

import json
import re

import pytest

from revideo import advise, cli
from revideo.prompting import load_models, map_ratio, model_pack, plan_clips, prompt_pack, shot_spec

MODELS = {m["id"]: m for m in load_models()["models"]}
VEO, RUNWAY, SEEDANCE = (MODELS[k]["durations"] for k in ("veo-3.1", "runway-gen4.5", "seedance-2.5"))


@pytest.mark.parametrize(
    "dur,limits,clips,trim",
    [
        (12.0, VEO, [8, 4], 0.0),  # fewest clips, nothing to trim
        (9.0, VEO, [6, 4], 1.0),  # 6+4 beats 8+4 (less to throw away)
        (1.2, VEO, [4], 2.8),  # shorter than the minimum: render 4 s, trim
        (12.0, RUNWAY, [6, 6], 0.0),  # integer 2–10 s: split evenly
        (25.0, RUNWAY, [9, 8, 8], 0.0),
        (0.4, RUNWAY, [2], 1.6),
        (25.0, SEEDANCE, [25], 0.0),  # 4–30 s: one generation
        (31.0, SEEDANCE, [16, 15], 0.0),
    ],
)
def test_clip_plan_known_splits(dur, limits, clips, trim):
    out = plan_clips(dur, limits)
    assert out["clips_sec"] == clips
    assert out["trim_sec"] == pytest.approx(trim)


def test_ratio_mapping_and_crop():
    scope = map_ratio(2.39, MODELS["veo-3.1"]["ratios"])
    assert scope["ratio"] == "16:9" and "top/bottom" in scope["crop"] and "74 %" in scope["crop"]
    reel = map_ratio(9 / 16, MODELS["runway-gen4.5"]["ratios"])
    assert reel == {"ratio": "720:1280", "crop": None}
    feed = map_ratio(0.8, MODELS["seedance-2.5"]["ratios"])  # 4:5 feed post → 3:4 is the closest
    assert feed["ratio"] == "3:4" and "94 %" in feed["crop"]


def test_model_data_is_sourced_and_retired_models_are_never_targeted():
    data = load_models()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["checked"])
    for m in data["models"]:
        assert m["sources"] and all(s["url"].startswith("https://") and s["checked"] for s in m["sources"])
    pack = prompt_pack({"fingerprint": {"active_picture_aspect_ratio": 0.5625}, "shots": []})
    assert "sora-2" not in [m["id"] for m in pack["models"]]
    assert [u["id"] for u in pack["unavailable"]] == ["sora-2"]
    assert "September 24, 2026" in pack["unavailable"][0]["note"]


def _shot(i, dur, cam="pan_right (stabilized)"):
    return {
        "index": i,
        "duration_sec": dur,
        "keyframes": {"mid": f"keyframes/shot{i:03d}_mid.jpg"},
        "camera": {"type": cam},
        "palette": [{"hex": "#112233"}, {"hex": "#ddeeff"}],
        "grade": {"look_labels": ["teal-orange"]},
        "optics": {"depth_of_field_guess": "shallow (subject isolated)"},
        "framing": {"faces": {"shot_size_estimate": "close-up"}},
    }


def test_prompt_shapes_follow_each_model():
    specs = [shot_spec(_shot(1, 12.0), {"tempo_bpm_estimate": 120.0})]
    veo = model_pack(MODELS["veo-3.1"], specs, 0.5625)
    first, second = veo["shots"][0]["clips"]
    assert (first["seconds"], second["seconds"]) == (8, 4)
    assert "Close-up shot of" in first["prompt"] and "Camera: slow pan right" in first["prompt"]
    assert "Audio: music at about 120 BPM." in first["prompt"]  # audio in its own sentence
    assert "(part 2/2, continuous" in second["prompt"]
    assert not re.search(r"\b(no|don't|without)\b", first["negative"])  # negatives listed, not instructed
    runway = model_pack(MODELS["runway-gen4.5"], specs, 0.5625)
    assert runway["ratio"] == "720:1280" and runway["shots"][0]["clips"][0]["negative"] is None
    assert runway["shots"][0]["clips"][0]["prompt"].startswith("Slow pan right")
    assert "#ddeeff" in runway["shots"][0]["clips"][0]["prompt"]  # hex codes keep their case


def test_runway_prompt_is_capped_at_1000_utf16_units():
    s = shot_spec(_shot(1, 4.0))
    s["subject"] = "a dancer in a mirrored hall 🎬 " * 80
    clip = model_pack(MODELS["runway-gen4.5"], [s], 0.5625)["shots"][0]["clips"][0]
    assert clip["capped"] and len(clip["prompt"].encode("utf-16-le")) // 2 <= 1000


def test_multi_shot_model_groups_short_reel_shots():
    specs = [shot_spec(_shot(i, d)) for i, d in enumerate([1.0, 1.5, 2.0, 1.0, 20.0, 9.0])]
    sd = model_pack(MODELS["seedance-2.5"], specs, 0.5625)
    assert [q["shots"] for q in sd["sequences"]] == [[0, 1, 2, 3, 4], [5]]  # 25.5 s fits one 4–30 s generation
    assert sd["sequences"][0]["clips_sec"] == [26] and sd["generations_as_sequences"] == 2 < sd["generations"]
    assert sd["sequences"][0]["prompt"].startswith("0-1 seconds:") and "1-2.5 seconds:" in sd["sequences"][0]["prompt"]


def test_end_to_end_prompts_json_and_plan(edit_video, tmp_path):
    out = tmp_path / "v"
    assert cli.main(["analyze", edit_video, "-o", str(out), "--quiet", "--no-audio"]) == 0
    r = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    pack = json.loads((out / "prompts.json").read_text(encoding="utf-8"))
    assert {m["id"] for m in pack["models"]} == {"veo-3.1", "runway-gen4.5", "seedance-2.5"}
    for m in pack["models"]:
        assert m["ratio"] in ("16:9", "1280:720")  # the 16:9 test clip stays landscape on every model
        for s, measured in zip(m["shots"], r["shots"], strict=True):
            assert sum(c["seconds"] for c in s["clips"]) >= measured["duration_sec"] - 1e-6
    pan = next(s for s in r["shots"] if "pan_right" in s["camera"]["type"])
    veo = next(m for m in pack["models"] if m["id"] == "veo-3.1")
    assert "pan right" in veo["shots"][r["shots"].index(pan)]["clips"][0]["prompt"]
    plan = advise.plan(r)
    assert "## 7. Prompts per AI video model" in plan and "~~OpenAI Sora 2~~" in plan

    assert cli.main(["prompts", str(out), "--model", "veo-3.1"]) == 0
    only = json.loads((out / "prompts.json").read_text(encoding="utf-8"))
    assert [m["id"] for m in only["models"]] == ["veo-3.1"]
    assert cli.main(["prompts", str(out), "--model", "nope"]) == 2


def test_skill_bundle_ships_model_limits(tmp_path):
    import importlib.util
    import os
    import zipfile

    script = os.path.join(os.path.dirname(__file__), "..", "tools", "build_skill.py")
    spec = importlib.util.spec_from_file_location("build_skill", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    names = zipfile.ZipFile(mod.build(str(tmp_path))).namelist()
    assert "reverse-engineering-video/scripts/lib/revideo/data/video_models.json" in names
    assert "reverse-engineering-video/scripts/lib/revideo/prompting.py" in names
