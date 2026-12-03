"""Visual attention with known answers: a disc at a known place, a pop-out on stripes, letterbox bars,
eye-trace distances worked out by hand, and a 9:16 reel whose last shot sits under the Reels UI."""

import json

import cv2
import numpy as np
import pytest
from conftest import write

from revideo import advise, attention, composition, pipeline
from revideo.compare import _focus_match

H, W = 320, 180  # 9:16


def _disc(bg, x, y, r=14, color=(240, 240, 240), h=H, w=W):
    f = np.full((h, w, 3), bg, np.uint8)
    cv2.circle(f, (x, y), r, color, -1)
    return f


@pytest.mark.parametrize("x,y", [(40, 60), (140, 280), (90, 160)])
def test_focus_finds_a_disc_where_it_was_drawn(x, y):
    f = attention.focus(_disc((110, 110, 110), x, y))
    assert f is not None
    cx, cy = f["center_norm"]
    assert abs(cx - x / W) < 0.05 and abs(cy - y / H) < 0.05
    bx0, by0, bx1, by1 = f["box_norm"]
    assert bx0 <= x / W <= bx1 and by0 <= y / H <= by1
    assert f["strength"] > 3  # one clear subject, not a flat map


def test_pop_out_on_stripes_is_salient_where_gradient_weight_is_not():
    """Saliency finds the odd red disc; the existing gradient-based visual centre is pulled to the
    middle of the stripes. That gap is the new information."""
    f = np.zeros((H, W, 3), np.uint8)
    for x in range(0, W, 8):
        f[:, x : x + 4] = 200
    cv2.circle(f, (130, 80), 14, (0, 0, 255), -1)
    sal = attention.focus(f)["center_norm"]
    grad = composition.analyze_frame(f)["visual_center_norm"]
    target = (130 / W, 80 / H)
    d_sal = np.hypot(sal[0] - target[0], sal[1] - target[1])
    d_grad = np.hypot(grad[0] - target[0], grad[1] - target[1])
    assert d_sal < 0.1
    assert d_grad > 0.2


def test_large_uniform_subject_on_texture_is_found_whole():
    """A big pale body on a busy textured background (the case where spectral residual marked the
    edges and a corner of the real Big Buck Bunny clip): the focus lands on the body's centre."""
    rng = np.random.default_rng(3)
    tex = cv2.resize(rng.integers(20, 120, (40, 60, 3), dtype=np.uint8), (360, 240), interpolation=cv2.INTER_NEAREST)
    tex[..., 1] = np.clip(tex[..., 1].astype(int) + 60, 0, 255)  # greenish forest floor
    cv2.ellipse(tex, (150, 130), (45, 80), 0, 0, 360, (235, 235, 230), -1)
    f = attention.focus(tex)
    cx, cy = f["center_norm"]
    assert abs(cx - 150 / 360) < 0.06 and abs(cy - 130 / 240) < 0.06
    bx0, by0, bx1, by1 = f["box_norm"]
    assert bx0 < 150 / 360 < bx1 and by0 < 130 / 240 < by1 and (bx1 - bx0) > 0.15


def test_flat_frame_has_no_focus():
    assert attention.saliency_map(np.full((H, W, 3), 110, np.uint8)) is None
    assert attention.focus(np.full((H, W, 3), 110, np.uint8)) is None


def test_letterbox_bars_are_ignored_and_coordinates_are_full_frame():
    """A 16:9 canvas with a 2.39 picture: the bar edges must not win, and the focus is reported in
    full-frame coordinates (the disc is drawn at full-frame (480, 180) of 640×360)."""
    canvas = np.zeros((360, 640, 3), np.uint8)
    canvas[46:314] = 90
    cv2.circle(canvas, (480, 180), 18, (250, 250, 250), -1)
    c = attention.focus(canvas)["center_norm"]
    assert abs(c[0] - 0.75) < 0.04 and abs(c[1] - 0.5) < 0.04


def test_eye_trace_distances_and_classes_by_hand():
    def shot(i, inn, out):
        return {"index": i, "start_tc": f"00:00:0{i}:00", "attention": {"keyframes": {"in": inn, "out": out}}}

    shots = [shot(0, [0.5, 0.5], [0.5, 0.5]), shot(1, [0.55, 0.5], [0.1, 0.1]), shot(2, [0.9, 0.9], [0.9, 0.9])]
    et = attention.eye_trace(shots, 100, 100)
    d = [c["distance"] for c in et["cuts"]]
    # 0.05 / √2 = 0.035 (matched); √(0.8² + 0.8²) / √2 = 0.8 (jump)
    assert d == [pytest.approx(0.035, abs=1e-3), pytest.approx(0.8, abs=1e-3)]
    assert [c["class"] for c in et["cuts"]] == ["matched", "jump"]
    assert et["matched_ratio"] == 0.5 and [j["cut_to_shot"] for j in et["jumps"]] == [2]


def test_vertical_only_for_9_16():
    assert attention.is_vertical(1080, 1920)
    assert not attention.is_vertical(1080, 1350)  # 4:5 feed post
    assert not attention.is_vertical(1920, 1080)
    assert attention.safe_zone_summary([], vertical=False)["applies"] is False


def test_meta_safe_zone_is_the_official_figure():
    z = attention.SAFE_ZONES["meta_reels_bottom"]
    assert z["bottom"] == 0.35 and z["verified"] is True
    assert z["source"].startswith("https://developers.facebook.com/")


@pytest.fixture(scope="module")
def reel_run(tmp_path_factory):
    """9:16 reel, 3 shots of 1 s: subject top-left, top-left again (same place → matched cut),
    then bottom-centre inside the bottom 35 % (jump, and covered by the Reels interface)."""
    d = tmp_path_factory.mktemp("att")
    frames = [_disc((40, 40, 160), 45, 70) for _ in range(24)]
    frames += [_disc((160, 90, 30), 45, 70, color=(30, 230, 250)) for _ in range(24)]
    frames += [_disc((40, 150, 40), 90, 285) for _ in range(24)]
    video = write(str(d / "reel.mp4"), frames)
    out = str(d / "run")
    res = pipeline.analyze(video, out, no_audio=True, no_motion=True, quiet=True)
    return res, out


def test_reel_end_to_end(reel_run):
    res, out = reel_run
    assert res["schema_version"] == pipeline.SCHEMA_VERSION == 3
    assert len(res["shots"]) == 3
    ys = [s["attention"]["focus"]["center_norm"][1] for s in res["shots"]]
    assert ys[0] < 0.3 and ys[1] < 0.3 and ys[2] > 0.8
    et = res["fingerprint"]["attention"]["eye_trace"]
    assert [c["class"] for c in et["cuts"]] == ["matched", "jump"]
    sz = res["fingerprint"]["attention"]["safe_zones"]
    assert sz["applies"] and sz["zones"]["meta_reels_bottom"]["shots_in_covered_band"] == [2]
    with open(f"{out}/analysis.json", encoding="utf-8") as f:
        assert json.load(f)["fingerprint"]["attention"]["eye_trace"]["cuts_measured"] == 2


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_reel_reports_and_plan(reel_run):
    _, out = reel_run
    md = _read(f"{out}/report.md")
    assert "Focus (x, y)" in md and "Eye trace" in md and "⚠ focus covered in shots [2]" in md
    html = _read(f"{out}/report.html")
    assert 'class="focus"' in html and "eye trace matched" in html
    plan = _read(advise.write_plan(out))
    assert "## 2b. Attention" in plan
    assert "⚠ Shots [2]" in plan and "developers.facebook.com" in plan
    assert "cut to shot 2" in plan


def test_landscape_video_is_not_checked_against_reels_ui(edit_video, tmp_path):
    res = pipeline.analyze(edit_video, str(tmp_path / "e"), no_audio=True, no_motion=True, quiet=True)
    assert res["fingerprint"]["attention"]["safe_zones"]["applies"] is False
    assert all("safe_zones" not in (s.get("attention") or {}) for s in res["shots"])


def test_focus_match_in_compare():
    def shots(pts):
        return [{"attention": {"focus": {"center_norm": p}}} for p in pts]

    same = shots([[0.2, 0.2], [0.8, 0.8]])
    assert _focus_match(same, same) == 1.0
    # replica mirrors every subject: mean distance 0.6·√2 ≈ 0.85 > 0.5 → 0
    assert _focus_match(same, shots([[0.8, 0.8], [0.2, 0.2]])) == 0.0
    assert _focus_match(same, shots([])) is None


def test_vertical_photo_gets_attention_and_safe_zone(tmp_path):
    from revideo import media

    p = str(tmp_path / "story.png")
    cv2.imwrite(p, _disc((60, 60, 60), 90, 290, r=16, h=320, w=180))
    r = media.analyze_image(p, str(tmp_path / "img"), quiet=True)
    att = r["attention"]
    assert att["focus"]["center_norm"][1] > 0.8
    assert att["safe_zones"]["meta_reels_bottom"]["focus_in_covered_band"] is True
