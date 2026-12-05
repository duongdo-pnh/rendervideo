"""MediaPipe face preprocessing for one frame range (spawned by tbdub_fast's parallel
preprocessing; no torch import, CPU only).
usage: FRAMES.u8 NxHxWx3 MODEL START END OUT.pkl  (FRAMES.u8: raw uint8 RGB frames)"""
import pickle
import sys


def _mp_segment(frames_path, shape, model_path, start, end):
    """Worker: the original detection + landmark code for frames [start, end). Both MediaPipe
    stages are per-image (no tracking), so splitting the video gives the same result."""
    from types import SimpleNamespace
    import numpy as np
    import mediapipe as mp
    from mediapipe.tasks import python
    from mediapipe.tasks.python import vision
    from PIL import Image
    from preprocessing_mediapipe import crop_detected_face

    frames = [Image.fromarray(np.array(f)) for f in
              np.memmap(frames_path, dtype=np.uint8, mode="r", shape=shape)[start:end]]
    face_inputs, rows = [], []
    with mp.solutions.face_detection.FaceDetection(model_selection=1, min_detection_confidence=0.5) as detector:
        for offset, frame in enumerate(frames):
            pixels = np.asarray(frame)
            detections = detector.process(pixels).detections or []
            row = {"frame": start + offset, "detected_faces": len(detections), "landmark_faces": 0}
            if detections:
                detection = max(detections, key=lambda item: item.score[0])
                relative = detection.location_data.relative_bounding_box
                width, height = frame.size
                box = SimpleNamespace(
                    origin_x=int(relative.xmin * width), origin_y=int(relative.ymin * height),
                    width=int(relative.width * width), height=int(relative.height * height),
                )
                face_inputs.append(crop_detected_face(pixels, box))
                row.update(detector_score=float(detection.score[0]),
                           detection_box=[box.origin_x, box.origin_y, box.width, box.height])
            else:
                face_inputs.append(None)
            rows.append(row)
    options = vision.FaceLandmarkerOptions(
        base_options=python.BaseOptions(model_asset_path=str(model_path),
                                        delegate=python.BaseOptions.Delegate.CPU), num_faces=1)
    landmarks = []
    with vision.FaceLandmarker.create_from_options(options) as landmarker:
        for offset, face_input in enumerate(face_inputs):
            points = None
            if face_input is not None:
                crop, matrix = face_input
                result = landmarker.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=crop))
                rows[offset]["landmark_faces"] = len(result.face_landmarks)
                if result.face_landmarks:
                    local = np.array([(point.x * 256, point.y * 256, 1)
                                      for point in result.face_landmarks[0]], dtype=np.float32)
                    points = (local @ matrix.T) / np.array(frames[offset].size, dtype=np.float32)
            landmarks.append(points)
    return landmarks, rows


if __name__ == "__main__":
    import os
    if os.environ.get("TBDUB_MP_CORES"):
        # pin before MediaPipe/TFLite size their thread pools, so workers don't oversubscribe
        os.sched_setaffinity(0, {int(c) for c in os.environ["TBDUB_MP_CORES"].split(",")})
    import cv2
    cv2.setNumThreads(int(os.environ.get("TBDUB_MP_THREADS", "1")))
    frames_path, shape, model, start, end, out = sys.argv[1:7]
    result = _mp_segment(frames_path, tuple(int(v) for v in shape.split("x")), model, int(start), int(end))
    with open(out, "wb") as fh:
        pickle.dump(result, fh)
