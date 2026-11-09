"""
RVM person matting for the wan2 engine (Robust Video Matting: temporally stable alpha) and the LaMa fallback plate:
wan2.crop mattes the reference and every model crop with it, and paints the person out of the reference with LaMa
when there is no FireRed picture.
"""

import os

import cv2
import numpy as np
import torch

from wan2 import config

HUB_DIR = os.path.join(config.CKPT_DIR, "rvm/hub")  # torch.hub cache: RVM code + rvm_resnet50.pth
# RVM's internal resolution. At 0.25 it lost outstretched arms against a warm pink wall (they came out
# half-transparent); 0.5+ keeps them.
DOWNSAMPLE = 0.75
# Big-LaMa (TorchScript, as used by IOPaint) paints the backdrop behind the person: shelves, panels and light strips
# continue with detail. TELEA/row interpolation left smooth blobs that showed wherever the person moved away.
LAMA = os.path.join(config.CKPT_DIR, "lama/big-lama.pt")
HEAD_DIFF = 20  # _person_shape: Lab distance from the clean background that counts as the person
POSE_SCORE = 0.3  # DWPose keypoint score threshold
HIDE_HANDS = (0.15, 0.05)  # reference_hands: room around the reference's hand points, and kept off its torso (x the
#   shoulder width)
HIDE_FOREARM = (0.4, 0.35, 0.05)  # reference_hands(forearms=True): the forearm painted out from this far along it
#   (elbow 0, wrist 1), this thick and grown by this (x the shoulder width), see its docstring


class Matting:
    def __init__(self):
        torch.hub.set_dir(HUB_DIR)
        code = os.path.join(HUB_DIR, "PeterL1n_RobustVideoMatting_master")
        self.model = torch.hub.load(code, "resnet50", source="local").eval().cuda()
        self._lama = None  # Big-LaMa: loaded on the first plate() that inpaints (most renders use a FireRed plate)
        self.reset()

    @property
    def lama(self):
        """Big-LaMa (TorchScript, on the CPU; on the GPU only while painting a plate), loaded on first use."""
        if getattr(self, "_lama", None) is None:  # getattr: scripts build a Matting with object.__new__
            self._lama = torch.jit.load(LAMA, map_location="cpu").eval()
        return self._lama

    def reset(self):
        self.rec = [None] * 4  # recurrent state: one video at a time, frames in order

    @torch.no_grad()
    def __call__(self, frame):
        """uint8 RGB frame -> (foreground uint8 RGB, alpha float32 HxWx1), continuing the current video."""
        x = torch.from_numpy(frame).cuda().permute(2, 0, 1)[None].float() / 255
        fgr, pha, *self.rec = self.model(x, *self.rec, downsample_ratio=DOWNSAMPLE)
        fgr = (fgr[0].permute(1, 2, 0).clamp(0, 1) * 255).round().byte().cpu().numpy()
        return fgr, pha[0].permute(1, 2, 0).float().cpu().numpy()

    @torch.no_grad()
    def plate(self, reference, table_line=None, background=None):
        """The reference with the person painted out by LaMa (the fallback plate when there is no FireRed picture), or
        `background` (the same scene without the person, same size as `reference`) as it is. `table_line` is unused
        (kept for callers)."""
        if background is not None:
            return background
        self.reset()
        for _ in range(6):  # let the recurrent state settle on the still image
            _, alpha = self(reference)
        self.reset()
        # A wide margin around the matte: a tight one leaves a skin/hair halo for the inpainting to continue.
        mask = (alpha[..., 0] > 0.02).astype(np.uint8)
        mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (45, 45)))
        return _match_surroundings(self._inpaint(reference, mask), reference, mask.astype(bool))

    @torch.no_grad()
    def _inpaint(self, image, mask):
        """uint8 RGB image, uint8 0/1 mask -> uint8 RGB with the masked pixels painted by LaMa."""
        height, width = mask.shape
        pad = lambda n: (-n) % 8  # noqa: E731  (LaMa needs multiples of 8)
        x = torch.from_numpy(image).permute(2, 0, 1)[None].float().div(255)
        m = torch.from_numpy(mask)[None, None].float()
        x = torch.nn.functional.pad(x, (0, pad(width), 0, pad(height)), mode="reflect").cuda()
        m = torch.nn.functional.pad(m, (0, pad(width), 0, pad(height)), mode="reflect").cuda()
        self.lama.cuda()
        try:
            out = self.lama(x, m)[0, :, :height, :width]
        finally:
            self.lama.cpu()
            torch.cuda.empty_cache()
        out = (out.permute(1, 2, 0).clamp(0, 1) * 255).round().byte().cpu().numpy()
        keep = mask[..., None] == 0  # pixels outside the mask stay exactly the reference's
        return np.where(keep, image, out)


def _table_row(person, table_line=None):
    """The row where the table starts under the person in the reference (the composite keeps the table from there down
    in front of her, wan2.crop.Compositor): `table_line` when set, else the lowest flat run of her
    lower edge (her body cut by the table). Not the median edge: with her arms spread, most columns end at the arms
    (row 685 of 1152 where the counter starts at 746), and the known "table" then covered her waist and the model
    erased it (a green blur in its place). None without a table under her, or when the rows below the found line
    still hold more than 1% of her (hands resting on the table, a slanted table): nothing is given then."""
    height = person.shape[0]
    if table_line:
        return round(table_line * height)
    below = _person_front(person, 2)
    if not below.any():
        return None
    hem = np.where(below.any(axis=0), below.argmax(axis=0), -1)
    sits = np.array([h for x, h in enumerate(hem) if h > 12 and person[h - 12 : h - 2, x].mean() > 0.5])
    if len(sits) < 20:
        return None
    low = np.percentile(sits, 90)
    flat = sits[np.abs(sits - low) <= 3]
    if len(flat) < 20:
        return None
    row = int(np.median(flat))
    if person[row + 2 :].sum() > 0.01 * person.sum():
        return None
    return row


def _person_front(person, margin):
    """Below the person's lower edge in every column (carried to the sides, median-smoothed), as an HxW bool mask;
    empty when she reaches the bottom of the frame."""
    from scipy.ndimage import median_filter

    height, width = person.shape
    cols = np.where(person.any(axis=0))[0]
    if len(cols) == 0:
        return np.zeros((height, width), bool)
    bottom = np.empty(width)
    bottom[cols] = height - 1 - np.argmax(person[::-1, cols], axis=0)
    bottom[: cols[0]], bottom[cols[-1] + 1 :] = bottom[cols[0]], bottom[cols[-1]]
    inner = np.interp(np.arange(width), cols, bottom[cols])  # fill gaps between person columns
    bottom = median_filter(inner, size=31, mode="nearest")
    if np.median(bottom[cols]) >= height - 1 - margin:
        return np.zeros((height, width), bool)
    return (np.arange(height)[:, None] > bottom[None, :] + margin) & ~person


def _match_surroundings(plate, reference, hole, sigma=24):
    """`plate` with the large-scale colour of `hole` replaced by the background around it, carried inwards by a
    pull-push fill (coarser and coarser averages of the known pixels until the hole is covered, then back up); LaMa's
    finer detail stays. On a green screen LaMa painted the hole a greyer, bluer green with a dark ghost of the person
    in it (L -5, a +6, b -8 against the backdrop), and that showed as a washed-out halo around the person wherever
    they moved."""
    around = _pull_push(reference.astype(np.float32), (~hole).astype(np.float32))
    blur = lambda x: cv2.GaussianBlur(x, (0, 0), sigma)  # noqa: E731
    shift = blur(around) - blur(plate.astype(np.float32))
    fade = cv2.GaussianBlur(hole.astype(np.float32), (0, 0), 8)[..., None]  # no seam at the hole's edge
    return np.clip(plate + shift * fade, 0, 255).round().astype(np.uint8)


def _pull_push(image, weight):
    """`image` (HxWx3 float) with the pixels of zero `weight` filled from their known surroundings."""
    if weight.min() > 0 or min(weight.shape) < 4:
        return image
    small = (weight.shape[1] // 2, weight.shape[0] // 2)
    w = cv2.resize(weight, small, interpolation=cv2.INTER_AREA)
    coarse = cv2.resize(image * weight[..., None], small, interpolation=cv2.INTER_AREA) / np.maximum(w, 1e-6)[..., None]
    coarse = _pull_push(coarse, (w > 0).astype(np.float32))
    up = cv2.resize(coarse, (weight.shape[1], weight.shape[0]), interpolation=cv2.INTER_LINEAR)
    return np.where(weight[..., None] > 0, image, up)


def _person_shape(reference, background, alpha):
    """Where `reference` is not `background` (Lab distance over a 5px mean above HEAD_DIFF, small specks opened away)
    or RVM's reference alpha is solid: the person with every part RVM missed. HxW float32."""
    lab = lambda x: cv2.cvtColor(x, cv2.COLOR_RGB2LAB).astype(np.float32) * [100 / 255, 1, 1]  # noqa: E731
    differs = cv2.blur(np.linalg.norm(lab(reference) - lab(background), axis=-1), (5, 5)) > HEAD_DIFF
    shape = (differs | (alpha > 0.9)).astype(np.uint8)
    return cv2.morphologyEx(shape, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8)).astype(np.float32)


def _hull(points, shape):
    """uint8 HxW mask of the convex hull of `points` (N, 2)."""
    mask = np.zeros(shape, np.uint8)
    cv2.fillPoly(mask, [cv2.convexHull(points.astype(np.int32))], 1)
    return mask


def reference_hands(pose, shape, forearms=False):
    """Soft HxW float32 map of the reference's hands where they are off its torso (keypoints `pose`, the reference's
    own): each hand's points grown by HIDE_HANDS[0] x the shoulder width, minus the torso (shoulders to hips) grown by
    HIDE_HANDS[1]; None without shoulders or such hands. Over the torso a hand stays: what is behind it is unknown.
    `forearms`: the forearms too, from HIDE_FOREARM[0] of the way along them on (a flat cut, grown a little): the
    reference's spread arms, painted out of what the video model draws from (wan2.crop.hide_arms). Not the elbow: with the forearm painted out from the elbow (and the hands' room around it) her
    elbow was gone from what the model draws from, and from the second chunk on it drew her elbow, held at that place,
    running on into the skin-pink ledge behind it as a pointed wedge, ~60px past the joint (hyhy, 10s clip, 4.2-10s)."""
    if (pose[[2, 5], 2] <= POSE_SCORE).any():
        return None
    width = max(float(np.linalg.norm(pose[2, :2] - pose[5, :2])), 8.0)
    zone, fore = np.zeros(shape, np.uint8), np.zeros(shape, np.uint8)
    for wrist, hand in ((4, np.r_[113:134]), (7, np.r_[92:113])):
        fingers = pose[hand][pose[hand, 2] > POSE_SCORE, :2]
        if len(fingers) >= 3:
            zone |= _hull(fingers, shape)
        elbow = wrist - 1
        if forearms and (pose[[elbow, wrist], 2] > POSE_SCORE).all():  # the forearm too, where off the torso
            a, b = pose[elbow, :2], pose[wrist, :2]
            a = a + HIDE_FOREARM[0] * (b - a)
            side = np.array([a[1] - b[1], b[0] - a[0]]) / max(float(np.linalg.norm(b - a)), 1e-6)
            side *= HIDE_FOREARM[1] * width / 2
            cv2.fillPoly(fore, [np.round([a + side, b + side, b - side, a - side]).astype(np.int32)], 1)
            if len(fingers) < 3:  # the hand somewhere past the wrist
                cv2.circle(zone, tuple(int(v) for v in b), 1, 1, -1)
    if not zone.any() and not fore.any():
        return None
    grow = int(HIDE_HANDS[0] * width)
    zone = cv2.dilate(zone, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1,) * 2))
    grow = int(HIDE_FOREARM[2] * width)
    zone |= cv2.dilate(fore, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1,) * 2))
    body = [pose[2, :2], pose[5, :2]] + [pose[i, :2] for i in (8, 11) if pose[i, 2] > POSE_SCORE]
    if len(body) == 2:
        body += [pose[2, :2] + (0, 1.6 * width), pose[5, :2] + (0, 1.6 * width)]
    grow = int(HIDE_HANDS[1] * width)
    torso = cv2.dilate(_hull(np.array(body), shape), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1,) * 2))
    zone &= 1 - torso
    if not zone.any():
        return None
    return cv2.GaussianBlur(zone.astype(np.float32), (0, 0), 3)
