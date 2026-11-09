"""
Face identity lock for Wan2 output: put the reference image's face back on every frame.

Wan2 renders at 640×1152, where a presenter's face is ~90-110 px wide: too small for the 5B model to keep the
person's features, and each 121-frame chunk redraws the face a little differently (wider cheeks, glossy skin,
redder lips, a half-closed eye). This pass replaces the face's identity with the reference's while keeping what the
model drew for it: head pose, expression, mouth and eye movement, and the scene's light.

Per video (runs in the app's main venv: insightface + onnxruntime-gpu + GFPGAN, ~60-90 ms a frame on an RTX 3090):
  1. detect the main face in every frame (insightface buffalo_l: SCRFD det_10g + 5 key points);
  2. smooth the key points over time (centred Gaussian, gaps bridged) so the swapped face does not shake;
  3. swap identity with inswapper_128 (InsightFace; NON-COMMERCIAL licence) using the reference face's embedding;
  4. match the swapped face's colour to the frame's own face (Lab mean/std) so it keeps the scene's lighting;
  5. paste back with a fixed soft elliptical mask in the aligned face space (stable from frame to frame,
     unlike inswapper's own per-frame difference mask, which flickers);
  6. restore detail with GFPGAN v1.4 blended at `restore` (the 128 px swap is soft at 720×1280);
  7. give lips, lids and skin grain back their look in the frame (`_like_raw`, ~10 ms on the CPU): inswapper and
     GFPGAN put their own make-up on every face (rosy lips -> dark crimson with a hard outline, -12..-17 L; darker
     lids; airbrushed skin), while the frame's lips already have the reference's colour (wan2.facelock.FeatureLock)
     and its skin has the render's grain. Only colour, brightness and fine grain move, the shapes stay the swap's and
     so does the identity (ArcFace to the reference -0.007 and -0.012 on two 4 s clips, of the swap's +0.4..+0.5;
     pasting the frame's own lips back instead cost -0.08, its grain on eyes, nose and mouth too -0.17). The eye
     openings stay as the swap drew them (EYE_OPENING).
Frames are decoded and encoded through ffmpeg with explicit BT.709, as wan2 writes them, so colours do not shift.

  python -m wan2.faceswap ref.png in.mp4 out.mp4 [--restore 0.5]   (app root, main venv)
"""

import argparse
import json
import os
import subprocess
import time

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CKPT = os.environ.get("WAN2_CKPT_DIR") or os.path.join(ROOT, "checkpoints/wan2")
SWAPPER = os.path.join(CKPT, "faceswap/inswapper_128.onnx")
INSIGHTFACE_ROOT = os.path.join(ROOT, "checkpoints/auxiliary")  # models/buffalo_l (shipped with LatentSync)
GFPGAN = os.path.join(ROOT, "gfpgan/weights/GFPGANv1.4.pth")
# accurate_rnd: swscale's default rounding truncates, the decode + encode here darkened the whole frame ~1.8 levels.
COLOR_IN = "scale=in_color_matrix=bt709:in_range=tv:flags=accurate_rnd+full_chroma_int"
COLOR_OUT = ["-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int", "-colorspace", "bt709",
             "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
KPS_SIGMA = 1.5  # frames: removes detector jitter, keeps head moves faster than ~0.1s
MASK_CENTRE = (0.5, 0.52)  # paste mask: an ellipse in the aligned 128 px crop (cheek to cheek, brow to chin)
MASK_SCALE = (0.36, 0.40)  # its half-axes; with the feather it stays inside the crop: touching the crop's edge
#                            blended the warp's black border in (a thin dark line under the chin)
MASK_FEATHER = 6  # px (aligned space) of the mask's soft edge
MASK_MARGIN = 5  # px at the crop's border where the mask is forced to 0
# Feature areas in the aligned crop, as fractions of its size: the 5 key points sit on the ArcFace template there
# (eyes at (0.362, 0.404) and (0.637, 0.402), nose tip (0.5, 0.56), mouth corners at y 0.72), so fixed ellipses
# follow the face without a landmark model.
EYES = ((0.362, 0.404), (0.637, 0.402))
EYE_AREA = (0.10, 0.065)  # half-axes: the eye with its lids, liner and the shadow around it
EYE_OPENING = (0.07, 0.035)  # half-axes: between the lids, left as the swap drew it. The frame's own eyes are often
#                               broken (speckles, streaked irises, shut where the swap opened them): their light made
#                               the swap's irises milky and blotched and painted ghost lids on blinks
LIPS = (0.5, 0.73)  # the lips' area: centre (a little under the corners: the lower lip is the larger)
LIPS_AREA = (0.17, 0.12)  # its half-axes: both lips with the mouth half open
LIPS_SPLIT = 0.72  # the mouth corners' line: upper and lower lip are matched apart (the swap darkens the upper one
#                    more: it needed +18..+28 L, the lower one +13..+20; one shift for both left a dark upper lip)
FEATURE_FEATHER = (2.5, 1.5, 3.0)  # px (aligned space at 128) of the soft edge: areas, eye openings, NO_GRAIN
# Skin grain is taken from the frame in GRAIN_AREA except near these (eyes with brows, nose, mouth): there the
# frame's fine detail is the frame's own face (its grain over the whole face cost 0.17 ArcFace).
NO_GRAIN = (((0.362, 0.364), (0.14, 0.12)), ((0.637, 0.362), (0.14, 0.12)), ((0.5, 0.56), (0.09, 0.08)),
            ((0.5, 0.73), (0.20, 0.15)))
LIP_RED = (4.0, 10.0)  # a pixel in the lips' area is lip when its a (OpenCV Lab) is this much above the skin's
#                        median, fully at the second value (teeth, the mouth's inside and skin are not)
LIP_SHIFT = (30.0, 10.0)  # largest move of a lip's mean L / a and b towards the frame's (measured: up to +28 L)
# How far a lip's shift is trusted, faded in between the two values so nothing jumps from frame to frame:
LIP_SEEN = (0.4, 0.8)  # the frame's lip (summed weights) as a share of the swap's (clean frames 1.0..1.5; a hand
#                        over the mouth leaves a sliver, 0..0.17, darker than the lip: it made the lip darker)
LIP_MIN = (0.04, 0.10)  # the smaller of the two as a share of the lip's area (clean 0.2..0.5): mouth hidden, profile
LID_SHIFT = (12.0, 6.0)  # largest move of an eye's lids' mean L (brighter only) / a and b towards the frame's
GRAIN_SIGMA = 1.0  # px (aligned space, ~1.3 px on a 720p presenter): finer detail than this is the frame's
GRAIN_AREA = (0.30, 0.34)  # half-axes (centre MASK_CENTRE) of the skin whose grain is the frame's: inside the paste
#                             mask, off the face's outline (the frame's outline there cost as much ArcFace as the grain)


def available():
    return all(os.path.isfile(p) for p in (SWAPPER, GFPGAN)) and os.path.isdir(os.path.join(INSIGHTFACE_ROOT,
                                                                                          "models/buffalo_l"))


class FaceSwapper:
    def __init__(self, restore=0.5):
        import insightface
        from insightface.app import FaceAnalysis

        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        self.app = FaceAnalysis(name="buffalo_l", root=INSIGHTFACE_ROOT, providers=providers,
                                allowed_modules=["detection", "recognition"])
        self.app.prepare(ctx_id=0, det_size=(640, 640))
        self.swapper = insightface.model_zoo.get_model(SWAPPER, providers=providers)
        self.restore = float(restore)
        self.restorer = None
        if self.restore > 0:
            from gfpgan import GFPGANer

            self.restorer = GFPGANer(model_path=GFPGAN, upscale=1, arch="clean", channel_multiplier=2,
                                     bg_upsampler=None)
        self.mask = _paste_mask(self.swapper.input_size[0])
        self.features = _feature_masks(self.swapper.input_size[0])

    def main_face(self, bgr, previous=None):
        """The biggest face (or the one nearest `previous`'s centre), or None."""
        faces = self.app.get(bgr)
        if not faces:
            return None
        if previous is not None:
            centre = previous.mean(axis=0)
            return min(faces, key=lambda f: np.linalg.norm(f.kps.mean(axis=0) - centre))
        return max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))

    def source(self, bgr):
        face = self.main_face(bgr)
        if face is None:
            raise ValueError("Không tìm thấy khuôn mặt trong ảnh nhân vật để ghép mặt")
        return face

    def swap(self, bgr, kps, source):
        """`bgr` with the face at key points `kps` (5×2) given `source`'s identity. Works on a region around the
        face only: warping and blending whole 720×1280 frames cost ~0.5s a frame on the CPU."""
        kps = np.asarray(kps, np.float32)
        h, w = bgr.shape[:2]
        size = float(np.linalg.norm(kps[0] - kps[1])) * 4.0 + 64  # eye distance -> generous face-and-hair box
        cx, cy = kps.mean(axis=0)
        x0, y0 = max(int(cx - size), 0), max(int(cy - size), 0)
        x1, y1 = min(int(cx + size), w), min(int(cy + size), h)
        out = bgr.copy()
        out[y0:y1, x0:x1] = self._swap_region(np.ascontiguousarray(bgr[y0:y1, x0:x1]), kps - (x0, y0), source)
        return out

    def _swap_region(self, bgr, kps, source):
        from insightface.utils import face_align

        size = self.swapper.input_size[0]
        aligned, M = face_align.norm_crop2(bgr, kps, size)
        blob = cv2.dnn.blobFromImage(aligned, 1.0 / self.swapper.input_std, (size, size),
                                     (self.swapper.input_mean,) * 3, swapRB=True)
        latent = source.normed_embedding.reshape((1, -1)) @ self.swapper.emap
        latent /= np.linalg.norm(latent)
        pred = self.swapper.session.run(self.swapper.output_names,
                                        {self.swapper.input_names[0]: blob, self.swapper.input_names[1]: latent})[0]
        fake = np.clip(255 * pred.transpose((0, 2, 3, 1))[0], 0, 255).astype(np.uint8)[:, :, ::-1]
        fake = _match_colour(fake, aligned, self.mask)
        IM = cv2.invertAffineTransform(M)
        h, w = bgr.shape[:2]
        warped = cv2.warpAffine(fake, IM, (w, h), borderMode=cv2.BORDER_REPLICATE)
        alpha = cv2.warpAffine(self.mask, IM, (w, h), borderValue=0)[..., None]
        out = (warped.astype(np.float32) * alpha + bgr.astype(np.float32) * (1 - alpha)).round().astype(np.uint8)
        if self.restorer is not None:
            out = self._restore(out, kps, alpha)
        # After GFPGAN, so its make-up is undone too.
        return _like_raw_at(out, bgr, self.features, IM)

    def _restore(self, bgr, kps, alpha):
        """GFPGAN on the face at the (smoothed) key points `kps`, blended at self.restore inside the swap mask.
        GFPGANer.enhance() minus its own face detection: re-detecting every 720×1280 frame cost ~0.4s a frame
        and jittered the crop; insightface's 5 points are in the same order as facexlib's."""
        import torch
        from basicsr.utils import img2tensor, tensor2img
        from torchvision.transforms.functional import normalize

        helper = self.restorer.face_helper
        helper.clean_all()
        helper.read_image(bgr)
        helper.all_landmarks_5 = [np.asarray(kps, np.float32)]
        helper.align_warp_face()
        face = img2tensor(helper.cropped_faces[0] / 255.0, bgr2rgb=True, float32=True)
        normalize(face, (0.5, 0.5, 0.5), (0.5, 0.5, 0.5), inplace=True)
        with torch.no_grad():
            restored = self.restorer.gfpgan(face.unsqueeze(0).to(self.restorer.device), return_rgb=False,
                                            weight=0.5)[0]
        restored = tensor2img(restored.squeeze(0), rgb2bgr=True, min_max=(-1, 1)).astype("uint8")
        # Own inverse warp + the swap's own mask instead of facexlib's paste_faces_to_input_image(): its
        # face-parsing mask and 101-px blurs were half of the frame time, and the region is already masked.
        h, w = bgr.shape[:2]
        restored = cv2.warpAffine(restored, cv2.invertAffineTransform(helper.affine_matrices[0]), (w, h),
                                  flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        grown = cv2.GaussianBlur(np.clip(alpha[..., 0] * 1.4, 0, 1), (0, 0), 3)[..., None] * self.restore
        return (restored.astype(np.float32) * grown + bgr.astype(np.float32) * (1 - grown)).round().astype(np.uint8)


def _paste_mask(size):
    """Soft elliptical mask (size×size float32) in the aligned crop: the same for every frame (no flicker), and 0
    at the crop's border."""
    mask = np.zeros((size, size), np.float32)
    cv2.ellipse(mask, (int(size * MASK_CENTRE[0]), int(size * MASK_CENTRE[1])),
                (int(size * MASK_SCALE[0]), int(size * MASK_SCALE[1])), 0, 0, 360, 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), MASK_FEATHER)
    edge = np.zeros_like(mask)
    edge[MASK_MARGIN:-MASK_MARGIN, MASK_MARGIN:-MASK_MARGIN] = 1
    return mask * cv2.GaussianBlur(edge, (0, 0), 2)


def _match_colour(fake, target, mask):
    """`fake`'s colour moved to `target`'s (Lab mean/std inside `mask`): the swap keeps the frame's own lighting."""
    m = mask > 0.5
    if m.sum() < 50:
        return fake
    f = cv2.cvtColor(fake, cv2.COLOR_BGR2LAB).astype(np.float32)
    t = cv2.cvtColor(target, cv2.COLOR_BGR2LAB).astype(np.float32)
    fm, fs = f[m].mean(0), f[m].std(0) + 1e-3
    tm, ts = t[m].mean(0), t[m].std(0) + 1e-3
    scale = np.clip(ts / fs, 0.8, 1.25)  # keep the swap's contrast: only small std corrections
    out = (f - fm) * scale + tm
    return cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)


def _feature_masks(size):
    """Soft masks in the aligned crop (size×size×5 float32): upper and lower lip's area, each eye's lids (round the
    opening, which is left as the swap drew it) and the skin where the frame's grain is used (GRAIN_AREA away from
    eyes, brows, nose and mouth)."""
    areas, openings, near = (f * size / 128 for f in FEATURE_FEATHER)
    lips = _ellipses(size, [(LIPS, LIPS_AREA)], areas)
    upper = np.clip((LIPS_SPLIT * size - np.arange(size, dtype=np.float32)) / areas + 0.5, 0, 1)[:, None]
    opening = _ellipses(size, [(c, EYE_OPENING) for c in EYES], openings)
    lids = [_ellipses(size, [(c, EYE_AREA)], areas) * (1 - opening) for c in EYES]
    skin = _ellipses(size, [(MASK_CENTRE, GRAIN_AREA)], MASK_FEATHER * size / 128)
    skin *= 1 - np.clip(1.5 * _ellipses(size, NO_GRAIN, near), 0, 1)
    return np.dstack([lips * upper, lips * (1 - upper), *lids, skin])


def _ellipses(size, shapes, feather):
    """Filled ellipses ((centre, half-axes) as fractions of `size`), blurred by `feather` px."""
    mask = np.zeros((size, size), np.float32)
    for (cx, cy), (ax, ay) in shapes:
        cv2.ellipse(mask, (round(cx * size), round(cy * size)), (round(ax * size), round(ay * size)),
                    0, 0, 360, 1.0, -1)
    return cv2.GaussianBlur(mask, (0, 0), feather)


def _like_raw_at(swapped, raw, features, IM):
    """_like_raw() on the aligned crop's box of the image (the region around the face is mostly hair): `features`
    is _feature_masks() in the aligned crop, `IM` the aligned crop -> image transform."""
    size = features.shape[0]
    h, w = swapped.shape[:2]
    corners = cv2.transform(np.float32([[[0, 0], [size, 0], [0, size], [size, size]]]), IM)[0]
    x0, y0 = np.maximum(np.floor(corners.min(0)).astype(int), 0)
    x1, y1 = np.minimum(np.ceil(corners.max(0)).astype(int) + 1, (w, h))
    if x1 <= x0 or y1 <= y0:
        return swapped
    to_box = IM.astype(np.float32)
    to_box[:, 2] -= (x0, y0)
    masks = cv2.warpAffine(features, to_box, (int(x1 - x0), int(y1 - y0)), borderValue=0)
    scale = float(np.sqrt(abs(np.linalg.det(to_box[:, :2]))))  # image px per aligned px
    out = swapped.copy()
    out[y0:y1, x0:x1] = _like_raw(swapped[y0:y1, x0:x1], raw[y0:y1, x0:x1], masks, GRAIN_SIGMA * scale)
    return out


def _like_raw(swapped, raw, masks, sigma):
    """The swapped face's lips, lids and skin grain moved back to the frame's (`raw`: the same pixels before the
    swap). `masks`: _feature_masks() on this image; finer detail than `sigma` px is grain. Lips and lids move as a
    whole (mean shift: scaling their contrast too put a pale halo round the lips) and the grain is swapped on the
    skin only: the swap's shapes stay, and with them its identity."""
    upper, lower, lids_l, lids_r, skin = cv2.split(masks)
    skin_core = skin > 0.5
    if np.count_nonzero(skin_core) < 50:
        return swapped
    o, r = _lab(swapped), _lab(raw)
    skin_a = np.median(o[1][skin_core]), np.median(r[1][skin_core])
    for lip in (upper, lower):
        lip_o, lip_r = _lip_weights(o[1], lip, skin_a[0]), _lip_weights(r[1], lip, skin_a[1])
        trust = _lip_trust(float(lip_o.sum()), float(lip_r.sum()), float(lip.sum()))
        if trust > 0:
            for plane, shift in zip(o, _mean_shift(o, r, lip_o, lip_r, LIP_SHIFT)):
                plane += trust * shift * lip_o
    for lids in (lids_l, lids_r):  # apart: a hand or hair over one eye must not lighten the other's lids
        shift = _mean_shift(o, r, lids, lids, LID_SHIFT)
        shift[0] = max(shift[0], 0)  # the swap's darker liner and shadow made the eyes look smaller: never darker
        for plane, s in zip(o, shift):
            plane += lids * s
    o[0] += skin * (_fine(r[0], sigma) - _fine(o[0], sigma))
    out = _bgr(o)
    away = masks.sum(axis=-1) < 0.01  # moved < 0.3 L there, less than the Lab round trip's own level of error
    out[away] = swapped[away]
    return out


def _lip_weights(a, area, skin_a):
    """How much each pixel of `area` is lip: its a (OpenCV Lab) above the skin's (`skin_a`) by LIP_RED."""
    return area * _smooth(a - skin_a, *LIP_RED)


def _lip_trust(wo, wr, area):
    """0..1, how far a lip's mean shift is trusted: `wo`, `wr` its lip weights summed in the swap and the frame,
    `area` its area's. A sliver of lip in the frame (hand, mic) is no sample of the lip's colour."""
    if min(wo, wr) <= 0:
        return 0.0
    return float(_smooth(wr / wo, *LIP_SEEN) * _smooth(min(wo, wr) / max(area, 1e-3), *LIP_MIN))


def _smooth(x, lo, hi):
    """0 below `lo`, 1 above `hi`, smooth (smoothstep) between."""
    t = np.clip((x - lo) / (hi - lo), 0, 1)
    return t * t * (3 - 2 * t)


def _mean_shift(o, r, wo, wr, limit):
    """Per Lab plane: the mean of `r` weighted by `wr` minus `o`'s by `wo`, within ±limit (L, then a and b)."""
    so, sr = float(wo.sum()), float(wr.sum())
    if so < 1e-3 or sr < 1e-3:
        return np.zeros(3, np.float32)
    shift = [float(wr.ravel() @ pr.ravel()) / sr - float(wo.ravel() @ po.ravel()) / so for po, pr in zip(o, r)]
    limit = np.float32([limit[0], limit[1], limit[1]])
    return np.clip(np.float32(shift), -limit, limit)


def _fine(x, sigma):
    return x - cv2.GaussianBlur(x, (0, 0), sigma)


def _lab(bgr):
    """[L, a, b] planes on OpenCV's 8-bit Lab scale (L 0..255, a and b around 128, as in _match_colour), unrounded."""
    L, a, b = cv2.split(cv2.cvtColor(bgr.astype(np.float32) / 255, cv2.COLOR_BGR2LAB))
    return [L * 2.55, a + 128, b + 128]


def _bgr(planes):
    L, a, b = planes
    bgr = cv2.cvtColor(cv2.merge([L / 2.55, a - 128, b - 128]), cv2.COLOR_LAB2BGR)
    return np.clip(bgr * 255, 0, 255).round().astype(np.uint8)


def _smooth_kps(kps, sigma=KPS_SIGMA):
    """Per-frame key points (list of 5×2 or None) -> smoothed, gaps of up to 15 frames bridged, longer gaps None."""
    n = len(kps)
    known = np.array([k is not None for k in kps])
    if not known.any():
        return kps
    idx = np.arange(n)
    arr = np.zeros((n, 5, 2), np.float32)
    for c in range(10):
        values = np.array([k.reshape(-1)[c] for k in kps if k is not None], np.float32)
        arr.reshape(n, -1)[:, c] = np.interp(idx, idx[known], values)
    radius = int(3 * sigma)
    weights = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    padded = np.concatenate([arr[:1].repeat(radius, 0), arr, arr[-1:].repeat(radius, 0)])
    smooth = np.stack([np.tensordot(weights / weights.sum(), padded[i:i + 2 * radius + 1], axes=(0, 0))
                       for i in range(n)])
    out = []
    last_seen = -999
    next_seen = [None] * n
    nxt = None
    for i in range(n - 1, -1, -1):
        if known[i]:
            nxt = i
        next_seen[i] = nxt
    for i in range(n):
        if known[i]:
            last_seen = i
        gap = min(i - last_seen, (next_seen[i] - i) if next_seen[i] is not None else 999)
        out.append(smooth[i] if gap <= 15 else None)
    return out


def _probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,r_frame_rate", "-of", "json", path],
                         capture_output=True, text=True, check=True)
    s = json.loads(out.stdout)["streams"][0]
    return int(s["width"]), int(s["height"]), s["r_frame_rate"]


def _frames(path):
    """BGR frames of `path`, streamed (a 90s clip would be ~7.5 GB held at once)."""
    w, h, _ = _probe(path)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", path, "-vf", COLOR_IN, "-f", "rawvideo",
                             "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            buf = proc.stdout.read(w * h * 3)
            if len(buf) < w * h * 3:
                break
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def swap_video(reference_path, in_path, out_path, restore=0.5, log=print, cancel=None):
    """Write `in_path` with the reference image's face identity to `out_path`. Returns stats (dict)."""
    tic = time.time()
    swapper = FaceSwapper(restore=restore)
    ref = cv2.imread(reference_path)
    if ref is None:
        raise ValueError(f"không đọc được ảnh nhân vật {reference_path}")
    source = swapper.source(ref)
    w, h, fps = _probe(in_path)
    # Pass 1: the main face's key points in every frame (smoothed over time before any swap).
    kps, previous = [], None
    for frame in _frames(in_path):
        face = swapper.main_face(frame, previous)
        kps.append(None if face is None else face.kps.astype(np.float32))
        previous = kps[-1] if kps[-1] is not None else previous
    if not kps:
        raise ValueError(f"không đọc được video {in_path}")
    log(f"faceswap: {len(kps)} frames, face in {sum(k is not None for k in kps)}")
    smooth = _smooth_kps(kps)
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}",
                            "-r", fps, "-i", "-", *COLOR_OUT, "-c:v", "libx264", "-preset", "medium", "-crf", "16",
                            "-bf", "0", "-x264-params", "keyint=9000:min-keyint=9000:scenecut=0",  # as wan2.run: a
                            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path],  # keyframe made the background tick
                           stdin=subprocess.PIPE)
    swapped = 0
    try:
        for i, (frame, k) in enumerate(zip(_frames(in_path), smooth)):
            if cancel is not None and i % 30 == 0 and cancel():
                raise InterruptedError("cancelled")
            if k is not None:
                frame = swapper.swap(frame, k, source)
                swapped += 1
            enc.stdin.write(np.ascontiguousarray(frame).tobytes())
            if i % 150 == 0:
                log(f"faceswap: {i}/{len(kps)}")
        enc.stdin.close()
        if enc.wait() != 0:
            raise RuntimeError("ffmpeg encode failed")
    except BaseException:
        enc.kill()
        if os.path.exists(out_path):
            os.remove(out_path)
        raise
    stats = {"frames": len(kps), "swapped": swapped, "missed": sum(k is None for k in kps),
             "seconds": round(time.time() - tic, 1)}
    log(f"faceswap: done {stats}")
    return stats


def identity_scores(reference_path, video_path, step=5):
    """ArcFace cosine similarity of the video's main face to the reference's, every `step` frames (evaluation)."""
    from insightface.app import FaceAnalysis

    app = FaceAnalysis(name="buffalo_l", root=INSIGHTFACE_ROOT, providers=["CUDAExecutionProvider"],
                       allowed_modules=["detection", "recognition"])
    app.prepare(ctx_id=0, det_size=(640, 640))
    pick = lambda faces: max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))  # noqa: E731
    ref = pick(app.get(cv2.imread(reference_path))).normed_embedding
    sims, embs = [], []
    for i, frame in enumerate(_frames(video_path)):
        if i % step:
            continue
        faces = app.get(frame)
        if faces:
            e = pick(faces).normed_embedding
            sims.append(float(e @ ref))
            embs.append(e)
    steady = [float(a @ b) for a, b in zip(embs, embs[1:])]
    return {"mean": round(float(np.mean(sims)), 3), "min": round(float(np.min(sims)), 3),
            "p10": round(float(np.percentile(sims, 10)), 3), "frame_to_frame": round(float(np.mean(steady)), 3),
            "n": len(sims)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("reference")
    ap.add_argument("video")
    ap.add_argument("out")
    ap.add_argument("--restore", type=float, default=0.5, help="GFPGAN blend 0..1 (0 = off)")
    ap.add_argument("--score", action="store_true", help="print identity scores before/after")
    a = ap.parse_args()
    swap_video(a.reference, a.video, a.out, restore=a.restore)
    if a.score:
        print("before", identity_scores(a.reference, a.video))
        print("after ", identity_scores(a.reference, a.out))


if __name__ == "__main__":
    main()
