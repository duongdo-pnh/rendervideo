"""Veo continuation without drift: the Veo watermark is removed and colours are pulled back to the original
before a frame is sent as the next clip's start; the last clip ends on the original image so the source loops;
clips are generated for the whole chosen length (a source cap, if set, is looped instead)."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from veo_source import assemble, continuation, quality, render

GREEN = (40, 190, 30)  # BGR


def _scene(shift=0, saturate=0.0, w=720, h=1280):
    """Green screen + a dark 'person' block (+ a 'product' block that shift moves away)."""
    img = np.full((h, w, 3), GREEN, np.uint8)
    cv2.rectangle(img, (300, 300), (500, 1100), (80, 40, 30), -1)
    cv2.rectangle(img, (120 + shift, 500), (300 + shift, 800), (90, 50, 20), -1)
    if saturate:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
        hsv[..., 1] = np.clip(hsv[..., 1] * (1 + saturate), 0, 255)
        hsv[..., 2] = np.clip(hsv[..., 2] * (1 + saturate / 2), 0, 255)
        img = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    return img


def _with_watermark(img):
    out = img.copy()
    h, w = out.shape[:2]
    cv2.putText(out, "Veo", (w - 42, h - 13), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
    return out


def _video(path, frames, fps=24):
    h, w = frames[0].shape[:2]
    cmd = [assemble.ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-c:v", "libx264", "-crf", "1", "-pix_fmt", "yuv444p",
           str(path)]
    subprocess.run(cmd, input=b"".join(f.tobytes() for f in frames), check=True)


class FrameFixTests(unittest.TestCase):
    def test_watermark_is_removed_and_nothing_else_changes(self):
        clean = _scene()
        marked = _with_watermark(clean)
        h, w = clean.shape[:2]
        box = (slice(h - 40, h), slice(w - 50, w))
        self.assertGreater(np.abs(marked[box].astype(int) - clean[box]).mean(), 5)
        fixed = continuation.clean_watermark(marked)
        self.assertLess(np.abs(fixed[box].astype(int) - clean[box]).mean(), 2)
        self.assertTrue(np.array_equal(fixed[: h - 40], marked[: h - 40]))

    def test_colour_drift_is_pulled_back_to_the_original(self):
        original, drifted = _scene(), _scene(saturate=0.4)
        gain, shift = continuation.color_transfer(drifted, original)
        fixed = continuation.apply_transfer(drifted, gain, shift)
        lab = lambda im: cv2.cvtColor(im, cv2.COLOR_BGR2LAB).reshape(-1, 3).astype(float).mean(0)
        self.assertGreater(np.linalg.norm(lab(drifted) - lab(original)), 8)
        self.assertLess(np.linalg.norm(lab(fixed) - lab(original)), 2)
        self.assertTrue(np.array_equal(continuation.apply_transfer(drifted, gain, shift, t=0), drifted))

    def test_drift_ignores_colour_but_sees_a_missing_product(self):
        # Ngưỡng DRIFT_MAX đo trên clip Veo thật (xem continuation); cảnh giả chỉ kiểm hướng đo.
        original = _scene()
        colour = continuation.drift(_scene(saturate=0.4), original)
        moved = continuation.drift(_scene(shift=400), original)
        self.assertEqual(continuation.drift(original, original), 0)
        self.assertLess(colour, 0.15)
        self.assertGreater(moved, 3 * colour)

    def test_prepare_next_writes_a_clean_colour_matched_start_frame(self):
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "in.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_01.mp4"
        cv2.imwrite(str(continuation.anchor(clip)), _with_watermark(_scene(saturate=0.4)))
        out = continuation.prepare_next(clip, ref)
        self.assertEqual(out, continuation.next_image(clip))
        img = cv2.imread(str(out))
        h, w = img.shape[:2]
        corner = img[h - 40:, w - 50:].astype(int)
        self.assertLess(np.abs(corner - cv2.imread(str(ref))[h - 40:, w - 50:]).mean(), 6)


class LoopSeamTests(unittest.TestCase):
    def test_loop_cut_picks_the_frame_closest_to_the_original(self):
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "in.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "c.mp4"
        # Sản phẩm đi xa rồi quay lại gần vị trí gốc ở khung 60, sau đó đi xa tiếp.
        shifts = [abs(60 - i) * 6 + 30 for i in range(72)]
        _video(clip, [_scene(shift=x) for x in shifts])
        cut, gone = continuation.loop_cut(clip, ref, 72)
        self.assertEqual(cut, 61)  # giữ 61 khung -> khung cuối là khung 60
        self.assertLess(gone, continuation.drift(_scene(shift=shifts[-1]), _scene()))

    def test_first_frame_is_saved_without_the_veo_mark(self):
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "clip_01.mp4"
        frames = [_scene(shift=i) for i in range(6)]
        for f in frames:
            cv2.putText(f, "Veo", (650, 1255), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
        _video(clip, frames)
        out = continuation.first_frame(clip)
        self.assertEqual(out.name, "clip_01.first.png")
        img = cv2.imread(str(out))
        self.assertLess(continuation.drift(img, _scene()), 0.05)  # đúng khung 0
        corner = img[1236:1268, 640:712].astype(int)
        self.assertLess(np.abs(corner - _scene()[1236:1268, 640:712]).mean(), 25)  # chữ Veo đã xoá

    def test_next_image_keeps_the_sharpness_of_the_clip_end(self):
        # Làm mờ ảnh nối cộng dồn qua các clip (job 10: mặt nét 281 -> 65): ảnh nối phải nét như khung cuối clip.
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "clip_01.mp4"
        rng = np.random.default_rng(0)
        end = _scene()
        end[300:1100, 300:500] = np.clip(end[300:1100, 300:500] + rng.integers(-40, 40, (800, 200, 3)), 0, 255)
        cv2.imwrite(str(continuation.anchor(clip)), end)
        cv2.imwrite(str(tmp / "in.png"), _scene())
        out = cv2.imread(str(continuation.prepare_next(clip, tmp / "in.png")))
        sharp = lambda im: cv2.Laplacian(cv2.cvtColor(im[300:1100, 300:500], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
        self.assertGreater(sharp(out), 0.95 * sharp(end))

    def test_seam_frames_lead_back_to_the_first_frame(self):
        a, b = _scene(), _scene(shift=40)
        out = list(render._with_seam(iter([a, b]), 4, render.Interpolator(720, 1280)))
        self.assertEqual(len(out), 6)
        gaps = [continuation.drift(f, a) for f in out[1:]]
        self.assertTrue(all(x >= y - 1e-6 for x, y in zip(gaps, gaps[1:])), gaps)  # đi dần về khung đầu

    def test_wrong_pose_guess_never_moves_a_good_frame(self):
        # Người ngồi sau bàn (không thấy hông): MediaPipe đoán thân lệch -> không được dịch khung đã đúng (job 3).
        import numpy as np
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "in.png"
        cv2.imwrite(str(ref), _scene())
        guesses = iter([(np.array([360.0, 500.0]), 300.0), (np.array([360.0, 640.0]), 300.0)])
        with mock.patch.object(continuation, "_body", lambda f: next(guesses)):
            self.assertIsNone(continuation.body_transform(_scene(), ref))

    def test_body_position_is_pulled_back_to_the_original(self):
        m = np.float32([[1, 0, -40], [0, 1, 10]])
        frame = continuation.apply_move(_scene(), m, t=1.0)
        self.assertEqual(continuation.apply_move(frame, None) is frame, True)
        half = continuation.apply_move(_scene(), m, t=0.5)
        shifted = cv2.warpAffine(_scene(), np.float32([[1, 0, -20], [0, 1, 5]]), (720, 1280),
                                 borderMode=cv2.BORDER_REPLICATE)
        self.assertLess(np.abs(half.astype(int) - shifted).mean(), 1)


class SmallClipTests(unittest.TestCase):
    """Flow đôi khi trả link bản xem trước 360p thay vì mp4 gốc 720p (job 5, clip_05)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.small = self.tmp / "small.mp4"
        _video(self.small, [_scene(shift=i, w=360, h=640) for i in range(12)])
        self.big = self.tmp / "big.mp4"
        _video(self.big, [_scene(shift=i) for i in range(12)])

    def test_fit_size_upscales_and_keeps_every_frame(self):
        self.assertEqual(assemble.fit_size(self.small, 720, 1280), "360x640")
        info = assemble.probe(self.small)
        self.assertEqual((info["width"], info["height"]), (720, 1280))
        cap = cv2.VideoCapture(str(self.small))
        self.assertEqual(int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), 12)
        cap.release()
        self.assertIsNone(assemble.fit_size(self.big, 720, 1280))

    def test_worker_refetches_the_original_link_before_upscaling(self):
        import veo_worker as w
        files = {"preview": self.small, "original": self.big}
        session = mock.Mock()
        session.download.side_effect = lambda src, dst: Path(dst).write_bytes(files[src].read_bytes())
        session.refetch_src.return_value = "original"
        dst = self.tmp / "clip_05.mp4"
        self.assertIsNone(w._fetch(session, "preview", dst, {"aspect": "9:16"}, 5))
        session.refetch_src.assert_called_once_with("preview")
        self.assertEqual(assemble.probe(dst)["width"], 720)

    def test_worker_upscales_when_flow_only_has_the_small_one(self):
        import veo_worker as w
        session = mock.Mock()
        session.download.side_effect = lambda src, dst: Path(dst).write_bytes(self.small.read_bytes())
        session.refetch_src.return_value = None
        dst = self.tmp / "clip_05.mp4"
        self.assertEqual(w._fetch(session, "preview", dst, {"aspect": "9:16"}, 5), "360x640")
        self.assertEqual(session.download.call_count, 3)
        self.assertEqual(assemble.probe(dst)["height"], 1280)

    def test_render_names_the_clip_with_the_wrong_size(self):
        with self.assertRaises(assemble.AssembleError) as ctx:
            list(render._frames([(self.big, 12), (self.small, 12)], 720, 1280, False, {}))
        self.assertIn("small.mp4 có kích thước 360x640", str(ctx.exception))


class RenderAndLoopTests(unittest.TestCase):
    def test_colour_ramp_starts_untouched_and_ends_fully_corrected(self):
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "c.mp4"
        drifted = _scene(saturate=0.4)
        _video(clip, [drifted] * 10)
        ramp = continuation.color_transfer(drifted, _scene())
        frames = list(render._frames([(clip, 10, ramp)], 720, 1280, False, {"cleaned_frames": 0}))
        self.assertEqual(len(frames), 10)
        diff = lambda a, b: np.abs(a.astype(int) - b).mean()
        self.assertLess(diff(frames[0], drifted), 2)
        self.assertLess(diff(frames[-1], _scene()), diff(drifted, _scene()) / 3)

    def test_start_colour_is_corrected_when_the_model_repaints_the_first_frame(self):
        # Omni vẽ lại cả khung đầu (ngả màu): chỉnh từ khung đầu, rồi đi dần tới màu đích ở khung cuối.
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "c.mp4"
        red = _scene(saturate=0.4)
        _video(clip, [red] * 10)
        fix = continuation.color_transfer(red, _scene())
        frames = list(render._frames([(clip, 10, fix, None, fix)], 720, 1280, False, {"cleaned_frames": 0}))
        diff = lambda a, b: np.abs(a.astype(int) - b).mean()
        for frame in (frames[0], frames[5], frames[-1]):
            self.assertLess(diff(frame, _scene()), diff(red, _scene()) / 3)
        # Không có màu đích: về lại màu clip ở khung cuối.
        frames = list(render._frames([(clip, 10, None, None, fix)], 720, 1280, False, {"cleaned_frames": 0}))
        self.assertLess(diff(frames[0], _scene()), diff(red, _scene()) / 3)
        self.assertLess(diff(frames[-1], red), 2)

    def test_original_clips_keep_their_first_frame_and_are_joined_by_interpolation(self):
        tmp = Path(tempfile.mkdtemp())
        a, b = tmp / "a.mp4", tmp / "b.mp4"
        _video(a, [_scene(shift=i * 8) for i in range(6)])
        _video(b, [_scene(shift=i * 8) for i in range(6)])
        out = tmp / "o.mp4"
        info = render.render([(a, 5), (b, 4)], out, {}, lambda *_: None, seam_frames=3, join_frames=3)
        self.assertEqual(info["frames"], 5 + 3 + 4 + 3)
        cap = cv2.VideoCapture(str(out))
        frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(f)
        self.assertEqual(len(frames), 15)
        diff = lambda x, y: np.abs(x.astype(int) - y).mean()
        self.assertLess(diff(frames[8], _scene()), 3)  # khung đầu clip 2 (ảnh gốc) được giữ, sau 3 khung nội suy
        # khung nội suy nằm giữa khung cắt clip 1 (shift 32) và ảnh gốc
        self.assertLess(diff(frames[6], _scene(shift=16)), diff(frames[6], _scene(shift=32)))

    def test_original_clip_is_cut_where_it_comes_back_to_the_image(self):
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "clip_01.mp4"
        cv2.imwrite(str(tmp / "in.png"), _scene())
        # 8 s: đi xa dần tới giây 2,7, quay về đúng ảnh gốc ở khung 157 (giây 6,5), rồi lại đi xa.
        shifts = [3 * i if i <= 64 else round(192 * (156 - i) / 92) if i <= 156 else 4 * (i - 156)
                  for i in range(192)]
        _video(clip, [_scene(shift=s) for s in shifts])
        with mock.patch.object(quality, "STILL_MAX", 0.0):  # cảnh giả lập ít điểm ảnh chuyển động
            result = continuation.anchor_check(clip, tmp / "in.png", lambda: None)
        self.assertTrue(result["ok"], result)
        self.assertLess(abs(result["keep_frames"] - 157), 4)
        self.assertTrue(continuation.anchor(clip).exists())
        away = tmp / "clip_02.mp4"
        _video(away, [np.roll(_scene(), min(i * 3, 300), axis=1) for i in range(192)])  # người trôi hẳn sang bên
        with mock.patch.object(quality, "STILL_MAX", 0.0):
            result = continuation.anchor_check(away, tmp / "in.png", lambda: None)
        self.assertFalse(result["ok"])
        self.assertIn("Không trở về gần ảnh gốc", result["problem"])

    def test_source_covers_the_whole_length_unless_capped(self):
        self.assertEqual(assemble.source_seconds(30), 30)
        self.assertEqual(assemble.source_seconds(180), 180)  # mặc định tạo đủ cả thời lượng
        with mock.patch.object(assemble, "SOURCE_MAX_SECONDS", 60.0):
            self.assertEqual(assemble.source_seconds(180), 60)

    def test_loop_to_repeats_the_source_to_the_chosen_length(self):
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "s.mp4"
        _video(src, [_scene(shift=i * 4) for i in range(24)])  # 1 s
        assemble.loop_to(src, tmp / "o.mp4", 2.5)
        self.assertAlmostEqual(assemble.probe(tmp / "o.mp4")["duration"], 2.5, delta=0.1)


class WorkerLoopTests(unittest.TestCase):
    def test_short_source_is_looped_to_the_job_length(self):
        import veo_worker
        tmp = Path(tempfile.mkdtemp())
        job = {"id": 7, "settings": {"mode": "continuation"}, "target_seconds": 150, "image_path": str(tmp / "in.png")}
        clips = [{"file": "clip_01.mp4", "use": True, "final": True, "qa": {"ok": True, "keep_frames": 191}}]
        updates = {}
        with mock.patch.object(veo_worker, "JOBS_DIR", tmp), \
                mock.patch.object(veo_worker.render, "render",
                                  return_value={"duration": 60.0, "clips_used": 1, "pairs": 0}), \
                mock.patch.object(veo_worker, "_ramps", return_value=(None, None)), \
                mock.patch.object(veo_worker, "_check_size", return_value=None), \
                mock.patch.object(veo_worker.continuation, "loop_cut", return_value=(190, 0.1)), \
                mock.patch.object(veo_worker.assemble, "loop_to") as loop, \
                mock.patch.object(veo_worker.os, "replace"), \
                mock.patch.object(veo_worker.quality, "check_source", return_value={"ok": True}), \
                mock.patch.object(veo_worker.db, "update", lambda _id, **kw: updates.update(kw)):
            veo_worker.assemble_job(job, clips)
        loop.assert_called_once()
        self.assertEqual(loop.call_args.args[2], 150)
        self.assertEqual(updates["status"], "done")
        self.assertTrue(updates["output_info"]["looped"])
        self.assertEqual(updates["output_info"]["source_seconds"], 60.0)
        self.assertIn("lặp lại cho đủ 150s", updates["message"])
        self.assertNotIn("biến hình", updates["message"])

    def test_large_loop_drift_is_reported_with_a_hint_to_use_omni(self):
        import veo_worker
        tmp = Path(tempfile.mkdtemp())
        job = {"id": 7, "settings": {"mode": "continuation"}, "target_seconds": 60, "image_path": str(tmp / "in.png")}
        clips = [{"file": "clip_01.mp4", "use": True, "final": True, "model": "Veo 3.1 - Lite",
                  "qa": {"ok": True, "keep_frames": 191}}]
        updates = {}
        with mock.patch.object(veo_worker, "JOBS_DIR", tmp), \
                mock.patch.object(veo_worker.render, "render",
                                  return_value={"duration": 60.0, "clips_used": 1, "pairs": 0}), \
                mock.patch.object(veo_worker, "_ramps", return_value=(None, None)), \
                mock.patch.object(veo_worker, "_check_size", return_value=None), \
                mock.patch.object(veo_worker.continuation, "loop_cut", return_value=(190, 0.42)), \
                mock.patch.object(veo_worker.os, "replace"), \
                mock.patch.object(veo_worker.quality, "check_source", return_value={"ok": True}), \
                mock.patch.object(veo_worker.db, "update", lambda _id, **kw: updates.update(kw)):
            veo_worker.assemble_job(job, clips)
        self.assertIn("lệch khung đầu clip 1 nhiều (0.42)", updates["message"])
        self.assertIn("chọn Omni cho clip cuối", updates["message"])

    def test_final_clip_is_pulled_to_the_first_frame_of_clip_one(self):
        import veo_worker
        tmp = Path(tempfile.mkdtemp())
        clips_dir = tmp / "3" / "clips"
        clips_dir.mkdir(parents=True)
        first, last = _scene(), _scene(saturate=0.4)
        _video(clips_dir / "clip_01.mp4", [first] * 4)
        _video(clips_dir / "clip_02.mp4", [last] * 4)
        start = tmp / "start.png"
        cv2.imwrite(str(start), first)
        job = {"id": 3, "settings": {"mode": "continuation"}, "target_seconds": 8, "image_path": str(tmp / "in.png")}
        cv2.imwrite(job["image_path"], _scene(shift=40))
        clips = [{"file": "clip_01.mp4", "use": True, "prepared": True, "qa": {"ok": True, "keep_frames": 4}},
                 {"file": "clip_02.mp4", "use": True, "prepared": True, "final": True, "start": str(start),
                  "qa": {"ok": True, "keep_frames": 4}}]
        with mock.patch.object(veo_worker, "JOBS_DIR", tmp), \
                mock.patch.object(veo_worker, "_check_size", return_value=None), \
                mock.patch.object(veo_worker.continuation, "loop_cut", return_value=(4, 0.1)), \
                mock.patch.object(veo_worker.continuation, "color_transfer",
                                  side_effect=lambda f, ref: ("fix", ref.mean())) as transfer, \
                mock.patch.object(veo_worker.continuation, "body_transform", return_value=None) as move, \
                mock.patch.object(veo_worker.render, "render", side_effect=RuntimeError("stop")) as render_:
            with self.assertRaises(RuntimeError):
                veo_worker.assemble_job(job, clips)
        parts = render_.call_args.args[0]
        self.assertIsNone(parts[0][4])  # clip 1 giữ nguyên khung mở đầu
        target = clips_dir / "clip_01.first.png"
        self.assertEqual(move.call_args.args[1], target)
        self.assertAlmostEqual(parts[-1][2][1], continuation.read_image(target).mean())
        self.assertAlmostEqual(parts[-1][4][1], first.mean())  # khung đầu chỉnh theo ảnh đầu vào đã gửi
        self.assertEqual(transfer.call_count, 4)


if __name__ == "__main__":
    unittest.main()
