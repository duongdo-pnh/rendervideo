"""Wan2 clean plate (wan2/plate.py align, merge): the editor's picture, warped onto the reference and pasted into the
person's hole, keeps its straight lines straight and meets the reference's lines at the hole's edge. The scene is
hyhy's left edge in small: a fluted wall whose faint vertical shading the editor redrew differently (optical flow
there only knows the horizontal motion), a white ledge and a pillar line, a hand over the ledge in a hole that touches
the frame's edge, and the editor's picture stretched 1.2% across and moved 0.4 px down."""
import unittest

import cv2
import numpy as np

from wan2 import plate

H, W = 256, 192
LEDGE_Y, LEDGE_END, PILLAR_X = 150.0, 170.0, 130.0  # the ledge's top edge, from the frame's left edge to x 170
RNG = np.random.default_rng(1)
WAVES = [(RNG.uniform(0, 2 * np.pi), 2 * np.pi / RNG.uniform(5, 16), RNG.uniform(0, 2 * np.pi), RNG.uniform(6, 14))
         for _ in range(14)]


def shading(seed):
    """Faint horizontal bands (the wall's vertical shading), different in each picture."""
    r = np.random.default_rng(seed)
    return [(2 * np.pi / r.uniform(12, 40), r.uniform(0, 2 * np.pi), r.uniform(1, 3)) for _ in range(5)]


def scene(x, y, shade, shade_left=None):
    """Grey value of the scene at (x, y): textured strips (products) at the top and bottom, a fluted wall between with
    `shade` (`shade_left` on its left part), the ledge's flat face below LEDGE_Y and a dark pillar line."""
    sig = lambda t: 1 / (1 + np.exp(-t))  # noqa: E731
    bands = lambda s: sum(a * np.sin(k * y + p) for k, p, a in s)  # noqa: E731
    left = 0 if shade_left is None else sig((60 - x) / 8)
    wall = 150 + 18 * np.sin(2 * np.pi * x / 7) + (1 - left) * bands(shade)
    if shade_left is not None:
        wall = wall + left * bands(shade_left)
    texture = 140 + sum(a * np.sin(k * (np.cos(t) * x + np.sin(t) * y) + p) for t, k, p, a in WAVES)
    strips = sig((44 - y) / 1.5) + sig((y - 212) / 1.5)
    img = wall * (1 - strips) + texture * strips
    face = sig((y - LEDGE_Y) / 0.7) * sig((LEDGE_END - x) / 0.7) * sig((200 - y) / 0.7)
    img = img * (1 - face) + 205 * face
    return np.clip(img - 50 * np.exp(-(((x - PILLAR_X) / 1.2) ** 2)), 0, 255)


def rgb(grey):
    return np.clip(grey[..., None] * np.array([1.0, 0.85, 0.8]), 0, 255).round().astype(np.uint8)


def pictures():
    """(reference with a hand over the ledge, the editor's picture of the scene without it, the hand's hole)."""
    y, x = np.mgrid[0:H, 0:W].astype(np.float64)
    noise = np.random.default_rng(2)
    hand = ((x - 50) / 75) ** 2 + ((y - 152) / 22) ** 2 < 1
    reference = rgb(np.where(hand, 225, scene(x, y, shading(2)) + noise.normal(0, 1.5, (H, W))))
    shift = 0.012 * (x - W / 2)
    edited = rgb(scene(x - shift, y - 0.4, shading(3), shading(4)) + noise.normal(0, 1.5, (H, W)))
    mask = cv2.dilate(hand.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21)))
    return reference, edited, mask


def grey(img):
    return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)


def peak(v):
    """Sub-pixel position of the largest value of `v`."""
    i = int(np.clip(np.argmax(v), 1, len(v) - 2))
    a, b, c = v[i - 1], v[i], v[i + 1]
    return i + 0.5 * (a - c) / (a - 2 * b + c)


def ledge_rows(img, xs):
    """Row of the ledge's top edge (darker wall above, light face below) in each column of `xs`."""
    gy = np.diff(grey(img), axis=0)
    return np.array([130 + peak(gy[130:175, x]) + 0.5 for x in xs])


def pillar_cols(img, ys):
    """Column of the pillar's dark line in each row of `ys`."""
    g = grey(img)
    return np.array([118 + peak(-g[y, 118:142]) for y in ys])


class AlignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reference, cls.edited, cls.mask = pictures()
        cls.aligned = plate.align(cls.reference, cls.edited, cls.mask)
        cls.plate = plate.merge(cls.reference, cls.aligned, cls.mask)

    def test_scene(self):
        self.assertEqual(cv2.boundingRect(self.mask)[0], 0)  # the hole touches the frame's left edge
        self.assertTrue(self.mask[150, 4:120].all() and self.mask[140:165, int(PILLAR_X)].all())

    def test_ledge_stays_straight_in_the_hole(self):
        # The raw flow carried into the hole: rows 138.5-144.5, rising towards the frame's edge (the true edge: 150).
        rows = ledge_rows(self.plate, range(6, 118, 4))
        self.assertLess(rows.max() - rows.min(), 1.0, rows)
        self.assertLess(abs(np.polyfit(np.arange(6, 118, 4), rows, 1)[0]), 0.005, rows)
        self.assertLess(abs(rows.mean() - ledge_rows(self.reference, range(150, 168, 2)).mean()), 0.5, rows)

    def test_lines_meet_the_reference_at_the_edge(self):
        inside = ledge_rows(self.plate, range(122, 133, 2)).mean()
        outside = ledge_rows(self.reference, range(150, 168, 2)).mean()  # the ledge goes on to the right of the hole
        self.assertLess(abs(inside - outside), 0.5, (inside, outside))
        inside = pillar_cols(self.plate, range(143, 162)).mean()
        outside = pillar_cols(self.reference, list(range(108, 120)) + list(range(172, 184))).mean()
        self.assertLess(abs(inside - outside), 0.5, (inside, outside))

    def test_nothing_to_measure_leaves_the_picture_as_it_is(self):
        flat = np.full((H, W, 3), 140, np.uint8)  # no structure anywhere: no flow can be trusted
        mask = np.zeros((H, W), np.uint8)
        mask[60:200, 0:100] = 1
        np.testing.assert_array_equal(plate.align(flat, self.edited, mask), self.edited)


class MergeTests(unittest.TestCase):
    def test_fill_stays_in_place(self):
        """The fill's lines are where they are in `edited`, whatever the parity of the mask's box (seamlessClone moved
        it 1 px left / up for an even width / height)."""
        reference = np.full((120, 100, 3), 128, np.uint8)
        edited = reference.copy()
        edited[:, 40] = edited[50] = 30  # a dark cross
        for w, h in ((40, 50), (41, 50), (40, 51), (41, 51), (60, 120)):
            with self.subTest(width=w, height=h):
                mask = np.zeros((120, 100), np.uint8)
                mask[30 if h < 120 else 0:][:h, 20:20 + w] = 1
                out = grey(plate.merge(reference, edited, mask))
                self.assertEqual(int(np.argmin(out[65, 25:55])) + 25, 40)
                self.assertEqual(int(np.argmin(out[35:75, 30])) + 35, 50)


if __name__ == "__main__":
    unittest.main()
