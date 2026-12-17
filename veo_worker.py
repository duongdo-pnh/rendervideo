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
    default = assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
    keeps = [max(2, int(round((t or default) * fps))) for t in _turns(use, settings)]
    return assemble.covered_seconds(keeps, fps, int(settings.get("blend_frames", assemble.BLEND_FRAMES)))


def _previous(job, clips):
    for clip in reversed(clips):
        if clip.get("use", True):
            path = job_dir(job["id"]) / "clips" / clip["file"]
            image = continuation.anchor(path)
            if not image.exists():
                continuation.restore_anchor(path, clip["qa"]["keep_frames"])
            return image, clip["qa"]["next_prompt"]
    return job["image_path"], ""


def review_clips(job, clips):
    """Tự kiểm các clip chưa kiểm; clip lỗi bị bỏ chọn. Lưu kết quả vào DB. Trả về số clip lỗi mới."""
    todo = {i for i, c in enumerate(clips) if "qa" not in c}
    if not todo:
        return 0
    paths = [job_dir(job["id"]) / "clips" / c["file"] for c in clips]
    if job["settings"].get("mode") == "continuation":
        for i in sorted(todo):
            image, _ = _previous(job, clips[:i])
            db.update(job["id"], message=f"MediaPipe đang phân tích cuối clip {i+1}")
            result = continuation.analyze(paths[i], image, lambda: _check_cancel(job["id"]))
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


def _check_cancel(job_id):
    if db.cancel_requested(job_id):
        raise Cancelled()


def generate_clips(job):
    """Tạo cho tới khi đủ clips_needed clip. Trả về danh sách clip (đã lưu vào DB sau mỗi clip)."""
    job_id = job["id"]
    settings = job["settings"]
    chain = settings.get("mode") == "continuation"
    outputs = 1 if chain else int(settings.get("outputs", 2))
    clips = _existing_clips(job)
    review_clips(job, clips)
    needed = job["clips_needed"]
    max_bad = _int_env("VEO_MAX_BAD_CLIPS", 6)

    target = float(job["target_seconds"])

    def finished():
        """Đủ số clip và đủ thời lượng (theo điểm quay đầu thật), hoặc đã quá nhiều clip lỗi."""
        nonlocal needed
        if _bad(clips) >= max_bad and not chain:
            return True
        if chain and _bad(clips) >= max_bad and (_good(clips) < needed or _covered(clips, settings) < target):
            raise assemble.AssembleError("Đã đạt giới hạn clip lỗi. Kiểm tra chuỗi trước khi tạo tiếp.")
        if _good(clips) < needed:
            return False
        short = target - _covered(clips, settings)
        if short <= 0:
            return True
        # Clip quay đầu sớm nên ngắn hơn dự tính: tăng số clip cần (hiện trên giao diện) rồi tạo tiếp.
        per_clip = 2 * assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
        if chain:
            per_clip = 191/24
        elif settings.get("mode") == "hybrid":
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
    image, hint = job["image_path"], ""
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
        progress(f"Mở Google Flow ({_good(clips)}/{needed} clip đạt)")
        try:
            with flow.FlowSession(job_dir(job_id) / "debug", log=_log) as s:
                s.open_project()
                flow_info = s.apply_settings(aspect=settings.get("aspect", "9:16"), outputs=outputs,
                                             model=settings.get("model", "fast")) or {}
                if chain and s.frame_attached():
                    raise flow.FlowError("Flow còn giữ ảnh cũ, cần mở dự án mới.", step="frame")
                while not finished():
                    _check_cancel(job_id)
                    level = prompts.policy_level_for(job["options"], policy_failures)
                    text = prompts.final_prompt((hint + "\n\n" if hint else "") + job["prompt"], level)
                    generations += 1
                    db.update(job_id, generations=generations)
                    progress(f"Lượt {generations}: đang tạo trên Flow ({_good(clips)}/{needed} clip đạt)")

                    def waiting(seconds, got, n=generations, have=_good(clips)):
                        _check_cancel(job_id)
                        db.update(job_id, message=f"Lượt {n}: Veo đang tạo… {seconds // 60}:{seconds % 60:02d} "
                                                  f"({have + got}/{needed} clip)")

                    try:
                        srcs = s.generate(text, image, expected=outputs, on_wait=waiting)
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
                        s.download(src, clips_dir / name)
                        clips.append({"file": name, "use": True, "generation": generations,
                                      "policy_level": level, "model": flow_info.get("model"),
                                      "created": time.time(), "motion_prompt": hint})
                        db.update(job_id, clips=clips)
                    progress(f"Lượt {generations}: đang tự kiểm clip")
                    if review_clips(job, clips):
                        progress(f"Lượt {generations}: {_bad(clips)} clip lỗi đã bị loại, tạo bù "
                                 f"({_good(clips)}/{needed} clip đạt)")
                    errors = 0
                    if chain:
                        break  # Flow giữ ảnh cũ, mở dự án riêng cho khung mới
        except (Cancelled, flow.NotLoggedIn):
            raise
        except flow.FlowError as e:
            if not e.retryable:
                raise
            errors += 1
            db.update(job_id, debug=e.debug)
            _log(f"job {job_id}: flow error #{errors} at {e.step}: {e}")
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

    paths = [job_dir(job_id) / "clips" / c["file"] for c in use]
    if chain:
        parts = [(path, c["qa"]["keep_frames"]) for path, c in zip(paths, use)]
        info = render.render(parts, out, settings, encoding)
    else:
        raw = out.with_name("source.raw.mp4") if post else out
        info = assemble.assemble(paths, raw, target_seconds=job["target_seconds"], keep_seconds=_keep(settings),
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
    if chain and info["duration"] < job["target_seconds"]:
        note += " · ngắn hơn mục tiêu, có thể tạo thêm clip"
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
            if job["settings"].get("mode") == "continuation":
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
