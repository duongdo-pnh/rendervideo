"""
Person-centric crop around Wan-Animate-2 (ComfyUI), ported from the validated prototype (wan_animate2_test/:
drv_box.py, ref_box.py, box_for2.py, prep_crop.py, compose_crop.py).

Wan-Animate-2 draws the person only: the driving video is mapped onto the reference with one similarity
ref = s * drv + t (render 640x1152 coordinates, from the eyes or the person boxes), both are cut to a box around the
person's motion (out px, 720x1280, multiples of 16), the model animates the reference's crop, and every frame's
person is put back on the clean 720x1280 plate with RVM (Compositor). Outside the box the plate shows: the scene
stays exactly the reference's, and the model spends its pixels on the person.

Coordinates: "render" = 640x1152 (ImageOps.fit of the source; the plate cache key and the old Wan2 framing),
"out" = 720x1280 (the same 5:9 crop fitted at 2x and stretched to 9:16, as the app's output always was).
Torch is only needed through wan2.matting (imported where used), so the geometry runs in the main venv's tests.
"""

import cv2
import numpy as np
from PIL import Image, ImageOps

from wan2 import config
from wan2.plate_key import RENDER_H, RENDER_W

OUT_W, OUT_H = 720, 1280
FULL_W, FULL_H = 576, 1024  # keep_background=False: the whole frame at this size, Lanczos-upscaled to OUT (VRAM/time)
FULL_BOX = (0, 0, OUT_W, OUT_H)  # ... cut with the identity mapping (s=1, t=0)
FPS = config.FPS
SETTLE = 6  # RVM frames on a still image before its alpha is read (recurrent state)
BOX_PERCENTILES = (1, 99)  # driver_box: per-frame extents over the clip, robust to a few bad mattes
BOX_MARGIN = (0.08, 40, 60)  # crop_box: x the driver box's width each side, render px above and below
REF_MARGIN = 16  # crop_box: out px around the reference's own person (outside the crop only the plate shows)
BLOCK = 16  # the model's size step (VAE /8, patch 2)
EYES = (14, 15)  # DWPose (OpenPose order): right eye, left eye
EYE_FRAMES = range(0, 30, 5)  # the driver frames eye_similarity is given (as face_map.py: the first second)
EYE_SCORE = 0.3
PERSON_SCALE = (0.8, 1.25)  # person_similarity's scale bounds: box heights include whatever cuts the person (table,
#   frame edge); on the prototype's 6 pairs height ratios were off the eye scale by up to 0.4
DRIVER_CRF = 10  # driver segments: near lossless libx264, which ComfyUI's LoadVideo (PyAV) reads
LOWER_BAND = 110  # Compositor: out px of her body above the table row held solid, whatever RVM saw
FRONT_MARGIN, FRONT_FEATHER = 2, 1.5  # Compositor: what stands in front of her (below her lower edge), px
SOLID_RAMP = (0.05, 0.35)  # Compositor: RVM alpha ramped from 0 at the first to 1 at first + second
SOLID_CORE, SOLID_CLOSE, SOLID_FEATHER = 0.3, 15, 1.5  # ... holes inside alpha > core closed (px), feathered
OUTPUT_PARAMS = config.VIDEO_COLOR_PARAMS + ["-bf", "0", "-x264-params", "keyint=9000:min-keyint=9000:scenecut=0"]


class Cancelled(Exception):
    """The caller's cancel() turned true during a long RVM pass."""


FRONT_GAP, FRONT_SPREAD, FRONT_FILL = 40, 8, 120  # Compositor front layer: px above the table row a column's lower
#   edge may end and still be her body on the table; px her body's columns are widened by (her edge next to a box);
#   widest gap between them filled (something standing before her body)
STEADY_SIGMA = 1.5  # Steady: px, the scale of the detail kept at the first segment's level
STEADY_GAIN, STEADY_SHIFT = (0.85, 1.15), 8.0  # Steady: limits of the colour match (Lab spread gain, mean shift)
LOOK_SHIFT, LOOK_EMA = 12.0, 0.08  # Look: max Lab shift toward the reference's colour; per-frame smoothing
STEADY_MIN_AREA = 0.02  # Steady: her share of the frame (and the background's) below which the frame is matched whole
OUTWARD_MARGIN, OUTWARD_RAMP = 0.05, 12.0  # hide_arms: x the shoulder width past the elbow before hiding; ramp px

PERSON_BOX_MIN = 0.05  # person_box: each side at least this share of the frame
OTHERS_GROW = 9  # Compositor: px the other figures' mask (outside person_box) is widened, so no edge of theirs leaks


def person_box(value):
    """`person_box` of a request/job (fractions of the 5:9 frame [x0, y0, x1, y1], or None) checked; ValueError when
    it is not a box inside the frame with each side >= PERSON_BOX_MIN."""
    if value is None:
        return None
    try:
        box = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        raise ValueError(f"person_box không hợp lệ: {value!r}") from None
    if len(box) != 4 or not all(np.isfinite(box)):
        raise ValueError(f"person_box phải là [x0, y0, x1, y1], nhận {value!r}")
    x0, y0, x1, y1 = box
    # 1e-9: a 5% side (15% - 10% is 0.0499.. in floats) is valid, as akali checks it in whole %
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1) or min(x1 - x0, y1 - y0) < PERSON_BOX_MIN - 1e-9:
        raise ValueError(f"person_box phải là [x0, y0, x1, y1] trong khung, mỗi cạnh ≥ {PERSON_BOX_MIN:.0%}, "
                         f"nhận {value!r}")
    return box


def box_mask(box, shape):
    """HxW float32: 1 inside `box` (fractions of the frame, see person_box) on a grid of `shape`, 0 outside; all ones
    without a box. Every grid here (out 720x1280, render 640x1152) is the same 5:9 frame, so one box fits them all."""
    height, width = shape[:2]
    if box is None:
        return np.ones((height, width), np.float32)
    x0, y0, x1, y1 = box
    mask = np.zeros((height, width), np.float32)
    mask[round(y0 * height) : round(y1 * height), round(x0 * width) : round(x1 * width)] = 1
    return mask


def limit(alpha, box):
    """RVM alpha (HxW or HxWx1) with everything outside `box` set to 0: with a person_box only the person inside it
    counts in the reference (a mannequin, a statue or a passer-by beside her is scenery). Unchanged without a box."""
    if box is None:
        return alpha
    mask = box_mask(box, alpha.shape)
    return alpha * (mask[..., None] if alpha.ndim == 3 else mask)


def person_hole(alpha, person=None):
    """uint8 0/1 mask of what a plate paints out: RVM's person (alpha > 0.02) with a wide margin, since a tight one
    leaves a skin/hair halo for the inpainting to continue. With `person` (person_box fractions) only the person inside
    it, and the margin kept inside it too: outside the box everything is scenery and stays the reference's."""
    mask = (limit(alpha[..., 0], person) > 0.02).astype(np.uint8)
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (45, 45)))
    if person is not None:
        mask &= box_mask(person, mask.shape).astype(np.uint8)
    return mask


def box_px(box, size):
    """`box` (fractions) as (x0, y0, x1, y1) px on a `size` (W, H) grid, or None."""
    if box is None:
        return None
    width, height = size
    return (box[0] * width, box[1] * height, box[2] * width, box[3] * height)


def _image(img):
    return Image.fromarray(img) if isinstance(img, np.ndarray) else img.convert("RGB")


def fit_out(img):
    """PIL image (or RGB array) -> 720x1280 uint8 RGB: fitted to 1280x2304 (Lanczos) and area-resized, so it is the
    same crop as fit_render() and the old app's output framing."""
    big = np.asarray(ImageOps.fit(_image(img), (2 * RENDER_W, 2 * RENDER_H), Image.LANCZOS))
    return cv2.resize(big, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)


def fit_render(img):
    """PIL image (or RGB array) -> 640x1152 uint8 RGB (ImageOps.fit, Lanczos): the plate cache key's framing."""
    return np.asarray(ImageOps.fit(_image(img), (RENDER_W, RENDER_H), Image.LANCZOS))


def _fit_frame(frame, size):
    """Center-crop a decoded frame to `size`'s aspect and area-resize it (as wan2.run._fit, prep_crop.py)."""
    width, height = size
    h, w = frame.shape[:2]
    if w * height > h * width:  # too wide
        c = round(h * width / height)
        frame = frame[:, (w - c) // 2 : (w - c) // 2 + c]
    else:
        c = round(w * height / width)
        frame = frame[(h - c) // 2 : (h - c) // 2 + c]
    return cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)


def resample_index(n, src_fps, fps=FPS):
    """Source frame numbers of a clip of `n` frames at `src_fps` played at `fps` (wan2.run.read_driving's rule)."""
    return np.minimum(np.round(np.arange(int(n / src_fps * fps)) * src_fps / fps).astype(int), n - 1)


def _probe(video_path):
    """(frame count, fps) of a video; the count is read by decoding when the container does not give it."""
    cap = cv2.VideoCapture(str(video_path))
    try:
        if not cap.isOpened():
            raise ValueError(f"Không đọc được video {video_path}")
        n, src_fps = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), cap.get(cv2.CAP_PROP_FPS)
        if n <= 0:
            n = 0
            while cap.grab():
                n += 1
    finally:
        cap.release()
    if n <= 0 or not src_fps or src_fps <= 0:
        raise ValueError(f"Video không có khung hình: {video_path}")
    return n, src_fps


def count_driver_frames(video_path, fps=FPS):
    """How many frames driver_frames() yields."""
    return len(resample_index(*_probe(video_path), fps))


def driver_frames(video_path, size=(RENDER_W, RENDER_H), fps=FPS):
    """RGB uint8 frames of the driving video resampled to `fps` (repeats or skips by resample_index) and center-fit to
    `size`, decoded one at a time. Always count_driver_frames() frames: a stream shorter than its header repeats its
    last frame."""
    n, src_fps = _probe(video_path)
    cap = cv2.VideoCapture(str(video_path))
    pos, fitted, ended = -1, None, False
    try:
        for i in resample_index(n, src_fps, fps):
            while pos < i and not ended:
                ok, read = cap.read()
                if not ok:
                    ended = True
                    break
                pos, frame, fitted = pos + 1, read, None
            if fitted is None:
                if pos < 0:
                    raise ValueError(f"Không đọc được khung hình nào: {video_path}")
                fitted = cv2.cvtColor(_fit_frame(frame, size), cv2.COLOR_BGR2RGB)
            yield fitted
    finally:
        cap.release()


def rvm_matting():
    """RVM on the GPU; Big-LaMa loads only if a LaMa plate is painted (Matting.lama)."""
    from wan2.matting import Matting

    return Matting()


def _extents(alpha):
    """(x0, y0, x1, y1) of alpha > 0.5, or None."""
    person = alpha[..., 0] > 0.5 if alpha.ndim == 3 else alpha > 0.5
    cols, rows = np.where(person.any(0))[0], np.where(person.any(1))[0]
    return (int(cols[0]), int(rows[0]), int(cols[-1]), int(rows[-1])) if len(cols) else None


def driver_box(matting, frames, cancelled=None):
    """The driver's motion box [x0, y0, x1, y1] (render coords): RVM's person (alpha > 0.5) in every frame (640x1152),
    each side's 1st/99th percentile over the clip. ValueError when no frame shows a person."""
    lo, hi = BOX_PERCENTILES
    boxes = []
    matting.reset()
    for i, frame in enumerate(frames):
        if cancelled is not None and i % 16 == 0 and cancelled():
            raise Cancelled
        box = _extents(matting(frame)[1])
        if box is not None:
            boxes.append(box)
    matting.reset()
    if not boxes:
        raise ValueError("Không tìm thấy người trong video mẫu")
    b = np.array(boxes, np.float64)
    return [float(np.percentile(b[:, 0], lo)), float(np.percentile(b[:, 1], lo)),
            float(np.percentile(b[:, 2], hi)), float(np.percentile(b[:, 3], hi))]


def reference_box(matting, ref720, person=None):
    """The reference's person box [x0, y0, x1, y1] (out px, alpha > 0.5 after SETTLE frames; only inside `person`,
    the job's person_box, when given), or None."""
    matting.reset()
    for _ in range(SETTLE):
        _, alpha = matting(ref720)
    matting.reset()
    box = _extents(limit(alpha, person))
    return list(box) if box is not None else None


def to_render(box):
    """An out-px box [x0, y0, x1, y1] in render coords."""
    sx, sy = RENDER_W / OUT_W, RENDER_H / OUT_H
    return [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy]


def _eyes(detector, rgb, region=None):
    kp = detector(rgb) if region is None else detector(rgb, region=region)
    if kp is None or (kp[list(EYES), 2] <= EYE_SCORE).any():
        return None
    return kp[EYES[0], :2], kp[EYES[1], :2]


def eye_similarity(detector, ref640, frames, person=None):
    """(s, tx, ty) with ref = s * drv + t (render coords) that lays the driver's eyes on the reference's (face_map.py's
    math): s from the eye distances, t from the eye midpoints, the driver's eyes averaged over `frames` (640x1152,
    give it the frames EYE_FRAMES; frames without both eyes are skipped). None when the reference or every frame lacks
    the eyes (dwpose.PoseDetector as `detector`). `person`: the job's person_box, the eyes looked for in the reference
    only on the person inside it (a mannequin's face is not hers)."""
    ref = _eyes(detector, ref640, box_px(person, (RENDER_W, RENDER_H)))
    if ref is None:
        return None
    seen = [e for e in (_eyes(detector, f) for f in frames) if e is not None]
    if not seen:
        return None
    dr, dl = np.mean([e[0] for e in seen], 0), np.mean([e[1] for e in seen], 0)
    rr, rl = ref
    apart = float(np.linalg.norm(dl - dr))
    if apart < 1:
        return None
    s = float(np.linalg.norm(rl - rr)) / apart
    t = (rr + rl) / 2 - s * (dr + dl) / 2
    return s, float(t[0]), float(t[1])


def person_similarity(drv_box, ref_box):
    """Fallback for eye_similarity (both boxes [x0, y0, x1, y1] in render coords): scaled by the box heights (bounded
    by PERSON_SCALE), the top centres laid on each other."""
    dx0, dy0, dx1, dy1 = drv_box
    rx0, ry0, rx1, ry1 = ref_box
    s = float(np.clip((ry1 - ry0) / max(dy1 - dy0, 1.0), *PERSON_SCALE))
    return s, (rx0 + rx1) / 2 - s * (dx0 + dx1) / 2, ry0 - s * dy0


def crop_box(s, tx, ty, drv_box, ref_box=None):
    """(x0, y0, W, H) out px, W and H multiples of 16: the driver's motion box mapped onto the reference with margins,
    joined with the reference's own person box (out px; outside the crop only the plate shows), centred and clamped
    to the frame (box_for2.py)."""
    dx0, dy0, dx1, dy1 = drv_box
    w = dx1 - dx0
    mx, top, bottom = BOX_MARGIN
    dx0, dx1, dy0, dy1 = dx0 - mx * w, dx1 + mx * w, dy0 - top, dy1 + bottom
    x0, x1 = max(0, (s * dx0 + tx) * OUT_W / RENDER_W), min(OUT_W, (s * dx1 + tx) * OUT_W / RENDER_W)
    y0, y1 = max(0, (s * dy0 + ty) * OUT_H / RENDER_H), min(OUT_H, (s * dy1 + ty) * OUT_H / RENDER_H)
    if ref_box is not None:
        r, m = ref_box, REF_MARGIN
        x0, y0 = min(x0, max(0, r[0] - m)), min(y0, max(0, r[1] - m))
        x1, y1 = max(x1, min(OUT_W, r[2] + m)), max(y1, min(OUT_H, r[3] + m))
    W = min(OUT_W, int(-(-(x1 - x0) // BLOCK) * BLOCK))
    H = min(OUT_H, int(-(-(y1 - y0) // BLOCK) * BLOCK))
    X0 = int(min(max(round((x0 + x1) / 2 - W / 2), 0), OUT_W - W))
    Y0 = int(min(max(round((y0 + y1) / 2 - H / 2), 0), OUT_H - H))
    return X0, Y0, W, H


def hide_arms(ref720, plate720, pose, from_size=(RENDER_W, RENDER_H)):
    """`ref720` with its forearms and hands where they are off its torso painted out with the plate (soft,
    matting.reference_hands(forearms=True)), for the image Wan-Animate-2 animates: from her spread arms it drew a
    second, ghost forearm where the driver's arm went elsewhere. `pose`: the reference's DWPose keypoints in a frame
    of `from_size` (default: detected on fit_render(), 640x1152), scaled here to 720x1280. Unchanged without such
    arms or pose."""
    from wan2.matting import reference_hands

    if pose is None:
        return ref720
    p = np.array(pose, np.float64, copy=True)
    p[:, 0] *= OUT_W / from_size[0]
    p[:, 1] *= OUT_H / from_size[1]
    hide = reference_hands(p, ref720.shape[:2], forearms=True)
    if hide is None:
        return ref720
    hide = hide * _outward(p, ref720.shape[:2])
    if hide.max() < 0.05:
        return ref720
    hide = hide[..., None]
    return (ref720 * (1 - hide) + plate720.astype(np.float32) * hide).round().clip(0, 255).astype(np.uint8)


def _outward(pose, shape):
    """HxW 0..1: only what lies farther out from her body's midline than her elbow, on each side (a spread arm
    presenting the products). Hands held in front of her body (E-King: forearms pointing inwards across his chest)
    were painted out too, the plate's white wall stood beside his ribs in what the model draws from, and it drew a
    white patch over his arm in every frame. Without both elbows: nothing (the old rule alone is unsafe)."""
    out = np.zeros(shape, np.float32)
    if (pose[[2, 5, 3, 6], 2] <= 0.3).any():
        return out
    mid = (pose[2, 0] + pose[5, 0]) / 2
    xs = np.arange(shape[1], dtype=np.float32)
    margin = OUTWARD_MARGIN * abs(pose[5, 0] - pose[2, 0])
    for elbow in (3, 6):
        ex = pose[elbow, 0]
        side = np.sign(ex - mid) or 1.0
        beyond = (xs - mid) * side - (abs(ex - mid) + margin)  # px past the elbow, outwards
        out = np.maximum(out, np.clip(beyond / OUTWARD_RAMP, 0, 1)[None, :] * (((xs - mid) * side) > 0)[None, :])
    return out


def _check_size(width, height):
    if width % BLOCK or height % BLOCK:
        raise ValueError(f"crop {width}x{height} is not a multiple of {BLOCK}")


def write_reference(path, ref720, box, size=None):
    """The reference's crop `box` (x0, y0, W, H out px) as a PNG, area-resized to `size` (W, H) when given (FULL_*)."""
    x0, y0, W, H = box
    crop = ref720[y0 : y0 + H, x0 : x0 + W]
    if size is not None and tuple(size) != (W, H):
        crop = cv2.resize(crop, tuple(size), interpolation=cv2.INTER_AREA)
    _check_size(crop.shape[1], crop.shape[0])
    Image.fromarray(crop).save(path)


def write_driver_segment(path, frames, box, s, tx, ty, size=None, fps=FPS):
    """Driver frames (640x1152 RGB) cut to `box` mapped back through ref = s * drv + t (prep_crop.py: an inverse
    affine warp, edges replicated), at `size` (default the box's W, H), as a near-lossless mp4 for ComfyUI's
    LoadVideo. Returns the frame count."""
    x0, y0, W, H = box
    width, height = size if size is not None else (W, H)
    _check_size(width, height)
    rx0, rx1 = x0 * RENDER_W / OUT_W, (x0 + W) * RENDER_W / OUT_W
    ry0, ry1 = y0 * RENDER_H / OUT_H, (y0 + H) * RENDER_H / OUT_H
    dx0, dx1, dy0, dy1 = (rx0 - tx) / s, (rx1 - tx) / s, (ry0 - ty) / s, (ry1 - ty) / s
    M = np.float32([[(dx1 - dx0) / width, 0, dx0], [0, (dy1 - dy0) / height, dy0]])  # out px -> driver render px
    import imageio

    n = 0
    writer = imageio.get_writer(str(path), fps=fps, codec="libx264", quality=None, pixelformat="yuv420p",
                                macro_block_size=BLOCK, output_params=["-crf", str(DRIVER_CRF)],
                                ffmpeg_log_level="error")
    try:
        for frame in frames:
            writer.append_data(cv2.warpAffine(frame, M, (width, height), flags=cv2.INTER_AREA | cv2.WARP_INVERSE_MAP,
                                              borderMode=cv2.BORDER_REPLICATE))
            n += 1
    finally:
        writer.close()
    return n


def make_plate(ref720, matting, raw=None, background=None, table_line=None, person=None):
    """The clean 720x1280 plate: an uploaded `background` fitted as is; else FireRed's `raw` picture (the cached
    640x1152 one) merged into the reference outside its person (plate.compose); else LaMa (Matting.plate). With
    `person` (the job's person_box) only the person inside it is painted out: the rest stays the reference's."""
    if background is not None:
        return fit_out(background)
    if raw is not None:
        from wan2 import plate

        if person is None:
            return plate.compose(ref720, fit_out(raw), matting)
        return plate.compose(ref720, fit_out(raw), matting, person=person)
    if person is None:
        return matting.plate(ref720, table_line=table_line)
    return matting.plate(ref720, table_line=table_line, person=person)


def _detail(gray, mask=None):
    """Mean absolute high-frequency detail of a float grey image (what sharpening and noise raise), over `mask`."""
    hf = np.abs(gray - cv2.GaussianBlur(gray, (0, 0), STEADY_SIGMA))
    return float(hf[mask].mean() if mask is not None else hf.mean())


def _regions(alpha, shape):
    """(person, background) bool HxW masks from an RVM alpha (HxW or HxWx1, 0..1); without one, or when either side
    is under STEADY_MIN_AREA of the frame, None (match the frame as a whole)."""
    if alpha is None:
        return None
    person = np.asarray(alpha, np.float32).reshape(shape) > 0.5
    return (person, ~person) if STEADY_MIN_AREA <= person.mean() <= 1 - STEADY_MIN_AREA else None


def _stats(pixels):
    """Lab mean and spread of Nx3 pixels."""
    return pixels.mean(0), pixels.std(0) + 1e-3


def _match(lab, cur, ref):
    """`lab` moved from the `cur` (mean, spread) to the `ref` one, within STEADY_GAIN and STEADY_SHIFT."""
    gain = np.clip(ref[1] / cur[1], *STEADY_GAIN)
    shift = np.clip(ref[0] - cur[0], -STEADY_SHIFT, STEADY_SHIFT)
    return (lab - cur[0]) * gain + cur[0] + shift


class Steady:
    """
    Keeps the frame each segment continues from (Wan-Animate-2's continue_motion) at the first segment's look: her
    fine detail no stronger than the anchor's, and her colour and the background's (Lab mean and spread, each on its
    own) the anchor's, within limits. Every segment starts from the previous one's last frame, and each pass through
    the model drew it a little crisper and shifted its colour: over a minute (24 segments, a full-body crop) the
    detail rose 58% steadily (4.3 -> 6.8), the skin of her arms went white and her edges and a mannequin's shirt
    beside her turned into coloured, crunchy noise from about 30s. Matched over the whole frame, the bright background
    hid her own drift (she still darkened ~1 L a segment), hence the two regions. Her colour is the reference's when
    `look` is given (the first segment already drew her ~4 L darker and ~5 a redder than the picture), her spread the
    first segment's (the picture's framing differs; matching it flattened her). `anchor`: the first segment's last
    frame (RGB uint8); `alpha`: its RVM alpha (None: the frame as a whole); `look`: the reference's Look.
    """

    def __init__(self, anchor, alpha=None, look=None):
        lab = cv2.cvtColor(anchor, cv2.COLOR_RGB2LAB).astype(np.float32)
        regions = _regions(alpha, lab.shape[:2])
        self.whole = _stats(lab.reshape(-1, 3))
        self.parts = None if regions is None else [_stats(lab[m]) for m in regions]
        if self.parts is not None and look is not None:
            self.parts[0] = (look.mean, self.parts[0][1])
        self.detail = _detail(lab[..., 0], None if regions is None else regions[0])

    def __call__(self, frame, alpha=None):
        """`frame` (RGB uint8, `alpha` its RVM alpha) at the anchor's detail and colour."""
        lab = cv2.cvtColor(frame, cv2.COLOR_RGB2LAB).astype(np.float32)
        regions = _regions(alpha, lab.shape[:2]) if self.parts is not None else None
        detail = _detail(lab[..., 0], None if regions is None else regions[0])
        if detail > self.detail:  # only ever softened back, never sharpened
            k = self.detail / detail
            for c in range(3):
                soft = cv2.GaussianBlur(lab[..., c], (0, 0), STEADY_SIGMA)
                lab[..., c] = soft + (lab[..., c] - soft) * k
        if regions is None:
            lab = _match(lab, _stats(lab.reshape(-1, 3)), self.whole)
        else:
            her, rest = (_match(lab, _stats(lab[m]), ref) for m, ref in zip(regions, self.parts))
            w = np.clip(np.asarray(alpha, np.float32).reshape(lab.shape[:2]), 0, 1)[..., None]
            lab = her * w + rest * (1 - w)
        return cv2.cvtColor(np.clip(lab, 0, 255).round().astype(np.uint8), cv2.COLOR_LAB2RGB)


class Look:
    """
    Her colour in the reference picture (Lab mean where RVM's alpha > 0.5), and the model's frames pulled to it: the
    difference is smoothed over frames (LOOK_EMA, so a pose showing more skin or more shirt does not flicker) and
    limited to LOOK_SHIFT. Wan-Animate-2 drew her darker and redder than the picture from the first segment on.
    """

    def __init__(self, ref_crop, alpha):
        lab = cv2.cvtColor(ref_crop, cv2.COLOR_RGB2LAB).astype(np.float32)
        person = np.asarray(alpha, np.float32).reshape(lab.shape[:2]) > 0.5
        if person.mean() < STEADY_MIN_AREA:
            raise ValueError("no person in the reference crop")
        self.mean, self.offset = lab[person].mean(0), None

    def __call__(self, frame, alpha):
        """`frame` (RGB uint8, `alpha` its RVM alpha) with her colour moved toward the reference's."""
        w = np.clip(np.asarray(alpha, np.float32).reshape(frame.shape[:2]), 0, 1)
        if (w > 0.5).mean() < STEADY_MIN_AREA:
            return frame
        lab = cv2.cvtColor(frame, cv2.COLOR_RGB2LAB).astype(np.float32)
        off = np.clip(self.mean - lab[w > 0.5].mean(0), -LOOK_SHIFT, LOOK_SHIFT)
        self.offset = off if self.offset is None else self.offset + (off - self.offset) * LOOK_EMA
        lab += self.offset * w[..., None]
        return cv2.cvtColor(np.clip(lab, 0, 255).round().astype(np.uint8), cv2.COLOR_LAB2RGB)


def reference_look(matting, ref720, box, size=None, person=None):
    """The Look of the reference's crop `box` (x0, y0, W, H out px; area-resized to `size` like write_reference), or
    None without a person in it. `person`: the job's person_box (her colour only, not a mannequin's)."""
    matting.reset()
    for _ in range(SETTLE):
        _, alpha = matting(ref720)
    matting.reset()
    alpha = limit(alpha, person)
    x0, y0, W, H = box
    crop, alpha = ref720[y0 : y0 + H, x0 : x0 + W], alpha[y0 : y0 + H, x0 : x0 + W, 0]
    if size is not None and tuple(size) != (W, H):
        crop = cv2.resize(crop, tuple(size), interpolation=cv2.INTER_AREA)
        alpha = cv2.resize(alpha, tuple(size), interpolation=cv2.INTER_AREA)
    try:
        return Look(crop, alpha)
    except ValueError:
        return None


def upscale(frame):
    """A keep_background=False frame (FULL_W x FULL_H) at 720x1280, Lanczos."""
    return cv2.resize(frame, (OUT_W, OUT_H), interpolation=cv2.INTER_LANCZOS4)


def _front(person, table_row):
    """HxW bool: what stands in front of her in the reference: the table rows (from `table_row` down, the whole
    width) and, in the columns where her body goes down to the table, what is under her lower edge (a mirror or a
    box standing before her). Not under her spread arms: every column's "below her lower edge" (matting's
    _person_front) took the wall under her arms too (up to the elbows, beside her shoulders), and the reference's
    wall was pasted over every hand that went there (ACROS: the presenting hand cut off; E-King: his lowered hands).
    Without a table row: her lowest columns stand for it."""
    from wan2.matting import _person_front

    below = _person_front(person, FRONT_MARGIN)
    cols = np.where(person.any(axis=0))[0]
    if not below.any() or len(cols) == 0:
        return below
    bottom = np.full(person.shape[1], -1)
    bottom[cols] = person.shape[0] - 1 - np.argmax(person[::-1, cols], axis=0)
    low = table_row if table_row is not None else int(bottom[cols].max())
    body = (bottom >= low - FRONT_GAP).astype(np.uint8)[None, :]  # her body reaches the table there
    # Columns between them too (a mirror or a box before her body ends her edge higher up), then a little wider.
    body = cv2.morphologyEx(body, cv2.MORPH_CLOSE, np.ones((1, 2 * FRONT_FILL + 1), np.uint8))
    body = cv2.dilate(body, np.ones((1, 2 * FRONT_SPREAD + 1), np.uint8))[0].astype(bool)
    front = below & body[None, :]
    if table_row is not None:
        front[table_row + FRONT_MARGIN :] = True
    return front


class Compositor:
    """Wan-Animate-2's crops put back on the plate (compose_crop.py, SOLID): RVM's person made solid (partial alpha
    ramped up, holes inside the silhouette closed), her body just above the table held solid whatever RVM sees, and
    what stands in front of her in the reference (below her lower edge; with `table_line` also every row from it down)
    kept on top. RVM lost a white shirt in front of a white chair: the plate showed through her without the ramp.
    The front layer shows the reference's own pixels: where the plate is the reference (outside the widened person
    mask) that is the prototype exactly, and with `table_line` the table and what rests on it stay as drawn."""

    def __init__(self, plate, ref720, box, matting, table_line=None, person_box=None):
        from wan2.matting import _person_front, _person_shape, _table_row

        self.matting, self.box = matting, tuple(box)
        x0, y0, W, H = self.box
        self.crop = np.s_[y0 : y0 + H, x0 : x0 + W]
        matting.reset()
        for _ in range(SETTLE):
            _, alpha = matting(ref720)
        matting.reset()
        whole = alpha[..., 0]
        alpha = limit(whole, person_box)
        # With person_box: the figures RVM sees outside it (mannequin, statue, passer-by) stay the reference's in
        # every frame, even where the model drew them again inside its crop.
        others = (whole > 0.5) & (box_mask(person_box, whole.shape) == 0) if person_box is not None else None
        if others is not None and others.any():
            others = cv2.dilate(others.astype(np.uint8), cv2.getStructuringElement(
                cv2.MORPH_ELLIPSE, (2 * OTHERS_GROW + 1, 2 * OTHERS_GROW + 1))).astype(np.float32)
            others = cv2.GaussianBlur(others, (0, 0), FRONT_FEATHER)
        else:
            others = None
        person = alpha > 0.5
        row = _table_row(person, table_line)
        front = _front(person, row)
        if table_line:
            front |= np.arange(OUT_H)[:, None] >= round(table_line * OUT_H)
        front = cv2.GaussianBlur(front.astype(np.float32), (0, 0), FRONT_FEATHER)
        if others is not None:
            front = np.maximum(front, others)
        shape = _person_shape(ref720, plate, alpha)
        lower = np.zeros_like(shape)
        if row is not None:
            lower[max(row - LOWER_BAND, 0) : row + 2] = shape[max(row - LOWER_BAND, 0) : row + 2]
        lower = cv2.GaussianBlur((lower > 0.5).astype(np.float32), (0, 0), 2)
        base = plate.astype(np.float32) * (1 - front[..., None]) + ref720.astype(np.float32) * front[..., None]
        self.out = base.round().clip(0, 255).astype(np.uint8)  # outside the crop
        self.base, self.front, self.lower = base[self.crop], front[self.crop], lower[self.crop]
        self.close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (SOLID_CLOSE, SOLID_CLOSE))

    def frame(self, crop_rgb, look=None):
        """The model's next crop (W x H RGB uint8, frames in order: RVM is recurrent) -> the 720x1280 RGB frame;
        her colour pulled to the reference's by `look` (a Look) when given."""
        _, _, W, H = self.box
        if crop_rgb.shape[:2] != (H, W):
            raise ValueError(f"model frame {crop_rgb.shape[1]}x{crop_rgb.shape[0]} is not the crop {W}x{H}")
        _, a = self.matting(crop_rgb)
        a = a[..., 0]
        if look is not None:
            crop_rgb = look(crop_rgb, a)
        solid = np.clip((a - SOLID_RAMP[0]) / SOLID_RAMP[1], 0, 1)
        core = cv2.morphologyEx((a > SOLID_CORE).astype(np.uint8), cv2.MORPH_CLOSE, self.close)
        solid = np.maximum(solid, cv2.GaussianBlur(core.astype(np.float32), (0, 0), SOLID_FEATHER))
        solid = np.maximum(solid, self.lower)
        a = (solid * (1 - self.front))[..., None]
        out = self.out.copy()
        out[self.crop] = (crop_rgb * a + self.base * (1 - a)).round().clip(0, 255).astype(np.uint8)
        return out


def write_video(frames, out_path, fps=FPS):
    """720x1280 RGB frames as the app's H.264 output (BT.709 tagged, no B-frames, one keyframe). Returns the count."""
    import imageio

    n = 0
    writer = imageio.get_writer(str(out_path), fps=fps, quality=8, macro_block_size=8, output_params=OUTPUT_PARAMS,
                                ffmpeg_log_level="error")
    try:
        for frame in frames:
            writer.append_data(frame)
            n += 1
    finally:
        writer.close()
    return n
