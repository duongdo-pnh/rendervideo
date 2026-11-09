"""wan2/matting.py reference_hands: what of the reference's spread arms the video model is not shown (the forearm
and hand off the torso, not the elbow)."""
import unittest

import numpy as np

from wan2.matting import reference_hands

H, W = 1152, 640


def pose(hands=True):
    """Shoulders at x 240/400 (y 400), elbows at (200, 560)/(440, 560), wrists out at (110, 480)/(530, 480), each hand
    a fan of 21 points above its wrist."""
    kp = np.zeros((134, 3))
    for i, xy in {1: (320, 400), 2: (240, 400), 5: (400, 400), 3: (200, 560), 6: (440, 560), 4: (110, 480),
                  7: (530, 480)}.items():
        kp[i] = (*xy, 0.9)
    if hands:
        for idx, wrist in ((np.r_[113:134], 4), (np.r_[92:113], 7)):
            kp[idx] = np.c_[kp[wrist, 0] + np.linspace(-25, 25, 21), kp[wrist, 1] - np.abs(np.linspace(-40, 40, 21)),
                            np.full(21, 0.9)]
    return kp


class ReferenceForearmTests(unittest.TestCase):
    def test_forearm_and_hand_hidden_elbow_kept(self):
        zone = reference_hands(pose(), (H, W), forearms=True)
        for x, y in ((530, 470), (490, 516), (110, 470)):  # the hands, the far half of the forearm
            self.assertGreater(zone[y, x], 0.9, (x, y))
        self.assertLess(zone[560, 440], 0.05)  # the elbow joint stays in what the model draws from
        self.assertLess(zone[548, 452], 0.05)  # a little along the forearm too

    def test_hand_without_points_still_hidden(self):
        zone = reference_hands(pose(hands=False), (H, W), forearms=True)
        self.assertGreater(zone[480, 530], 0.9)  # the wrist (the hand is past it)
        self.assertLess(zone[560, 440], 0.05)

    def test_no_forearms_only_the_hands(self):
        zone = reference_hands(pose(), (H, W))
        self.assertGreater(zone[465, 530], 0.9)
        self.assertLess(zone[516, 490], 0.05)


if __name__ == "__main__":
    unittest.main()
