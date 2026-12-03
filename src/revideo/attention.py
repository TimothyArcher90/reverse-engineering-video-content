"""Visual attention: where the eye goes in each shot, how it travels across cuts, and UI safe zones.

Saliency is the frequency-tuned model of Achanta, Hemami, Estrada & Süsstrunk (CVPR 2009): how far
each pixel's CIE Lab colour is from the frame's mean colour, after a light blur. It needs only OpenCV
and numpy. The spectral residual of Hou & Zhang (CVPR 2007) was tried first and dropped: on real
footage (the *Big Buck Bunny* test clip) it lit up edges and the frame corner instead of the large
white subject, which the frequency-tuned map finds. Both are bottom-up models with no learning: they
say what *stands out*, not what a viewer cares about (faces and text attract more than they predict),
and a large bright sky can win. The agent confirms the subject on the keyframe.

Three measurements come out of it:

* ``focus``: the salient region of a frame (centroid and box of the connected blob of pixels at
  ≥ 50 % of the peak that holds the most saliency) and how strongly it stands out (peak / mean).
* eye trace across each cut: distance between the focus at the end of one shot and at the start of
  the next, as a fraction of the frame diagonal. Editors call keeping it short "eye trace"
  (Walter Murch, *In the Blink of an Eye*); a long jump makes the viewer search the new shot.
* vertical (9:16) delivery: whether the focus sits in the bottom band that the Reels interface
  covers. Meta's official Reels ads guidance says to keep the bottom 35 % free of text, logos and key
  elements; TikTok publishes its safe zones only as downloadable templates (no figures in the text),
  so no TikTok number is used here.
"""

from __future__ import annotations

import cv2
import numpy as np

from .composition import active_area

MAP_WIDTH = 64  # enough for a focus position; finer maps add texture noise
FOCUS_LEVEL = 0.5  # salient region = pixels at or above this fraction of the peak
FLAT_STD = 2.0 / 255  # below this luma/chroma spread there is nothing to look at

# Eye-trace classes, as a fraction of the frame diagonal. Heuristic boundaries (INFERRED labels).
EYE_TRACE_MATCHED = 0.15
EYE_TRACE_JUMP = 0.35

SAFE_ZONES = {
    "meta_reels_bottom": {
        "label": "Instagram/Facebook Reels: bottom 35 % covered by the interface",
        "bottom": 0.35,
        "source": "https://developers.facebook.com/docs/marketing-api/creative/reels-ads",
        "quote": "Keep the bottom 35% of your 9:16 creative free of text, logos, and other key elements.",
        "checked": "2026-12-03",
        "verified": True,
    },
}
TIKTOK_SAFE_ZONE_NOTE = (
    "TikTok gives safe zones only as template files (https://ads.tiktok.com/help/article/video-ads-specifications, "
    "page dated June 2026): check the focus against the current template."
)
VERTICAL_MAX_AR = 0.6  # 9:16 = 0.5625; 4:5 (0.8) and wider are not checked against the 9:16 overlay


def saliency_map(frame: np.ndarray, width: int = MAP_WIDTH) -> np.ndarray | None:
    """Frequency-tuned saliency in [0, 1] at ``width`` px wide, or None for a flat frame.

    Achanta et al. (CVPR 2009): distance in CIE Lab between each lightly blurred pixel and the mean
    colour of the whole frame. Whole objects that differ from the frame's overall colour light up
    uniformly, not just their edges.
    """
    h, w = frame.shape[:2]
    if h < 4 or w < 4:
        return None
    nh = max(8, int(round(width * h / w)))
    bgr = frame if frame.ndim == 3 else cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    small = cv2.resize(bgr, (width, nh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)  # float input → L 0–100, a/b about −127…127
    if float(lab.reshape(-1, 3).std(axis=0).max()) < FLAT_STD * 100:
        return None
    blurred = cv2.GaussianBlur(lab, (0, 0), 1.0)
    dist = np.linalg.norm(blurred - lab.reshape(-1, 3).mean(axis=0), axis=2).astype(np.float32)
    dist -= dist.min()
    peak = float(dist.max())
    return dist / peak if peak > 0 else None


def focus(frame: np.ndarray) -> dict | None:
    """Salient region of one frame, in coordinates normalised to the full frame (0–1, origin top-left).

    Black bars are excluded first (their edge would otherwise be the most salient thing on screen)
    and the result is mapped back to the full frame so it can be checked against UI overlays.
    """
    H, W = frame.shape[:2]
    x0, y0, x1, y1 = active_area(frame)["box"]
    if (x1 - x0) < 16 or (y1 - y0) < 16:
        x0, y0, x1, y1 = 0, 0, W, H
    m = saliency_map(frame[y0:y1, x0:x1])
    if m is None:
        return None
    mh, mw = m.shape
    above = (m >= FOCUS_LEVEL).astype(np.uint8)
    n, labels = cv2.connectedComponents(above, connectivity=8)
    # the salient region is the connected blob holding the most saliency, not every scattered bright pixel
    best = max(range(1, n), key=lambda i: float(m[labels == i].sum()))
    mask = labels == best
    ys, xs = np.nonzero(mask)
    wts = m[mask]
    cx = (float((xs + 0.5) @ wts) / float(wts.sum())) / mw
    cy = (float((ys + 0.5) @ wts) / float(wts.sum())) / mh
    bx0, bx1 = xs.min() / mw, (xs.max() + 1) / mw
    by0, by1 = ys.min() / mh, (ys.max() + 1) / mh

    def fx(v):  # active-area fraction → full-frame fraction
        return (x0 + v * (x1 - x0)) / W

    def fy(v):
        return (y0 + v * (y1 - y0)) / H

    return {
        "center_norm": [round(fx(cx), 3), round(fy(cy), 3)],
        "box_norm": [round(fx(bx0), 3), round(fy(by0), 3), round(fx(bx1), 3), round(fy(by1), 3)],
        "area_ratio": round(float(mask.mean()), 3),
        "strength": round(float(1.0 / max(m.mean(), 1e-6)), 2),  # peak (=1) over mean: 1 = flat, higher = one clear subject
    }


def _in_bottom(f: dict, band: float) -> bool:
    return f["center_norm"][1] >= 1.0 - band


def shot_attention(frames: dict[str, np.ndarray], vertical: bool) -> dict | None:
    """Focus at each keyframe of a shot ("in", "mid", "out") plus the safe-zone check for 9:16."""
    per = {k: focus(v) for k, v in frames.items() if v is not None}
    per = {k: v for k, v in per.items() if v}
    if not per:
        return None
    main = per.get("mid") or next(iter(per.values()))
    out = {
        "focus": main,
        "keyframes": {k: v["center_norm"] for k, v in per.items()},
    }
    if vertical:
        out["safe_zones"] = {
            key: {
                "focus_in_covered_band": _in_bottom(main, z["bottom"]),
                "keyframes_in_covered_band": sorted(k for k, v in per.items() if _in_bottom(v, z["bottom"])),
            }
            for key, z in SAFE_ZONES.items()
        }
    return out


def _trace_class(d: float) -> str:
    return "matched" if d < EYE_TRACE_MATCHED else "shift" if d < EYE_TRACE_JUMP else "jump"


def eye_trace(per_shot: list[dict], width: int, height: int) -> dict | None:
    """Distance the focus travels across every cut, as a fraction of the frame diagonal."""
    diag = float(np.hypot(width, height)) or 1.0
    cuts = []
    for a, b in zip(per_shot, per_shot[1:], strict=False):
        fa = ((a.get("attention") or {}).get("keyframes") or {}).get("out")
        fb = ((b.get("attention") or {}).get("keyframes") or {}).get("in")
        if not fa or not fb:
            continue
        d = float(np.hypot((fa[0] - fb[0]) * width, (fa[1] - fb[1]) * height)) / diag
        cuts.append({"cut_to_shot": b["index"], "at_tc": b.get("start_tc"), "distance": round(d, 3), "class": _trace_class(d)})
    if not cuts:
        return None
    ds = np.array([c["distance"] for c in cuts])
    classes = [c["class"] for c in cuts]
    return {
        "cuts_measured": len(cuts),
        "median_distance": round(float(np.median(ds)), 3),
        "matched_ratio": round(classes.count("matched") / len(cuts), 3),
        "jumps": [c for c in cuts if c["class"] == "jump"],
        "cuts": cuts,
        "thresholds": {"matched_below": EYE_TRACE_MATCHED, "jump_from": EYE_TRACE_JUMP},
    }


def safe_zone_summary(per_shot: list[dict], vertical: bool) -> dict:
    """Which shots put their focus under the Reels interface (9:16 only)."""
    if not vertical:
        return {"applies": False, "reason": "not a 9:16 delivery"}
    out = {"applies": True, "zones": {}, "tiktok": TIKTOK_SAFE_ZONE_NOTE}
    for key, z in SAFE_ZONES.items():
        hits = [
            s["index"]
            for s in per_shot
            if (((s.get("attention") or {}).get("safe_zones") or {}).get(key) or {}).get("focus_in_covered_band")
        ]
        keep = {k: z[k] for k in ("label", "bottom", "source", "checked", "verified")}
        out["zones"][key] = {**keep, "shots_in_covered_band": hits}
    return out


def is_vertical(width: int, height: int) -> bool:
    return height > 0 and width / height <= VERTICAL_MAX_AR


def plan_lines(fp: dict) -> list[str]:
    """Replication-plan bullets for the attention block of a video fingerprint."""
    att = fp.get("attention") or {}
    out = []
    et = att.get("eye_trace")
    if et:
        out.append(
            f"- Eye trace [M]: median jump {et['median_distance']} of the diagonal across {et['cuts_measured']} cuts; "
            f"{round(et['matched_ratio'] * 100)} % *matched* (< {EYE_TRACE_MATCHED})."
        )
        for j in et["jumps"][:8]:
            out.append(
                f"  - cut to shot {j['cut_to_shot']} at {j['at_tc']}: focus jumps {j['distance']} → "
                "keep the jump if it is the intended jolt; otherwise place the new subject near the old one."
            )
        if not et["jumps"]:
            out.append("  - No jumps: frame each new shot's subject where the last one ended to keep the same flow.")
    sz = att.get("safe_zones") or {}
    if sz.get("applies"):
        for z in sz["zones"].values():
            if z["shots_in_covered_band"]:
                out.append(
                    f"- ⚠ Shots {z['shots_in_covered_band']} have their focus in the bottom {round(z['bottom'] * 100)} % "
                    f"({z['label']}; source {z['source']}, checked {z['checked']}). Reframe or move the subject up."
                )
            else:
                out.append(f"- Every shot keeps its focus above the bottom {round(z['bottom'] * 100)} % ({z['label']}) [M].")
        out.append(f"- {sz['tiktok']}")
    return out
