"""24/7 render worker.

Loop: GPU health check -> 6-hourly SQLite backup -> claim oldest queued job ->
normalize video (NVENC) + audio (16kHz mono) -> render in an isolated subprocess ->
copy result to downloads/ on success, else retry up to MAX_RETRIES then fail.

The render runs as a subprocess (core/render_job.py) so a crash there never kills this loop.
Run with:  conda activate latentsync && python queue_worker.py
"""
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

# Thêm bin của python hiện hành (conda env) vào PATH -> subprocess thấy ffmpeg/ffprobe
# (chạy 'python queue_worker.py' trực tiếp không activate env nên PATH thiếu bin của env).
_envbin = os.path.dirname(sys.executable)
if _envbin and _envbin not in os.environ.get("PATH", "").split(os.pathsep):
    os.environ["PATH"] = _envbin + os.pathsep + os.environ.get("PATH", "")

import app_updater
from core import database as db
from core import dashboard_reporter
from core import gpu_info
from core import job_files
from core import render_limits

# Google Drive auto-upload là tùy chọn: thiếu thư viện google-* thì worker vẫn chạy bình thường.
try:
    from core import google_drive_upload as gdrive
except Exception as _gdrive_err:
    gdrive = None
    _GDRIVE_IMPORT_ERROR = _gdrive_err

ROOT = Path(__file__).parent
DOWNLOADS_DIR = db.RENDERS_DIR        # video render xong tự đổ ra Desktop cho dễ nhìn
WORK_DIR = ROOT / "work"
LOGS_DIR = ROOT / "logs"
BACKUP_DIR = ROOT / "backups"
WORKER_LOCK_PATH = ROOT / ".queue_worker.lock"

POLL_SECONDS = 5            # idle poll interval when the queue is empty
BACKUP_INTERVAL = 6 * 3600  # SQLite backup cadence
BACKUP_KEEP = 8             # keep this many most-recent backups
RENDER_CLEANUP_INTERVAL = 6 * 3600   # how often to sweep for stale renders (a 1-day limit stays ~1 day)
RENDER_RETENTION_DAYS = 2            # delete 'done' output video this long after finished_at
UPLOAD_RETENTION_DAYS = 2            # delete a finished job's uploaded input this long after finished_at
TTS_AUDIO_DIR = job_files.UPLOADS_DIR / "tts"  # voices tts_worker makes (excel_import.TTS_AUDIO_DIR)
TTS_AUDIO_RETENTION_DAYS = 2         # delete a generated voice this long after it was made
TBDUB_AUDIO_CACHE_DIR = (Path(os.environ["TBDUB_CACHE_DIR"]).expanduser() if os.environ.get("TBDUB_CACHE_DIR")
                         else Path.home() / ".cache" / "tbdub" / "audio")  # TBDub's own hubert-feature cache
TBDUB_AUDIO_CACHE_RETENTION_DAYS = 1  # (audio_processor.py); outside the app dir, grows ~100 MB a job
MUSETALK_AVATARS_VIDEO_DIR = ROOT / "engines" / "MuseTalk" / "results" / "v15" / "avatars_video"
MUSETALK_CACHE_RETENTION_DAYS = 2    # delete a video-render avatar cache this long after last use
OS_DOWNLOADS_DIR = Path.home() / "Downloads"  # the OS's general Downloads folder — NOT
OS_DOWNLOADS_RETENTION_DAYS = 2               # DOWNLOADS_DIR/Desktop-Renders above; nothing
                                               # here is tracked by the render queue's own DB
TRASH_DIR = Path.home() / ".local" / "share" / "Trash"  # freedesktop.org trash — where a
TRASH_RETENTION_DAYS = 2                                # GUI file manager delete lands, not
                                                         # a real delete; also not app-tracked
GPU_MIN_FREE_MB = 2048      # require at least this much free VRAM before claiming a job
GPU_WAIT_SECONDS = 30       # back-off when the GPU is unhealthy/busy
RENDER_IDLE_TIMEOUT = 20 * 60  # no new log output this long means the renderer is genuinely stuck
# Ngoài ra mỗi video có giới hạn tổng thời gian riêng, tính theo engine + card GPU + độ dài video
# (core/render_limits.py). Quá giới hạn thì coi như kẹt dù log vẫn chạy: dừng render, reset server của
# engine đó để GPU không bị ép chạy mãi, và báo hỏng video đó (không thử lại).
RENDER_POLL_SECONDS = 5
MUSETALK_BATCH_COLLECT_SECONDS = 10
MUSETALK_BATCH_POLL_SECONDS = 0.5
# Hàng chờ Drive: đẩy lần lượt, video render xong trước lên trước. Hỏng thì thử lại
# 3 lần (chờ giữa các lần theo DRIVE_RETRY_DELAYS); vẫn hỏng thì hẹn 5 tiếng sau rồi
# lại cả đợt như thế, cho tới khi lên được hoặc file bị dọn (RENDER_RETENTION_DAYS).
DRIVE_RETRY_DELAYS = (10, 30, 60)
DRIVE_RETRY_LATER_SECONDS = 5 * 3600
DRIVE_POLL_SECONDS = 5


RENDER_EXIT_REJECTED = 3  # render_job.EXIT_REJECTED: the job's input is bad, do not retry


class JobTimedOut(Exception):
    """A single video's render ran past its limit (render_limits). Its process group is already stopped;
    the engine's server still has to be reset. Not retried: the same video would hold the GPU as long again."""


class JobRejected(Exception):
    """core/render_job.py exited RENDER_EXIT_REJECTED (the wan2 engine found no person, unreadable file, ...)."""


class JobCancelled(Exception):
    """Raised out of _run_render() when the DB's cancel_requested flag is seen mid-render —
    caught separately from a real render failure so the job lands as 'cancelled', not
    retried/'failed'."""

_RUNNING = True
_WORKER_LOCK_FILE = None


def _log(msg):
    print(f"[worker {datetime.now():%H:%M:%S}] {msg}", flush=True)


def _ensure_dirs():
    for d in (DOWNLOADS_DIR, WORK_DIR, LOGS_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _acquire_worker_lock():
    """Allow exactly one queue worker for this project.

    SQLite makes claiming a job atomic, but it intentionally does not limit the number of
    consumers. Multiple workers therefore claim different jobs and launch render subprocesses
    that wait on the same GPU lock. That wait used to count against each render timeout, which is
    especially harmful for slower 512 jobs. Keep the lock file descriptor open for the lifetime
    of this process; the OS releases the lock automatically if the worker exits or crashes.
    """
    global _WORKER_LOCK_FILE
    lock_file = open(WORKER_LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.seek(0)
        owner = lock_file.read().strip() or "unknown"
        lock_file.close()
        _log(f"another queue worker is already running (pid={owner}); exiting")
        return False

    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    _WORKER_LOCK_FILE = lock_file
    return True


# ---------------------------------------------------------------- GPU health

def gpu_healthy():
    """True if nvidia-smi responds and free VRAM >= GPU_MIN_FREE_MB."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode != 0:
            _log(f"GPU check failed: {out.stderr.strip()}")
            return False
        free_mb = min(int(x) for x in out.stdout.split())  # min across GPUs
        if free_mb < GPU_MIN_FREE_MB:
            _log(f"GPU busy: {free_mb}MB free < {GPU_MIN_FREE_MB}MB needed")
            return False
        return True
    except Exception as e:
        _log(f"GPU check error: {e}")
        return False


# ---------------------------------------------------------------- normalize

def _ffprobe_duration(path):
    """Seconds of media at path, or 0.0 if unknown."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def normalize_video(src, work_dir, out_res=None):
    """Re-encode to 25fps via NVENC (GPU). Falls back to libx264 if NVENC fails."""
    dst = str(Path(work_dir) / "norm_video.mp4")
    target = {"1080": 1080, "720": 720, "480 Nhanh": 480}.get(out_res)
    vf = []
    if target:
        vf.append(
            f"scale=\x27if(gt(iw,ih),-2,min(iw,{target}))\x27:"
            f"\x27if(gt(iw,ih),min(ih,{target}),-2)\x27"
        )
    vf.append("fps=25")
    video_filter = ",".join(vf)
    nvenc = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-vf", video_filter, "-c:v", "h264_nvenc", "-preset", "p1",
             "-tune", "ll", "-cq", "19",
             "-pix_fmt", "yuv420p", "-an", dst]
    r = subprocess.run(nvenc, capture_output=True, text=True)
    if r.returncode == 0:
        return dst
    _log(f"NVENC failed ({r.stderr.strip()[:200]}); falling back to libx264")
    x264 = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
            "-vf", video_filter, "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-an", dst]
    subprocess.run(x264, check=True)
    return dst


def normalize_audio(src, work_dir):
    """Resample to 16kHz mono WAV (what the pipeline's whisper/audio reader expects)."""
    dst = str(Path(work_dir) / "norm_audio.wav")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
         "-ar", "16000", "-ac", "1", dst],
        check=True,
    )
    return dst


def _stop_process_tree(proc):
    """Stop the render process group, including ffmpeg children, without leaving GPU users."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    except ProcessLookupError:
        pass


def _run_render(cmd, log_path, job_id=None, idle_timeout=RENDER_IDLE_TIMEOUT,
                max_seconds=render_limits.FALLBACK_SECONDS, env=None):
    """Run a render while distinguishing slow-but-progressing work from a real stall.
    Past max_seconds in total it is stopped even while still logging (JobTimedOut)."""
    started = last_progress = time.monotonic()
    last_size = -1

    with open(log_path, "w") as lf:
        proc = subprocess.Popen(
            cmd,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
        try:
            while True:
                returncode = proc.poll()
                if returncode is not None:
                    return returncode

                # Backend (FastAPI) chỉ đặt được cờ trong DB — nó không có cách nào signal
                # trực tiếp subprocess của tiến trình worker này. Poll cờ ở đây, cùng nhịp
                # với stall-check, nên hủy có hiệu lực trong vòng RENDER_POLL_SECONDS.
                if job_id is not None and db.is_cancel_requested(job_id):
                    raise JobCancelled(f"job #{job_id} cancel requested")

                now = time.monotonic()
                try:
                    size = log_path.stat().st_size
                except OSError:
                    size = 0
                if size != last_size:
                    last_size = size
                    last_progress = now

                if now - last_progress > idle_timeout:
                    raise RuntimeError(
                        f"render stalled: no log progress for {idle_timeout // 60} minutes"
                    )
                if max_seconds and now - started > max_seconds:
                    raise JobTimedOut(
                        f"render quá {max_seconds // 60} phút (giới hạn của video này) chưa xong: đã dừng "
                        f"render và reset server engine để GPU nghỉ, không thử lại video này"
                    )
                time.sleep(RENDER_POLL_SECONDS)
        except BaseException:
            _stop_process_tree(proc)
            raise


def trim_video_for_musetalk(video_path, work_dir, seconds=30):
    """Create a stable, audio-independent avatar carrier for MuseTalk caching."""
    if _ffprobe_duration(video_path) <= seconds:
        return str(video_path)
    out = str(Path(work_dir) / "musetalk_carrier.mp4")
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-nostdin", "-i", str(video_path),
                        "-t", str(seconds), "-c", "copy", "-an", out], check=True)
        return out
    except Exception as e:
        _log(f"MuseTalk fixed carrier trim failed ({e}); using full video")
        return str(video_path)


def trim_video_to_audio(video_path, audio_path, work_dir, margin=2.0):
    """If the carrier video is LONGER than the audio, stream-copy trim it to ~audio length BEFORE
    NVENC normalize, so we never re-encode (here + downscale + scenedetect downstream) the tail the
    renderer discards anyway — it only renders audio-length. Near-instant (no re-encode).

    No-op if the video is already <= audio+margin: short carriers are forward-looped + cut to audio
    length downstream by prepare_carrier. +margin keeps it safely longer than the audio (stream-copy
    cuts on keyframe boundaries). Falls back to the original on any failure (correctness first)."""
    vdur = _ffprobe_duration(video_path)
    adur = _ffprobe_duration(audio_path)
    if not vdur or not adur or vdur <= adur + margin:
        return str(video_path)
    keep = adur + margin
    out = str(Path(work_dir) / "trim_video.mp4")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-nostdin", "-i", str(video_path),
             "-t", f"{keep:.3f}", "-c", "copy", "-an", out],
            check=True,
        )
    except Exception as e:
        _log(f"trim failed ({e}); using full video")
        return str(video_path)
    if _ffprobe_duration(out) < adur:            # keyframe cut landed too short -> unsafe, skip
        return str(video_path)
    _log(f"trim carrier {vdur:.0f}s -> ~{keep:.0f}s (audio {adur:.0f}s) before normalize")
    return out


# ---------------------------------------------------------------- backup

def backup_db():
    if not db.DB_PATH.exists():
        return
    import sqlite3
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = BACKUP_DIR / f"jobs_{ts}.db"
    src = sqlite3.connect(db.DB_PATH)
    try:
        out = sqlite3.connect(dst)            # online backup — safe while worker writes
        src.backup(out)
        out.close()
    finally:
        src.close()
    _log(f"DB backup -> {dst.name}")
    backups = sorted(BACKUP_DIR.glob("jobs_*.db"))
    for old in backups[:-BACKUP_KEEP]:        # prune oldest beyond BACKUP_KEEP
        old.unlink(missing_ok=True)


# ---------------------------------------------------------------- render cleanup

def cleanup_old_renders():
    """Xóa khỏi đĩa các video 'done' đã render xong quá RENDER_RETENTION_DAYS ngày.

    Chỉ xóa file + gỡ output_path trong DB — job vẫn giữ nguyên 'done' làm lịch sử.
    Không điều kiện theo trạng thái Drive: video đã lên Drive hay chưa đều bị dọn như
    nhau sau hạn, đúng như yêu cầu (chỉ tính theo thời gian render xong)."""
    stale = db.list_stale_done_jobs(RENDER_RETENTION_DAYS)
    removed = 0
    for job in stale:
        path = Path(job["output_path"])
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            _log(f"cleanup: failed to remove {path} (job #{job['id']}): {e}")
            continue
        db.clear_output_path(job["id"])
        removed += 1
    if removed:
        _log(f"cleanup: removed {removed} render(s) older than {RENDER_RETENTION_DAYS} days")


def cleanup_old_uploads():
    """Xóa file input (video/audio) đã upload của job đã kết thúc (done/failed/cancelled)
    quá UPLOAD_RETENTION_DAYS ngày — trước giờ chỉ được dọn khi người dùng tự tay xóa job
    (backend/jobs.py delete_job/clear_jobs), nên job nào không ai xóa thì uploads/ phình
    vô hạn. job_files.cleanup_job_files() tự bỏ qua uploads/videos và uploads/tts (không
    phải thư mục riêng của 1 job) và no-op nếu file đã không còn, nên gọi lại nhiều lần
    là an toàn."""
    stale = db.list_stale_upload_jobs(UPLOAD_RETENTION_DAYS)
    removed = 0
    for job in stale:
        job_dir = Path(job.get("video_path") or "").parent
        if not job_dir.exists():
            continue  # already cleaned (manually, or an earlier sweep) — nothing to count
        job_files.cleanup_job_files(job)
        removed += 1
    if removed:
        _log(f"cleanup: removed {removed} job upload(s) older than {UPLOAD_RETENTION_DAYS} days")


def cleanup_old_tts_audio():
    """Xóa giọng đọc TTS (uploads/tts/*.wav) tạo ra quá TTS_AUDIO_RETENTION_DAYS ngày.

    cleanup_old_uploads() cố ý bỏ qua uploads/tts (nhiều job có thể dùng chung thư
    mục này) nên trước giờ các file giọng không bao giờ bị dọn. Tính theo mtime của
    file, nhưng giữ lại giọng của job render còn 'queued'/'rendering' — job đó vẫn
    cần file để render. Render lại một job cũ sau hạn này sẽ báo thiếu file giọng."""
    if not TTS_AUDIO_DIR.is_dir():
        return
    cutoff = time.time() - TTS_AUDIO_RETENTION_DAYS * 86400
    in_use = set()
    for path in db.active_audio_paths():
        try:
            in_use.add(Path(path).resolve())
        except (OSError, ValueError):
            pass
    removed = 0
    for entry in TTS_AUDIO_DIR.iterdir():
        try:
            if not entry.is_file() or entry.stat().st_mtime >= cutoff or entry.resolve() in in_use:
                continue
            entry.unlink()
            removed += 1
        except OSError as e:
            _log(f"cleanup: failed to remove tts audio {entry.name}: {e}")
    if removed:
        _log(f"cleanup: removed {removed} tts audio file(s) older than {TTS_AUDIO_RETENTION_DAYS} days")


def cleanup_old_tbdub_audio_cache():
    """Xóa cache đặc trưng audio của TBDub (~/.cache/tbdub/audio/*.npy) quá
    TBDUB_AUDIO_CACHE_RETENTION_DAYS ngày theo mtime.

    TBDub tự tạo cache này ngoài thư mục app; khóa cache gồm đường dẫn + size + mtime
    của file audio nên gần như không job nào dùng lại cache của job khác, chỉ phình
    đĩa. Xóa luôn an toàn: thiếu file (kể cả bị xóa ngay lúc đang đọc — OSError) thì
    TBDub tự tính lại. Chỉ xóa *.npy ở thư mục này, không đụng gì khác."""
    if not TBDUB_AUDIO_CACHE_DIR.is_dir():
        return
    cutoff = time.time() - TBDUB_AUDIO_CACHE_RETENTION_DAYS * 86400
    removed = 0
    for entry in TBDUB_AUDIO_CACHE_DIR.glob("*.npy"):
        try:
            if not entry.is_file() or entry.stat().st_mtime >= cutoff:
                continue
            entry.unlink()
            removed += 1
        except OSError as e:
            _log(f"cleanup: failed to remove tbdub audio cache {entry.name}: {e}")
    if removed:
        _log(f"cleanup: removed {removed} tbdub audio cache file(s) older than "
             f"{TBDUB_AUDIO_CACHE_RETENTION_DAYS} day(s)")


def cleanup_old_musetalk_avatar_cache():
    """Xóa avatar cache MuseTalk (video render, results/v15/avatars_video) không được
    dùng lại quá MUSETALK_CACHE_RETENTION_DAYS ngày.

    avatar_id ở đây là hash nội dung video của một job cụ thể (musetalk_adapter.
    _video_cache_key) nên hiếm khi được job khác tái sử dụng — khác với cache
    realtime (dùng lại liên tục qua nhiều phiên live, dọn thủ công qua tab
    "Avatar Cache"), cache này cần tự hết hạn để khỏi phình vô hạn trên đĩa.
    musetalk_engine/render_server.py touch lại avator_info.json mỗi lần avatar được
    dùng, nên mtime của file đó phản ánh đúng lần dùng gần nhất, không phải
    lần build."""
    if not MUSETALK_AVATARS_VIDEO_DIR.is_dir():
        return
    cutoff = time.time() - MUSETALK_CACHE_RETENTION_DAYS * 86400
    removed = 0
    for entry in MUSETALK_AVATARS_VIDEO_DIR.iterdir():
        if not entry.is_dir():
            continue
        marker = entry / "avator_info.json"
        stat_target = marker if marker.is_file() else entry
        try:
            if stat_target.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(entry)
            removed += 1
        except OSError as e:
            _log(f"cleanup: failed to remove musetalk cache {entry.name}: {e}")
    if removed:
        _log(f"cleanup: removed {removed} musetalk avatar cache(s) older than {MUSETALK_CACHE_RETENTION_DAYS} days")


def cleanup_old_os_downloads():
    """Xóa mọi file/thư mục nằm trực tiếp trong ~/Downloads (thư mục Downloads chung của
    hệ điều hành — KHÁC hẳn DOWNLOADS_DIR/~/Desktop/Renders ở trên) cũ hơn
    OS_DOWNLOADS_RETENTION_DAYS ngày theo mtime. Dọn máy chung theo yêu cầu, không liên
    quan gì tới job/DB của render queue — không có gì trong ~/Downloads được app này tạo
    ra hay theo dõi, nên xóa thẳng theo tuổi, không qua DB như các cleanup khác."""
    if not OS_DOWNLOADS_DIR.is_dir():
        return
    cutoff = time.time() - OS_DOWNLOADS_RETENTION_DAYS * 86400
    removed = 0
    for entry in OS_DOWNLOADS_DIR.iterdir():
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as e:
            _log(f"cleanup: failed to remove ~/Downloads entry {entry.name}: {e}")
    if removed:
        _log(f"cleanup: removed {removed} ~/Downloads entr(ies) older than {OS_DOWNLOADS_RETENTION_DAYS} days")


def cleanup_old_trash():
    """Xóa mục trong ~/.local/share/Trash (thùng rác chuẩn freedesktop.org — nơi file
    manager GUI chuyển file bị xóa tới thay vì xóa thẳng) quá TRASH_RETENTION_DAYS ngày.

    Đọc DeletionDate trong info/*.trashinfo thay vì mtime của chính file trong files/ —
    file khi vào thùng rác vẫn giữ nguyên mtime GỐC (lúc tạo/sửa lần cuối, có khi từ rất
    lâu trước), không phải lúc bị xóa, nên dùng mtime sẽ tính sai hoàn toàn thời điểm cần
    so. Xóa cả 2 phía (files/ + info/*.trashinfo) cùng lúc để không để lại metadata mồ côi."""
    info_dir = TRASH_DIR / "info"
    if not info_dir.is_dir():
        return
    cutoff = datetime.now() - timedelta(days=TRASH_RETENTION_DAYS)
    removed = 0
    for info_path in info_dir.glob("*.trashinfo"):
        try:
            text = info_path.read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r"^DeletionDate=(.+)$", text, re.MULTILINE)
        if not m:
            continue
        try:
            deleted_at = datetime.strptime(m.group(1).strip(), "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
        if deleted_at >= cutoff:
            continue
        target = TRASH_DIR / "files" / info_path.name[: -len(".trashinfo")]
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            info_path.unlink()
            removed += 1
        except OSError as e:
            _log(f"cleanup: failed to remove trash entry {info_path.stem}: {e}")
    if removed:
        _log(f"cleanup: removed {removed} trash entr(ies) older than {TRASH_RETENTION_DAYS} days")


# ---------------------------------------------------------------- one job

def _safe_name(name):
    # NFC: gộp dấu tổ hợp tiếng Việt (NFD) -> ký tự dựng sẵn, để isalnum() GIỮ được chữ có dấu
    # (không thì 'ả' = 'a'+dấu rời, dấu bị thay '_' -> tên nát kiểu 'Cha_o_chô_ng').
    name = unicodedata.normalize("NFC", name or "job")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    if len(safe) <= 140:
        return safe or "job"
    if "__ASK_" in safe:
        head, tail = safe.split("__ASK_", 1)
        suffix = f"__ASK_{tail}"
        keep_head = max(20, 140 - len(suffix))
        return f"{head[:keep_head]}{suffix}"[:140] or "job"
    if "__" in safe:
        head, tail = safe.rsplit("__", 1)
        keep_head = max(20, 140 - len(tail) - 2)
        return f"{head[:keep_head]}__{tail}"[:140] or "job"
    return safe[:140] or "job"


def _drive_safe_name(path):
    """ASCII-only Drive filename with one underscore between name segments."""
    path = Path(path)
    ascii_stem = unicodedata.normalize("NFKD", path.stem).encode(
        "ascii", "ignore"
    ).decode("ascii")
    stem = re.sub(r"[^A-Za-z0-9]+", "_", ascii_stem).strip("_") or "video"
    suffix = re.sub(r"[^A-Za-z0-9]", "", path.suffix.lstrip("."))
    return f"{stem[:140]}.{suffix}" if suffix else stem[:140]


def _wan2_command(job, out_path):
    """core/render_job.py args of a wan2 (Wan-Animate-2) job. Its inputs go in as uploaded: the wan2 server
    resamples the driving video to 30 fps and cuts the person-centric crop itself, and there is no audio
    to normalize. The stall timeout holds through long ComfyUI segments: the adapter prints a heartbeat
    every 30 s."""
    cmd = [
        sys.executable, str(ROOT / "core" / "render_job.py"), "--engine", "wan2",
        "--job-id", str(job["id"]), "--ref-image", job["ref_image_path"], "--video", job["video_path"],
        "--output", str(out_path), "--preset", job.get("wan2_preset") or db.WAN2_DEFAULT_PRESET,
        "--seed", str(job["seed"]), "--keep-background", str(int(job.get("keep_background", 1))),
        "--auto-background", str(int(job.get("auto_background", 1))),
        "--sharp-hands", str(int(job.get("sharp_hands", 0))),
        "--face-lock", str(int(job.get("face_lock", 1))),
    ]
    if job.get("table_line") is not None:
        cmd += ["--table-line", str(job["table_line"])]
    if job.get("person_box"):
        cmd += ["--person-box", job["person_box"]]  # JSON text as stored
    if job.get("background_path"):
        cmd += ["--background", job["background_path"]]
    return cmd


def process_job(job):
    job_id = job["id"]
    _log(f"claim job #{job_id} '{job['name']}' engine={job.get('engine')} model={job['model_res']}")
    work = WORK_DIR / str(job_id)
    work.mkdir(parents=True, exist_ok=True)
    log_path = LOGS_DIR / f"job_{job_id}.log"

    if job.get("engine") == "wan2":
        out_path = work / "out.mp4"
        returncode = _timed_render(job, _wan2_command(job, out_path), log_path, out_path,
                                   _ffprobe_duration(job["video_path"]))
        if returncode == RENDER_EXIT_REJECTED:
            raise JobRejected(_tail(log_path, 4))
        if returncode != 0 or not out_path.exists():
            raise RuntimeError(f"render rc={returncode}; log tail:\n{_tail(log_path)}")
        _finish_job(job, out_path)
        return

    # Keep MuseTalk video stable across different audio lengths so its avatar cache is reusable.
    if job.get("engine", "musetalk") == "musetalk":
        src_video = trim_video_for_musetalk(job["video_path"], work)
    else:
        src_video = trim_video_to_audio(job["video_path"], job["audio_path"], work)
    nv = normalize_video(src_video, work, job["out_res"])
    na = normalize_audio(job["audio_path"], work)
    out_path = work / "out.mp4"
    _log(f"job #{job_id} normalized")

    cmd = [
        sys.executable, str(ROOT / "core" / "render_job.py"),
        "--video", nv, "--audio", na, "--output", str(out_path),
        "--config", job["config_path"], "--checkpoint", job["checkpoint_path"],
        "--guidance", str(job["guidance"]), "--steps", str(job["steps"]),
        "--seed", str(job["seed"]), "--enhance_mouth", str(job["enhance_mouth"]),
        "--enhance_region", job["enhance_region"], "--out_res", job["out_res"],
        "--input_type", job.get("input_type", "real"),
        "--engine", job.get("engine", "musetalk"),
    ]
    returncode = _timed_render(job, cmd, log_path, out_path, _ffprobe_duration(na))

    if returncode != 0 or not out_path.exists():
        tail = _tail(log_path)
        raise RuntimeError(f"render rc={returncode}; log tail:\n{tail}")
    _finish_job(job, out_path)


def _timed_render(job, cmd, log_path, out_path, media_seconds):
    """Run one video's render under its own limit (render_limits: engine, GPU card, video length).
    A successful render's time is stored: it is the history the next limits average."""
    job_id = job["id"]
    engine = job.get("engine") or "musetalk"
    gpu = gpu_info.current_gpu_name()
    limit = render_limits.compute(engine, media_seconds, gpu, gpu_info.gpu_total_gib(),
                                  db.render_rates(engine, gpu, render_limits.HISTORY))
    _log(f"job #{job_id} {engine} rendering ({limit.describe(media_seconds)}, "
         f"stall {RENDER_IDLE_TIMEOUT // 60}min) -> {log_path.name}")
    # The adapters' own wait limits (MuseTalk 2 h, wan2 6 h) go just above this one, so this one decides.
    env = {**os.environ, "MUSETALK_MAX_RENDER_SECONDS": str(limit.seconds + 600),
           "WAN2_MAX_RENDER_SECONDS": str(limit.seconds + 600)}
    started = time.monotonic()
    returncode = _run_render(cmd, log_path, job_id=job_id, max_seconds=limit.seconds, env=env)
    if returncode == 0 and out_path.exists() and media_seconds > 0:
        db.record_render_timing(job_id, media_seconds, time.monotonic() - started, gpu)
    return returncode


def _finish_job(job, out_path):
    job_id = job["id"]
    # Point 4: download ra ĐÚNG TÊN nhập (tên này = khóa match khi import sang hệ live).
    dst = DOWNLOADS_DIR / f"{_safe_name(job['name'])}.mp4"
    if dst.exists():
        dst = DOWNLOADS_DIR / f"{_safe_name(job['name'])}_{job_id}.mp4"
    shutil.copy(out_path, dst)
    db.mark_done(job_id, str(dst), drive_subfolder=_drive_subfolder(job))
    _log(f"job #{job_id} DONE -> {dst}")
    _DRIVE_WAKE.set()


# ---------------------------------------------------------------- Google Drive
#
# Một thread duy nhất (drive_upload_loop) đẩy LẦN LƯỢT từng video theo thứ tự render
# xong. Hàng chờ nằm trong DB (cột drive_pending/drive_next_at) nên tắt/bật worker
# giữa chừng không mất video nào, và lịch "thử lại sau 5 tiếng" vẫn giữ nguyên.
# Upload chạy ngoài vòng render — mạng chậm không giữ GPU chờ job kế tiếp.

_DRIVE_WAKE = threading.Event()


def _drive_subfolder(job):
    """Tên thư mục con trên Drive, hoặc None nếu máy không bật Drive (video không vào
    hàng chờ). Job import Excel: tên file Excel (drive_folder); job render tay: ngày
    render 'dd-mm-yyyy' — chốt ngay lúc xong, đẩy lại sau 5 tiếng qua nửa đêm vẫn
    vào đúng thư mục ngày render."""
    if gdrive is None:
        _log(f"skip Drive upload (google libs missing: {_GDRIVE_IMPORT_ERROR})")
        return None
    if not gdrive.drive_enabled():
        return None
    return job.get("drive_folder") or datetime.now().strftime("%d-%m-%Y")


def _sleep_while(is_running, seconds):
    deadline = time.monotonic() + seconds
    while is_running() and time.monotonic() < deadline:
        time.sleep(min(1.0, deadline - time.monotonic()))
    return is_running()


def _upload_one(job, is_running):
    """Một đợt: 1 lần đẩy + tối đa len(DRIVE_RETRY_DELAYS) lần thử lại. Hỏng cả đợt thì
    hẹn DRIVE_RETRY_LATER_SECONDS sau. Worker tắt giữa đợt thì để nguyên drive_pending,
    lần chạy sau đẩy tiếp."""
    job_id, path, subfolder = job["id"], job.get("output_path"), job.get("drive_folder")
    if not path or not Path(path).is_file():
        db.drive_upload_give_up(job_id, f"không còn file video để đẩy lên Drive: {path}")
        _log(f"job #{job_id} Drive upload bỏ hẳn: file không còn ({path})")
        return
    where = f" [{subfolder}]" if subfolder else ""
    last_error, attempts = None, 0
    for delay in (0, *DRIVE_RETRY_DELAYS):
        if delay:
            _log(f"job #{job_id} Drive upload thử lại {attempts}/{len(DRIVE_RETRY_DELAYS)} sau {delay}s")
            if not _sleep_while(is_running, delay):
                return
            if not db.is_drive_pending(job_id):  # batch bị huỷ trong lúc chờ
                _log(f"job #{job_id} Drive upload đã bị rút khỏi hàng chờ — bỏ")
                return
        attempts += 1
        try:
            if gdrive is None or not gdrive.drive_enabled():
                raise RuntimeError("máy chưa bật upload Google Drive")
            info = gdrive.upload_file(path, name=_drive_safe_name(path), subfolder=subfolder)
        except Exception as e:
            last_error = e
            _log(f"job #{job_id} Drive upload FAILED (lần {attempts}){where}: {e}")
            continue
        db.drive_upload_succeeded(job_id, info.get("webViewLink"), attempts)
        _log(f"job #{job_id} Drive upload OK{where} -> {info.get('webViewLink')}")
        return
    db.drive_upload_round_failed(job_id, last_error, attempts, DRIVE_RETRY_LATER_SECONDS)
    _log(f"job #{job_id} Drive upload hỏng {attempts} lần liền — hẹn đẩy lại sau "
         f"{DRIVE_RETRY_LATER_SECONDS // 3600} tiếng")


def drive_upload_loop(is_running):
    while is_running():
        try:
            # App sắp tự cập nhật (app_updater.py): không bắt đầu video mới, để nó khởi động
            # lại được ngay khi video đang đẩy xong. Video còn lại đẩy tiếp sau khi lên bản mới.
            if app_updater.update_pending():
                _sleep_while(is_running, DRIVE_POLL_SECONDS)
                continue
            job = db.next_drive_upload()
            if job is None:
                _DRIVE_WAKE.wait(DRIVE_POLL_SECONDS)
                _DRIVE_WAKE.clear()
                continue
            with app_updater.drive_uploading():
                _upload_one(job, is_running)
        except Exception as e:  # never let the upload thread die
            _log(f"drive upload loop error (continuing): {e}")
            _sleep_while(is_running, DRIVE_POLL_SECONDS)


def _tail(path, n=15):
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except Exception:
        return "(no log)"


def _reset_engine_server(engine, reason="timeout"):
    """Stop the render server of `engine` after one of its renders ran out of time.

    _run_render already killed the render's process group, which takes LatentSync and TBDub with it
    (they run inside core/render_job.py). MuseTalk and wan2 (ComfyUI) run in servers of their own session
    that keep working the GPU on the abandoned request; MuseTalk would even hand a retry the same
    in-flight render. The next job that needs the server starts a fresh one (_ensure_server)."""
    if engine == "musetalk":
        from musetalk_engine import adapter as musetalk_adapter
        kill = musetalk_adapter._kill_server
    elif engine == "wan2":
        from wan2 import adapter as wan2_adapter
        kill = wan2_adapter._kill_server
    else:
        _log(f"{engine}: render process stopped, no separate server to reset")
        return
    try:
        kill(reason=reason)
        _log(f"{engine} server reset; GPU health is re-checked before the next job")
    except Exception as e:  # never let a reset failure take the worker loop down
        _log(f"reset {engine} server failed (ignored): {e}")


def _process_claimed_job(job):
    job_id = job["id"]
    try:
        process_job(job)
    except JobCancelled:
        db.mark_cancelled(job_id)
        _log(f"job #{job_id} cancelled by user")
    except JobTimedOut as exc:
        _log(f"job #{job_id} TIMED OUT (not retried): {exc}")
        _reset_engine_server(job.get("engine") or "musetalk")
        db.mark_failed(job_id, exc)
    except JobRejected as exc:  # bad input (e.g. no person in the image): a retry would fail the same way
        db.mark_failed(job_id, exc)
        _log(f"job #{job_id} FAILED (not retried): {exc}")
    except Exception as exc:
        retries = job["retries"]
        if retries < db.MAX_RETRIES:
            db.requeue_for_retry(job_id, exc)
            _log("job #{} failed (retry {}/{}): {}".format(
                job_id, retries + 1, db.MAX_RETRIES, exc))
        else:
            db.mark_failed(job_id, exc)
            _log("job #{} FAILED permanently: {}".format(job_id, exc))
    finally:
        # Scratch dir (trimmed/normalized video+audio, raw out.mp4) — the output is
        # already copied out to DOWNLOADS_DIR by now, and a retry regenerates this
        # from uploads/ from scratch, so nothing downstream ever needs it again.
        shutil.rmtree(WORK_DIR / str(job_id), ignore_errors=True)

def _collect_musetalk_pair(anchor):
    """Wait briefly for a second matching job created asynchronously by Excel/TTS."""
    if anchor.get("engine") != "musetalk" or not db.has_completed_matching_avatar(anchor):
        return []
    deadline = time.monotonic() + MUSETALK_BATCH_COLLECT_SECONDS
    while _RUNNING:
        matches = db.claim_matching_jobs(anchor, limit=1)
        if matches:
            waited = MUSETALK_BATCH_COLLECT_SECONDS - max(0.0, deadline - time.monotonic())
            _log(f"batch avatar: collected #{matches[0]['id']} after {waited:.1f}s")
            return matches
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        time.sleep(min(MUSETALK_BATCH_POLL_SECONDS, remaining))


# ---------------------------------------------------------------- main loop

def _stop(*_):
    global _RUNNING
    _RUNNING = False
    _log("shutdown signal received; finishing current cycle...")


def main():
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    _ensure_dirs()
    if not _acquire_worker_lock():
        return
    # Node key = "đăng nhập" của máy. Chưa có thì không render gì cả.
    if not dashboard_reporter.wait_until_activated(lambda: _RUNNING, _log):
        return

    db.init_db()
    n = db.reset_stuck_jobs()
    if n:
        _log(f"requeued {n} stuck 'rendering' job(s) from a previous run")
    _log("worker started; polling for jobs...")

    # Own thread, not the main claim loop below: that loop blocks for a render's full
    # duration (can be 1h+), which would starve dashboard pushes right when the GPU/job
    # status is most worth reporting. No-ops on every push until DASHBOARD_URL is set
    # in .env (see core/dashboard_reporter.py), so this is always safe to start.
    threading.Thread(
        target=dashboard_reporter.run_forever, args=(lambda: _RUNNING,), daemon=True
    ).start()
    threading.Thread(
        target=drive_upload_loop, args=(lambda: _RUNNING,), daemon=True, name="drive-upload"
    ).start()

    last_backup = time.time()
    last_cleanup = time.time()
    while _RUNNING:
        try:
            if not gpu_healthy():
                time.sleep(GPU_WAIT_SECONDS)
                continue

            if time.time() - last_backup >= BACKUP_INTERVAL:
                backup_db()
                last_backup = time.time()

            if time.time() - last_cleanup >= RENDER_CLEANUP_INTERVAL:
                cleanup_old_renders()
                cleanup_old_uploads()
                cleanup_old_tts_audio()
                cleanup_old_tbdub_audio_cache()
                cleanup_old_musetalk_avatar_cache()
                cleanup_old_os_downloads()
                cleanup_old_trash()
                last_cleanup = time.time()

            # App sắp tự cập nhật: không nhận render mới, chờ app_updater khởi động lại
            # (job vẫn nằm trong hàng chờ, bản mới render tiếp).
            if app_updater.update_pending():
                time.sleep(POLL_SECONDS)
                continue

            job = db.claim_next_job()
            if not job:
                time.sleep(POLL_SECONDS)
                continue

            # Warm a new avatar with one job first. Once warm, briefly collect a matching
            # partner that Excel/TTS may still be creating asynchronously.
            jobs = [job]
            jobs += _collect_musetalk_pair(job)
            if len(jobs) > 1:
                _log(f"batch avatar: running {len(jobs)} jobs concurrently: " +
                     ", ".join(f"#{item['id']}" for item in jobs))
            with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                futures = [pool.submit(_process_claimed_job, item) for item in jobs]
                for future in as_completed(futures):
                    future.result()
        except Exception as loop_err:
            # Never let the loop die — log and keep going.
            _log(f"loop error (continuing): {loop_err}")
            time.sleep(POLL_SECONDS)

    _log("worker stopped.")


if __name__ == "__main__":
    main()
