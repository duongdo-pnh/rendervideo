"""Daemon tạo source Veo 3: lấy job trong veo_jobs, tạo clip trên Google Flow rồi ghép source.

Khởi động:  ./venv/bin/python -u veo_worker.py   (backend/workers.py tự bật cùng các worker khác)

Chế độ nối tiếp tạo từng clip trong dự án Flow riêng, dùng khung cuối đã chọn và prompt
từ MediaPipe. Hai chế độ đều hỗ trợ nội suy và xử lý nền xanh trên CPU.

Chế độ xuôi + ngược:
  1. Mở một dự án mới trên Flow; cài đặt: Video, Khung hình, tỉ lệ khung, model Veo, 720p, số video mỗi lượt.
  2. Lặp: gắn ảnh làm khung đầu, gửi prompt, chờ video, tải về uploads/veo/<id>/clips/ — tới khi đủ clip.
     Veo từ chối vì chính sách: thêm câu khẳng định mục đích quảng cáo (tăng dần) rồi gửi lại.
     Mỗi clip tải về được tự kiểm (veo_source/quality.py): khung đầu lệch ảnh gốc, nhảy hình / cắt cảnh,
     đứng hình -> bỏ chọn, không tính vào số clip cần, tạo bù.
     Lúc kiểm cũng chọn điểm quay đầu cho từng clip (khoảnh khắc chậm nhất từ giây 6) -> đảo chiều không giật.
     Tạo tới khi đủ số clip VÀ đủ thời lượng (clip quay đầu sớm thì ngắn hơn, có thể cần thêm clip).
  3. Ghép xuôi + đảo ngược các clip đạt thành source (veo_source/assemble.py), rồi kiểm lại cả source.
Clip đã tải được giữ lại: job bị ngắt giữa chừng (cập nhật app, mất điện) chạy tiếp phần còn thiếu.

Cấu hình (env, đều có mặc định):
  VEO_MAX_POLICY_RETRIES = 4    (số lần liên tiếp Veo từ chối vì chính sách thì dừng job)
  VEO_MAX_ERRORS         = 3    (số lỗi khác liên tiếp — giao diện, mạng — thì dừng job)
  VEO_MAX_BAD_CLIPS      = 6    (số clip lỗi tối đa mỗi job; quá thì thôi tạo bù, ghép bằng clip đạt)
  VEO_GENERATE_TIMEOUT   = 900  (giây chờ mỗi lượt tạo)
"""
import fcntl
import math
import os
import sys
import time
import traceback
from pathlib import Path

_envbin = os.path.dirname(sys.executable)
if _envbin and _envbin not in os.environ.get("PATH", "").split(os.pathsep):
    os.environ["PATH"] = _envbin + os.pathsep + os.environ.get("PATH", "")

import app_updater
import database as db_main
from veo_source import assemble, flow, prompts, quality
from veo_source import db, continuation, render

ROOT = Path(__file__).resolve().parent
JOBS_DIR = ROOT / "uploads" / "veo"
WORKER_LOCK_PATH = ROOT / ".veo_worker.lock"
_WORKER_LOCK_FILE = None
POLL_SECONDS = 3
LOGIN_RETRY_SECONDS = 60


def _log(msg):
    print(f"[veo-worker {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _int_env(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _acquire_worker_lock():
    global _WORKER_LOCK_FILE
    lock_file = open(WORKER_LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.seek(0)
        owner = lock_file.read().strip() or "unknown"
        lock_file.close()
        _log(f"another veo worker is already running (pid={owner}); exiting")
        return False
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    _WORKER_LOCK_FILE = lock_file
    return True


class Cancelled(Exception):
    pass


def job_dir(job_id):
    return JOBS_DIR / str(job_id)


def _existing_clips(job):
    """Clip đã tải của job (bỏ mục mà file đã mất)."""
    return [c for c in job["clips"] if (job_dir(job["id"]) / "clips" / c["file"]).is_file()]


def _good(clips):
    return sum(1 for c in clips if c.get("use", True))


def _bad(clips):
    return sum(1 for c in clips if c.get("qa") and not c["qa"].get("ok", True))


def _turn_min(settings):
    """Job cũ (trước khi có tuỳ chọn này) cũng dùng điểm quay đầu tự chọn."""
    return float(settings.get("turn_min_seconds", assemble.TURN_MIN_SECONDS) or 0)


def _keep(settings):
    return float(settings.get("keep_seconds", assemble.KEEP_SECONDS))


def _turns(clips, settings):
    """Điểm quay đầu đã đo lúc tự kiểm (chỉ dùng khi đo cùng chế độ với cài đặt hiện tại)."""
    tm = _turn_min(settings)
    return [c["qa"]["turn"] if c.get("qa", {}).get("turn") and c["qa"].get("turn_min") == tm else None
            for c in clips]


def _covered(clips, settings, fps=24.0):
    """Thời lượng source ghép được từ các clip đang dùng (theo điểm quay đầu đã đo)."""
    use = [c for c in clips if c.get("use", True)]
    if settings.get("mode") == "continuation":
        return (sum(c["qa"]["keep_frames"] for c in use) - max(0, len(use)-1)) / fps
    if settings.get("mode") == "original":
        return sum(c["qa"]["keep_frames"] + JOIN_FRAMES for c in use if c.get("qa")) / fps
    default = assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
    keeps = [max(2, int(round((t or default) * fps))) for t in _turns(use, settings)]
    return assemble.covered_seconds(keeps, fps, int(settings.get("blend_frames", assemble.BLEND_FRAMES)))


# Mỗi clip nối tiếp góp tối đa chừng này (n-1 khung của clip 8 giây 24 FPS).
CHAIN_CLIP_SECONDS = 191 / 24
# Đoạn chuyển từ khung cuối source về khung đầu (nội suy optical flow) để source lặp lại liền mạch.
SEAM_FRAMES = _int_env("VEO_SEAM_FRAMES", 18)
# Độ lệch (continuation.drift) giữa khung cắt cuối và khung đầu clip 1 mà chỗ loop bắt đầu trông như biến hình.
# Trong cùng một clip ~0,2 (job 10 clip 1); clip cuối Veo 3.1 Lite (bỏ qua khung "Kết thúc"): 0,37-0,42.
LOOP_WARN = 0.3
# Bước điều khiển giao diện Flow (lỗi ở đây tính vào bộ đếm đổi giao diện cũ <-> Tác nhân Flow).
UI_STEPS = {"open", "settings", "frame", "prompt", "submit", "generate"}
UI_NAMES = {"classic": "cũ", "agent": "Tác nhân Flow (/animate)"}
# Chế độ từ ảnh gốc: số khung nội suy giữa hai clip (và ở chỗ loop), 24 FPS.
JOIN_FRAMES = _int_env("VEO_JOIN_FRAMES", 12)


def _previous(job, clips):
    """Khung đầu + gợi ý chuyển động cho clip nối tiếp sau: khung nối của clip đang dùng gần nhất, đã xoá chữ
    Veo và chỉnh màu về ảnh gốc (gửi thẳng khung Veo tạo thì chữ Veo phóng to và màu trôi dần qua các clip)."""
    for clip in reversed(clips):
        if clip.get("use", True):
            path = job_dir(job["id"]) / "clips" / clip["file"]
            if not continuation.anchor(path).exists():
                continuation.restore_anchor(path, clip["qa"]["keep_frames"])
            image = continuation.next_image(path)
            if not image.exists():
                image = continuation.prepare_next(path, job["image_path"])
            return image, clip["qa"]["next_prompt"]
    return job["image_path"], ""


def _model_for(settings, final):
    """Model của lượt tạo: clip cuối (nối tiếp) có thể dùng model riêng — vd. Omni bám khung "Kết thúc",
    Veo 3.1 Lite thì bỏ qua khung đó."""
    model = settings.get("model", "fast")
    return (settings.get("final_model") or model) if final else model


def _loop_target(job, clips):
    """Khung đầu (đã xoá chữ Veo) của clip mở đầu source; None nếu chưa có clip đạt."""
    first = next((c for c in clips if c.get("use", True)), None)
    path = job_dir(job["id"]) / "clips" / first["file"] if first else None
    return continuation.first_frame(path) if path and path.is_file() else None


def _needs_final(job, clips):
    """Clip tiếp theo là clip cuối của chuỗi (prompt nhắc trở về gần tư thế ảnh gốc) khi chỉ còn thiếu một clip."""
    short = assemble.source_seconds(job["target_seconds"]) - _covered(clips, job["settings"])
    return short <= CHAIN_CLIP_SECONDS


def review_clips(job, clips):
    """Tự kiểm các clip chưa kiểm; clip lỗi bị bỏ chọn. Lưu kết quả vào DB. Trả về số clip lỗi mới."""
    todo = {i for i, c in enumerate(clips) if "qa" not in c}
    if not todo:
        return 0
    paths = [job_dir(job["id"]) / "clips" / c["file"] for c in clips]
    if job["settings"].get("mode") == "original":
        for i in sorted(todo):
            db.update(job["id"], message=f"Đang tìm điểm cắt giống ảnh gốc nhất của clip {i+1}")
            result = continuation.anchor_check(paths[i], job["image_path"], lambda: _check_cancel(job["id"]))
            clips[i]["qa"] = result
            if not result["ok"]:
                clips[i]["use"] = False
                _log(f"job {job['id']}: {clips[i]['file']} bị loại: {result['problem']}")
            db.update(job["id"], clips=clips)
        return sum(not clips[i]["qa"]["ok"] for i in todo)
    if job["settings"].get("mode") == "continuation":
        for i in sorted(todo):
            image, _ = _previous(job, clips[:i])
            db.update(job["id"], message=f"MediaPipe đang phân tích cuối clip {i+1}")
            result = continuation.analyze(paths[i], image, lambda: _check_cancel(job["id"]),
                                          original=job["image_path"])
            clips[i]["qa"] = result
            if not result["ok"]:
                clips[i]["use"] = False
            db.update(job["id"], clips=clips)
        return sum(not clips[i]["qa"]["ok"] for i in todo)
    extra = {}
    if job["settings"].get("mode") == "hybrid":
        def picker(path, steps, fps, earliest):
            db.update(job["id"], message=f"MediaPipe đang chọn điểm đảo chiều {Path(path).name}")
            return continuation.hybrid_turn(path, steps, fps, earliest, lambda: _check_cancel(job["id"]))
        extra["turn_picker"] = picker
    try:
        results = quality.check_clips(paths, job["image_path"], _keep(job["settings"]), only=todo,
                                      turn_min_seconds=_turn_min(job["settings"]), **extra)
    except Exception as e:  # không kiểm được thì vẫn dùng clip, chỉ ghi lại để biết
        if extra or isinstance(e, Cancelled):
            raise
        _log(f"job {job['id']}: quality check failed: {e}")
        results = {i: {"ok": True, "problem": None, "error": str(e)} for i in todo}
    new_bad = 0
    for i, r in results.items():
        clips[i]["qa"] = r
        if not r.get("ok", True):
            clips[i]["use"] = False
            new_bad += 1
            _log(f"job {job['id']}: {clips[i]['file']} bị loại: {r['problem']}")
    db.update(job["id"], clips=clips)
    return new_bad


def _check_size(path, settings):
    """(rộng, cao) nếu clip nhỏ hơn 720p của job, None nếu đủ."""
    want = assemble.target_size(settings.get("aspect", "9:16"))
    info = assemble.probe(path)
    got = (info["width"], info["height"])
    return got if got[0] < want[0] or got[1] < want[1] else None


def _fetch(s, src, dst, settings, job_id, attempts=3):
    """Tải clip; nếu Flow trả bản xem trước nhỏ hơn 720p thì lấy lại link gốc (không tốn credit). Vẫn nhỏ thì
    phóng lên 720p để ghép được. Trả về kích thước cũ "WxH" khi đã phóng, None khi clip đủ 720p."""
    for attempt in range(1, attempts + 1):
        s.download(src, dst)
        got = _check_size(dst, settings)
        if got is None:
            return None
        _log(f"job {job_id}: {dst.name} tải về chỉ {got[0]}x{got[1]} (link {src[:90]}…) — "
             f"lấy lại link gốc ({attempt}/{attempts})")
        src = s.refetch_src(src) or src
    small = assemble.fit_size(dst, *assemble.target_size(settings.get("aspect", "9:16")))
    _log(f"job {job_id}: {dst.name} Flow chỉ trả {small} — đã phóng lên 720p")
    return small


def _fit_clips(job, clips, use):
    """Clip cũ tải nhầm bản nhỏ (trước khi có _fetch): phóng lên 720p trước khi ghép."""
    for c in use:
        path = job_dir(job["id"]) / "clips" / c["file"]
        if _check_size(path, job["settings"]) is not None:
            c["upscaled_from"] = assemble.fit_size(path, *assemble.target_size(job["settings"].get("aspect", "9:16")))
            _log(f"job {job['id']}: {c['file']} chỉ {c['upscaled_from']} — đã phóng lên 720p")
            db.update(job["id"], clips=clips)


def _check_cancel(job_id):
    if db.cancel_requested(job_id):
        raise Cancelled()


def generate_clips(job):
    """Tạo cho tới khi đủ clips_needed clip. Trả về danh sách clip (đã lưu vào DB sau mỗi clip)."""
    job_id = job["id"]
    settings = job["settings"]
    chain = settings.get("mode") == "continuation"
    from_original = settings.get("mode") == "original"
    outputs = 1 if chain else int(settings.get("outputs", 2))
    clips = _existing_clips(job)
    review_clips(job, clips)
    needed = job["clips_needed"]
    max_bad = _int_env("VEO_MAX_BAD_CLIPS", 6)

    target = assemble.source_seconds(job["target_seconds"])  # đủ cả thời lượng (trừ khi đặt VEO_SOURCE_MAX_SECONDS)

    def finished():
        """Đủ số clip và đủ thời lượng (theo điểm quay đầu thật), hoặc đã quá nhiều clip lỗi."""
        nonlocal needed
        if from_original:
            short = target - _covered(clips, settings)
            if short <= 0 or _bad(clips) >= max_bad:
                return True
            needed = _good(clips) + math.ceil(short / continuation.ANCHOR_CLIP_SECONDS)
            db.update(job_id, clips_needed=needed)
            return False
        if chain:
            short = target - _covered(clips, settings)
            if short <= 0:
                return True
            if _bad(clips) >= max_bad:
                raise assemble.AssembleError("Đã đạt giới hạn clip lỗi. Kiểm tra chuỗi trước khi tạo tiếp.")
            needed = _good(clips) + math.ceil(short / CHAIN_CLIP_SECONDS)
            db.update(job_id, clips_needed=needed)
            return False
        if _bad(clips) >= max_bad:
            return True
        if _good(clips) < needed:
            return False
        short = target - _covered(clips, settings)
        if short <= 0:
            return True
        # Clip quay đầu sớm nên ngắn hơn dự tính: tăng số clip cần (hiện trên giao diện) rồi tạo tiếp.
        per_clip = 2 * assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
        if settings.get("mode") == "hybrid":
            per_clip = 16
        needed = _good(clips) + max(1, math.ceil(short / per_clip))
        db.update(job_id, clips_needed=needed)
        _log(f"job {job_id}: thiếu {short:.1f}s -> cần {needed} clip")
        return False

    if finished():
        if not _good(clips):
            raise assemble.AssembleError("Không còn clip đạt để ghép.")
        return clips
    clips_dir = job_dir(job_id) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    image, hint, final, end = job["image_path"], "", False, None
    policy_failures = job["policy_failures"]
    policy_streak, errors = 0, 0
    max_policy = _int_env("VEO_MAX_POLICY_RETRIES", 4)
    max_errors = _int_env("VEO_MAX_ERRORS", 3)
    generations = job["generations"]

    def progress(msg):
        db.update(job_id, message=msg)

    while not finished():
        _check_cancel(job_id)
        if chain:
            image, hint = _previous(job, clips)
            final = _needs_final(job, clips)
            hint = "\n".join(x for x in (hint, continuation.FINAL_LINE if final else "") if x)
            # Clip cuối: khung "Kết thúc" = khung đầu của clip 1 (không phải ảnh gốc) -> source về đúng khung mở đầu.
            end = _loop_target(job, clips) if final else None
        progress(f"Mở Google Flow ({_good(clips)}/{needed} clip đạt)" + (" · clip cuối" if final else ""))
        ui = flow.preferred_ui()
        try:
            with flow.FlowSession(job_dir(job_id) / "debug", log=_log) as s:
                s.open_project()
                ui = s.ui or ui
                flow_info = s.apply_settings(aspect=settings.get("aspect", "9:16"), outputs=outputs,
                                             model=_model_for(settings, final)) or {}
                if chain and s.frame_attached():
                    raise flow.FlowError("Flow còn giữ ảnh cũ, cần mở dự án mới.", step="frame")
                while not finished():
                    _check_cancel(job_id)
                    level = prompts.policy_level_for(job["options"], policy_failures)
                    if from_original:  # về lại tư thế ảnh gốc; chuyển động đổi theo lượt
                        hint = continuation.anchor_hint(generations)
                    text = prompts.final_prompt((hint + "\n\n" if hint else "") + job["prompt"], level)
                    generations += 1
                    db.update(job_id, generations=generations)
                    progress(f"Lượt {generations}: đang tạo trên Flow ({_good(clips)}/{needed} clip đạt)")

                    def waiting(seconds, got, n=generations, have=_good(clips)):
                        _check_cancel(job_id)
                        db.update(job_id, message=f"Lượt {n}: Veo đang tạo… {seconds // 60}:{seconds % 60:02d} "
                                                  f"({have + got}/{needed} clip)")

                    try:
                        srcs = s.generate(text, image, expected=outputs, on_wait=waiting, end_image_path=end)
                    except flow.PolicyRejected as e:
                        policy_failures += 1
                        policy_streak += 1
                        db.update(job_id, policy_failures=policy_failures, debug=e.debug)
                        _log(f"job {job_id}: policy rejection #{policy_streak}")
                        if policy_streak >= max_policy:
                            raise flow.FlowError(
                                f"Veo 3 từ chối {policy_streak} lần liên tiếp vì chính sách, kể cả khi đã thêm câu "
                                f"khẳng định mục đích quảng cáo. Thử sửa prompt hoặc ảnh rồi bấm Thử lại.",
                                step="policy", debug=e.debug, retryable=False)
                        progress(f"Veo báo vi phạm chính sách — gửi lại với câu khẳng định mục đích "
                                 f"(lần {policy_streak}/{max_policy})")
                        continue
                    policy_streak = 0
                    for src in srcs[:outputs]:
                        number = len(clips) + 1
                        while (clips_dir / f"clip_{number:02d}.mp4").exists():
                            number += 1
                        name = f"clip_{number:02d}.mp4"
                        small = _fetch(s, src, clips_dir / name, settings, job_id)
                        clips.append({"file": name, "use": True, "generation": generations,
                                      **({"upscaled_from": small} if small else {}),
                                      "policy_level": level, "model": flow_info.get("model"),
                                      "created": time.time(), "motion_prompt": hint, "final": final,
                                      # bắt đầu từ ảnh gốc hoặc khung nối đã xử lý (prepare_next): màu và
                                      # vị trí đầu clip đã đúng ảnh gốc, nên clip trước được kéo dần về đó
                                      "prepared": chain,
                                      # ảnh đầu vào gửi Flow: đo màu khung đầu lệch bao nhiêu (Omni đổi màu)
                                      **({"start": str(image)} if chain or from_original else {})})
                        db.update(job_id, clips=clips)
                    progress(f"Lượt {generations}: đang tự kiểm clip")
                    if review_clips(job, clips):
                        progress(f"Lượt {generations}: {_bad(clips)} clip lỗi đã bị loại, tạo bù "
                                 f"({_good(clips)}/{needed} clip đạt)")
                    errors = 0
                    flow.ui_result(ui, True)
                    if chain:
                        break  # Flow giữ ảnh cũ, mở dự án riêng cho khung mới
        except (Cancelled, flow.NotLoggedIn):
            raise
        except flow.FlowError as e:
            if not e.retryable:
                raise
            errors += 1
            db.update(job_id, debug=e.debug)
            _log(f"job {job_id}: flow error #{errors} at {e.step} ({ui}): {e}")
            # Lỗi ở bước điều khiển giao diện: đủ UI_FAIL_LIMIT lần liên tiếp thì đổi sang giao diện kia
            # (cũ <-> Tác nhân Flow) và cho job thêm lượt thử.
            if e.step in UI_STEPS:
                switched = flow.ui_result(ui, False)
                if switched:
                    _log(f"job {job_id}: giao diện {ui} lỗi {flow.UI_FAIL_LIMIT} lần, chuyển sang {switched}")
                    progress(f"Giao diện Flow {UI_NAMES[ui]} lỗi liên tiếp — chuyển sang {UI_NAMES[switched]}")
                    errors = 0
                    time.sleep(5)
                    continue
            if errors >= max_errors:
                raise
            progress(f"Lỗi Flow ({e}); thử lại lần {errors + 1}/{max_errors}")
            time.sleep(10)
    if not _good(clips):
        raise flow.FlowError(
            f"Cả {len(clips)} clip Veo tạo ra đều lỗi (khung đầu lệch ảnh, nhảy hình hoặc đứng hình). "
            f"Xem lý do dưới từng clip; có thể chọn lại clip rồi Ghép lại, hoặc sửa prompt/ảnh rồi Thử lại.",
            step="quality", retryable=False)
    return clips


def _ramps(path, clip, job, frame_count=None, target=None):
    """(màu, vị trí) kéo khung cuối được giữ của clip về ảnh gốc: ((gain, shift) | None, ma trận 2x3 | None).
    frame_count: số khung giữ khác điểm nối đã lưu (clip cuối cắt lại để loop).
    target: ảnh đích thay ảnh gốc (clip cuối: khung đầu clip 1, nơi source lặp lại)."""
    import cv2
    try:
        if frame_count:
            cap = cv2.VideoCapture(str(path))
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_count - 1)
            ok, frame = cap.read()
            cap.release()
            if not ok:
                raise RuntimeError("không đọc được khung cắt")
        else:
            anchor = continuation.anchor(path)
            if not anchor.exists():
                continuation.restore_anchor(path, clip["qa"]["keep_frames"])
            frame = continuation.read_image(anchor)
        target = target or job["image_path"]
        return (continuation.color_transfer(frame, continuation.read_image(target)),
                continuation.body_transform(frame, target))
    except Exception as e:
        _log(f"job {job['id']}: không chỉnh được màu/vị trí {Path(path).name}: {e}")
        return None, None


def _start_ramp(path, clip, job, default=None):
    """(gain, shift) đưa màu khung đầu clip về ảnh đầu vào đã gửi Flow. Veo 3.1 Lite giữ nguyên ảnh đó (gần như
    không chỉnh), Omni vẽ lại cả khung đầu (vd. ngả đỏ): không chỉnh thì chỗ nối nhảy màu. None nếu không đo được."""
    start = clip.get("start") or default
    if not start or not Path(start).is_file():
        return None
    try:
        return continuation.color_transfer(continuation.read_image(path), continuation.read_image(start))
    except Exception as e:
        _log(f"job {job['id']}: không đo được màu khung đầu {Path(path).name}: {e}")
        return None


def assemble_job(job, clips):
    job_id = job["id"]
    use = [c for c in clips if c.get("use", True)]
    if not use:
        raise assemble.AssembleError("Chưa chọn clip nào để ghép.")
    settings = job["settings"]
    out = job_dir(job_id) / "source.mp4"
    chain = settings.get("mode") == "continuation"
    post = settings.get("interpolate") or settings.get("clean_logo")
    db.update(job_id, status="assembling", message=f"Đang ghép {len(use)} clip")

    def progress(done, total):
        _check_cancel(job_id)
        db.update(job_id, message=f"Đang ghép: cặp {done}/{total}")

    def encoding(done, total):
        _check_cancel(job_id)
        db.update(job_id, message=f"Xuất video trên CPU · {done}/{total} khung")

    _fit_clips(job, clips, use)
    paths = [job_dir(job_id) / "clips" / c["file"] for c in use]
    if settings.get("mode") == "original":
        # Mọi clip bắt đầu từ ảnh gốc: màu mỗi clip chỉnh về ảnh gốc ở khung đầu và khung cắt (Veo đẩy màu nhẹ
        # trong mỗi clip), giữa hai clip và ở chỗ loop là JOIN_FRAMES khung nội suy.
        parts = [(path, c["qa"]["keep_frames"], _ramps(path, c, job)[0], None,
                  _start_ramp(path, c, job, default=job["image_path"]))
                 for path, c in zip(paths, use)]
        info = render.render(parts, out, settings, encoding, seam_frames=JOIN_FRAMES, join_frames=JOIN_FRAMES)
    elif chain:
        # Màu mỗi clip được kéo dần về ảnh gốc tới khung nối, khớp với ảnh nối đã chỉnh màu mà clip sau bắt đầu.
        # Chỉ kéo màu/vị trí một clip về ảnh gốc khi clip sau bắt đầu từ khung đã xử lý (job cũ: khung thô, kéo
        # thì chỗ nối nhảy) — và clip cuối (về khung đầu để loop).
        # Clip 1 giữ nguyên màu khung đầu: đó là khung mở đầu source, nơi clip cuối quay về.
        target = _loop_target(job, use) or job["image_path"]
        parts = [(path, c["qa"]["keep_frames"],
                  *(_ramps(path, c, job, target=target) if i == len(use) - 1 else
                    _ramps(path, c, job) if use[i + 1].get("prepared") else (None, None)),
                  _start_ramp(path, c, job) if i else None)
                 for i, (path, c) in enumerate(zip(paths, use))]
        # Loop: cắt clip cuối ở khung giống khung đầu clip 1 nhất, kéo màu/vị trí về khung đó, rồi nội suy về khung
        # đầu (không nhờ Veo quay về).
        last, keep, start = parts[-1][0], parts[-1][1], parts[-1][4]
        cut, gone = continuation.loop_cut(last, target, keep, move=parts[-1][3])
        parts[-1] = (last, cut, *_ramps(last, use[-1], job, frame_count=cut, target=target), start)
        _log(f"job {job_id}: loop cắt {last.name} ở khung {cut}/{keep} (lệch khung đầu clip 1 {gone:.2f})")
        info = render.render(parts, out, settings, encoding, seam_frames=SEAM_FRAMES)
        info["loop_cut"] = {"clip": last.name, "frames": cut, "drift": round(gone, 3)}
    else:
        raw = out.with_name("source.raw.mp4") if post else out
        info = assemble.assemble(paths, raw, target_seconds=assemble.source_seconds(job["target_seconds"]),
                                 keep_seconds=_keep(settings),
                                 blend_frames=int(settings.get("blend_frames", assemble.BLEND_FRAMES)),
                                 work_dir=str(job_dir(job_id) / "work"), progress=progress,
                                 turn_min_seconds=_turn_min(settings), turns=_turns(use, settings))
        if post:
            try:
                result = render.render([(raw, info["frames"])], out, settings, encoding)
                info.update({k: v for k, v in result.items() if k not in ("pairs", "clips_used")})
            finally:
                raw.unlink(missing_ok=True)
    _check_cancel(job_id)
    note = f"Xong: source {info['duration']:.1f}s từ {info['clips_used']} clip"
    target = float(job["target_seconds"])
    if info["duration"] < target - 0.05:
        db.update(job_id, message=f"Lặp source {info['duration']:.1f}s cho đủ {target:g}s")
        looped = out.with_name("source.loop.mp4")
        assemble.loop_to(out, looped, target)
        os.replace(looped, out)
        info.update(source_seconds=info["duration"], duration=round(target, 3), looped=True)
        note += f" · lặp lại cho đủ {target:g}s"
    gone = info.get("loop_cut", {}).get("drift")
    if gone is not None and gone > LOOP_WARN:
        # Nội suy chỗ nối giữa hai tư thế khác xa nhau trông như biến hình.
        note += f" · chỗ lặp lại lệch khung đầu clip 1 nhiều ({gone:.2f}), có thể thấy biến hình"
        if "omni" not in str(use[-1].get("model") or "").lower():
            note += ": chọn Omni cho clip cuối để clip cuối về đúng khung đầu"
    if settings.get("clean_logo"):
        note += f" · xử lý nền xanh {info['cleaned_frames']} khung"
    if info["pairs"] > len(use):
        note += f" (thiếu clip nên dùng lặp lại — {info['pairs']} cặp)"
    bad = _bad(clips)
    if bad:
        note += f" · đã tự loại {bad} clip lỗi"
    db.update(job_id, message="Đang kiểm tra source")
    try:
        info["check"] = quality.check_source(out)
        if not info["check"]["ok"]:
            note += f" · CẦN XEM LẠI: {info['check']['problem']}"
    except Exception as e:
        _log(f"job {job_id}: source check failed: {e}")
    _check_cancel(job_id)
    db.update(job_id, status="done", output_path=str(out), output_info=info, message=note, error=None)


def run_job(job):
    job_id = job["id"]
    try:
        if job["status"] == "running":
            clips = generate_clips(job)
        else:
            clips = _existing_clips(job)
            if job["settings"].get("mode") in ("continuation", "original"):
                review_clips(job, clips)
        _check_cancel(job_id)
        assemble_job(db.get_job(job_id) or job, clips)
        _log(f"job {job_id}: done")
        return True
    except Cancelled:
        db.update(job_id, status="cancelled", message="Đã huỷ")
    except flow.NotLoggedIn as e:
        db.update(job_id, status="pending", message=str(e), debug=e.debug)
        return False
    except flow.FlowError as e:
        db.update(job_id, status="failed", error=str(e), message=str(e), debug=e.debug)
    except assemble.AssembleError as e:
        db.update(job_id, status="failed", error=str(e), message=str(e))
    except Exception as e:  # lỗi không lường trước: không để worker chết, ghi lại để xem log
        traceback.print_exc()
        db.update(job_id, status="failed", error=f"Lỗi không xác định: {e}", message=f"Lỗi không xác định: {e}")
    return True


def main():
    if not _acquire_worker_lock():
        return
    db_main.init_db()
    db.init_db()
    db.recover_interrupted()
    _log("started")
    login_wait_until = 0.0
    while True:
        if app_updater.update_pending():
            time.sleep(POLL_SECONDS)
            continue
        if time.time() < login_wait_until:
            time.sleep(POLL_SECONDS)
            continue
        job = db.claim_next()
        if job is None:
            time.sleep(POLL_SECONDS)
            continue
        _log(f"job {job['id']} ({job['status']}): {job['name']}")
        if not run_job(job):
            # Chưa đăng nhập Google: job đã quay về hàng chờ; đợi rồi thử lại (người dùng đăng nhập trong lúc đó).
            login_wait_until = time.time() + LOGIN_RETRY_SECONDS


if __name__ == "__main__":
    main()
