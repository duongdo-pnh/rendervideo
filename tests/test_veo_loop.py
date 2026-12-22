"""Veo continuation without drift: the Veo watermark is removed and colours are pulled back to the original
before a frame is sent as the next clip's start; clips are generated for the whole chosen length and the video
ends on its last clip (no loop back to the start)."""
import json
import shutil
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
        info = render.render([(a, 5), (b, 4)], out, {}, lambda *_: None, join_frames=3)
        self.assertEqual(info["frames"], 5 + 3 + 4)
        cap = cv2.VideoCapture(str(out))
        frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(f)
        self.assertEqual(len(frames), 12)
        diff = lambda x, y: np.abs(x.astype(int) - y).mean()
        self.assertLess(diff(frames[-1], _scene(shift=24)), 3)  # kết thúc ở khung cắt clip 2, không về khung đầu
        self.assertLess(diff(frames[8], _scene()), 3)  # khung đầu clip 2 (ảnh gốc) được giữ, sau 3 khung nội suy
        # khung nội suy nằm giữa khung cắt clip 1 (shift 32) và ảnh gốc
        self.assertLess(diff(frames[6], _scene(shift=16)), diff(frames[6], _scene(shift=32)))

    def test_seam_between_two_renderings_hands_detail_over_gradually(self):
        # Job 43: clip Omni cùng tư thế khung cuối clip Lite nhưng vẽ lại chi tiết và mềm hơn -> cắt thẳng thấy giật ở
        # đúng 1 khung. Chuyển dần chi tiết trong HANDOFF_FRAMES khung đầu clip sau, cân độ nét hai clip.
        tmp = Path(tempfile.mkdtemp())
        texture = lambda seed: (cv2.GaussianBlur(np.random.default_rng(seed).normal(0, 60, (1280, 720)).astype(np.float32), (0, 0), 2)[..., None]).astype(np.int16)  # hoa văn mịn
        sharp_tex, soft_tex = texture(2), texture(3)
        lite = [np.clip(_scene(shift=i).astype(np.int16) + sharp_tex, 0, 255).astype(np.uint8) for i in range(24)]
        omni = [cv2.GaussianBlur(np.clip(_scene(shift=23 + i).astype(np.int16) + soft_tex, 0, 255).astype(np.uint8),
                                 (0, 0), 1.2) for i in range(24)]
        a, b = tmp / "a.mp4", tmp / "b.mp4"
        _video(a, lite)
        _video(b, omni)
        parts = [(a, 24, None, None, None, 0), (b, 24, None, None, None, 0)]
        self.assertTrue(render.detail_levels(parts))  # hai clip lệch nét -> có cân
        small = lambda f: cv2.resize(f, None, fx=.25, fy=.25, interpolation=cv2.INTER_AREA).astype(np.float32)
        def worst(frames):
            steps = [np.abs(small(x) - small(y)).mean() for x, y in zip(frames, frames[1:])]
            return max(steps) / np.median(steps)
        stats = {"cleaned_frames": 0}
        new = list(render._frames(parts, 720, 1280, False, stats, detail=render.detail_levels(parts)))
        with mock.patch.object(render, "HANDOFF_JOIN_MAX", 0):
            old = list(render._frames(parts, 720, 1280, False, {"cleaned_frames": 0}))
        self.assertEqual(len(new), len(old))  # không thêm/bớt khung
        self.assertEqual(stats.get("handoff"), 1)
        self.assertLess(worst(new), worst(old) / 2)

    def test_stalls_are_not_cut_right_at_a_seam(self):
        steps = [1.0] * 40 + [0.1] * 30 + [1.0] * 40
        free, runs = render.stall_map(steps)
        kept, _ = render.stall_map(steps, protect=[55])
        self.assertTrue(runs)
        self.assertLess(len(free), len(kept))  # quanh khung 55 không bị cắt
        self.assertTrue(np.allclose(np.diff(kept[44:66]), 1.0))

    def test_seam_inside_one_rendering_is_left_alone(self):
        tmp = Path(tempfile.mkdtemp())
        a, b = tmp / "a.mp4", tmp / "b.mp4"
        _video(a, [_scene(shift=i * 2) for i in range(12)])
        _video(b, [_scene(shift=22 + i * 2) for i in range(12)])  # khung đầu b = khung cuối a
        stats = {"cleaned_frames": 0}
        parts = [(a, 12, None, None, None, 0), (b, 12, None, None, None, 0)]
        self.assertEqual(render.detail_levels(parts), [])
        list(render._frames(parts, 720, 1280, False, stats))
        self.assertNotIn("handoff", stats)

    def test_restarted_clip_keeps_its_first_frame_and_chained_clip_skips_it(self):
        tmp = Path(tempfile.mkdtemp())
        a, b, c = tmp / "a.mp4", tmp / "b.mp4", tmp / "c.mp4"
        _video(a, [_scene(shift=i * 8) for i in range(6)])
        _video(b, [_scene(shift=32 + i * 8) for i in range(6)])  # nối tiếp: khung đầu = khung cắt clip a
        _video(c, [_scene(shift=i * 8) for i in range(6)])       # bắt đầu lại từ ảnh gốc
        out = tmp / "o.mp4"
        info = render.render([(a, 5, None, None, None, 0), (b, 4, None, None, None, 0), (c, 4, None, None, None, 3)],
                             out, {}, lambda *_: None)
        self.assertEqual(info["frames"], 5 + 3 + 3 + 4)
        cap = cv2.VideoCapture(str(out))
        frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(f)
        self.assertEqual(len(frames), 15)
        diff = lambda x, y: np.abs(x.astype(int) - y).mean()
        self.assertLess(diff(frames[5], _scene(shift=40)), 3)   # khung thứ 2 của b (khung đầu b bỏ)
        self.assertLess(diff(frames[11], _scene()), 3)          # khung đầu c giữ lại, sau 3 khung nội suy
        self.assertLess(diff(frames[9], _scene(shift=28)), diff(frames[9], _scene(shift=56)))

    def test_repainted_start_frame_is_judged_by_layout_not_pixels(self):
        # Omni vẽ lại khung đầu (ở đây: sáng hơn cả khung) nhưng đúng bố cục ảnh nối -> không loại.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_02.mp4"
        _video(clip, [cv2.add(_scene(shift=i), (12, 12, 12, 0)) for i in range(30)])
        with mock.patch.object(quality, "STILL_MAX", 0.0):
            strict = continuation.analyze(clip, ref, lambda: None)
            repaint = continuation.analyze(clip, ref, lambda: None, repaint=True)
        self.assertIn("Khung đầu lệch ảnh nối", strict["problem"] or "")
        self.assertTrue(repaint["ok"], repaint)
        other = tmp / "other.png"
        cv2.imwrite(str(other), np.roll(_scene(), 200, axis=1))  # ảnh khác hẳn: vẫn bị loại
        with mock.patch.object(quality, "STILL_MAX", 0.0):
            wrong = continuation.analyze(clip, other, lambda: None, repaint=True)
        self.assertIn("Khung đầu lệch ảnh nối", wrong["problem"] or "")

    def test_clip_that_morphs_in_the_middle_is_rejected(self):
        # Đầu và cuối clip đúng ảnh gốc, giữa clip sản phẩm trôi xa rồi trở lại (không bước nhảy nào lớn).
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        shifts = [min(i, 40 - i) * 12 if i < 40 else 0 for i in range(60)]
        clip = tmp / "clip_02.mp4"
        _video(clip, [_scene(shift=s) for s in shifts])
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0), \
                mock.patch.object(continuation, "PEAK_DRIFT_MAX", 0.2):  # cảnh giả: lệch tối đa ~0,25
            peak, at, _, _ = continuation.peak_drift(clip, ref, 60, lambda: None)
            result = continuation.analyze(clip, ref, lambda: None, original=ref)
        self.assertGreater(peak, 0.2)
        self.assertAlmostEqual(at, 20 / 24, delta=4 / 24)
        self.assertIn("Biến hình", result["problem"] or "")
        steady = tmp / "clip_03.mp4"
        _video(steady, [_scene(shift=i % 4) for i in range(60)])
        with mock.patch.object(quality, "STILL_MAX", 0.0):
            self.assertLess(continuation.analyze(steady, ref, lambda: None, original=ref)["peak_drift"], 0.05)

    def test_brief_morph_is_rejected_but_slow_pose_change_is_not(self):
        # Job 27 clip 2: áo trên móc lật/méo trong ~0,5 s rồi về lại, lệch ảnh gốc chỉ 0,34 (< 0,4) nên lọt.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        brief = tmp / "clip_02.mp4"
        _video(brief, [_scene(shift=90 if 24 <= i < 34 else i % 4) for i in range(60)])
        slow = tmp / "clip_03.mp4"
        _video(slow, [_scene(shift=2 * i) for i in range(60)])  # sản phẩm trôi đều, không về lại
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0):
            bad = continuation.analyze(brief, ref, lambda: None, original=ref)
            good = continuation.analyze(slow, ref, lambda: None, original=ref)
        self.assertLess(bad["peak_drift"], continuation.PEAK_DRIFT_MAX)
        self.assertGreater(bad["morph"], continuation.MORPH_MAX)
        self.assertIn("thoáng qua ở giây 1.", bad["problem"] or "")
        self.assertLess(good["morph"], continuation.MORPH_MAX)
        self.assertNotIn("Biến hình", good["problem"] or "")

    def test_cut_is_placed_before_a_fast_swing_at_the_end(self):
        # Job 27 clip 2: 0,4 s cuối tay vung nhanh ngang người -> cắt trước cú vung, không lấy ảnh nối sau nó.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        shifts = [i for i in range(46)] + [45 + 25 * k for k in range(1, 9)] + [245] * 6
        clip = tmp / "clip_02.mp4"
        _video(clip, [_scene(shift=s) for s in shifts])
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0):
            result = continuation.analyze(clip, ref, lambda: None)
        self.assertLessEqual(result["keep_frames"], 47)
        with mock.patch.object(continuation, "BURST_RATIO", 1e9), mock.patch.object(quality, "STILL_MAX", 0.0), \
                mock.patch.object(quality, "CUT_MIN", 99.0):
            self.assertGreater(continuation.analyze(clip, ref, lambda: None)["keep_frames"], 54)  # luật cũ

    def test_agent_picks_the_anchor_and_its_motion_goes_into_the_next_prompt(self):
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_02.mp4"
        _video(clip, [_scene(shift=i) for i in range(60)])
        seen = {}

        def advisor(context, candidates, info=None):
            seen.update(context=context, candidates=candidates)
            return {"choice": len(candidates) - 1, "motion": "Tay hạ xuống.", "reason": "tay rõ"}

        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0):
            plain = continuation.analyze(clip, ref, lambda: None)
            result = continuation.analyze(clip, ref, lambda: None, advisor=advisor)
        candidates = seen["candidates"]
        self.assertTrue(2 <= len(candidates) <= continuation.ANCHOR_OPTIONS)
        times = [t for _, t, _ in seen["context"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(sorted(m for *_, m in seen["context"] if m), [f"C{k + 1}" for k in range(len(candidates))])
        self.assertAlmostEqual(candidates[0][1], (plain["keep_frames"] - 1) / 24)  # C1 = khung điểm tốt nhất
        self.assertEqual(result["keep_frames"], round(candidates[-1][1] * 24) + 1)
        self.assertIn("Tay hạ xuống.", result["next_prompt"])
        self.assertNotIn("Tay hạ xuống.", plain["next_prompt"])
        self.assertEqual(result["anchor_agent"]["choice"], len(candidates))
        other = tmp / "other.png"
        cv2.imwrite(str(other), np.roll(_scene(), 200, axis=1))
        asked = []
        with mock.patch.object(quality, "STILL_MAX", 0.0):
            bad = continuation.analyze(clip, other, lambda: None, advisor=lambda *a: asked.append(a))
        self.assertFalse(bad["ok"])
        self.assertEqual(asked, [])  # clip bị loại: không tốn lượt hỏi agent

    def _fake_faces(self, bad_from):
        # Giả điểm mặt theo ô đánh dấu ở góc khung: khung đánh dấu (mặt kém giống) 0,5, khung khác 0,8.
        def similarity(frame, original):
            return 0.5 if frame[:20, :20].mean() > 242 else 0.8
        return mock.patch.multiple(continuation.face_id, available=lambda: True, similarity=similarity)

    def _marked(self, i, bad):
        img = _scene(shift=i)  # chuyển động đều: không có khung nào yên hơn
        img[:20, :20] = 250 if bad else 235  # khác rất ít: không thành chuyển động
        return img

    def test_return_clip_is_cut_at_the_earliest_frame_close_to_the_original(self):
        # Job 43: Omni về sát ảnh gốc rồi đứng gần im tới hết clip; cắt ở khung muộn nhất giữ cả đoạn đứng im.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "orig.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_03.mp4"
        _video(clip, [_scene(shift=max(0, 40 - i)) for i in range(72)])  # tới khung 40 là đúng ảnh gốc, rồi đứng im
        late, _ = continuation.loop_cut(clip, ref, 72)
        early, drift = continuation.loop_cut(clip, ref, 72, early=continuation.RETURN_EARLY)
        self.assertGreater(late, 60)
        self.assertLessEqual(early, 44)
        self.assertLess(drift, 0.05)

    def test_anchor_candidates_without_a_face_are_never_offered(self):
        # Thẩm định 21/12: khung không nhận ra mặt (phạt FACE_MISSING) vẫn lọt vào ứng viên khi khung tốt nhất bị phạt
        # nặng ở chỗ khác; agent chọn nó thì clip sau mất hết phép kiểm mặt.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_02.mp4"
        _video(clip, [self._marked(i, i >= 52) for i in range(60)])  # 8 khung cuối: không thấy mặt
        similarity = lambda frame, original: None if frame[:20, :20].mean() > 242 else 0.8
        seen = {}
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0), \
                mock.patch.object(continuation, "FACE_MISSING", 0.5), \
                mock.patch.multiple(continuation.face_id, available=lambda: True, similarity=similarity):
            result = continuation.analyze(clip, ref, lambda: None, original=ref,
                                          advisor=lambda c, cand, **k: seen.update(cand=cand) or None)
        self.assertEqual(result["face"], 0.8)
        self.assertLessEqual(result["keep_frames"], 52)
        self.assertTrue(all(round(t * 24) < 52 for _, t in seen["cand"]))

    def test_cut_picks_a_frame_where_the_face_matches_the_original(self):
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_02.mp4"
        _video(clip, [self._marked(i, i >= 50) for i in range(60)])  # 10 khung cuối mặt kém giống
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0):
            plain = continuation.analyze(clip, ref, lambda: None, original=ref)
            with self._fake_faces(50):
                result = continuation.analyze(clip, ref, lambda: None, original=ref)
        self.assertIsNone(plain["face"])
        self.assertGreater(plain["keep_frames"], 50)
        self.assertLessEqual(result["keep_frames"], 50)
        self.assertEqual((result["face"], result["face_ref"]), (0.8, 0.8))
        self.assertTrue(result["ok"], result)

    def test_clip_whose_face_changes_is_rejected(self):
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_02.mp4"
        _video(clip, [self._marked(i, 6 <= i < 56) for i in range(60)])  # gần cả clip mặt kém giống
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0), \
                self._fake_faces(6):
            with mock.patch.object(continuation, "FACE_KEEP_MIN", 0.55):
                result = continuation.analyze(clip, ref, lambda: None, original=ref)
                with mock.patch.object(continuation, "FACE_DROP_MAX", 0.35):
                    lenient = continuation.analyze(clip, ref, lambda: None, original=ref)
            # Mặc định: tụt 0,8 -> 0,5 nhưng còn trên FACE_KEEP_MIN 0,45 -> vẫn đúng người (job 42 clip 4: 0,83 -> 0,51)
            kept = continuation.analyze(clip, ref, lambda: None, original=ref)
        self.assertEqual(result["face_median"], 0.5)
        self.assertIn("Mặt đổi người", result["problem"] or "")
        self.assertTrue(lenient["ok"], lenient)
        self.assertTrue(kept["ok"], kept)

    def test_small_face_is_judged_against_the_clip_first_frame(self):
        # Job 35, 36: ảnh gốc so với chính nó 1,00, khung đầu clip (mặt nhỏ qua mã hoá Veo) chỉ 0,62.
        tmp = Path(tempfile.mkdtemp())
        ref = tmp / "next.png"
        cv2.imwrite(str(ref), _scene())
        clip = tmp / "clip_01.mp4"
        _video(clip, [self._marked(i, i >= 6) for i in range(60)])

        def similarity(frame, original):
            corner = frame[:20, :20].mean()
            return 0.45 if corner > 242 else 0.62 if corner > 228 else 1.0
        with mock.patch.object(quality, "STILL_MAX", 0.0), mock.patch.object(quality, "CUT_MIN", 99.0), \
                mock.patch.multiple(continuation.face_id, available=lambda: True, similarity=similarity):
            result = continuation.analyze(clip, ref, lambda: None, original=ref)
        self.assertEqual((result["face_ref"], result["face_start"], result["face_median"]), (1.0, 0.62, 0.45))
        self.assertTrue(result["ok"], result)

    def test_position_fix_keeps_the_frame_sharp(self):
        # Ảnh nối mờ thì Veo giữ độ mờ đó cho cả clip sau (job 20: bilinear làm mặt 102 -> 56).
        rng = np.random.default_rng(0)
        img = cv2.GaussianBlur(rng.integers(0, 255, (1280, 720, 3), dtype=np.uint8), (3, 3), 0)
        move = np.float32([[1.021, 0, -20.1], [0, 1.021, -10.3]])
        sharp = lambda f: cv2.Laplacian(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
        self.assertGreater(sharp(continuation.apply_move(img, move)), 0.75 * sharp(img))

    def test_return_cut_picks_the_frame_closest_to_the_target(self):
        tmp = Path(tempfile.mkdtemp())
        clip, target = tmp / "r.mp4", tmp / "t.png"
        shifts = [min(i, 40 - i if i <= 40 else i - 40) * 6 for i in range(48)]  # ra xa rồi về ảnh gốc ở khung 41
        _video(clip, [_scene(shift=s) for s in shifts])
        cv2.imwrite(str(target), _scene())
        with mock.patch.object(continuation, "RETURN_EARLY", 0.0):  # khớp nhất; cắt sớm: test bên dưới
            keep, gone = continuation.return_cut(clip, target, lambda: None)
        self.assertEqual(keep, 41)
        # Cắt sớm không nhảy về khung chỉ lướt qua gần ảnh gốc ở đầu clip.
        self.assertGreater(continuation.loop_cut(clip, target, 48, early=0.02)[0], 30)
        self.assertLess(gone, 0.05)
        self.assertLess(np.abs(continuation.read_image(continuation.anchor(clip)).astype(int) - _scene()).mean(), 3)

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
    def test_short_chain_source_is_not_looped_and_ends_on_its_last_clip(self):
        import veo_worker
        tmp = Path(tempfile.mkdtemp())
        job = {"id": 7, "settings": {"mode": "continuation"}, "target_seconds": 150, "image_path": str(tmp / "in.png")}
        clips = [{"file": "clip_01.mp4", "use": True, "qa": {"ok": True, "keep_frames": 191}},
                 {"file": "clip_02.mp4", "use": True, "prepared": True, "qa": {"ok": True, "keep_frames": 150}}]
        updates = {}
        with mock.patch.object(veo_worker, "JOBS_DIR", tmp), \
                mock.patch.object(veo_worker.render, "render",
                                  return_value={"duration": 60.0, "clips_used": 2, "pairs": 0}) as encode, \
                mock.patch.object(veo_worker.render, "even_pace", return_value={"max_shift": 0}), \
                mock.patch.object(veo_worker.seam_agent, "available", return_value=False), \
                mock.patch.object(veo_worker, "_ramps", return_value=("colour", "move")), \
                mock.patch.object(veo_worker, "_start_ramp", return_value=None), \
                mock.patch.object(veo_worker, "_check_size", return_value=None), \
                mock.patch.object(veo_worker.assemble, "loop_to") as loop, \
                mock.patch.object(veo_worker.quality, "check_source", return_value={"ok": True}), \
                mock.patch.object(veo_worker.db, "update", lambda _id, **kw: updates.update(kw)):
            veo_worker.assemble_job(job, clips)
        loop.assert_not_called()
        self.assertEqual(encode.call_args.kwargs, {"intermediate": True})  # không nội suy về khung đầu
        parts = encode.call_args.args[0]
        self.assertEqual(parts[0][1:4], (191, "colour", "move"))  # khớp ảnh nối clip 2 bắt đầu
        self.assertEqual(parts[1][1:4], (150, "colour", None))     # clip cuối giữ nguyên điểm cắt, chỉ chỉnh màu
        self.assertEqual(updates["status"], "done")
        self.assertNotIn("looped", updates["output_info"])
        self.assertIn("không lặp lại video", updates["message"])


class SeamTuneTests(unittest.TestCase):
    """Rà chỗ nối trước khi ghép: chỗ giật hơn 2,5 lần chuyển động thường thì bỏ khung / chèn khung nội suy."""

    def _clips(self, b_shifts):
        tmp = Path(tempfile.mkdtemp())
        a, b = tmp / "clip_01.mp4", tmp / "clip_02.mp4"
        _video(a, [_scene(shift=2 * i) for i in range(30)])          # khung cuối: shift 58
        _video(b, [_scene(shift=s) for s in b_shifts])
        return tmp, [(a, 30), (b, len(b_shifts))]

    def test_smooth_seam_is_left_alone(self):
        _, parts = self._clips([58 + 2 * i for i in range(30)])
        tuned, report = render.tune_seams(parts)
        self.assertLessEqual(report[0]["before"], render.SEAM_RATIO_MAX)
        self.assertNotIn("cut_head", report[0])
        self.assertEqual([p[1] for p in tuned], [30, 30])
        self.assertEqual([p[5:] for p in tuned], [(0, 0), (0, 1)])  # clip sau vẫn bỏ khung đầu trùng như cũ

    def test_glitched_first_frame_is_cut(self):
        # Khung thứ 2 của clip sau giật hẳn ra rồi về lại: bỏ nó là khớp, không cần nội suy.
        tmp, parts = self._clips([58, 150] + [60 + 2 * i for i in range(28)])
        tuned, report = render.tune_seams(parts)
        r = report[0]
        self.assertGreater(r["before"], render.SEAM_RATIO_MAX)
        self.assertEqual((r["cut_head"], r["added_frames"]), (1, 0))
        self.assertLessEqual(r["after"], render.SEAM_RATIO_MAX)
        out = tmp / "out.mp4"
        info = render.render(tuned, out, {}, lambda *_: None)
        self.assertEqual(info["frames"], render._frame_count(tuned))
        self.assertEqual(info["frames"], 30 + 30 - 2)
        self.assertEqual(int(cv2.VideoCapture(str(out)).get(cv2.CAP_PROP_FRAME_COUNT)), info["frames"])

    def test_unavoidable_jump_gets_interpolated_frames(self):
        tmp, parts = self._clips([140 + 2 * i for i in range(30)])  # clip sau lệch hẳn từ đầu
        tuned, report = render.tune_seams(parts)
        r = report[0]
        self.assertGreaterEqual(r["added_frames"], render.SEAM_JOIN_RANGE[0])
        self.assertLessEqual(r["added_frames"], render.SEAM_JOIN_RANGE[1])
        self.assertLess(r["after"], r["before"])
        out = tmp / "out.mp4"
        info = render.render(tuned, out, {}, lambda *_: None)
        self.assertEqual(int(cv2.VideoCapture(str(out)).get(cv2.CAP_PROP_FRAME_COUNT)), info["frames"])

    def test_direction_reversal_at_the_seam_is_found_and_cut(self):
        # Job 37: cuối clip trước đang đi một hướng, đầu clip sau quay ngược lại (bước điểm ảnh vẫn nhỏ, chấm theo
        # tốc độ thì "đạt").
        _, parts = self._clips([58, 57, 56, 57, 58, 60] + [62 + 2 * i for i in range(24)])
        tuned, report = render.tune_seams(parts)
        r = report[0]
        self.assertLessEqual(r["before"], render.SEAM_RATIO_MAX)
        self.assertGreater(r["motion_before"], render.SEAM_MOTION_MAX)
        self.assertTrue(r["changed"])
        self.assertLessEqual(r["motion_after"], render.SEAM_MOTION_OK)

    def test_speed_jump_at_the_seam_scores_worse_than_a_smooth_join(self):
        _, smooth = self._clips([58 + 2 * i for i in range(30)])
        _, double = self._clips([58 + 4 * i for i in range(30)])  # clip sau chạy gấp đôi ngay từ đầu
        scores = []
        for parts in (smooth, double):
            parts = [tuple(p) + (None,) * 5 for p in parts]
            scans = [render._scan(p, i, lambda: None, 13, flow=True) for i, p in enumerate(parts)]
            scores.append(render._SeamMotion(parts[0], parts[1], scans[0], scans[1], 1).score(0, 0, 0)[1])
        self.assertLess(scores[0], render.SEAM_MOTION_OK)
        self.assertGreater(scores[1], scores[0] + 0.5)


def seam_agent_max():
    from veo_source import seam_agent
    return seam_agent.BRIDGE_MAX


class SeamAgentTests(unittest.TestCase):
    """Agent Antigravity quyết định cách cắt chỗ nối; bộ chấm cục bộ chỉ giữ giới hạn."""

    def _clips(self, b_shifts):
        tmp = Path(tempfile.mkdtemp())
        a, b = tmp / "clip_01.mp4", tmp / "clip_02.mp4"
        _video(a, [_scene(shift=2 * i) for i in range(30)])
        _video(b, [_scene(shift=s) for s in b_shifts])
        return tmp, [(a, 30), (b, len(b_shifts))]

    def test_agent_picks_among_scored_options_and_the_pick_is_rendered(self):
        _, parts = self._clips([140 + 2 * i for i in range(30)])  # clip sau lệch hẳn: cần cắt / nội suy
        seen = {}

        def advisor(views):
            (i, options), = views.items()
            seen.update(i=i, options=options)
            return {i: {"option": len(options) - 1, "reason": "tay liền hơn"}}

        tuned, report = render.tune_seams(parts, advisor=advisor)
        options = seen["options"]
        self.assertEqual(seen["i"], 1)
        self.assertTrue(2 <= len(options) <= render.SEAM_OPTIONS)
        for o in options:
            self.assertEqual((len(o["tail"]), len(o["head"])), (4, 4))
            self.assertEqual(o["mid"] is None, o["bridge"] == 0)
        r = report[0]
        self.assertEqual((r["by"], r["option"], r["options"], r["reason"]),
                         ("agent", len(options), len(options), "tay liền hơn"))
        self.assertEqual(tuned[1][5], options[-1]["bridge"])
        self.assertLess(r["after"], r["before"])
        out = Path(tempfile.mkdtemp()) / "out.mp4"
        info = render.render(tuned, out, {}, lambda *_: None)
        self.assertEqual(int(cv2.VideoCapture(str(out)).get(cv2.CAP_PROP_FRAME_COUNT)), info["frames"])

    def test_every_option_offered_is_close_to_the_best_score(self):
        _, parts = self._clips([140 + 2 * i for i in range(30)])
        got = {}
        _, report = render.tune_seams(parts, advisor=lambda views: got.update(views) or {})
        local = render.tune_seams(parts)[1][0]
        self.assertNotIn("by", report[0])
        self.assertEqual((report[0]["after"], report[0]["motion_after"]), (local["after"], local["motion_after"]))
        self.assertEqual(report[0]["options"], len(got[1]))

    def test_out_of_range_answer_falls_back_to_the_best_score(self):
        _, parts = self._clips([58, 150] + [60 + 2 * i for i in range(28)])
        _, report = render.tune_seams(parts, advisor=lambda views: {i: {"option": 99, "reason": ""} for i in views})
        r = report[0]
        self.assertNotIn("by", r)
        self.assertEqual((r["cut_head"], r["added_frames"]), (1, 0))

    def _fake_agy(self, tmp, payload):
        exe = tmp / "agy"
        exe.write_text("#!/bin/sh\n" f"cat <<'EOF'\n{json.dumps(payload)}\nEOF\n")
        exe.chmod(0o755)
        return str(exe)

    def test_ask_sends_every_join_in_one_call_and_checks_answers(self):
        from veo_source import seam_agent
        tmp = Path(tempfile.mkdtemp())
        f = [_scene(shift=i) for i in range(4)]
        option = {"tail": f, "mid": f[0], "head": f, "bridge": 3}
        exe = self._fake_agy(tmp, {"status": "SUCCESS", "response": "", "structured_output": {"joins": [
            {"image": "seam_01.png", "option": 2, "reason": "ok"},
            {"image": "seam_02.png", "option": 9, "reason": "ngoài"},
            {"image": "seam_09.png", "option": 1, "reason": "lạ"}]}})
        views = {1: [option, dict(option, mid=None, bridge=0)], 2: [option] * 3, 3: [option]}
        with mock.patch.object(seam_agent, "binary", return_value=exe):
            got = seam_agent.ask(tmp / "seams", views)
        self.assertEqual(got, {1: {"option": 1, "reason": "ok"}})
        sheet = cv2.imread(str(tmp / "seams" / "seam_02.png"))
        self.assertEqual(sheet.shape[1], 110 + 9 * seam_agent.THUMB_W)
        self.assertFalse((tmp / "seams" / "seam_03.png").exists())  # một cách cắt: không cần hỏi

    def test_review_clip_turns_the_agent_times_into_frames(self):
        from veo_source import seam_agent
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "c.mp4"
        _video(clip, [_scene(shift=i) for i in range(48)])
        cv2.imwrite(str(tmp / "in.png"), _scene())
        answer = {"good_until": 1.33, "cut": 1.9, "motion": "Tay hạ xuống", "problem": "tay méo", "reason": "r"}
        with mock.patch.object(seam_agent, "binary", return_value="agy"), \
                mock.patch.object(seam_agent, "_run", return_value=answer) as run:
            got = seam_agent.review_clip(tmp / "r", clip, tmp / "in.png")
        self.assertEqual(got["good_until"], 33)  # giây 1,33 = khung thứ 33
        self.assertEqual(got["cut"], 33)          # cắt không được sau chỗ còn đúng
        self.assertEqual(got["motion"], "Tay hạ xuống.")
        self.assertTrue((tmp / "r" / "clip.png").exists())
        self.assertIn("(24 fps, 2.0", run.call_args.args[1])  # độ dài clip trong lời dặn
        with mock.patch.object(seam_agent, "binary", return_value="agy"), \
                mock.patch.object(seam_agent, "_run", return_value={"good_until": "x"}):
            self.assertIsNone(seam_agent.review_clip(tmp / "r2", clip, tmp / "in.png"))

    def test_ask_anchor_returns_the_choice_and_the_motion(self):
        from veo_source import seam_agent
        tmp = Path(tempfile.mkdtemp())
        frames = [_scene(shift=i) for i in range(10)]
        exe = self._fake_agy(tmp, {"status": "SUCCESS", "response": "", "structured_output": {
            "choice": 2, "motion": "  Tay ở bên phải khung hình đang hạ xuống ", "reason": "tay rõ"}})
        context = [(f, 6 + i / 24, "C1" if i == 5 else "C2" if i == 9 else "") for i, f in enumerate(frames)]
        with mock.patch.object(seam_agent, "binary", return_value=exe):
            got = seam_agent.ask_anchor(tmp / "a", context, [(frames[5], 6.2), (frames[9], 6.4)])
        self.assertEqual(got, {"choice": 1, "motion": "Tay ở bên phải khung hình đang hạ xuống.", "reason": "tay rõ"})
        self.assertIsNotNone(cv2.imread(str(tmp / "a" / "anchor.png")))
        bad = self._fake_agy(tmp, {"status": "SUCCESS", "response": "", "structured_output": {
            "choice": 5, "motion": "x", "reason": ""}})
        with mock.patch.object(seam_agent, "binary", return_value=bad):
            self.assertIsNone(seam_agent.ask_anchor(tmp / "b", context, [(frames[5], 6.2)]))

    def test_quota_error_pauses_the_agent_until_reset(self):
        from veo_source import seam_agent
        tmp = Path(tempfile.mkdtemp())
        frames = [_scene()] * 4
        exe = self._fake_agy(tmp, {"status": "ERROR", "response": "",
                                   "error": "Individual quota reached. Resets in 2h30m5s."})
        logs = []
        with mock.patch.object(seam_agent, "binary", return_value=exe), \
                mock.patch.dict(seam_agent._status, {"at": 0.0, "ok": False}):
            option = {"tail": frames, "mid": None, "head": frames, "bridge": 0}
            self.assertEqual(seam_agent.ask(tmp / "s", {1: [option, option]}, logs.append), {})
            left = seam_agent._status["paused_until"] - __import__("time").time()
            self.assertAlmostEqual(left, 2 * 3600 + 30 * 60 + 5, delta=5)
            self.assertFalse(seam_agent.available())
        self.assertIn("quota", logs[0])


class MouthTests(unittest.TestCase):
    """Mặt dài dần qua chỗ nối khi ảnh nối đang há miệng: đo độ há miệng, phạt khung há, Nano Banana khép miệng."""

    def _mesh(self, gap):
        from types import SimpleNamespace as P
        pts = [P(x=0.5, y=0.5) for _ in range(468)]
        pts[33], pts[263] = P(x=0.4, y=0.4), P(x=0.6, y=0.4)       # mắt cách 0,2 x 100 = 20 px
        pts[13], pts[14] = P(x=0.5, y=0.6), P(x=0.5, y=0.6 + gap)
        return P(landmark=pts)

    def test_mouth_open_is_lip_gap_over_eye_width(self):
        self.assertAlmostEqual(continuation.mouth_open(self._mesh(0.03), 100, 100), 0.15, places=3)
        self.assertAlmostEqual(continuation.mouth_open(self._mesh(0.0), 100, 100), 0.0, places=3)
        self.assertIsNone(continuation.mouth_open(None, 100, 100))

    def test_open_mouth_costs_more_than_a_little_extra_motion(self):
        # job 31 clip 3: khung há 0,15 phải thua khung ngậm 0,065 dù khung ngậm đắt hơn 0,1 vì tay bắt đầu vung.
        cost = lambda m: max(0.0, m - continuation.MOUTH_CLOSED) / continuation.MOUTH_STEP
        self.assertGreater(cost(0.154) - cost(0.065), 0.1 + 0.5)
        self.assertEqual(cost(0.03), 0.0)

    def test_regen_prompt_closes_the_mouth(self):
        self.assertIn("Mouth gently closed", continuation.REGEN_PROMPT)
        self.assertIn("face length", continuation.REGEN_PROMPT)


class EncodeColorTests(unittest.TestCase):
    def test_encoding_keeps_the_colours(self):
        # Job 31: mỗi lần xuất nền xanh đậm thêm ~4 và tối đi ~2 (2 lần -> 162 thành 171). Bản trung gian 4:4:4 +
        # bản cuối nén màu chính xác: lệch nhỏ, và file ghi hệ màu như clip Veo.
        tmp = Path(tempfile.mkdtemp())
        frame = _scene()
        mid, out = tmp / "mid.mp4", tmp / "out.mp4"
        subprocess.run(render._encoder(mid, 720, 1280, 24, intermediate=True), input=frame.tobytes() * 30, check=True)
        cap = cv2.VideoCapture(str(mid))
        frames = [cap.read()[1] for _ in range(30)]
        subprocess.run(render._encoder(out, 720, 1280, 24), input=b"".join(f.tobytes() for f in frames), check=True)
        got = cv2.VideoCapture(str(out)).read()[1]
        old = frame  # cách cũ: hai lần 4:2:0 mặc định
        for k in range(2):
            path = tmp / f"old{k}.mp4"
            subprocess.run([assemble.ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                            "-s", "720x1280", "-r", "24", "-i", "-", "-c:v", "libx264", "-crf", "15",
                            "-pix_fmt", "yuv420p", str(path)], input=old.tobytes() * 3, check=True)
            old = cv2.VideoCapture(str(path)).read()[1]
        sat = lambda f: cv2.cvtColor(f, cv2.COLOR_BGR2HSV)[..., 1].astype(float).mean()
        self.assertLess(abs(sat(got) - sat(frame)), 0.5 * abs(sat(old) - sat(frame)))  # cảnh giả: 5,9 -> 2,1
        self.assertLess(np.abs(got.astype(int) - frame.astype(int)).mean(), 2.0)
        probe = subprocess.run([str(Path(assemble.ffmpeg_bin()).with_name("ffprobe")) if Path(assemble.ffmpeg_bin()).with_name("ffprobe").exists() else "ffprobe",
                                "-v", "error", "-show_entries", "stream=color_space,color_range,pix_fmt", "-of", "csv=p=0", str(out)],
                               capture_output=True, text=True).stdout
        self.assertIn("yuv420p", probe)
        self.assertIn("smpte170m", probe)


class EvenPaceTests(unittest.TestCase):
    """Làm đều nhịp: bỏ nhịp nhích 8 khung của Veo và nhịp dừng-rồi-chạy ở chỗ nối (job 29 giây 14-16)."""

    def test_steady_motion_is_left_alone(self):
        pos = render.pace_map([1.0] * 99)
        self.assertLess(np.abs(pos - np.arange(100)).max(), 1e-6)

    def test_eight_frame_tick_and_pause_are_evened_out(self):
        tick = [1.5 if i % 8 == 7 else 1.0 for i in range(120)]
        pause = [0.3] * 24 + [3.0] * 24  # đứng gần yên 1 s rồi vung nhanh
        steps = np.array(tick + pause + tick)
        pos = render.pace_map(steps)
        self.assertEqual((pos[0], pos[-1], len(pos)), (0.0, len(steps), len(steps) + 1))
        self.assertTrue((np.diff(pos) >= 0).all())
        self.assertLessEqual(np.abs(pos - np.arange(len(pos))).max(), render.PACE_SHIFT_MAX)
        moved = np.interp(pos, np.arange(len(pos)), np.concatenate([[0], np.cumsum(steps)]))
        out = np.diff(moved)
        self.assertLess(np.ptp([out[20 + q:100:8].mean() for q in range(8)]), 0.1)  # hết nhịp 8 khung
        self.assertGreater(out[125:140].mean(), 1.5 * steps[125:140].mean())    # đoạn đứng trôi nhanh hơn
        self.assertLess(out[150:165].max(), steps[150:165].max())                 # cú vung chậm lại

    def test_stall_is_shortened_but_normal_motion_is_not(self):
        steps = [1.0] * 100 + [0.3] * 24 + [1.0] * 100  # gần đứng yên 1 s giữa video
        pos, runs = render.stall_map(steps)
        self.assertEqual(len(runs), 1)
        a, b = runs[0]
        self.assertTrue(98 <= a <= 102 and 122 <= b <= 126, runs)
        cut = len(steps) + 1 - len(pos)
        self.assertTrue(10 <= cut <= 18, cut)                  # đoạn khựng chạy nhanh lên ~2,5 lần
        self.assertTrue((np.diff(pos) > 0).all())
        self.assertLess(np.abs(np.diff(pos)[:90] - 1).max(), 1e-6)  # phần thường giữ nguyên từng khung
        same, none = render.stall_map([1.0] * 224)
        self.assertEqual((len(same), none), (225, []))
        many, _ = render.stall_map(([1.0] * 20 + [0.1] * 20) * 6)
        self.assertGreaterEqual(len(many), 0.9 * 241 - 1)  # cắt tối đa STALL_CUT_MAX

    def test_video_keeps_its_frame_count(self):
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "source.mp4"
        shifts = np.cumsum([0] + [6 if i % 8 == 7 else 2 for i in range(59)])
        _video(clip, [_scene(shift=int(x)) for x in shifts])
        stats = render.even_pace(clip)
        self.assertGreater(stats["frames_interpolated"], 0)
        self.assertEqual(int(cv2.VideoCapture(str(clip)).get(cv2.CAP_PROP_FRAME_COUNT)), 60)

    def test_short_video_is_stretched_to_the_target_length(self):
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "src.mp4"
        _video(src, [_scene(shift=2 * i) for i in range(48)])
        out = tmp / "a.mp4"
        shutil.copy(src, out)
        info = render.even_pace(out, min_frames=50)
        self.assertEqual(info["frames"], 50)
        self.assertGreater(info["stretched"], 1.0)
        self.assertEqual(int(cv2.VideoCapture(str(out)).get(cv2.CAP_PROP_FRAME_COUNT)), 50)
        far = tmp / "b.mp4"
        shutil.copy(src, far)
        self.assertEqual(render.even_pace(far, min_frames=60)["frames"], int(48 * render.PACE_STRETCH_MAX))  # giãn hết mức

    def test_stall_cut_leaves_room_to_reach_the_target(self):
        # 725 khung cho mục tiêu 720, đoạn đứng yên dài: cắt khựng 10% thì giãn 6% không đủ (thẩm định 21/12).
        import numpy as np
        steps = np.ones(724)
        for start in range(30, 700, 60):
            steps[start:start + 25] = 0.05
        first, _ = render.stall_map(steps)
        self.assertLess(len(first) * render.PACE_STRETCH_MAX, 720)
        capped, _ = render.stall_map(steps, 725 - int(np.ceil(720 / render.PACE_STRETCH_MAX)))
        self.assertGreaterEqual(len(capped) * render.PACE_STRETCH_MAX, 720)

    def test_no_source_frame_is_shown_twice(self):
        # Job 37: 11 khung lặp — cú vung nhanh bị dàn chậm lại, hai vị trí liền nhau cùng làm tròn về một khung nguồn:
        # mỗi khung lặp là một lần khựng. Bản cũ: 3 khung lặp ở ca này.
        tmp = Path(tempfile.mkdtemp())
        clip = tmp / "source.mp4"
        shifts = np.cumsum([0] + [3] * 50 + [12] * 6 + [3] * 50)  # đi đều, vung nhanh 6 khung, đi đều lại
        _video(clip, [_scene(shift=int(x)) for x in shifts])
        stats = render.even_pace(clip)
        cap = cv2.VideoCapture(str(clip))
        frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(f.astype(np.int16))
        same = sum(np.abs(a - b).mean() < 0.005 for a, b in zip(frames, frames[1:]))
        self.assertEqual(same, 0, stats)


class RegenFrameTests(unittest.TestCase):
    """Sửa ảnh nối bằng Nano Banana trước clip nối tiếp: chỉ dùng ảnh giữ đúng bố cục ảnh nối."""

    def _run(self, make, settings=None):
        import veo_worker as w
        tmp = Path(tempfile.mkdtemp())
        clips_dir = tmp / "5" / "clips"
        clips_dir.mkdir(parents=True)
        original = tmp / "in.png"
        cv2.imwrite(str(original), _scene())
        nxt = clips_dir / "clip_02.next.png"
        cv2.imwrite(str(nxt), _scene(shift=30))  # ảnh nối: người đã trôi
        job = {"id": 5, "image_path": str(original),
               "settings": settings if settings is not None else {"mode": "continuation", "regen_frames": True}}
        calls = []
        self.prompts = []
        prompts = self.prompts

        class Session:
            ui = "classic"
            prompts = None

            def __init__(self, *a, **kw):
                self.prompts = prompts

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def open_project(self):
                pass

            def generate_image(self, images, prompt, out, aspect="9:16"):
                calls.append([Path(i).name for i in images])
                self.prompts.append(prompt)
                img = make()
                if img is None:
                    raise w.flow.FlowError("Flow báo tạo ảnh không thành công.", step="image")
                cv2.imwrite(str(out), cv2.resize(img, (360, 640)))  # Nano Banana trả cỡ khác
                return "Nano Banana 3"

        with mock.patch.object(w, "JOBS_DIR", tmp), mock.patch.object(w.flow, "FlowSession", Session):
            first = w._regen_start(job, nxt, lambda m: None)
            again = w._regen_start(job, nxt, lambda m: None)
        return first, again, calls, nxt

    def test_layout_kept_is_used_and_reused(self):
        (image, info), (image2, _), calls, nxt = self._run(lambda: _scene(shift=28))
        self.assertEqual(image.name, "clip_02.regen.png")
        self.assertEqual(image2, image)
        self.assertEqual(calls, [["clip_02.next.png", "in.png"]])  # ảnh 1 = ảnh nối, ảnh 2 = ảnh gốc; lần 2 dùng lại
        self.assertEqual(cv2.imread(str(image)).shape[:2], cv2.imread(str(nxt)).shape[:2])
        self.assertLessEqual(info["layout"], continuation.REGEN_LAYOUT_MAX)

    def test_moved_layout_or_flow_error_falls_back_to_the_prepared_frame(self):
        for make, tries in ((lambda: np.roll(_scene(), 250, axis=1), continuation.REGEN_TRIES), (lambda: None, 1)):
            (image, info), (image2, _), calls, nxt = self._run(make)
            self.assertEqual((image, image2), (nxt, nxt))
            self.assertFalse(info["ok"])
            self.assertEqual(len(calls), tries)  # bố cục lệch: thử lại 1 lần; Flow lỗi: thôi; lượt sau dùng lại

    def test_copy_of_the_original_is_retried_with_a_stricter_prompt(self):
        # Nano Banana hay trả về gần nguyên ảnh gốc (job 20, 23, 27): thử lại, lần sau giữ bố cục thì dùng.
        outputs = iter([np.roll(_scene(), 250, axis=1), _scene(shift=28)])
        (image, info), _, calls, nxt = self._run(lambda: next(outputs))
        self.assertEqual(image.name, "clip_02.regen.png")
        self.assertEqual((info["tries"], len(calls)), (2, 2))
        self.assertGreater(info["first"]["layout"], continuation.REGEN_LAYOUT_MAX)

    def test_open_mouth_regen_is_retried_with_a_closed_mouth_prompt(self):
        problems = iter(["miệng đang há 0.15 (ảnh gốc 0.03)", None])
        with mock.patch.object(continuation, "start_face_problem", lambda *a: next(problems)):
            (image, info), _, calls, nxt = self._run(lambda: _scene(shift=28))
        self.assertEqual(image.name, "clip_02.regen.png")
        self.assertEqual(info["tries"], 2)
        self.assertIn("miệng", info["first"]["problem"])
        self.assertNotIn(continuation.REGEN_MOUTH_LINE, self.prompts[0])
        self.assertIn(continuation.REGEN_MOUTH_LINE, self.prompts[1])

    def test_open_mouth_after_both_tries_keeps_the_prepared_frame(self):
        with mock.patch.object(continuation, "start_face_problem", lambda *a: "mặt dài 1.330 (ảnh gốc 1.280)"):
            (image, info), _, calls, nxt = self._run(lambda: _scene(shift=28))
        self.assertEqual(image, nxt)  # worker đo lại ảnh này và bắt đầu lại từ ảnh gốc
        self.assertFalse(info["ok"])
        self.assertEqual(len(calls), continuation.REGEN_TRIES)

    def test_regen_with_a_less_similar_face_is_not_used(self):
        tmp = Path(tempfile.mkdtemp())
        original, prepared, raw = tmp / "in.png", tmp / "next.png", tmp / "raw.jpg"
        cv2.imwrite(str(original), _scene())
        cv2.imwrite(str(prepared), _scene(shift=30))
        cv2.imwrite(str(raw), _scene(shift=28))
        faces = iter([0.6, 0.7])  # ảnh sửa 0,6 < ảnh nối cũ 0,7
        with mock.patch.object(continuation.face_id, "similarity", lambda *a: next(faces)):
            ok, info = continuation.regen_check(raw, prepared, original, tmp / "out.png")
        self.assertFalse(ok)
        self.assertEqual((info["face"], info["face_before"]), (0.6, 0.7))

    def test_off_or_restart_from_original_does_nothing(self):
        import veo_worker as w
        (image, info), _, calls, nxt = self._run(lambda: _scene(), settings={"mode": "continuation"})
        self.assertEqual((image, info, calls), (nxt, None, []))
        self.assertEqual(w._regen_start({"settings": {"regen_frames": True}}, "/x/in.png", print), (Path("/x/in.png"), None))

    def test_regenerated_start_is_joined_by_interpolation(self):
        import veo_worker as w
        self.assertEqual(w._join_for({"regen": True, "qa": {"start": 0.9}}), w.REPAINT_JOIN_FRAMES)
        self.assertEqual(w._join_for({"qa": {"start": 0.9}}), 0)


if __name__ == "__main__":
    unittest.main()
