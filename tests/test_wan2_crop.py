"""Wan-Animate-2 person crop (wan2/crop.py): the prototype's crop boxes (batch.log of wan_animate2_test), the
30 fps resample, the eye / person-box similarity, the driver segment's mapping, the plate choice, and (with torch) the
reference's arms painted out and the SOLID composite. CPU only: RVM and DWPose are replaced by fakes."""
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np
from PIL import Image

from wan2 import crop as X

HAS_TORCH = importlib.util.find_spec("torch") is not None

# wan_animate2_test/input: the driver motion boxes (drv_box.py, render px) and reference person boxes (ref_box.py, out
# px), and batch.sh's eye similarities with the boxes box_for2.py printed (batch.log).
DRIVER_BOXES = {"drive10s": [132.0, 311.0, 591.0, 834.0], "yen10s": [0.0, 268.0, 639.0, 715.0]}
REF_BOXES = {"eking": [183, 242, 561, 846], "acros": [156, 346, 600, 926], "globalart": [59, 178, 686, 717]}
BATCH = [("eking", "drive10s", 0.776, 87.5, -21.0, (167, 208, 480, 656)),
         ("eking", "yen10s", 0.82, 74.8, 5.5, (32, 210, 688, 656)),
         ("acros", "drive10s", 1.035, -13.7, -10.3, (94, 298, 624, 720)),
         ("acros", "yen10s", 1.094, -30.6, 25.1, (0, 301, 720, 672)),
         ("globalart", "drive10s", 0.926, 13.8, -118.9, (36, 139, 672, 656)),
         ("globalart", "yen10s", 0.978, -1.3, -87.2, (0, 144, 720, 608))]


def pose():
    """DWPose keypoints in 640x1152 (as tests/test_wan2_matting.py): shoulders at x 240/400 (y 400), elbows at
    (200, 560)/(440, 560), wrists out at (110, 480)/(530, 480), each hand a fan of 21 points above its wrist."""
    kp = np.zeros((134, 3))
    for i, xy in {1: (320, 400), 2: (240, 400), 5: (400, 400), 3: (200, 560), 6: (440, 560), 4: (110, 480),
                  7: (530, 480)}.items():
        kp[i] = (*xy, 0.9)
    for idx, wrist in ((np.r_[113:134], 4), (np.r_[92:113], 7)):
        kp[idx] = np.c_[kp[wrist, 0] + np.linspace(-25, 25, 21), kp[wrist, 1] - np.abs(np.linspace(-40, 40, 21)),
                        np.full(21, 0.9)]
    return kp


class FakeMatting:
    """RVM stand-in: alpha 1 inside `boxes[shape]` ((x0, y0, x1, y1) per frame size), else 0."""

    def __init__(self, boxes):
        self.boxes, self.calls, self.resets = boxes, 0, 0

    def reset(self):
        self.resets += 1

    def __call__(self, frame):
        self.calls += 1
        alpha = np.zeros((*frame.shape[:2], 1), np.float32)
        box = self.boxes.get(frame.shape[:2])
        if box is not None:
            x0, y0, x1, y1 = box
            alpha[y0:y1, x0:x1] = 1
        return frame, alpha


class CropBoxTests(unittest.TestCase):
    def test_prototype_boxes(self):
        for ref, drv, s, tx, ty, box in BATCH:
            with self.subTest(ref=ref, drv=drv):
                self.assertEqual(X.crop_box(s, tx, ty, DRIVER_BOXES[drv], REF_BOXES[ref]), box)

    def test_box_is_in_frame_and_a_multiple_of_16(self):
        for s, tx, ty in [(0.5, -300, -300), (2.0, 400, 900), (1.0, 0, 0)]:
            x0, y0, w, h = X.crop_box(s, tx, ty, [10.0, 20.0, 630.0, 1100.0])
            self.assertEqual((w % 16, h % 16), (0, 0))
            self.assertTrue(0 <= x0 and x0 + w <= X.OUT_W and 0 <= y0 and y0 + h <= X.OUT_H)

    def test_reference_person_is_inside_the_crop(self):
        x0, y0, w, h = X.crop_box(1.0, 0, 0, [300.0, 300.0, 340.0, 400.0], [100, 200, 600, 1000])
        self.assertTrue(x0 <= 84 and y0 <= 184 and x0 + w >= 616 and y0 + h >= 1016)


class SimilarityTests(unittest.TestCase):
    def test_person_similarity_lays_top_centres_on_each_other(self):
        drv, ref = [100.0, 200.0, 300.0, 700.0], [150.0, 100.0, 350.0, 650.0]
        s, tx, ty = X.person_similarity(drv, ref)
        self.assertAlmostEqual(s, 1.1)
        self.assertAlmostEqual(s * 200 + tx, 250)  # top centre x
        self.assertAlmostEqual(s * 200 + ty, 100)  # top
        self.assertEqual(X.person_similarity([0, 0, 10, 100], [0, 0, 10, 1000])[0], X.PERSON_SCALE[1])
        self.assertEqual(X.person_similarity([0, 0, 10, 1000], [0, 0, 10, 100])[0], X.PERSON_SCALE[0])

    def test_to_render(self):
        self.assertEqual(X.to_render([720, 1280, 360, 640]), [640, 1152, 320, 576])

    def test_eye_similarity_maps_the_driver_eyes_onto_the_reference(self):
        def kp(right, left, score=0.9):
            k = np.zeros((134, 3))
            k[14], k[15] = (*right, score), (*left, score)
            return k

        ref = np.zeros((4, 4, 3), np.uint8)
        frames = [np.full((4, 4, 3), i, np.uint8) for i in range(4)]
        poses = {0: kp((300, 400), (340, 400)), 1: kp((100, 200), (120, 200)), 2: None,
                 3: kp((104, 200), (124, 200), score=0.1)}  # frame 2: no person, frame 3: eyes not seen
        detector = lambda rgb: poses[int(rgb[0, 0, 0])] if rgb is not ref else kp((200, 300), (240, 302))  # noqa
        s, tx, ty = X.eye_similarity(detector, ref, frames)
        drv = np.mean([[300, 400], [100, 200]], 0), np.mean([[340, 400], [120, 200]], 0)
        self.assertAlmostEqual(s, np.hypot(40, 2) / np.linalg.norm(drv[1] - drv[0]))
        mid = (drv[0] + drv[1]) / 2
        self.assertAlmostEqual(s * mid[0] + tx, 220)
        self.assertAlmostEqual(s * mid[1] + ty, 301)
        self.assertIsNone(X.eye_similarity(lambda rgb: None, ref, frames))
        self.assertIsNone(X.eye_similarity(lambda rgb: kp((1, 1), (9, 1)) if rgb is ref else None, ref, frames))


class DriverFramesTests(unittest.TestCase):
    def test_resample_index(self):
        idx = X.resample_index(250, 25.0)  # 10 s at 25 fps -> 300 frames, every 5th source frame shown twice
        self.assertEqual(len(idx), 300)
        self.assertEqual(sorted(set(idx)), list(range(250)))
        self.assertTrue((np.diff(idx) >= 0).all())
        self.assertEqual(list(X.resample_index(600, 60.0)), list(range(0, 600, 2)))
        self.assertEqual(list(X.resample_index(90, 30.0)), list(range(90)))
        self.assertEqual(X.resample_index(5, 30000 / 1001).max(), 4)

    def test_driver_frames_from_a_25fps_video(self):
        import imageio

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "drive.mp4")
            w = imageio.get_writer(path, fps=25, codec="libx264", output_params=["-crf", "0"], pixelformat="yuv444p")
            for i in range(20):  # landscape 128x64 frames: grey level 10*i, a white column at the centre
                f = np.full((64, 128, 3), 10 * i, np.uint8)
                f[:, 63:65] = 255
                w.append_data(f)
            w.close()
            frames = list(X.driver_frames(path))
            self.assertEqual(len(frames), X.count_driver_frames(path))
            self.assertEqual(len(frames), 24)
            self.assertEqual(frames[0].shape, (X.RENDER_H, X.RENDER_W, 3))
            levels = [int(round(f[:, :200].mean() / 10)) for f in frames]
            self.assertEqual(levels, list(X.resample_index(20, 25.0)))
            self.assertGreater(frames[0][:, 300:340].mean(), 150)  # center crop keeps the centre column
            small = next(iter(X.driver_frames(path, size=(64, 112))))
            self.assertEqual(small.shape, (112, 64, 3))


class WriteTests(unittest.TestCase):
    def test_driver_segment_maps_the_driver_onto_the_reference(self):
        import imageio

        s, tx, ty, box = 0.8, 70.0, 10.0, (32, 208, 688, 656)
        frame = np.zeros((X.RENDER_H, X.RENDER_W, 3), np.uint8)
        frame[580:620, 300:340] = 255  # a square centred at driver render (320, 600)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "seg.mp4")
            self.assertEqual(X.write_driver_segment(path, [frame] * 3, box, s, tx, ty), 3)
            got = imageio.mimread(path)
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0].shape, (656, 688, 3))
        ys, xs = np.nonzero(got[1][..., 0] > 128)
        # ref = s * drv + t in render px, then out px, then inside the crop
        self.assertAlmostEqual(xs.mean(), (s * 320 + tx) * 720 / 640 - box[0], delta=1.5)
        self.assertAlmostEqual(ys.mean(), (s * 600 + ty) * 1280 / 1152 - box[1], delta=1.5)

    def test_full_frame_segment_is_the_identity_at_the_small_size(self):
        import imageio

        frame = np.zeros((X.RENDER_H, X.RENDER_W, 3), np.uint8)
        frame[536:616, 280:360] = 255  # centred at the frame centre
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "seg.mp4")
            X.write_driver_segment(path, [frame], X.FULL_BOX, 1.0, 0.0, 0.0, size=(X.FULL_W, X.FULL_H))
            got = imageio.mimread(path)[0]
        self.assertEqual(got.shape, (X.FULL_H, X.FULL_W, 3))
        ys, xs = np.nonzero(got[..., 0] > 128)
        self.assertAlmostEqual(xs.mean(), X.FULL_W / 2, delta=1)
        self.assertAlmostEqual(ys.mean(), X.FULL_H / 2, delta=1)

    def test_reference_crop(self):
        ref = np.random.default_rng(0).integers(0, 255, (X.OUT_H, X.OUT_W, 3), dtype=np.uint8)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ref.png")
            X.write_reference(path, ref, (32, 208, 688, 656))
            np.testing.assert_array_equal(np.asarray(Image.open(path)), ref[208:864, 32:720])
            X.write_reference(path, ref, X.FULL_BOX, size=(X.FULL_W, X.FULL_H))
            self.assertEqual(Image.open(path).size, (X.FULL_W, X.FULL_H))
            with self.assertRaises(ValueError):
                X.write_reference(path, ref, (0, 0, 100, 160))

    def test_fit(self):
        img = Image.fromarray(np.random.default_rng(1).integers(0, 255, (300, 400, 3), dtype=np.uint8))
        self.assertEqual(X.fit_out(img).shape, (1280, 720, 3))
        self.assertEqual(X.fit_render(img).shape, (1152, 640, 3))
        self.assertEqual(X.fit_out(np.asarray(img)).shape, (1280, 720, 3))
        self.assertEqual(X.upscale(np.zeros((X.FULL_H, X.FULL_W, 3), np.uint8)).shape, (1280, 720, 3))

    def test_write_video(self):
        import imageio

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.mp4")
            n = X.write_video((np.full((X.OUT_H, X.OUT_W, 3), 40 * i, np.uint8) for i in range(4)), path)
            self.assertEqual(n, 4)
            reader = imageio.get_reader(path)
            self.assertEqual(reader.get_meta_data()["fps"], 30)
            self.assertEqual(reader.count_frames(), 4)
            reader.close()


class RvmBoxTests(unittest.TestCase):
    def test_driver_box_percentiles(self):
        frames = [np.full((X.RENDER_H, X.RENDER_W, 3), i, np.uint8) for i in range(100)]

        class Moving(FakeMatting):
            def __call__(self, frame):  # the person moves right 1 px a frame; frame 50 shows nobody
                i = int(frame[0, 0, 0])
                alpha = np.zeros((*frame.shape[:2], 1), np.float32)
                if i != 50:
                    alpha[300:900, 100 + i : 300 + i] = 1
                return frame, alpha

        box = X.driver_box(Moving({}), iter(frames))
        np.testing.assert_allclose(box, [np.percentile([100 + i for i in range(100) if i != 50], 1), 300,
                                         np.percentile([299 + i for i in range(100) if i != 50], 99), 899])
        with self.assertRaises(ValueError):
            X.driver_box(FakeMatting({}), iter(frames[:3]))
        with self.assertRaises(X.Cancelled):
            X.driver_box(Moving({}), iter(frames), cancelled=lambda: True)

    def test_reference_box(self):
        m = FakeMatting({(X.OUT_H, X.OUT_W): (100, 200, 500, 1100)})
        ref = np.zeros((X.OUT_H, X.OUT_W, 3), np.uint8)
        self.assertEqual(X.reference_box(m, ref), [100, 200, 499, 1099])
        self.assertEqual(m.calls, X.SETTLE)
        self.assertIsNone(X.reference_box(FakeMatting({}), ref))


class PersonBoxTests(unittest.TestCase):
    BOX = (0.25, 0.2, 0.75, 0.9)  # out px x 180-540, y 256-1152

    def test_person_box_checks(self):
        self.assertIsNone(X.person_box(None))
        self.assertEqual(X.person_box([0.25, 0.2, 0.75, 0.9]), self.BOX)
        self.assertEqual(X.person_box([0.1, 0.1, 0.15, 0.9]), (0.1, 0.1, 0.15, 0.9))  # 5% exactly
        for bad in ([0.8, 0.1, 0.2, 0.9], [0.1, 0.1, 0.12, 0.9], [0, 0, 1.1, 1], [0.1, 0.2], "abcd", [None] * 4):
            with self.assertRaises(ValueError):
                X.person_box(bad)

    def test_box_mask_and_limit(self):
        mask = X.box_mask(self.BOX, (X.OUT_H, X.OUT_W))
        self.assertEqual((mask[256, 180], mask[1151, 539], mask[255, 180], mask[256, 540]), (1, 1, 0, 0))
        np.testing.assert_array_equal(X.box_mask(None, (4, 6)), np.ones((4, 6), np.float32))
        alpha = np.ones((X.OUT_H, X.OUT_W, 1), np.float32)
        self.assertIs(X.limit(alpha, None), alpha)
        limited = X.limit(alpha, self.BOX)
        self.assertEqual(limited.shape, alpha.shape)
        self.assertEqual((limited[600, 360, 0], limited[600, 100, 0]), (1, 0))
        self.assertEqual(X.box_px(self.BOX, (X.RENDER_W, X.RENDER_H)), (160.0, 230.4, 480.0, 1036.8))
        self.assertIsNone(X.box_px(None, (X.RENDER_W, X.RENDER_H)))

    def test_reference_box_ignores_the_mannequin_outside_the_box(self):
        class Two(FakeMatting):  # her at x 250-450, a mannequin at x 560-700
            def __call__(self, frame):
                _, alpha = super().__call__(frame)
                alpha[300:1100, 560:700] = 1
                return frame, alpha

        ref = np.zeros((X.OUT_H, X.OUT_W, 3), np.uint8)
        m = Two({(X.OUT_H, X.OUT_W): (250, 300, 450, 1100)})
        self.assertEqual(X.reference_box(m, ref), [250, 300, 699, 1099])  # both, as before
        self.assertEqual(X.reference_box(m, ref, self.BOX), [250, 300, 449, 1099])

    def test_person_hole_stays_inside_the_box(self):
        alpha = np.zeros((X.OUT_H, X.OUT_W, 1), np.float32)
        alpha[300:1100, 250:450] = 1  # her
        alpha[300:1100, 560:700] = 1  # the mannequin
        whole = X.person_hole(alpha)
        self.assertTrue(whole[600, 600] and whole[600, 350] and whole[600, 230])  # both, with the wide margin
        hole = X.person_hole(alpha, self.BOX)
        self.assertTrue(hole[600, 350] and hole[600, 230])
        self.assertFalse(hole[600, 600] or hole[600, 545] or hole[200, 350])  # nothing outside the box

    def test_eye_similarity_looks_for_her_eyes_inside_the_box(self):
        seen = []

        def detector(rgb, region=None):
            seen.append(region)
            return pose()

        X.eye_similarity(detector, np.zeros((X.RENDER_H, X.RENDER_W, 3), np.uint8), [], self.BOX)
        self.assertEqual(seen, [(160.0, 230.4, 480.0, 1036.8)])
        seen.clear()
        X.eye_similarity(lambda rgb: seen.append("plain") or None, None, [])  # a one-argument detector still works
        self.assertEqual(seen, ["plain"])


class PickTests(unittest.TestCase):
    def test_region_keeps_the_person_inside_it(self):
        from wan2.dwpose import pick

        kp = np.zeros((2, 134, 2), np.float32)
        kp[0, :18] = np.stack([np.linspace(100, 300, 18), np.linspace(200, 900, 18)], 1)  # her
        kp[1, :18] = np.stack([np.linspace(350, 630, 18), np.linspace(100, 1100, 18)], 1)  # bigger mannequin
        scores = np.ones((2, 134), np.float32)
        self.assertEqual(pick(kp, scores)[0, 0], 350)  # the biggest, as before
        self.assertEqual(pick(kp, scores, region=(80, 150, 320, 950))[0, 0], 100)
        self.assertIsNone(pick(kp, scores, region=(0, 0, 50, 50)))
        self.assertIsNone(pick(kp[:0], scores[:0]))


class PlateTests(unittest.TestCase):
    def test_choice(self):
        ref = np.zeros((X.OUT_H, X.OUT_W, 3), np.uint8)
        bg = Image.new("RGB", (1080, 1920), (10, 20, 30))
        np.testing.assert_array_equal(X.make_plate(ref, None, raw=np.ones((4, 4, 3), np.uint8), background=bg),
                                      X.fit_out(bg))
        raw = np.full((X.RENDER_H, X.RENDER_W, 3), 77, np.uint8)
        with mock.patch("wan2.plate.compose", return_value="composed") as compose:
            self.assertEqual(X.make_plate(ref, "m", raw=raw), "composed")
        self.assertIs(compose.call_args[0][0], ref)
        np.testing.assert_array_equal(compose.call_args[0][1], X.fit_out(raw))
        lama = mock.Mock()
        lama.plate.return_value = "lama"
        self.assertEqual(X.make_plate(ref, lama, table_line=0.7), "lama")
        lama.plate.assert_called_once_with(ref, table_line=0.7)
        lama.plate.reset_mock()
        X.make_plate(ref, lama, table_line=0.7, person=(0.1, 0.1, 0.9, 0.9))
        lama.plate.assert_called_once_with(ref, table_line=0.7, person=(0.1, 0.1, 0.9, 0.9))
        with mock.patch("wan2.plate.compose", return_value="composed") as compose:
            X.make_plate(ref, "m", raw=raw, person=(0.1, 0.1, 0.9, 0.9))
        self.assertEqual(compose.call_args[1], {"person": (0.1, 0.1, 0.9, 0.9)})


@unittest.skipUnless(HAS_TORCH, "wan2.matting needs torch")
class TorchTests(unittest.TestCase):
    def test_hide_arms_paints_the_spread_forearms_with_the_plate(self):
        ref = np.full((X.OUT_H, X.OUT_W, 3), 50, np.uint8)
        plate = np.full((X.OUT_H, X.OUT_W, 3), 200, np.uint8)
        out = X.hide_arms(ref, plate, pose())  # 640x1152 keypoints: right hand fan above (530, 480)
        self.assertGreater(out[round(465 * 1280 / 1152), round(530 * 720 / 640), 0], 190)  # the hand
        self.assertEqual(out[round(700 * 1280 / 1152), 360, 0], 50)  # her body
        self.assertEqual(out[round(560 * 1280 / 1152), round(440 * 720 / 640), 0], 50)  # the elbow stays
        self.assertIs(X.hide_arms(ref, plate, None), ref)

    def scene(self):
        """Plate grey 100; the reference: her (50) at x 200-520, y 300-900, a table (200) from row 902 down; the
        model's crop (box x 160-560, y 256-960) draws her (80) at y 300-700 only."""
        plate = np.full((X.OUT_H, X.OUT_W, 3), 100, np.uint8)
        ref = plate.copy()
        ref[300:900, 200:520] = 50
        ref[902:] = 200
        box = (160, 256, 400, 704)
        matting = FakeMatting({(X.OUT_H, X.OUT_W): (200, 300, 520, 900), (704, 400): (40, 44, 360, 444)})
        return plate, ref, box, matting, np.full((704, 400, 3), 80, np.uint8)

    def test_compositor(self):
        plate, ref, box, matting, crop = self.scene()
        out = X.Compositor(plate, ref, box, matting).frame(crop)
        self.assertEqual(out.shape, (X.OUT_H, X.OUT_W, 3))
        self.assertEqual(out[500, 360, 0], 80)  # the model's person
        self.assertEqual(out[500, 180, 0], 100)  # the plate around her, inside the crop
        self.assertEqual(out[850, 360, 0], 80)  # her body above the table, held although RVM lost it
        self.assertEqual(out[950, 360, 0], 200)  # the table in front of her (reference), inside the crop
        self.assertEqual(out[1100, 360, 0], 200)  # ... and below it
        self.assertEqual(out[100, 360, 0], 100)  # outside the crop: the plate
        with self.assertRaises(ValueError):
            X.Compositor(plate, ref, box, matting).frame(crop[:-16])

    def test_compositor_keeps_the_mannequin_outside_the_person_box(self):
        plate, ref, box, _, crop = self.scene()
        ref[300:900, 540:620] = 30  # a mannequin right of her (x 200-520), partly inside the crop (x 160-560)

        class Two(FakeMatting):
            def __call__(self, frame):
                _, alpha = super().__call__(frame)
                if frame.shape[:2] == (X.OUT_H, X.OUT_W):
                    alpha[300:900, 540:620] = 1
                else:  # the model drew it again at the crop's right edge (out x 540-560)
                    alpha[44:644, 380:400] = 1
                return frame, alpha

        boxes = {(X.OUT_H, X.OUT_W): (200, 300, 520, 900), (704, 400): (40, 44, 360, 444)}
        person_box = (0.2, 0.15, 0.735, 0.8)  # out x 144-529: her only
        out = X.Compositor(plate, ref, box, Two(boxes), person_box=person_box).frame(crop)
        self.assertEqual(out[500, 360, 0], 80)  # her, from the model
        self.assertEqual(out[500, 550, 0], 30)  # the mannequin inside the crop: the reference's, not the model's
        self.assertEqual(out[500, 600, 0], 30)  # ... and outside the crop: not painted out of the plate
        before = X.Compositor(plate, ref, box, Two(boxes)).frame(crop)
        self.assertEqual(before[500, 550, 0], 80)  # without a box: the model's drawing, as before
        self.assertEqual(before[500, 360, 0], 80)

    def test_compositor_table_line(self):
        plate, ref, box, matting, crop = self.scene()
        out = X.Compositor(plate, ref, box, matting, table_line=0.6).frame(crop)  # row 768
        self.assertEqual(out[800, 360, 0], 50)  # below the line: the reference, her body included
        self.assertEqual(out[740, 360, 0], 80)  # just above it: held solid from the model's frame
        self.assertEqual(out[500, 360, 0], 80)


if __name__ == "__main__":
    unittest.main()


class OutwardTests(unittest.TestCase):
    """hide_arms only paints out what lies past the elbows, outwards (spread arms), never arms held in front."""

    def pose(self, wrist_l, wrist_r):
        kp = np.zeros((134, 3))
        for i, xy in {2: (250, 400), 5: (470, 400), 3: (200, 560), 6: (520, 560), 4: wrist_l, 7: wrist_r}.items():
            kp[i] = (*xy, 0.9)
        return kp

    def test_spread_hands_outside_the_elbows(self):
        from wan2.crop import _outward

        out = _outward(self.pose((100, 500), (620, 500)), (1280, 720))
        self.assertGreater(out[500, 100], 0.99)
        self.assertGreater(out[500, 620], 0.99)
        self.assertEqual(out[500, 360], 0)  # her body
        self.assertEqual(out[500, 210], 0)  # just past the left elbow: within the margin

    def test_without_elbows_nothing(self):
        from wan2.crop import _outward

        kp = self.pose((100, 500), (620, 500))
        kp[3, 2] = 0.1
        self.assertFalse(_outward(kp, (1280, 720)).any())


class FrontLayerTests(unittest.TestCase):
    """The Compositor's front layer: the table rows and what stands before her body, never the wall under her arms."""

    def scene(self):
        person = np.zeros((1280, 720), bool)
        person[300:900, 260:460] = True  # her body down to the table at 900
        person[440:480, 60:660] = True  # her arms spread out at the sides
        person[700:900, 330:390] = False  # a mirror standing in front of her
        return person

    def test_wall_under_spread_arms_is_not_in_front(self):
        from wan2.crop import _front

        front = _front(self.scene(), 900)
        self.assertFalse(front[600, 100])  # the wall under her left arm
        self.assertFalse(front[700, 620])  # and under her right arm

    def test_table_and_what_stands_before_her(self):
        from wan2.crop import _front

        front = _front(self.scene(), 900)
        self.assertTrue(front[1000, 100] and front[1000, 620])  # the table, whole width
        self.assertTrue(front[800, 360])  # the mirror before her body

    def test_without_a_table_row_her_lowest_columns(self):
        from wan2.crop import _front

        front = _front(self.scene(), None)
        self.assertTrue(front[1000, 360])
        self.assertFalse(front[600, 100])


class SteadyTests(unittest.TestCase):
    """The continuation frame kept at the first segment's detail and colour (her and the background each on its own)."""

    def setUp(self):
        rng = np.random.default_rng(0)
        self.alpha = np.zeros((200, 120, 1), np.float32)
        self.alpha[40:180, 30:90] = 1
        self.anchor = np.full((200, 120, 3), 200, np.uint8)  # a bright wall
        self.anchor[40:180, 30:90] = (190, 140, 120)  # her, darker skin and shirt
        self.anchor = np.clip(self.anchor + rng.normal(0, 4, self.anchor.shape), 0, 255).astype(np.uint8)
        self.rng = rng

    def _lab(self, img, m):
        return cv2.cvtColor(img, cv2.COLOR_RGB2LAB).astype(np.float32)[m].mean(0)

    def test_anchor_unchanged(self):
        out = X.Steady(self.anchor, self.alpha)(self.anchor, self.alpha)
        self.assertLess(np.abs(out.astype(int) - self.anchor).mean(), 0.6)

    def test_her_drift_undone_even_with_the_background_steady(self):
        her = self.alpha[..., 0] > 0.5
        drift = self.anchor.astype(np.float32)
        drift[her] *= 0.96  # she darkened (~5 L), the wall did not
        drift = drift.astype(np.uint8)
        out = X.Steady(self.anchor, self.alpha)(drift, self.alpha)
        want = self._lab(self.anchor, her)[0]
        self.assertLess(abs(self._lab(out, her)[0] - want), 1.0)
        self.assertLess(abs(self._lab(out, ~her)[0] - self._lab(self.anchor, ~her)[0]), 1.0)

    def test_sharpening_softened_back_never_sharpened(self):
        her = self.alpha[..., 0] > 0.5
        crisp = np.clip(self.anchor + self.rng.normal(0, 10, self.anchor.shape), 0, 255).astype(np.uint8)
        steady = X.Steady(self.anchor, self.alpha)
        gray = lambda img: cv2.cvtColor(img, cv2.COLOR_RGB2LAB)[..., 0].astype(np.float32)
        self.assertLess(X._detail(gray(steady(crisp, self.alpha)), her), X._detail(gray(crisp), her) * 0.7)
        soft = cv2.GaussianBlur(self.anchor, (0, 0), 2)
        self.assertLess(np.abs(steady(soft, self.alpha).astype(int) - soft).mean(), 3.0)

    def test_shift_is_limited(self):
        dark = np.clip(self.anchor.astype(int) - 40, 0, 255).astype(np.uint8)  # far darker, the same spread
        out = X.Steady(self.anchor, self.alpha)(dark, self.alpha)
        whole = np.ones(out.shape[:2], bool)
        rise = self._lab(out, whole)[0] - self._lab(dark, whole)[0]
        self.assertGreater(rise, X.STEADY_SHIFT - 1.5)
        self.assertLess(rise, X.STEADY_SHIFT + 1.5)

    def test_tiny_or_missing_mask_matches_the_whole_frame(self):
        self.assertIsNone(X._regions(None, (200, 120)))
        speck = np.zeros((200, 120), np.float32)
        speck[0, 0] = 1
        self.assertIsNone(X._regions(speck, (200, 120)))
        out = X.Steady(self.anchor, speck)(self.anchor, speck)
        self.assertEqual(out.shape, self.anchor.shape)


class LookTests(unittest.TestCase):
    """Her colour pulled to the reference picture's: smoothed over frames, limited, only where she is."""

    def setUp(self):
        self.alpha = np.zeros((200, 120), np.float32)
        self.alpha[40:180, 30:90] = 1
        self.ref = np.full((200, 120, 3), 200, np.uint8)
        self.ref[40:180, 30:90] = (200, 150, 130)
        self.her = self.alpha > 0.5

    def _L(self, img, m):
        return cv2.cvtColor(img, cv2.COLOR_RGB2LAB).astype(np.float32)[m].mean(0)

    def test_frames_move_toward_the_reference_smoothly(self):
        look = X.Look(self.ref, self.alpha)
        dark = self.ref.copy()
        dark[self.her] = (180, 140, 125)  # the model's darker, redder her
        want, start = self._L(self.ref, self.her), self._L(dark, self.her)
        errs = []
        for _ in range(60):
            out = look(dark, self.alpha)
            errs.append(np.abs(self._L(out, self.her) - want).max())
        self.assertTrue(all(b <= a + 1e-3 for a, b in zip(errs, errs[1:])))  # no jumps back
        self.assertLess(errs[-1], 1.0)
        self.assertLess(np.abs(out.astype(int) - dark)[~self.her].max(), 1)  # the background untouched
        self.assertGreater(np.abs(start - want).max(), 5)

    def test_shift_limited(self):
        look = X.Look(self.ref, self.alpha)
        black = self.ref.copy()
        black[self.her] = 20
        out = look(black, self.alpha)
        self.assertLessEqual(self._L(out, self.her)[0] - self._L(black, self.her)[0], X.LOOK_SHIFT + 1)

    def test_no_person_left_alone(self):
        look = X.Look(self.ref, self.alpha)
        frame = self.ref.copy()
        self.assertIs(look(frame, np.zeros_like(self.alpha)), frame)
        with self.assertRaises(ValueError):
            X.Look(self.ref, np.zeros_like(self.alpha))

    def test_steady_holds_her_at_the_reference_colour(self):
        look = X.Look(self.ref, self.alpha)
        anchor = self.ref.copy()
        anchor[self.her] = (192, 145, 127)  # within STEADY_SHIFT of the picture
        out = X.Steady(anchor, self.alpha, look)(anchor, self.alpha)
        self.assertLess(np.abs(self._L(out, self.her) - look.mean).max(), 1.5)
