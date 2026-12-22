"""Wan2 face lock (wan2/faceswap.py) and its wiring: smoothing, colour match, paste mask, lips/lids/grain back to
the frame's, the face_lock flag from the DB to render_job, and the best-effort fallback. The models themselves
(insightface, inswapper, GFPGAN) are not run here; the end-to-end check is on a real render (see
docs/WAN2_INTEGRATION_PLAN.md)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from core import database as db
import queue_worker
from tts import db as tts_db
from wan2 import faceswap as fs


class SmoothKpsTests(unittest.TestCase):
    def kps(self, x):
        return np.array([[x, 0], [x + 10, 0], [x + 5, 5], [x, 10], [x + 10, 10]], np.float32)

    def test_jitter_is_smoothed(self):
        noisy = [self.kps(100 + (3 if i % 2 else -3)) for i in range(30)]
        out = fs._smooth_kps(noisy)
        xs = np.array([k[0, 0] for k in out[5:25]])
        self.assertLess(xs.std(), 1.0)
        self.assertAlmostEqual(float(xs.mean()), 100, delta=0.5)

    def test_short_gaps_are_bridged_long_ones_left_empty(self):
        seq = [self.kps(100)] * 10 + [None] * 5 + [self.kps(110)] * 10 + [None] * 40 + [self.kps(120)] * 5
        out = fs._smooth_kps(seq)
        self.assertTrue(all(k is not None for k in out[10:15]))  # 5-frame gap: interpolated
        self.assertTrue(100 < out[12][0, 0] < 110)
        self.assertIsNone(out[45])  # middle of a 40-frame gap: no face to swap
        self.assertIsNotNone(out[-1])

    def test_no_face_anywhere(self):
        self.assertEqual(fs._smooth_kps([None, None]), [None, None])


class ColourAndMaskTests(unittest.TestCase):
    def test_colour_moves_to_the_target(self):
        mask = np.ones((32, 32), np.float32)
        fake = np.full((32, 32, 3), (60, 60, 200), np.uint8)
        target = np.full((32, 32, 3), (70, 80, 150), np.uint8)
        out = fs._match_colour(fake, target, mask)
        self.assertLess(np.abs(out.astype(int) - target.astype(int)).mean(), 6)

    def test_paste_mask_stays_inside_the_crop(self):
        # The crop border must carry no weight: the warped swap's border pixels drew a line under the chin.
        mask = fs._paste_mask(128)
        self.assertLess(max(mask[0].max(), mask[-1].max(), mask[:, 0].max(), mask[:, -1].max()), 0.02)
        self.assertGreater(mask[64, 64], 0.95)


SKIN, CRIMSON, ROSY = (170, 185, 225), (100, 85, 175), (120, 110, 200)  # BGR; lips: L 122 / 145 (measured 124 / 141)


def face(lips=CRIMSON, iris=(30, 30, 30)):
    """A 128 px aligned 'face': skin, lips and two eye openings where _feature_masks expects them."""
    img = np.zeros((128, 128, 3), np.uint8)
    img[:] = SKIN
    if lips is not None:
        cv2.ellipse(img, (64, 93), (16, 9), 0, 0, 360, lips, -1)
    for x in (46, 82):
        cv2.ellipse(img, (x, 52), (8, 4), 0, 0, 360, iris, -1)
    return img


def lab(img, mask):
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).reshape(-1, 3)[mask.reshape(-1)].astype(float).mean(0)


class LikeRawTests(unittest.TestCase):
    """The swapped face's lips, lids and skin grain moved back to the frame's (fs._like_raw)."""

    def setUp(self):
        self.masks = fs._feature_masks(128)
        self.lips = np.zeros((128, 128), bool)
        cv2.ellipse(self.lips.view(np.uint8), (64, 93), (13, 7), 0, 0, 360, 1, -1)

    def like_raw(self, swapped, raw):
        return fs._like_raw(swapped, raw, self.masks, fs.GRAIN_SIGMA)

    def test_masks_sit_on_the_aligned_face(self):
        upper, lower, lids_l, lids_r, skin = np.moveaxis(self.masks, -1, 0)
        self.assertGreater(upper[88, 64], 0.95)  # split at the mouth corners' line (y 92)
        self.assertGreater(lower[97, 64], 0.95)
        self.assertLess(upper[97, 64] + lower[88, 64], 0.05)
        for x, y, lids, other in ((46, 52, lids_l, lids_r), (82, 51, lids_r, lids_l)):
            self.assertLess(self.masks[y - 1:y + 2, x - 2:x + 3].sum(-1).max(), 0.02)  # the eye opening's middle
            self.assertGreater(lids[45, x], 0.5)
            self.assertLess(other[45, x], 0.01)
        for x, y in ((46, 52), (82, 52), (64, 72), (64, 93)):  # eyes, nose, mouth: the frame's detail is its identity
            self.assertLess(skin[y, x], 0.02)
        for x, y in ((38, 75), (90, 75)):  # cheeks
            self.assertGreater(skin[y, x], 0.9)
        self.assertGreater(skin[32, 64], 0.8)  # forehead
        self.assertLess(skin[:, :12].max(), 0.02)  # off the face's outline

    def test_same_frame_is_left_alone(self):
        img = face()
        np.testing.assert_allclose(self.like_raw(img, img), img, atol=1)

    def test_lips_take_the_frames_colour_without_a_halo(self):
        out = self.like_raw(face(CRIMSON), face(ROSY))
        np.testing.assert_allclose(lab(out, self.lips), lab(face(ROSY), self.lips), atol=4)
        ring = cv2.dilate(self.lips.view(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
        ring &= ~cv2.dilate(self.lips.view(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
        skin_L = lab(face(), self.masks[..., 4] > 0.9)[0]
        self.assertLess(lab(out, ring)[0], skin_L + 3)  # scaling the lips' contrast left a pale rim round them

    def test_upper_and_lower_lip_are_matched_apart(self):
        rosy = cv2.cvtColor(np.uint8([[ROSY]]), cv2.COLOR_BGR2LAB)[0, 0].astype(int)

        def darker(dL):
            return tuple(int(c) for c in cv2.cvtColor(np.uint8([[rosy - (dL, 0, 0)]]), cv2.COLOR_LAB2BGR)[0, 0])

        swapped = face(darker(5))
        swapped[:92][(swapped[:92] == darker(5)).all(-1)] = darker(20)  # the swap's upper lip is the darker one
        upper = self.lips.copy()
        upper[90:] = False
        out = self.like_raw(swapped, face(ROSY))
        lower = self.lips.copy()
        lower[:95] = False
        for lip in (upper, lower):
            self.assertAlmostEqual(lab(out, lip)[0], rosy[0], delta=4)

    def test_hidden_mouth_leaves_the_lips(self):
        swapped = face(CRIMSON)
        np.testing.assert_allclose(self.like_raw(swapped, face(lips=None)), swapped, atol=1)

    def test_a_hand_over_the_mouth_leaves_the_lips(self):
        # A skin-coloured hand over the frame's mouth leaves a dark sliver of lower lip: it is no sample of the lip's
        # colour (matching it took the lip from L 122 to 91).
        raw = face(ROSY)
        cv2.rectangle(raw, (40, 80), (88, 99), SKIN, -1)
        raw[100:102, 54:74] = (60, 50, 110)
        swapped = face(CRIMSON)
        np.testing.assert_allclose(lab(self.like_raw(swapped, raw), self.lips), lab(swapped, self.lips), atol=1)

    def test_lip_trust_fades_in(self):
        area = 1000.0
        self.assertEqual(fs._lip_trust(250, 26 / 149 * 250, area), 0)  # the hand's sliver: 0.17 of the swap's lip
        self.assertEqual(fs._lip_trust(250, 0, area), 0)
        self.assertEqual(fs._lip_trust(250, 300, area), 1)  # clean frames: the frame's lip 1.0..1.5x the swap's
        self.assertEqual(fs._lip_trust(20, 25, area), 0)  # 2% of the area: mouth closed tight, profile
        steps = [fs._lip_trust(250, 250 * k / 100, area) for k in range(0, 121)]
        self.assertTrue(all(b >= a for a, b in zip(steps, steps[1:])))
        self.assertLess(max(np.diff(steps)), 0.05)  # a hand sliding over the mouth: no jump between frames

    def test_eye_openings_are_left_as_the_swap_drew_them(self):
        swapped = face(iris=(30, 30, 30))
        swapped[50, 44] = (235, 235, 235)  # the swap's catchlight
        broken = face(iris=(90, 90, 90))
        broken[51:53, 40:52] = (200, 200, 200)  # a streaked iris
        shut = face(iris=SKIN)  # a blink the swap opened
        iris = (swapped == 30).all(-1)
        for raw in (broken, shut):
            out = self.like_raw(swapped, raw)
            # The opening's rim moves with the lids, flat, the rest is the swap's: taking the frame's light here made
            # irises milky and blotched (+42 levels on this iris) and painted the shut lid over the open eye.
            np.testing.assert_allclose(out[50, 44], swapped[50, 44], atol=1)
            self.assertLess(np.abs(out[iris].astype(int) - swapped[iris]).mean(), 2)

    def test_lids_are_lightened_never_darkened(self):
        lids = (self.masks[..., 2] + self.masks[..., 3]) > 0.5
        shadowed = face()
        shadowed[lids] = (110, 120, 160)
        self.assertGreater(lab(self.like_raw(face(), shadowed), lids)[0], lab(face(), lids)[0] - 1)
        self.assertGreater(lab(self.like_raw(shadowed, face()), lids)[0], lab(shadowed, lids)[0] + 5)

    def test_each_eyes_lids_are_matched_apart(self):
        # A hand over one eye of the frame lightens that eye's lids only.
        left, right = self.masks[..., 2] > 0.5, self.masks[..., 3] > 0.5
        raw = face()
        raw[right] = (225, 235, 250)
        out = self.like_raw(face(), raw)
        self.assertGreater(lab(out, right)[0], lab(face(), right)[0] + 5)
        self.assertAlmostEqual(lab(out, left)[0], lab(face(), left)[0], delta=0.5)

    def test_grain_comes_from_the_frame_on_the_skin_only(self):
        rng = np.random.default_rng(0)
        grain = rng.normal(0, 6, (128, 128, 1))
        raw = np.clip(face().astype(int) + grain, 0, 255).astype(np.uint8)
        added = self.like_raw(face(), raw).astype(float) - face()
        cheeks = self.masks[..., 4] > 0.9
        self.assertGreater(added[cheeks].std(), 0.5 * grain[cheeks].std())
        features = self.masks[..., 4] < 0.02
        features[:12], features[-12:], features[:, :12], features[:, -12:] = False, False, False, False
        features &= (self.masks[..., 2] + self.masks[..., 3]) < 0.02
        self.assertLess(np.abs(added[features]).mean(), 0.5)

    def test_placed_through_the_aligned_crops_transform(self):
        IM = np.float32([[1.5, 0, 40], [0, 1.5, 30]])  # aligned crop -> image

        def place(img):
            return cv2.warpAffine(img, IM, (300, 280), borderValue=(20, 90, 40))

        swapped, raw = place(face(CRIMSON)), place(face(ROSY))
        out = fs._like_raw_at(swapped, raw, self.masks, IM)
        lips = place(self.lips.astype(np.uint8) * 255) > 250
        np.testing.assert_allclose(lab(out, lips), lab(raw, lips), atol=4)
        outside = np.ones((280, 300), bool)
        outside[30:30 + 194, 40:40 + 194] = False  # the 128 px crop at 1.5x
        np.testing.assert_array_equal(out[outside], swapped[outside])

    def test_a_face_cut_by_the_frames_edge(self):
        IM = np.float32([[1.5, 0, -60], [0, 1.5, -20]])  # the crop's left third and top are off the frame

        def place(img):
            return cv2.warpAffine(img, IM, (200, 220), borderValue=(20, 90, 40))

        swapped, raw = place(face(CRIMSON)), place(face(ROSY))
        out = fs._like_raw_at(swapped, raw, self.masks, IM)
        self.assertEqual(out.shape, swapped.shape)
        lips = place(self.lips.astype(np.uint8) * 255) > 250
        np.testing.assert_allclose(lab(out, lips), lab(raw, lips), atol=4)
        np.testing.assert_array_equal(out[:, 135:], swapped[:, 135:])  # past the crop's right edge (x 132)


class SwapRegionTests(unittest.TestCase):
    """FaceSwapper._swap_region with inswapper and GFPGAN stubbed: the lips/lids/grain step runs on its output."""

    def test_like_raw_runs_on_the_pasted_swap(self):
        from types import SimpleNamespace

        size = 128
        fake = np.full((1, 3, size, size), 0.8, np.float32)
        fake[..., size // 2:, :] = 0.2  # not flat: _match_colour would make a flat fake the frame's skin
        session = SimpleNamespace(run=lambda names, feeds: [fake])
        sw = fs.FaceSwapper.__new__(fs.FaceSwapper)
        sw.swapper = SimpleNamespace(input_size=(size, size), input_std=255.0, input_mean=0.0, emap=np.eye(512),
                                     session=session, output_names=["out"], input_names=["target", "source"])
        sw.restorer = None
        sw.mask, sw.features = fs._paste_mask(size), fs._feature_masks(size)
        frame = np.zeros((300, 300, 3), np.uint8)
        frame[:] = SKIN
        kps = np.float32([[130, 140], [170, 140], [150, 165], [134, 185], [166, 185]])
        source = SimpleNamespace(normed_embedding=np.full(512, 512 ** -0.5, np.float32))
        seen = {}

        def like_raw_at(swapped, raw, features, IM):
            seen.update(swapped=swapped.copy(), raw=raw, features=features, IM=IM)
            return swapped * 0 + 7

        with patch.object(fs, "_like_raw_at", side_effect=like_raw_at):
            out = sw._swap_region(frame, kps, source)
        self.assertIs(seen["raw"], frame)  # the frame before the swap is the target
        self.assertIs(seen["features"], sw.features)
        self.assertGreater(np.abs(seen["swapped"].astype(int) - frame).max(), 20)  # after the paste
        centre = cv2.transform(np.float32([[[64, 64]]]), seen["IM"])[0, 0]
        np.testing.assert_allclose(centre, kps.mean(0), atol=12)  # IM: aligned crop -> this region
        self.assertTrue((out == 7).all())


class FaceLockWiringTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target in (db, tts_db):
            p = patch.object(target, "DB_PATH", Path(tmp.name) / "jobs.db")
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def test_flag_reaches_the_render_command(self):
        on = db.add_wan2_job("a", "/i.png", "/v.mp4")
        off = db.add_wan2_job("b", "/i.png", "/v.mp4", face_lock=False)
        for job_id, want in ((on, "1"), (off, "0")):
            cmd = queue_worker._wan2_command(db.get_job(job_id), Path("/w/out.mp4"))
            self.assertEqual(cmd[cmd.index("--face-lock") + 1], want)

    def test_render_job_passes_it_on(self):
        from core import render_job

        argv = ["--engine", "wan2", "--job-id", "5", "--ref-image", "i.png", "--video", "v.mp4",
                "--output", "o.mp4", "--face-lock", "0"]
        with patch.object(render_job, "render_wan2") as render:
            render_job.main_wan2(argv)
        self.assertFalse(render.call_args.kwargs["face_lock"])

    def test_missing_models_keep_the_wan2_video(self):
        from core import render_job

        with patch.object(fs, "available", return_value=False), patch.object(fs, "swap_video") as swap:
            render_job._wan2_face_lock(1, "i.png", "/nonexistent/o.mp4", db)
        swap.assert_not_called()

    def test_a_failing_swap_never_fails_the_render(self):
        from core import render_job

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "o.mp4"
            out.write_bytes(b"wan2 video")
            with patch.object(fs, "available", return_value=True), \
                    patch.object(fs, "swap_video", side_effect=RuntimeError("cuda boom")):
                render_job._wan2_face_lock(1, "i.png", str(out), db)
            self.assertEqual(out.read_bytes(), b"wan2 video")
            self.assertEqual(list(Path(tmp).iterdir()), [out])

    def test_reference_without_a_face_is_skipped(self):
        from core import render_job

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "o.mp4"
            out.write_bytes(b"wan2 video")
            with patch.object(fs, "available", return_value=True), \
                    patch.object(fs, "swap_video", side_effect=ValueError("Không tìm thấy khuôn mặt")):
                render_job._wan2_face_lock(1, "i.png", str(out), db)
            self.assertEqual(out.read_bytes(), b"wan2 video")


if __name__ == "__main__":
    unittest.main()
