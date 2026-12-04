"""Grade transfer → .cube LUT, checked against transforms whose result is known in advance."""

import json
import subprocess

import cv2
import numpy as np
import pytest

from revideo import color, lut
from revideo.cli import main
from revideo.video import find_ffmpeg


def write(path, frames, fps=24):
    h, w = frames[0].shape[:2]
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    for f in frames:
        vw.write(f)
    vw.release()
    return path


def _scene(seed, h=240, w=320):
    """Textured image covering shadows to highlights and many hues."""
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 255, (h // 16 + 1, w // 16 + 1, 3), dtype=np.uint8)
    img = cv2.resize(base, (w, h), interpolation=cv2.INTER_CUBIC).astype(np.float32)
    ramp = np.linspace(0, 255, w, dtype=np.float32)[None, :, None]
    return np.clip(img * 0.6 + ramp * 0.4, 0, 255).astype(np.uint8)


def _film_look(img):
    """Known grade: lifted blacks, S-contrast, teal shadows / orange highlights, -30 % saturation."""
    rgb = img[..., ::-1].astype(np.float32) / 255
    rgb = 0.10 + 0.85 * rgb
    rgb = np.clip((rgb - 0.5) * 1.35 + 0.5, 0, 1)
    lum = rgb.mean(-1, keepdims=True)
    rgb = rgb + (1 - lum) * np.array([-0.10, 0.03, 0.10]) + lum * np.array([0.12, 0.03, -0.10])
    rgb = lum + (rgb - lum) * 0.7
    return (np.clip(rgb[..., ::-1], 0, 1) * 255 + 0.5).astype(np.uint8)


def _warm(img):
    """Known grade: white balance pushed warm (+R, -B)."""
    return np.clip(img.astype(np.int16) + np.array([-25, 0, 20]), 0, 255).astype(np.uint8)  # BGR


def test_identity_when_reference_equals_source():
    x = _scene(1)
    table = lut.build_table(lut.fit_transfer([x], [x]), 33)
    assert np.abs(table - lut.identity_table(33)).max() < 0.005
    assert lut.mean_delta_e(lut.apply_table(x, table), x) < 0.5


def test_known_film_look_is_reproduced_on_unseen_footage():
    train, unseen = _scene(1), _scene(2)
    table = lut.build_table(lut.fit_transfer([train], [_film_look(train)]), 33)
    for img in (train, unseen):
        target = _film_look(img)
        before = lut.mean_delta_e(img, target)
        after = lut.mean_delta_e(lut.apply_table(img, table), target)
        assert before > 9 and after < 4.5 and after < before / 2, (before, after)
    # the measured look of the LUT output matches the target's: lifted blacks and contrast
    g_t, g_l = color.grade_stats([_film_look(unseen)]), color.grade_stats([lut.apply_table(unseen, table)])
    assert abs(g_t["black_point_L"] - g_l["black_point_L"]) < 2.5
    assert abs(g_t["contrast_std"] - g_l["contrast_std"]) < 1.5


def test_warm_white_balance_shift_lands_on_b_axis():
    x, y = _scene(3), _scene(4)
    table = lut.build_table(lut.fit_transfer([x], [_warm(x)]), 33)
    b_target = color.grade_stats([_warm(y)])["white_balance_ab"][1]
    b_lut = color.grade_stats([lut.apply_table(y, table)])["white_balance_ab"][1]
    b_src = color.grade_stats([y])["white_balance_ab"][1]
    assert b_target - b_src > 8 and abs(b_lut - b_target) < 1.5


def test_strength_zero_is_identity_and_half_is_between():
    x = _scene(5)
    model = lut.fit_transfer([x], [_film_look(x)])
    assert np.abs(lut.build_table(model, 17, strength=0) - lut.identity_table(17)).max() < 0.5 / 255
    full = lut.mean_delta_e(x, lut.apply_table(x, lut.build_table(model, 17, 1.0)))
    half = lut.mean_delta_e(x, lut.apply_table(x, lut.build_table(model, 17, 0.5)))
    assert 0.3 * full < half < 0.7 * full


def test_cube_file_follows_adobe_spec(tmp_path):
    table = lut.identity_table(5)
    p = lut.write_cube(str(tmp_path / "id.cube"), table, 'quote " title')
    with open(p, encoding="ascii") as f:
        lines = f.read().splitlines()
    assert lines[0] == 'TITLE "quote \' title"'
    assert "LUT_3D_SIZE 5" in lines and "DOMAIN_MIN 0.0 0.0 0.0" in lines and "DOMAIN_MAX 1.0 1.0 1.0" in lines
    data = [ln for ln in lines if ln[0].isdigit()]
    assert len(data) == 125
    # red changes fastest: row 1 is (0.25, 0, 0); row 5 is (0, 0.25, 0); row 25 is (0, 0, 0.25)
    assert data[1] == "0.250000 0.000000 0.000000"
    assert data[5] == "0.000000 0.250000 0.000000"
    assert data[25] == "0.000000 0.000000 0.250000"
    back, head = lut.read_cube(p)
    assert head["size"] == 5 and np.abs(back - table).max() < 1e-6
    with pytest.raises(ValueError):
        lut.build_table(lut.fit_transfer([_scene(1)], [_scene(1)]), 1)


@pytest.mark.skipif(find_ffmpeg() is None, reason="ffmpeg not available")
def test_ffmpeg_reads_our_cube_the_same_way(tmp_path):
    """Independent reader: ffmpeg's lut3d must produce the same pixels as our own lookup."""
    x, y = _scene(1), _scene(2)
    table = lut.build_table(lut.fit_transfer([x], [_film_look(x)]), 33)
    lut.write_cube(str(tmp_path / "look.cube"), table)
    cv2.imwrite(str(tmp_path / "in.png"), y)
    cmd = [find_ffmpeg(), "-loglevel", "error", "-y", "-i", str(tmp_path / "in.png")]
    cmd += ["-vf", "lut3d=file=look.cube:interp=trilinear", "-pix_fmt", "rgb24", str(tmp_path / "out.png")]
    subprocess.run(cmd, check=True, cwd=tmp_path)
    theirs = cv2.imread(str(tmp_path / "out.png")).astype(int)
    assert np.abs(theirs - lut.apply_table(y, table)).max() <= 2


def test_cli_lut_from_videos(tmp_path, capsys):
    ref = write(str(tmp_path / "ref.mp4"), [_film_look(_scene(10 + i % 3)) for i in range(24)])
    src = write(str(tmp_path / "mine.mp4"), [_scene(20 + i % 3) for i in range(24)])
    out = tmp_path / "look.cube"
    assert main(["lut", ref, src, "-o", str(out), "--size", "17"]) == 0
    text = capsys.readouterr().out
    assert "Your footage + LUT" in text and "lut3d" in text
    table, head = lut.read_cube(str(out))
    assert head["size"] == 17 and table.shape == (17, 17, 17, 3)
    assert (tmp_path / "look_lut.json").exists() and (tmp_path / "look_preview.jpg").exists()
    # different scenes, same look: every measured grade number lands on the reference's
    g = json.loads((tmp_path / "look_lut.json").read_text(encoding="utf-8"))["grade"]
    ref, before, after = g["reference"], g["source_before"], g["source_after"]
    for k in ("contrast_std", "saturation_mean"):
        assert abs(after[k] - ref[k]) < abs(before[k] - ref[k]) / 3, k
    assert abs(after["luma_p5_p50_p95"][2] - ref["luma_p5_p50_p95"][2]) < 1.5
    assert all(abs(x - y) < 1 for x, y in zip(after["white_balance_ab"], ref["white_balance_ab"], strict=True))


def test_plan_grade_recipe_points_to_lut():
    from revideo.advise import _grade_steps

    g = color.grade_stats([_scene(1)])
    assert any("revideo lut" in s for s in _grade_steps(g, None))
    assert not any("revideo lut" in s for s in _grade_steps(g, {"Exposure2012": "+0.5"}))
