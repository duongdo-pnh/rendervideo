"""
DWPose keypoints (yolox_l + dw-ll_ucoco_384 through rtmlib/onnxruntime) for the Wan-Animate-2 engine: the reference's
arms and hands (wan2_crop.hide_arms) and the eyes that map the driver onto the reference (wan2_crop.eye_similarity).
The same detector as the old wan2/pose.py, without VideoX-Fun's annotator, which the Wan2 venv does not have.
"""

import os

import numpy as np

from wan2 import config

DWPOSE_DIR = os.path.join(config.CKPT_DIR, "dwpose")
MIN_SCORE = 0.3  # a keypoint below this score is not seen
REGION_SHARE = 0.6  # pick(region=): share of a person's seen body joints inside the person_box


class PoseDetector:
    def __init__(self, device="cuda"):
        from rtmlib import Wholebody

        self.model = Wholebody(
            det=os.path.join(DWPOSE_DIR, "yolox_l.onnx"), det_input_size=(640, 640),
            pose=os.path.join(DWPOSE_DIR, "dw-ll_ucoco_384.onnx"), pose_input_size=(288, 384),
            to_openpose=True, backend="onnxruntime", device=device,
        )

    def __call__(self, rgb, region=None):
        """(134, 3) keypoints (x, y, score in pixels, OpenPose order with neck) of the biggest person, or None.
        Biggest, not most visible: a narrow shape on a shop shelf was detected with one visible joint more than the
        presenter in every other frame, and the skeleton jumped between them. `region` (x0, y0, x1, y1 px, the job's
        person_box): only people with most of their seen joints inside it count (a big mannequin beside her is not
        her); None when there is none."""
        keypoints, scores = self.model(rgb[..., ::-1].copy())  # rtmlib expects BGR
        return pick(keypoints, scores, region)


def pick(keypoints, scores, region=None):
    """The chosen person's (134, 3) keypoints from rtmlib's (N, 134, 2) keypoints and (N, 134) scores (see
    PoseDetector.__call__), or None."""
    if len(keypoints) == 0:
        return None
    visible = scores[:, :18] > MIN_SCORE
    people = list(range(len(keypoints)))
    if region is not None:
        x0, y0, x1, y1 = region

        def inside(i):
            body = keypoints[i, :18][visible[i]]
            if not len(body):
                return False
            hit = (body[:, 0] >= x0) & (body[:, 0] <= x1) & (body[:, 1] >= y0) & (body[:, 1] <= y1)
            return hit.mean() >= REGION_SHARE

        people = [i for i in people if inside(i)]
        if not people:
            return None

    def area(i):
        body = keypoints[i, :18][visible[i]]
        return np.ptp(body[:, 0]) * np.ptp(body[:, 1]) if len(body) >= 4 else -1.0

    best = max(people, key=area)
    if area(best) < 0:
        best = max(people, key=lambda i: visible[i].sum())
    return np.concatenate([keypoints[best], scores[best][:, None]], axis=1)
