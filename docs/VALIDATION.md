# Validation

What has been tested, how, and what the numbers were. Anything not listed here is **not validated**.

## 1. Automated tests (CI, every push)

42 tests on synthetic videos, photos and audio with known ground truth (`tests/`):

| Area | What is asserted |
|---|---|
| Cut detection | Exact cut frames on a 4-shot edit; cut between two shots with *similar colors* but different content |
| Flash rejection | Light bursts over a dark sky → 1 shot, 0 cuts |
| Dark shots | Hard cut into a dark shot that has fully black moments → both cuts kept, no fake fade |
| Fades | Fade-out → black → cut → labelled `fade_through_black`, black stretch not counted as a shot |
| Color | Warm vs cool white balance, low-key label, palette shares, ΔE = 0 on identity |
| Camera | Pan direction (content moving left → `pan_right`), static shot |
| Framing | Letterbox detection → 2.37:1 active area named "2.39 anamorphic/scope" |
| Sound | 120 BPM click track → tempo within ±3 BPM (or half-time), cuts on onsets ≥ 90 % |
| Subtitles | VTT parsing, tag stripping, rolling auto-caption de-duplication |
| Film-frame match | Center 9:16 crop → exact frame ±1; **left-aligned 4:5 crop + mirrored + re-graded** → exact frame ±1; unrelated shot → no match and **no timecode emitted** |
| Fidelity | Identity = 100; different videos < 80 |
| CLI | `analyze`, `compare`, `report` end to end; HTML report references keyframes and contains the chart |
| Photo forensics | JPEG with EXIF + Lightroom XMP → camera model and every Camera Raw slider recovered 1:1; plan copies them verbatim |
| AI forensics | PNG with Automatic1111 parameters → prompt, seed and sampler recovered; tool = Stable Diffusion |
| Creator claims | Tools named in the post text are reported as `creator_mention`, never as file evidence |
| Optics | Sharp centre on a blurred field → shallow DOF, focus at centre, vignette detected; flat image → `undetermined` |
| Composite vs lens | Sharp square pasted on a blur → falloff *abrupt* (2.0 % of short side); radial defocus ramp → *gradual* (4.5 %) |
| Photo subject | In-focus box located on the pasted square; still-image prompts carry no motion negatives |
| Key / tempo | A-minor triad at 120 BPM → A minor (or relative C major), 120 ± 1.5 BPM (reads 120.0) |
| Plans | Every measured shot appears with its duration; measured pan reaches the shot list; all tiers present |
| Catalog | No price figures, HTTPS links, unique names, `prices_verified: false` |
| Photo/audio compare | Identical input ≥ 99; photo vs audio refused |
| Skill package | Built `.skill` unzipped and run with installs disabled → analysis from the bundled source |
| LUT identity | Reference = source → table within 0.005 of identity, ΔE < 0.5 |
| LUT known grade | Known film look (lifted blacks, ×1.35 contrast, teal shadows / orange highlights, −30 % saturation) fitted on one image, applied to an **unseen** image → mean ΔE 9.9 → 3.6 (asserted < 4.5 and < half); black point within 2.5 L*, contrast within 1.5 |
| LUT white balance | Known warm shift (+R −B) → b* of the LUT output within 1.5 of the target |
| LUT strength | 0 → identity (< 0.5/255); 0.5 → between 30 % and 70 % of the full effect |
| `.cube` format | Header keywords, 125 rows for size 5, red changes fastest (rows 1, 5, 25 checked), round trip < 1e-6, size 1 refused |
| `.cube` with ffmpeg | ffmpeg `lut3d` (trilinear) on our file = our own lookup within 2/255 per channel (independent reader) |
| `lut` CLI | Two videos of *different scenes*: after the LUT, contrast and saturation close ≥ 3× the gap to the reference; p95 L* within 1.5; white balance a*/b* within 1 |

CI runs lint (ruff) and the test suite on Linux (3.10, 3.12), macOS and Windows. A daily run repeats the suite on the newest dependencies and checks every catalog link.

## 2. Real footage (manual, v0.2.0)

Clips from the OpenCV test-data repository (`opencv/opencv_extra`, `testdata/highgui/video`):
a 5.2 s excerpt of *Big Buck Bunny* (© Blender Foundation, CC BY 3.0) and a 39 s handheld phone
recording of fireworks.

| Test | Ground truth | Result |
|---|---|---|
| *Big Buck Bunny* excerpt | 1 shot | 1 shot ✅ |
| Fireworks phone clip (dark, many light bursts) | 1 continuous handheld shot | 1 shot, `handheld_static` ✅ — v0.1 reported 10 shots and 8 fake fades ❌ (fixed) |
| Montage of 5 real segments (BBB / fireworks / BBB / fireworks / BBB), H.264 | cuts at 1.2, 2.7, 3.7, 5.7 s | 1.2, 2.7, 3.7, 5.733 s — **4/4 cuts, max error 1 frame, 0 false positives** ✅ |
| Derived "reel": BBB 2.5–4.0 s → 9:16 crop, **mirrored**, contrast/saturation/gamma/color-balance change, 720×1280, 30 fps, H.264 CRF 26, + one unrelated shot | reel frame 40 = BBB 3.833 s = frame 92 @ 24 fps; shot starts at 2.5 s | **frame 92, 00:00:03:20**, r = 0.981, pHash distance 2, crop `9:16@center`, mirrored = true; shot-start estimate **2.500 s** ✅ · unrelated shot: no match ✅ |
| Timings (4-core container) | — | index 5 s film 0.3 s · analyze 3 s reel 1.4 s · match 0.5 s · analyze 39 s clip 2.4 s |

### LUT on real footage (manual, 2026-12-04)

*Big Buck Bunny* excerpt (OpenCV test data, © Blender Foundation, CC BY 3.0), split at 2.6 s. Both halves
were graded with the same ffmpeg chain, the known answer:
`curves=all='0/0.08 0.25/0.2 0.75/0.82 1/0.95',colorbalance=rs=-0.12:bs=0.12:rh=0.10:bh=-0.10,eq=saturation=0.75`.
The LUT was fitted on the first half (`revideo lut a_ref.mp4 a_src.mp4`) and scored on 16 frames of the second
half, which it never saw:

| Bands | Mean ΔE76 before | after |
|---|---|---|
| 3 (first draft) | 14.15 | 7.77 |
| **5 (shipped)** | 14.15 | **6.83** |
| 6 | 14.15 | 6.19 (not shipped: more bands fit noise on short clips) |

Before/after/reference table on the fitted half: p5/p50/p95 L* 0.53/27.28/79.34 → 4.75/21.84/84.80 (reference
5.91/21.89/85.13), saturation 0.674 → 0.561 (0.554), white balance b* 20.53 → 11.91 (11.74). The look label
"teal-and-orange split-tone" appears after the LUT, as in the reference.
What is left (≈ 7 ΔE) is hue-dependent: `eq=saturation` and `colorbalance` act per RGB channel, and the
model matches a*/b* per tonal band, not per hue.

## 3. Not yet validated

- Feature-length reference films (indexing time and precision with thousands of similar frames).
- Crops at arbitrary positions/zoom outside the left/center/right windows, speed ramps, heavy text overlays.
- Face-based shot size on real faces (Haar cascade; OpenCV 4.x only).
- Tempo and key on real music (only synthetic signals are tested); half/double-time and relative-key errors are possible.
- Photos straight from real phones/cameras (EXIF layouts vary by maker; HEIC is not decoded — convert to JPG).
- Tool fingerprints on real exports from each editor: the rules match documented strings, but each app's
  export metadata has not been sampled here.
- LUTs on log footage (S-Log3, V-Log, Apple Log): the LUT is creative Rec.709, so log needs a
  conversion first; fits between different cameras and lighting are not measured.
- Loading the `.cube` in Resolve, Premiere and Final Cut by hand. Only ffmpeg was checked here, as an
  independent reader.
- Catalog links: this environment's network policy blocked them; the daily workflow checks them on GitHub.
- URL download through `yt-dlp` (network was not available in the validation environment).
- The fidelity-score weights: they are a reasoned starting point, not calibrated against human judgement.
- `--engine scenedetect`: on the fireworks clip it still reports 7 shots after flash filtering (built-in: 1).

To reproduce section 2, see the commands in [`CONTRIBUTING.md`](../CONTRIBUTING.md#real-footage-check).
