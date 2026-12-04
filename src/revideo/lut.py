"""Grade transfer baked into a 3D LUT (.cube): make your footage look like the reference.

The measured grade (``color.grade_stats``) describes a look in numbers; this module turns it into a
file that DaVinci Resolve, Premiere/Lumetri, Final Cut, OBS, CapCut desktop and ffmpeg load directly.

Method (every step is a function of the input colour only, so it can be baked into a LUT):

- **Tone** — L* quantile mapping from your footage to the reference: a monotone curve that carries the
  reference's black point, contrast and highlight roll-off (lifted or crushed blacks included).
- **Colour** — a*/b* matched per tonal band (five bands, deep shadows to highlights) with soft weights:
  mean shift plus a bounded spread ratio. That carries white balance, split-toning and saturation.
- **Strength** — 0–1 blend with the identity, like the intensity slider of a creative LUT.

The file follows the Adobe Cube LUT Specification 1.0: ``TITLE``, ``LUT_3D_SIZE`` (2–256),
``DOMAIN_MIN``/``DOMAIN_MAX``, then N³ lines of ``R G B`` in 0–1 with **red changing fastest**.
It is a *creative* LUT for display-referred (Rec.709/sRGB) footage: apply it after your log→709
conversion, not on log footage directly.
"""

from __future__ import annotations

import os

import cv2
import numpy as np

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
_BANDS = (0.1, 0.3, 0.5, 0.7, 0.9)  # tonal band centres as quantiles of the source L*
_RATIO = (0.33, 3.0)  # bounds on the a*/b* spread ratio (keeps noise from exploding)


# ---------------------------------------------------------------- frames


def load_frames(path: str, max_frames: int = 24, max_side: int = 480) -> list[np.ndarray]:
    """BGR frames from a photo or evenly across a video."""
    from .video import probe, read_frames, resize_max

    if path.lower().endswith(IMAGE_EXT):
        img = cv2.imread(path)
        if img is None:
            raise SystemExit(f"cannot decode image: {path}")
        return [resize_max(img, max_side)]
    info = probe(path)
    n = max(1, min(max_frames, info.frame_count))
    idx = np.linspace(0, max(0, info.frame_count - 1), n).round().astype(int).tolist()
    frames = list(read_frames(path, idx, max_side=max_side).values())
    if not frames:
        raise SystemExit(f"no frames decoded from {path}")
    return frames


def _lab_pixels(frames: list[np.ndarray]) -> np.ndarray:
    """(N, 3) L*a*b* samples, letterbox bars removed so black bars do not count as shadows."""
    from .composition import crop_active

    out = []
    for f in frames:
        f = crop_active(f)
        lab = cv2.cvtColor(f.astype(np.float32) / 255.0, cv2.COLOR_BGR2LAB)
        out.append(lab.reshape(-1, 3))
    return np.concatenate(out)


# ---------------------------------------------------------------- fit


def _band_weights(L: np.ndarray, centres: np.ndarray) -> np.ndarray:
    width = max(float(np.diff(centres).mean()) if len(centres) > 1 else 25.0, 8.0)
    w = np.exp(-0.5 * ((L[:, None] - centres[None, :]) / width) ** 2) + 1e-6
    return w / w.sum(axis=1, keepdims=True)


def fit_transfer(source: list[np.ndarray], reference: list[np.ndarray]) -> dict:
    """Fit the colour transfer source → reference. Returns plain numbers (JSON-serialisable)."""
    s, r = _lab_pixels(source), _lab_pixels(reference)
    q = np.linspace(0, 100, 101)
    xs, ys = np.percentile(s[:, 0], q), np.percentile(r[:, 0], q)
    ys = np.maximum.accumulate(ys)  # monotone tone curve
    xs, keep = np.unique(xs, return_index=True)  # interp needs strictly increasing x
    ys = ys[keep]
    centres = np.percentile(s[:, 0], [c * 100 for c in _BANDS])
    centres = np.maximum.accumulate(centres + np.arange(len(centres)) * 1e-3)
    ws = _band_weights(s[:, 0], centres)
    mapped_L = np.interp(s[:, 0], xs, ys)
    # reference statistics per band, banded by the *mapped* source tones' counterparts in the reference
    wr = _band_weights(r[:, 0], np.interp(centres, xs, ys))
    bands = []
    for k in range(len(centres)):
        band = {}
        for ch, name in ((1, "a"), (2, "b")):
            sw, rw = ws[:, k], wr[:, k]
            sm = float((sw * s[:, ch]).sum() / sw.sum())
            rm = float((rw * r[:, ch]).sum() / rw.sum())
            ss = float(np.sqrt((sw * (s[:, ch] - sm) ** 2).sum() / sw.sum()))
            rs = float(np.sqrt((rw * (r[:, ch] - rm) ** 2).sum() / rw.sum()))
            ratio = float(np.clip(rs / ss, *_RATIO)) if ss > 0.5 else 1.0
            band[name] = {"src_mean": round(sm, 3), "ref_mean": round(rm, 3), "ratio": round(ratio, 4)}
        bands.append(band)
    return {
        "tone_curve": {"x": [round(float(v), 3) for v in xs], "y": [round(float(v), 3) for v in ys]},
        "band_centres_L": [round(float(c), 3) for c in centres],
        "bands": bands,
        "samples": {"source_px": int(len(s)), "reference_px": int(len(r))},
        "tone_check_L_p5_p50_p95": {
            "source": [round(float(v), 2) for v in np.percentile(s[:, 0], [5, 50, 95])],
            "reference": [round(float(v), 2) for v in np.percentile(r[:, 0], [5, 50, 95])],
            "source_after": [round(float(v), 2) for v in np.percentile(mapped_L, [5, 50, 95])],
        },
    }


def transfer_lab(lab: np.ndarray, model: dict, strength: float = 1.0) -> np.ndarray:
    """Apply the fitted transfer to (..., 3) L*a*b* values."""
    flat = lab.reshape(-1, 3).astype(np.float32)
    L, a, b = flat[:, 0], flat[:, 1], flat[:, 2]
    tc = model["tone_curve"]
    xs, ys = np.array(tc["x"]), np.array(tc["y"])
    # linear extrapolation outside the sampled range keeps the curve's end slopes instead of clamping
    L2 = np.interp(L, xs, ys)
    if len(xs) > 1:
        lo, hi = np.less(L, xs[0]), np.greater(L, xs[-1])
        s0 = (ys[1] - ys[0]) / max(xs[1] - xs[0], 1e-6)
        s1 = (ys[-1] - ys[-2]) / max(xs[-1] - xs[-2], 1e-6)
        L2[lo] = ys[0] + (L[lo] - xs[0]) * s0
        L2[hi] = ys[-1] + (L[hi] - xs[-1]) * s1
    w = _band_weights(L, np.array(model["band_centres_L"]))
    out_ab = []
    for name, ch in (("a", a), ("b", b)):
        sm = np.array([bd[name]["src_mean"] for bd in model["bands"]])
        rm = np.array([bd[name]["ref_mean"] for bd in model["bands"]])
        ra = np.array([bd[name]["ratio"] for bd in model["bands"]])
        out_ab.append((w * (rm[None, :] + (ch[:, None] - sm[None, :]) * ra[None, :])).sum(axis=1))
    res = np.stack([np.clip(L2, 0, 100), out_ab[0], out_ab[1]], axis=1)
    res = flat + (res - flat) * float(np.clip(strength, 0.0, 1.0))
    return res.reshape(lab.shape).astype(np.float32)


# ---------------------------------------------------------------- LUT table


def identity_table(size: int) -> np.ndarray:
    """(size, size, size, 3) RGB in 0–1, indexed [r, g, b]."""
    v = np.linspace(0.0, 1.0, size, dtype=np.float32)
    r, g, b = np.meshgrid(v, v, v, indexing="ij")
    return np.stack([r, g, b], axis=-1)


def build_table(model: dict, size: int = 33, strength: float = 1.0) -> np.ndarray:
    if not 2 <= size <= 256:
        raise ValueError("LUT_3D_SIZE must be 2–256 (Cube LUT Specification 1.0)")
    rgb = identity_table(size).reshape(-1, 1, 3)
    lab = cv2.cvtColor(np.ascontiguousarray(rgb[..., ::-1]), cv2.COLOR_BGR2LAB)
    bgr = cv2.cvtColor(transfer_lab(lab, model, strength), cv2.COLOR_LAB2BGR)
    return np.clip(bgr[..., ::-1], 0.0, 1.0).reshape(size, size, size, 3)


def write_cube(path: str, table: np.ndarray, title: str = "revideo look") -> str:
    """Adobe Cube 1.0: red index changes fastest, then green, then blue."""
    size = table.shape[0]
    safe = title.replace('"', "'").replace("\n", " ")[:120]
    lines = [
        f'TITLE "{safe}"',
        "# made by revideo lut: grade transfer, creative LUT for Rec.709/sRGB (apply after log-to-709)",
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    data = table.transpose(2, 1, 0, 3).reshape(-1, 3)  # [b][g][r] order → red fastest
    lines += [f"{r:.6f} {g:.6f} {b:.6f}" for r, g, b in data]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return path


def read_cube(path: str) -> tuple[np.ndarray, dict]:
    """Parse a 3D .cube (Adobe 1.0 / Resolve). Returns the [r, g, b] table and header fields."""
    head: dict = {"title": None, "domain_min": [0.0] * 3, "domain_max": [1.0] * 3}
    size, rows = None, []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key = line.split()[0].upper()
            if key == "TITLE":
                head["title"] = line[5:].strip().strip('"')
            elif key == "LUT_3D_SIZE":
                size = int(line.split()[1])
            elif key == "LUT_1D_SIZE":
                raise ValueError("1D LUTs are not supported here")
            elif key in ("DOMAIN_MIN", "DOMAIN_MAX"):
                head[key.lower()] = [float(v) for v in line.split()[1:4]]
            elif key[0].isdigit() or key[0] in "-.":
                rows.append([float(v) for v in line.split()[:3]])
    if size is None or len(rows) != size**3:
        raise ValueError(f"{path}: expected LUT_3D_SIZE³ data rows, got {len(rows)} for size {size}")
    head["size"] = size
    table = np.array(rows, np.float32).reshape(size, size, size, 3).transpose(2, 1, 0, 3)
    return table, head


def apply_table(img_bgr: np.ndarray, table: np.ndarray) -> np.ndarray:
    """Trilinear lookup of an 8-bit BGR image through an [r, g, b] table."""
    n = table.shape[0]
    rgb = img_bgr[..., ::-1].reshape(-1, 3).astype(np.float32) / 255.0 * (n - 1)
    i0 = np.clip(np.floor(rgb).astype(int), 0, n - 2)
    f = rgb - i0
    out = np.zeros_like(rgb)
    for dr in (0, 1):
        for dg in (0, 1):
            for db in (0, 1):
                w = (f[:, 0] if dr else 1 - f[:, 0]) * (f[:, 1] if dg else 1 - f[:, 1]) * (f[:, 2] if db else 1 - f[:, 2])
                out += w[:, None] * table[i0[:, 0] + dr, i0[:, 1] + dg, i0[:, 2] + db]
    res = np.clip(out * 255.0 + 0.5, 0, 255).astype(np.uint8).reshape(img_bgr.shape[:2] + (3,))
    return np.ascontiguousarray(res[..., ::-1])


# ---------------------------------------------------------------- end to end


def mean_delta_e(img1: np.ndarray, img2: np.ndarray) -> float:
    a = cv2.cvtColor(img1.astype(np.float32) / 255.0, cv2.COLOR_BGR2LAB)
    b = cv2.cvtColor(img2.astype(np.float32) / 255.0, cv2.COLOR_BGR2LAB)
    return round(float(np.linalg.norm(a - b, axis=-1).mean()), 2)


def make_lut(
    reference: str,
    source: str,
    out_path: str,
    size: int = 33,
    strength: float = 1.0,
    title: str | None = None,
) -> dict:
    """reference = the look to copy (video/photo); source = your own footage (video/photo)."""
    ref_frames, src_frames = load_frames(reference), load_frames(source)
    model = fit_transfer(src_frames, ref_frames)
    table = build_table(model, size=size, strength=strength)
    title = title or f"revideo look from {os.path.basename(reference)}"
    write_cube(out_path, table, title)
    from . import color

    graded = [apply_table(f, table) for f in src_frames]
    before = color.grade_stats(src_frames)
    after = color.grade_stats(graded)
    target = color.grade_stats(ref_frames)
    keys = ("luma_p5_p50_p95", "contrast_std", "black_point_L", "saturation_mean", "white_balance_ab")
    report = {
        "lut": out_path,
        "size": size,
        "strength": strength,
        "reference": reference,
        "source": source,
        "evidence": "[M] fitted from pixels; the look it reproduces is the reference's measured grade",
        "grade": {
            "reference": {k: target[k] for k in keys} | {"look_labels": target["look_labels"]},
            "source_before": {k: before[k] for k in keys} | {"look_labels": before["look_labels"]},
            "source_after": {k: after[k] for k in keys} | {"look_labels": after["look_labels"]},
        },
        "model": model,
    }
    preview = os.path.splitext(out_path)[0] + "_preview.jpg"
    mid = len(src_frames) // 2
    h = 270
    tiles = [cv2.resize(x, (int(x.shape[1] * h / x.shape[0]), h)) for x in (src_frames[mid], graded[mid], ref_frames[0])]
    cv2.imwrite(preview, np.hstack(tiles))
    report["preview"] = preview
    return report


def to_markdown(rep: dict) -> str:
    g = rep["grade"]
    rows = [("Reference", g["reference"]), ("Your footage", g["source_before"]), ("Your footage + LUT", g["source_after"])]
    out = [
        f"# LUT → `{rep['lut']}`",
        "",
        f"{rep['size']}³ · strength {rep['strength']} · reference `{rep['reference']}` · source `{rep['source']}`",
        "",
        "| | L* p5/p50/p95 | contrast σ | black point | saturation | WB a*/b* | look [I] |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, s in rows:
        out.append(
            f"| {name} | {'/'.join(str(v) for v in s['luma_p5_p50_p95'])} | {s['contrast_std']} | {s['black_point_L']} | "
            f"{s['saturation_mean']} | {s['white_balance_ab']} | {', '.join(s['look_labels'])} |"
        )
    out += [
        "",
        f"Preview (yours · yours + LUT · reference): `{rep['preview']}`",
        "",
        "Load it: Resolve → Color page, LUTs, or node → 3D LUT · Premiere → Lumetri Color → Creative → Look · "
        "Final Cut → Custom LUT effect · ffmpeg → `-vf lut3d=look.cube`. It is a creative Rec.709 LUT: "
        "convert log footage to Rec.709 first. Re-fit with footage from the same camera and light for best results.",
    ]
    return "\n".join(out)
