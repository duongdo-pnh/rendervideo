"""Tự cập nhật app từ một thư mục Google Drive công khai ("ai có link đều xem được").

Người phát hành chỉ việc kéo file .deb vừa build (byscom-render-desktop_1.4.1_amd64.deb) vào
thư mục đó. Mỗi máy render chạy tiến trình này (backend/workers.py khởi động cùng
queue_worker/tts_worker/akali_bridge), cứ UPDATE_CHECK_SECONDS lại:

  1. đọc danh sách file của thư mục (trang embeddedfolderview công khai, không cần tài khoản
     hay API key; máy đã kết nối Drive thì thử thêm Drive API) -> lấy .deb có version cao nhất;
  2. cao hơn .bundled-version đang chạy -> tải về, kiểm tra (dpkg-deb đọc được, Version trong
     gói khớp tên file, có đủ mã nguồn) rồi lấy resources/rendervideo-src.tar.gz trong gói ra;
  3. CHỜ máy rảnh: đặt cờ .update-pending -> queue_worker không nhận render mới, hàng chờ Drive
     không bắt đầu video mới, akali_bridge không claim job mới. Render đang chạy được chạy NỐT,
     không bị cắt giữa chừng;
  4. hết render và hết upload -> cài pip nếu requirements.txt đổi, giải nén mã nguồn mới đè lên
     thư mục cài (y như desktop shell làm lúc cài .deb), dừng các worker, khởi động lại
     backend -> backend tự bật lại mọi worker bằng code mới.

  5. cài luôn chính file .deb (vỏ desktop, /usr/bin) qua desktop/deb/install-update bằng sudo
     không mật khẩu (postinst của gói cấp, chỉ cho lệnh đó). Cửa sổ đang mở tự thấy file chạy
     bị thay và tự mở lại (watch_for_replaced_binary trong desktop/src-tauri/src/lib.rs).
     Máy chưa có helper (bản cài tay trước khi có tính năng này) hoặc user không phải admin:
     mã nguồn vẫn lên bản mới, chỉ vỏ đứng lại, giao diện báo "vỏ app chưa cập nhật".

Batch akali đang chạy dở nối lại được sau khi khởi động lại (akali_bridge._resume_pending_batches).

Không chạy trong bản git checkout (máy dev) hay khi APP_AUTO_UPDATE=0.
"""
import fcntl
import hashlib
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION_MARKER = ROOT / ".bundled-version"
PENDING_FLAG = ROOT / ".update-pending"
UPLOADING_MARKER = ROOT / ".drive-uploading"
STATE_FILE = ROOT / ".update-state.json"
REQUEST_FILE = ROOT / ".update-request"  # nút "Kiểm tra ngay" / "Cập nhật ngay" trên giao diện
STAGING = ROOT / ".update"
LOCK_PATH = ROOT / ".app_updater.lock"
BACKEND_PID_FILE = ROOT / ".backend_run.pid"
MAIN_PYTHON = ROOT / "venv" / "bin" / "python"
LOGS_DIR = ROOT / "logs"

# Thư mục Drive công khai ("ai có link đều xem được") chứa các bản .deb. Ghi thẳng trong code,
# không đọc từ .env: mọi máy cài từ .deb tự biết chỗ lấy bản mới. Đổi thư mục = sửa ở đây, build
# bản mới rồi thả vào thư mục CŨ, máy lên bản đó sẽ dùng thư mục mới.
UPDATE_FOLDER = "https://drive.google.com/drive/folders/1ShUXQzzGuAKN2WAlpNPOD8DkNSAp4anD?usp=sharing"

DEB_NAME_RE = re.compile(r"^byscom-render-desktop_(\d+)\.(\d+)\.(\d+)_amd64\.deb$")
SRC_IN_DEB = "./usr/lib/byscom-render-desktop/resources/rendervideo-src.tar.gz"
# Phải có trong gói mã nguồn, không thì không phải bản build của app này (hoặc tải hỏng).
REQUIRED_IN_SRC = ("backend/app.py", "backend/run.py", "queue_worker.py", "akali_bridge.py",
                   "app_updater.py", "frontend/dist/index.html")
WORKER_SCRIPTS = ("queue_worker.py", "tts_worker.py", "akali_bridge.py", "veo_worker.py")
BACKEND_PORT = 8000
# Cài .deb bằng quyền root cho vỏ desktop (desktop/deb/install-update): postinst của gói cho
# admin (%sudo/%admin) chạy đúng lệnh này không cần mật khẩu.
SHELL_HELPER = Path("/usr/lib/byscom-render-desktop/install-update")
SHELL_NOT_NEWER = 4  # install-update: gói không mới hơn bản đã cài (vd. đã cài tay) — coi như xong

_RUNNING = True
_LOCK_FILE = None


def _log(msg):
    print(f"[updater {datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- cờ "đang chờ cập nhật" (dùng chung)

def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def update_pending():
    """True khi updater đang chờ máy rảnh để cập nhật — queue_worker/akali_bridge gọi trước khi
    nhận việc mới. Cờ ghi pid updater: updater chết giữa chừng thì cờ tự hết hiệu lực, không
    bao giờ làm máy đứng nhận việc mãi."""
    try:
        data = json.loads(PENDING_FLAG.read_text())
    except (OSError, ValueError):
        return False
    return _pid_alive(data.get("pid"))


class drive_uploading:
    """with drive_uploading(): ... — đánh dấu đang đẩy 1 video lên Drive, để updater không
    khởi động lại giữa lúc upload (file lên Drive mà DB chưa ghi link -> lần sau đẩy trùng)."""

    def __enter__(self):
        try:
            UPLOADING_MARKER.write_text(str(os.getpid()))
        except OSError:
            pass
        return self

    def __exit__(self, *exc):
        try:
            UPLOADING_MARKER.unlink()
        except OSError:
            pass
        return False


def _upload_in_progress():
    try:
        return _pid_alive(UPLOADING_MARKER.read_text().strip())
    except OSError:
        return False


# ---------------------------------------------------------------- cấu hình

def _env(name, default=""):
    try:
        from dotenv import dotenv_values
        from core.env_path import resolve_env_path

        value = dotenv_values(resolve_env_path(ROOT / ".env")).get(name)
    except Exception:
        value = None
    if value is None:
        value = os.environ.get(name, default)
    return str(value or "").strip()


def folder_id():
    """Id thư mục cập nhật lấy từ UPDATE_FOLDER (link hoặc id)."""
    raw = UPDATE_FOLDER
    m = re.search(r"/folders/([\w-]+)", raw) or re.search(r"[?&]id=([\w-]+)", raw)
    return m.group(1) if m else raw.strip()


def installed_version():
    try:
        return VERSION_MARKER.read_text().strip()
    except OSError:
        return ""


def enabled():
    """(True, None) hoặc (False, lý do)."""
    if (ROOT / ".git").exists():
        return False, "bản git checkout (máy dev) — không tự cập nhật"
    if not installed_version():
        return False, "không phải bản cài từ .deb (thiếu .bundled-version)"
    if not folder_id():
        return False, "chưa có thư mục cập nhật (UPDATE_FOLDER trong app_updater.py)"
    return True, None


def auto_enabled():
    """Tự động cập nhật (tab Cài đặt > Cập nhật, lưu APP_AUTO_UPDATE trong .env của máy). Tắt thì
    updater vẫn kiểm tra và báo có bản mới, chỉ cài khi người dùng bấm "Cập nhật ngay"."""
    return _env("APP_AUTO_UPDATE", "1").lower() not in ("0", "false", "no", "off")


def set_auto(on):
    from core import google_drive_upload as gdrive

    gdrive._update_env_file({"APP_AUTO_UPDATE": "1" if on else "0"})


def request(action):
    """action = "check" | "install": updater đang ngủ giữa hai lần kiểm tra thì tỉnh dậy ngay."""
    REQUEST_FILE.write_text(json.dumps({"action": action, "at": datetime.now().isoformat(timespec="seconds")}))


def _take_request():
    try:
        action = json.loads(REQUEST_FILE.read_text()).get("action")
    except (OSError, ValueError):
        return None
    try:
        REQUEST_FILE.unlink()
    except OSError:
        pass
    return action


def updater_running():
    try:
        return _pid_alive(LOCK_PATH.read_text().strip())
    except OSError:
        return False


def check_seconds():
    try:
        return max(60.0, float(_env("UPDATE_CHECK_SECONDS", "600") or 600))
    except ValueError:
        return 600.0


def parse_version(text):
    parts = str(text or "").strip().split(".")
    try:
        return tuple(int(p) for p in parts) if len(parts) == 3 else None
    except ValueError:
        return None


# ---------------------------------------------------------------- trạng thái cho giao diện

def _read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def write_state(state, version=None, message=None, **extra):
    """extra: latest / checked_at (lần đọc thư mục Drive gần nhất) — giữ lại qua các lần ghi."""
    prev = _read_state()
    data = {"state": state, "version": version, "message": message,
            "at": datetime.now().isoformat(timespec="seconds"),
            "latest": prev.get("latest"), "checked_at": prev.get("checked_at"),
            "check_error": prev.get("check_error"), **extra}
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        tmp.replace(STATE_FILE)
    except OSError:
        pass


def status():
    """Cho GET /api/update: state = idle | available (có bản mới, tự động cập nhật đang tắt) |
    downloading | waiting | applying | failed | partial (mã nguồn đã lên, vỏ desktop chưa) | disabled."""
    ok, reason = enabled()
    data = _read_state()
    if not ok:
        data = {"state": "disabled", "message": reason}
    return {"installed": installed_version() or None, "state": data.get("state") or "idle",
            "version": data.get("version"), "message": data.get("message"), "at": data.get("at"),
            "latest": data.get("latest"), "checked_at": data.get("checked_at"),
            "check_error": data.get("check_error"), "auto": auto_enabled(), "running": updater_running(),
            "folder_url": f"https://drive.google.com/drive/folders/{folder_id()}" if folder_id() else None}


# ---------------------------------------------------------------- đọc thư mục Drive công khai

_ENTRY_RE = re.compile(r'id="entry-([\w-]+)"(.*?)flip-entry-title">([^<]*)<', re.S)


def parse_folder_listing(page):
    """[(file_id, tên)] từ trang https://drive.google.com/embeddedfolderview?id=<folder>."""
    return [(m.group(1), html.unescape(m.group(3)).strip()) for m in _ENTRY_RE.finditer(page)]


def _list_public(fid):
    import requests

    r = requests.get("https://drive.google.com/embeddedfolderview", params={"id": fid}, timeout=30)
    if r.status_code == 404:  # thư mục không công khai (hoặc sai id): Drive trả 404, không phải trang trống
        raise RuntimeError("không đọc được thư mục cập nhật — đã bật 'ai có link đều xem được' chưa?")
    r.raise_for_status()
    if 'class="flip-entries"' not in r.text:
        raise RuntimeError("trang thư mục Drive khác định dạng mong đợi (không thấy flip-entries)")
    return parse_folder_listing(r.text)


def _list_api(fid):
    from core import google_drive_upload as gdrive

    service = gdrive.get_service()
    res = service.files().list(q=f"'{fid}' in parents and trashed=false", fields="files(id,name)",
                               pageSize=200, supportsAllDrives=True,
                               includeItemsFromAllDrives=True).execute()
    return [(f["id"], f["name"]) for f in res.get("files", [])]


def list_folder(fid):
    try:
        return _list_public(fid)
    except Exception as public_err:
        try:
            return _list_api(fid)
        except Exception:
            raise public_err


def pick_update(files, current, skip=()):
    """(version_str, file_id, tên) của .deb cao nhất > current, hoặc None."""
    best = None
    cur = parse_version(current) or (0, 0, 0)
    for file_id, name in files:
        m = DEB_NAME_RE.match(name or "")
        if not m:
            continue
        ver = tuple(int(x) for x in m.groups())
        ver_s = ".".join(map(str, ver))
        if ver <= cur or ver_s in skip:
            continue
        if best is None or ver > parse_version(best[0]):
            best = (ver_s, file_id, name)
    return best


def latest_version(files):
    """Version cao nhất trong thư mục (kể cả không mới hơn bản đang chạy), None nếu chưa có .deb nào."""
    versions = [tuple(int(x) for x in m.groups()) for _, name in files if (m := DEB_NAME_RE.match(name or ""))]
    return ".".join(map(str, max(versions))) if versions else None


def download(file_id, dest):
    """Tải file công khai về dest. HTML trả về = trang lỗi/hạn mức của Drive, không phải file."""
    import requests

    dest = Path(dest)
    tmp = dest.with_suffix(dest.suffix + ".part")
    url = "https://drive.usercontent.google.com/download"
    with requests.get(url, params={"id": file_id, "export": "download", "confirm": "t"},
                      stream=True, timeout=60) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("Content-Type", ""):
            raise RuntimeError("Drive trả trang HTML thay vì file (file chưa công khai, hoặc hết lượt tải)")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                if not _RUNNING:
                    raise RuntimeError("updater dừng giữa lúc tải")
                f.write(chunk)
    tmp.replace(dest)
    return dest


# ---------------------------------------------------------------- chuẩn bị gói

def extract_source(deb_path, expected_version, work_dir):
    """Kiểm tra .deb rồi lấy gói mã nguồn ra. Trả đường dẫn rendervideo-src.tar.gz."""
    work_dir = Path(work_dir)
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True)
    out = subprocess.run(["dpkg-deb", "-f", str(deb_path), "Version"], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"file .deb hỏng: {out.stderr.strip()[:200]}")
    if out.stdout.strip() != expected_version:
        raise RuntimeError(f"Version trong gói là {out.stdout.strip()!r}, tên file ghi {expected_version}")
    subprocess.run(["dpkg-deb", "-x", str(deb_path), str(work_dir / "deb")], check=True,
                   capture_output=True)
    src = work_dir / "deb" / SRC_IN_DEB
    if not src.is_file():
        raise RuntimeError("trong .deb không có rendervideo-src.tar.gz")
    with tarfile.open(src) as tar:
        names = {n.lstrip("./") for n in tar.getnames()}
        for member in tar.getmembers():
            name = member.name.lstrip("./")
            if name.startswith("/") or ".." in Path(name).parts or member.issym() or member.islnk():
                raise RuntimeError(f"gói mã nguồn có đường dẫn không an toàn: {member.name}")
    missing = [n for n in REQUIRED_IN_SRC if n not in names]
    if missing:
        raise RuntimeError(f"gói mã nguồn thiếu {missing}")
    return src


def _file_sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def requirements_changed(src_tar, work_dir):
    """Trả đường dẫn requirements.txt mới nếu khác bản đang cài, None nếu y nguyên."""
    with tarfile.open(src_tar) as tar:
        try:
            member = tar.getmember("requirements.txt")
        except KeyError:
            try:
                member = tar.getmember("./requirements.txt")
            except KeyError:
                return None
        data = tar.extractfile(member).read()
    if hashlib.sha256(data).hexdigest() == _file_sha(ROOT / "requirements.txt"):
        return None
    path = Path(work_dir) / "requirements.txt"
    path.write_bytes(data)
    return path


def pip_install(requirements):
    """Như install/setup.sh: torch/torchvision cài riêng theo GPU, nên bỏ khỏi danh sách."""
    lines = [l for l in Path(requirements).read_text().splitlines()
             if not re.match(r"^(torch==|torchvision==|--extra-index-url)", l)]
    filtered = Path(requirements).with_name("main-requirements.txt")
    filtered.write_text("\n".join(lines) + "\n")
    out = subprocess.run([str(MAIN_PYTHON), "-m", "pip", "install", "-r", str(filtered)],
                         capture_output=True, text=True, timeout=3600)
    if out.returncode != 0:
        raise RuntimeError(f"pip install lỗi: {(out.stderr or out.stdout).strip()[-500:]}")


# Mã sha256 của requirements.txt đã cài vào venv (setup.sh, apply, ensure_requirements ghi sau khi pip xong).
REQUIREMENTS_STAMP = ROOT / ".requirements-installed"


def mark_requirements_installed(requirements=None):
    sha = _file_sha(requirements or ROOT / "requirements.txt")
    if sha:
        REQUIREMENTS_STAMP.write_text(sha)


def ensure_requirements():
    """Cài thư viện Python còn thiếu khi requirements.txt đổi mà venv chưa theo kịp. Cài .deb bằng tay (hay vỏ desktop
    giải nén bản mới) chỉ thay mã nguồn, không chạy pip: máy lên 1.4.9 từ bản trước Veo sẽ thiếu Playwright (điều
    khiển Chrome cho Google Flow) và tab Veo chờ mãi. Backend gọi hàm này mỗi lần khởi động (luồng nền); pip bỏ qua
    gói đã đủ. Bỏ qua khi venv là symlink (bản dev dùng chung venv của bản cài) hoặc đang chạy setup.sh.
    Trả về True nếu đã chạy pip."""
    req = ROOT / "requirements.txt"
    sha = _file_sha(req)
    venv = ROOT / "venv"
    if not sha or not MAIN_PYTHON.is_file() or venv.is_symlink() or (ROOT / ".setup-in-progress").exists():
        return False
    try:
        if REQUIREMENTS_STAMP.read_text().strip() == sha:
            return False
    except OSError:
        pass
    _log("requirements.txt khác bản đã cài vào venv — pip install (vd. Playwright cho Veo)")
    work = ROOT / ".install-tmp"
    work.mkdir(exist_ok=True)
    copy = work / "requirements.txt"
    shutil.copyfile(req, copy)
    pip_install(copy)
    REQUIREMENTS_STAMP.write_text(sha)
    _log("đã cài đủ thư viện theo requirements.txt")
    return True


# ---------------------------------------------------------------- chờ rảnh + áp dụng

def _set_pending(version):
    PENDING_FLAG.write_text(json.dumps({"pid": os.getpid(), "version": version,
                                        "at": datetime.now().isoformat(timespec="seconds")}))


def _clear_pending():
    try:
        PENDING_FLAG.unlink()
    except OSError:
        pass


def machine_idle():
    """Không còn render nào đang chạy và không có video nào đang đẩy lên Drive."""
    from core import database as db

    if db.list_rendering_jobs():
        return False
    return not _upload_in_progress()


def _lock_pid(script):
    try:
        return int((ROOT / f".{script[:-3]}.lock").read_text().strip())
    except (OSError, ValueError):
        return None


def _terminate(pid, label, timeout=30):
    if not pid or pid == os.getpid() or not _pid_alive(pid):
        return
    _log(f"dừng {label} pid={pid}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.5)
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# Bản cũ để code ở gốc repo; nay đã dời vào package (core/, tts/, musetalk_engine/...). Cập nhật chỉ
# giải nén đè (tar -x) nên file cũ vẫn nằm lại ở gốc trên máy đã cài: xoá đúng danh sách này.
# Không ai import chúng nữa, chỉ dọn cho gọn. Không đụng tới checkout git (máy dev).
OBSOLETE_FILES = (
    "database.py", "job_files.py", "job_naming.py", "render_limits.py", "rendered_videos.py",
    "render_job.py", "gpu_info.py", "env_path.py", "google_drive_upload.py", "dashboard_reporter.py",
    "excel_import.py", "tts_db.py", "tts_config.py", "tts_voice.py", "tts_errors.py",
    "tts_voice_config.json", "extend_video.py", "color_correct_mouth.py", "restore_mouth_gfpgan.py",
    "postprocess_mouth.py", "avatar_cache_lib.py", "precompute_avatar.py", "render_with_cache.py",
    "batch_render.py", "merge_clips.py", "web_ui.py", "gradio_app.py", "musetalk_adapter.py",
    "musetalk_render_server.py", "musetalk_stream_api.py", "avatar_cache.py", "stream_ui.py",
    "tbdub_adapter.py", "tbdub_setup.py", "wan2_adapter.py", "wan2_render_server.py", "wan2_setup.py",
    "inference.sh", "GOOGLE_DRIVE_SETUP.md", "cog.yaml", "predict.py", "test_gpu.py",
    "train_syncnet.sh", "train_unet.sh", "data_processing_pipeline.sh", "inference_thl.sh",
    "scripts/train_syncnet.py", "scripts/train_unet.py",
    # Bỏ hẳn (không còn ai dùng): demo LatentSync, công cụ avatar cache chạy tay, mã training.
    "scripts/inference.sh", "configs/unet/stage1.yaml", "configs/unet/stage1_512.yaml",
    "configs/unet/stage2_efficient.yaml", "latentsync/models/stable_syncnet.py",
    "latentsync/models/wav2lip_syncnet.py", "latentsync/utils/av_reader.py", "latentsync/utils/audio.py",
    "latentsync_tools/precompute_avatar.py", "latentsync_tools/render_with_cache.py",
    "latentsync_tools/batch_render.py", "latentsync_tools/merge_clips.py",
    "latentsync_tools/avatar_cache_lib.py", "latentsync_tools/postprocess_mouth.py",
    "assets/demo2_audio.wav", "assets/demo2_video.mp4", "assets/demo3_audio.wav", "assets/demo3_video.mp4",
    "assets/thl.PNG", "assets/thl2_trimmed.mp4", "assets/thl_trimmed.wav",
)
OBSOLETE_DIRS = ("musetalk_streaming", "eval", "gradio_ui", "systemd", "latentsync/data", "latentsync/trepa",
                 "configs/syncnet")


def remove_obsolete_files(root=None):
    """Xoá mã nguồn cũ còn sót ở gốc sau khi cập nhật lên bản đã dời code vào package.
    Trả số mục đã xoá. Bỏ qua thư mục là checkout git: ở đó git tự quản lý file."""
    root = Path(root or ROOT)
    if (root / ".git").exists() or not (root / "core" / "database.py").is_file():
        return 0
    removed = 0
    for rel in OBSOLETE_FILES:
        p = root / rel
        if p.is_file() and not p.is_symlink():
            p.unlink(missing_ok=True)
            removed += 1
    for rel in OBSOLETE_DIRS:
        p = root / rel
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    if removed:
        _log(f"đã xoá {removed} file/thư mục mã nguồn cũ ở gốc (đã dời vào package)")
    return removed


def stop_engine_servers():
    """Server MuseTalk/Wan2 thường trú (sống tách khỏi queue_worker) vẫn giữ code cũ sau khi thay
    mã nguồn: tắt đi, job sau tự bật lại bằng code mới. Chỉ tắt server đang rảnh — đang có
    render (hay livestream) giữ khoá thì để yên. Dùng cả ở backend/workers.py khi cài .deb tay."""
    try:
        import fcntl as _fcntl

        from musetalk_engine import adapter as musetalk_adapter

        with open(musetalk_adapter.ACTIVE_LOCK, "a+") as active:
            try:
                _fcntl.flock(active.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                _log("server MuseTalk đang bận — để nó chạy tiếp")
            else:
                try:
                    musetalk_adapter._kill_server(reason="update")
                finally:
                    _fcntl.flock(active.fileno(), _fcntl.LOCK_UN)
    except Exception as e:
        _log(f"không tắt được server MuseTalk (bỏ qua): {e}")
    try:
        from wan2 import adapter as wan2_adapter

        wan2_adapter.stop_server()
    except Exception as e:
        _log(f"không tắt được server Wan2 (bỏ qua): {e}")


def _spawn_backend():
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOGS_DIR / "backend.log", "a", buffering=1)
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER", "DISPLAY",
                                      "XDG_RUNTIME_DIR") if k in os.environ}
    env["PATH"] = f"{MAIN_PYTHON.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    subprocess.Popen([str(MAIN_PYTHON), "-m", "backend.run"], cwd=ROOT, stdout=log,
                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                     start_new_session=True, close_fds=True)


def _backend_managed(pid):
    """True when backend.run runs as the systemd user service (desktop/deb/byscom-render-backend
    .service): systemd starts it again by itself after it stops (Restart=always)."""
    try:
        return "byscom-render-backend.service" in Path(f"/proc/{int(pid)}/cgroup").read_text()
    except (OSError, ValueError):
        return False


def _port_up(timeout=60):
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", BACKEND_PORT)) == 0:
                return True
        time.sleep(0.5)
    return False


def _port_free(timeout=20):
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", BACKEND_PORT)) != 0:
                return True
        time.sleep(0.5)
    return False


def install_shell(deb):
    """Cài .deb (vỏ desktop) bằng helper root. Trả None khi xong, hoặc câu lý do khi không cài được."""
    if not SHELL_HELPER.is_file():
        return "máy chưa có công cụ cập nhật vỏ — cài tay .deb bản này một lần"
    try:
        out = subprocess.run(["sudo", "-n", str(SHELL_HELPER), str(deb)], capture_output=True,
                             text=True, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"không chạy được công cụ cập nhật vỏ: {e}"
    if out.returncode in (0, SHELL_NOT_NEWER):
        return None
    detail = (out.stderr or out.stdout).strip()[-300:]
    if "password" in detail.lower():
        return "tài khoản chạy app không phải admin (sudo) — cài tay .deb để cập nhật vỏ"
    return f"cài .deb lỗi (mã {out.returncode}, xem /var/log/byscom-render-update.log): {detail}"


def apply(src_tar, version, new_requirements=None, deb=None):
    """Máy đã rảnh: cài, thay mã nguồn, khởi động lại. Sau hàm này tiến trình nên thoát."""
    global _LOCK_FILE
    write_state("applying", version, "đang cài bản mới")
    if new_requirements:
        _log("requirements.txt đổi — pip install")
        pip_install(new_requirements)  # lỗi -> raise, mã nguồn cũ còn nguyên
    stop_engine_servers()
    for script in WORKER_SCRIPTS:
        _terminate(_lock_pid(script), script)
    subprocess.run(["tar", "-xzf", str(src_tar), "-C", str(ROOT)], check=True)
    remove_obsolete_files()
    VERSION_MARKER.write_text(version)
    if new_requirements:
        mark_requirements_installed()
    _clear_pending()
    write_state("idle", version, f"đã cập nhật lên {version}")
    _log(f"đã giải nén bản {version} — khởi động lại backend")
    try:
        backend_pid = int(BACKEND_PID_FILE.read_text().strip())
    except (OSError, ValueError):
        backend_pid = None
    managed = bool(backend_pid) and _backend_managed(backend_pid)
    # Nhả khoá TRƯỚC khi backend mới bật updater mới, không thì nó thấy khoá còn giữ và thoát.
    if _LOCK_FILE is not None:
        _LOCK_FILE.close()
        _LOCK_FILE = None
    _terminate(backend_pid, "backend.run", timeout=20)
    if managed:
        # Dịch vụ systemd tự chạy lại backend (Restart=always) — tự spawn thêm sẽ tranh cổng 8000.
        if not _port_up():
            _log("systemd chưa chạy lại backend sau 60s — tự khởi động")
            _spawn_backend()
    else:
        _port_free()
        _spawn_backend()
    # Vỏ sau cùng: mã nguồn đã đúng bản và backend đã chạy lại, nên cửa sổ mở lại là dùng được ngay.
    if deb is not None:
        _log("cài vỏ desktop (.deb)")
        problem = install_shell(deb)
        if problem:
            _log(f"vỏ desktop chưa cập nhật: {problem}")
            write_state("partial", version, problem)
        else:
            _log("đã cài vỏ desktop — cửa sổ đang mở sẽ tự mở lại")
    shutil.rmtree(STAGING, ignore_errors=True)


def run_once(skip, manual=False):
    """Một vòng kiểm tra. manual = người dùng bấm "Cập nhật ngay" (cài cả khi tự động đang tắt).
    Trả True nếu đã áp dụng bản mới (tiến trình nên thoát)."""
    ok, reason = enabled()
    if not ok:
        return False
    current = installed_version()
    files = list_folder(folder_id())
    checked = {"latest": latest_version(files), "checked_at": datetime.now().isoformat(timespec="seconds"),
               "check_error": None}
    found = pick_update(files, current, skip)
    if not found:
        prev = _read_state()
        # "partial" (vỏ chưa cập nhật) của chính bản đang chạy: giữ để giao diện còn báo.
        if prev.get("state") == "partial" and prev.get("version") == current:
            write_state("partial", current, prev.get("message"), **checked)
        else:
            write_state("idle", current, None, **checked)
        return False
    version, file_id, name = found
    if not (manual or auto_enabled()):
        write_state("available", version, "có bản mới — bấm Cập nhật ngay, hoặc bật tự động cập nhật",
                    **checked)
        return False
    write_state("downloading", version, f"đang tải {name}", **checked)
    _log(f"có bản mới {version} (đang chạy {current}) — tải {name}")
    STAGING.mkdir(parents=True, exist_ok=True)
    try:
        deb = download(file_id, STAGING / name)
        src = extract_source(deb, version, STAGING / "x")
        new_req = requirements_changed(src, STAGING / "x")
    except Exception as e:
        skip.add(version)
        write_state("failed", version, f"bản {version} hỏng, bỏ qua: {e}")
        _log(f"bản {version} hỏng, bỏ qua tới khi có bản mới hơn: {e}")
        shutil.rmtree(STAGING, ignore_errors=True)
        return False

    _set_pending(version)
    write_state("waiting", version, "chờ render đang chạy xong để cập nhật")
    _log(f"bản {version} sẵn sàng — ngừng nhận việc mới, chờ render đang chạy xong")
    while _RUNNING and not machine_idle():
        # Tắt tự động cập nhật trong lúc chờ (và không phải bấm tay): thôi, máy nhận việc lại.
        if not (manual or auto_enabled()):
            _clear_pending()
            shutil.rmtree(STAGING, ignore_errors=True)
            write_state("available", version, "đã tắt tự động cập nhật — bấm Cập nhật ngay khi muốn lên bản")
            _log(f"tự động cập nhật vừa tắt — bỏ chờ, giữ bản {current}")
            return False
        if _take_request() == "install":
            manual = True
        time.sleep(10)
    if not _RUNNING:
        _clear_pending()
        return False
    try:
        apply(src, version, new_req, deb)
    except Exception as e:
        skip.add(version)
        _clear_pending()
        write_state("failed", version, f"cập nhật {version} lỗi: {e}")
        _log(f"cập nhật {version} lỗi, giữ bản đang chạy: {e}")
        return False
    return True


# ---------------------------------------------------------------- vòng lặp

def _acquire_lock():
    global _LOCK_FILE
    lock_file = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        _log("another app_updater is already running; exiting")
        return False
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    _LOCK_FILE = lock_file
    return True


def _stop(*_):
    global _RUNNING
    _RUNNING = False


def main():
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    ok, reason = enabled()
    if not ok:
        _log(f"tự cập nhật tắt: {reason}")
        write_state("disabled", None, reason)
        return
    if not _acquire_lock():
        return
    _clear_pending()  # cờ sót của updater trước (đã chết) — đừng để máy đứng nhận việc
    _log(f"bắt đầu; đang chạy {installed_version()}, thư mục cập nhật {folder_id()}")
    skip = set()
    action = None
    while _RUNNING:
        manual = action == "install"
        if manual:
            skip.clear()  # bấm tay = thử lại cả bản từng hỏng
        try:
            if run_once(skip, manual=manual):
                return
        except Exception as e:
            # Không đổi state (mạng chập chờn không phải "cập nhật lỗi"): chỉ ghi để tab Cập nhật hiện.
            prev = _read_state()
            write_state(prev.get("state") or "idle", prev.get("version"), prev.get("message"),
                        check_error=str(e)[:300], checked_at=datetime.now().isoformat(timespec="seconds"))
            _log(f"kiểm tra cập nhật lỗi (thử lại sau): {e}")
        action = None
        deadline = time.monotonic() + check_seconds()
        while _RUNNING and time.monotonic() < deadline:
            action = _take_request()
            if action:
                break
            time.sleep(1)
    _clear_pending()


if __name__ == "__main__":
    sys.exit(main())
