"""Cầu nối máy render vào hàng đợi akali — xem doc_api/APi_RENDER_QUEUE.md.

Vòng lặp (mục 5 của tài liệu): rảnh? -> POST /claim -> tải folder Drive -> nhận
diện đúng 1 Excel + 1 video -> process_excel -> đè voice akali chỉ định ->
submit_jobs -> heartbeat tới khi mọi dòng xong (TTS lẫn render, kể cả upload
Drive) -> export_results -> upload Excel kết quả -> POST /complete (hoặc /fail
nếu không dòng nào ra video). Idempotency qua bảng akali_batches (mục 6): bridge
chết giữa chừng rồi bật lại thì nối tiếp đúng batch cũ thay vì dựng batch mới.

CHỈ ĐỌC hàng đợi render qua process_excel/submit_jobs — không tự render.
queue_worker.py (chạy riêng, 24/7) mới là thứ thật sự lấy job ra render.

Run with: conda activate latentsync && python akali_bridge.py
"""
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

import app_updater
import dashboard_reporter
import database as db
import excel_import as xi
import google_drive_upload as gdrive
import gpu_info
import tts_db
from env_path import resolve_env_path

ROOT = Path(__file__).parent
ENV_PATH = resolve_env_path(ROOT / ".env")
_env_mtime = None

WORKER_LOCK_PATH = ROOT / ".akali_bridge.lock"

# process_excel() bắt buộc 2 cột này không trống (mục 4 của tài liệu) dù giá trị
# thật bị đè lại ở bước 8 — akali không điền voice per-row nên bridge phải tự
# điền placeholder trước khi gọi process_excel, nếu không dòng đó bị văng vào
# `errors` ngay tại bước đọc Excel, không bao giờ tới bước đè được.
_PLACEHOLDER_PROVIDER = "autovoice"
_PLACEHOLDER_VOICE = "__akali_placeholder__"

_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# Engine "wan2" (ảnh nhân vật + video mẫu, không Excel/TTS; nay chạy FireRed + Wan-Animate-2 qua
# ComfyUI, khoá engine giữ tên cũ) — doc_api/AKALI_WAN2.md.
WAN2_ENGINE = "wan2"
# Lip-sync TBDub (doc_api/AKALI_TBDUB.md): job Excel như musetalk/latentsync, chỉ khác params.engine.
TBDUB_ENGINE = "tbdub"
_WAN2_BATCH_PREFIX = "wan2:"  # akali_batches.batch_id = "wan2:<render job id>"
_WAN2_UPLOADING_PROGRESS = 97  # render xong, đang đẩy lên Drive
# Tạo source Veo 3 trên Google Flow (doc_api/AKALI_VEO.md): 1 ảnh -> 1 source, không dùng GPU. Job chạy ở
# veo_worker.py (hàng chờ veo_jobs), source tự đẩy vào folder Drive veo__job<id>.
VEO_ENGINE = "veo"
_VEO_BATCH_PREFIX = "veo:"    # akali_batches.batch_id = "veo:<id veo_jobs>"
_VEO_UPLOADING_PROGRESS = 97
_VEO_WORKER_GRACE = 300       # giây veo_worker không chạy (job đứng chờ) trước khi trả job cho máy khác

_RUNNING = True
_LOCK_FILE = None


def _log(msg):
    print(f"[akali {datetime.now():%H:%M:%S}] {msg}", flush=True)


class BridgeFailure(Exception):
    """Lỗi đủ rõ ràng để quyết định retryable ngay tại chỗ raise (mục 3.4)."""

    def __init__(self, message, retryable):
        super().__init__(message)
        self.retryable = retryable


# ---------------------------------------------------------------- cấu hình (.env, mục 8)

_ENV_LOCK = threading.Lock()  # luồng resync đọc .env song song với vòng lặp chính


def _reload_env_if_changed():
    global _env_mtime
    try:
        mtime = ENV_PATH.stat().st_mtime
    except OSError:
        return
    with _ENV_LOCK:
        if mtime != _env_mtime:
            load_dotenv(ENV_PATH, override=True)
            _env_mtime = mtime


def _env(name, default=""):
    _reload_env_if_changed()
    return os.environ.get(name, default).strip()


def _base_url():
    return _env("AKALI_URL").rstrip("/")


def _worker_key():
    return _env("AKALI_WORKER_KEY")


def _worker_id():
    """Dùng chung tên máy với tab Dashboard Fleet (NODE_NAME/hostname) thay vì
    một biến .env riêng — một máy chỉ cần đặt tên một chỗ."""
    return dashboard_reporter.node_name()


def _poll_seconds():
    return float(_env("AKALI_POLL_SECONDS", "10") or 10)


def _heartbeat_seconds():
    return float(_env("AKALI_HEARTBEAT_SECONDS", "60") or 60)


def _reconcile_seconds():
    """Nhịp đối soát với akali lúc rảnh (mục 3.6 khuyến nghị 5-10 phút)."""
    return float(_env("AKALI_RECONCILE_SECONDS", "300") or 300)


def _resync_seconds():
    """Nhịp hỏi akali có job đã xong nào cần đẩy lại Drive không — chạy ở luồng riêng, kể cả khi
    đang render, nên một GET nhẹ mỗi phút là đủ để video thiếu lên Drive gần như ngay."""
    return float(_env("AKALI_RESYNC_SECONDS", "60") or 60)


def _workdir():
    d = Path(_env("AKALI_WORKDIR") or "/var/tmp/akali_batches")
    d.mkdir(parents=True, exist_ok=True)
    return d


def bridge_enabled():
    return bool(_base_url()) and bool(_worker_key())


def status():
    return {
        "configured": bridge_enabled(),
        "akali_url": _env("AKALI_URL") or None,
        "worker_key": _worker_key() or None,
        "worker_id": _worker_id(),  # luôn có giá trị — tên máy hoặc hostname, xem _worker_id()
    }


def _update_env_file(updates):
    """Ghi/đè KEY=VALUE vào .env, giữ nguyên mọi dòng khác — cùng cách làm với
    dashboard_reporter._update_env_file / google_drive_upload._update_env_file
    (mỗi module tự có bản riêng, không dùng chung — quy ước sẵn có của repo)."""
    lines = ENV_PATH.read_text().splitlines() if ENV_PATH.exists() else []
    seen = set()
    for i, line in enumerate(lines):
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key = line.split("=", 1)[0].strip()
        if key in updates:
            lines[i] = f"{key}={updates[key]}"
            seen.add(key)
    missing = [k for k in updates if k not in seen]
    if missing:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(f"{k}={updates[k]}" for k in missing)
    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    ENV_PATH.write_text("\n".join(lines) + "\n")
    os.chmod(ENV_PATH, 0o600)  # AKALI_WORKER_KEY là bí mật
    for k, v in updates.items():
        os.environ[k] = v
    global _env_mtime
    _env_mtime = ENV_PATH.stat().st_mtime  # vừa tự ghi — đừng tự reload lại ngay


def save_settings(akali_url, worker_key):
    """UI (tab kết nối akali) gọi hàm này thay vì bắt sửa tay .env — cùng trust
    model với dashboard_reporter.save_settings(): form round-trip lại secret hiện
    tại, nên xoá trắng field nghĩa là XOÁ THẬT, không có sentinel 'giữ nguyên'.

    Không có worker_id ở đây — nó ăn theo tên máy của tab Dashboard Fleet
    (xem _worker_id()), không phải cấu hình riêng của tab này.

    KHÔNG có bước "kiểm tra kết nối" thật ở đây (khác dashboard_reporter.test_push()):
    4 endpoint akali_bridge dùng đều có tác dụng phụ thật, đặc biệt claim() lấy
    luôn 1 job thật ra khỏi hàng đợi nếu đang có — gọi thử claim() chỉ để test
    kết nối có thể vô tình chiếm 1 job thật của máy khác. akali không có endpoint
    health/ping riêng (mục 3 của doc_api/APi_RENDER_QUEUE.md), nên chỉ lưu +
    báo lại trạng thái "đã điền đủ", không giả vờ đã xác nhận kết nối thật.
    """
    _update_env_file({
        "AKALI_URL": (akali_url or "").strip(),
        "AKALI_WORKER_KEY": (worker_key or "").strip(),
    })


# ---------------------------------------------------------------- hợp đồng API akali (mục 3)

def _headers():
    return {"Authorization": f"Bearer {_worker_key()}", "Content-Type": "application/json"}


def _post(path, payload, timeout=15):
    r = requests.post(_base_url() + path, headers=_headers(), json=payload, timeout=timeout)
    r.raise_for_status()
    return r


def _claim_engines():
    """Engine máy này chạy được NGAY LÚC NÀY, gửi kèm mỗi lần claim (doc_api/AKALI_WAN2.md §4).

    musetalk luôn có; latentsync theo đúng điều kiện của UI chọn engine (gpu_info); tbdub khi máy
    đã cài TBDub và GPU đủ VRAM (tbdub_adapter.unavailable_reason); wan2 chỉ khi
    đã tự cài xong bản Wan-Animate-2 (và không đang cài dở), GPU đủ VRAM và driver NVIDIA đủ mới
    (wan2_adapter.unavailable_reason). Máy còn bản Wan2 cũ thì chưa khai báo wan2 cho tới khi tự
    cài lại xong. veo (tạo source trên Google Flow, không dùng GPU) khi đã đăng nhập Flow, còn tín dụng, bật
    Drive và hàng chờ Veo trống (_veo_unavailable). Tính lại mỗi lần vì máy có thể vừa tự cài xong giữa chừng.
    Kiểm tra lỗi thì bỏ engine đó đi, không bao giờ làm hỏng claim."""
    engines = ["musetalk"]
    try:
        if not gpu_info.latentsync_blocked():
            engines.append("latentsync")
    except Exception as e:
        _log(f"không kiểm tra được latentsync, bỏ khỏi engines: {e}")
    try:
        import wan2_adapter
        import wan2_setup

        if wan2_adapter.unavailable_reason()[0] is None and not wan2_setup.running():
            engines.append(WAN2_ENGINE)
    except Exception as e:
        _log(f"không kiểm tra được wan2, bỏ khỏi engines: {e}")
    try:
        import tbdub_adapter

        if tbdub_adapter.unavailable_reason()[0] is None:  # đã cài TBDub và GPU >= 20 GB hoặc card có cấu hình low-VRAM riêng (RTX 3080, 3080 Ti)
            engines.append(TBDUB_ENGINE)
    except Exception as e:
        _log(f"không kiểm tra được tbdub, bỏ khỏi engines: {e}")
    try:
        if _veo_unavailable() is None:
            engines.append(VEO_ENGINE)
    except Exception as e:
        _log(f"không kiểm tra được veo, bỏ khỏi engines: {e}")
    return engines


def claim():
    """None nếu chưa có việc (204). Raise nếu akali lỗi thật (4xx/5xx khác 204).
    akali bản cũ bỏ qua `engines` (chỉ đọc worker_id) nên gửi kèm luôn là an toàn."""
    r = requests.post(_base_url() + "/api/worker/claim", headers=_headers(),
                       json={"worker_id": _worker_id(), "engines": _claim_engines()}, timeout=15)
    if r.status_code == 204:
        return None
    r.raise_for_status()
    return r.json()


def _conflict_reason(e):
    """Lấy `reason` trong body 409 (mục 3.2): canceled | lease_lost | not_found.

    Trả None nếu không phải 409. Body hỏng/thiếu reason -> 'unknown', vẫn là 409
    nên vẫn phải dừng — chỉ là không biết vì sao, xử như mất lease cho an toàn.
    """
    if e.response is None or e.response.status_code != 409:
        return None
    try:
        return (e.response.json() or {}).get("reason") or "unknown"
    except ValueError:
        return "unknown"


def _post_or_conflict(path, payload):
    """None nếu thành công, `reason` nếu 409. 4 endpoint /heartbeat, /complete,
    /fail, /cancel trả cùng dạng body 409 (docs/RENDER_SERVER_INTEGRATION.md
    mục 3.2). 409 KHÔNG phải lỗi tạm thời — gọi lại vẫn 409 mãi. Lỗi khác vẫn raise."""
    try:
        _post(path, payload)
        return None
    except requests.HTTPError as e:
        reason = _conflict_reason(e)
        if reason:
            return reason
        raise


def heartbeat(job_id, claim_token, progress, output_url=None):
    """None nếu còn giữ lease. Khác None = 409, trả luôn `reason` để caller xử đúng
    nhánh: 'canceled' phải dọn hàng chờ nội bộ (mục 4.1), 'lease_lost'/'not_found'
    thì chỉ cần buông.

    output_url (tuỳ chọn): link thư mục Drive của batch, gửi sớm để dashboard hiện
    nút "Mở" khi job còn đang chạy (docs/early-output-url.md). Không đổi status."""
    # Backend không kẹp giá trị (mục 11) — kẹp ở đây để dashboard không vẽ
    # thanh tiến độ quá 100%.
    payload = {"claim_token": claim_token, "progress": max(0, min(100, int(progress)))}
    if output_url:
        payload["output_url"] = output_url
    return _post_or_conflict(f"/api/worker/jobs/{job_id}/heartbeat", payload)


def cancel(job_id, claim_token, reason):
    """Báo job bị huỷ Ở PHÍA MÁY RENDER (mục 3.5). KHÔNG dùng /fail cho việc này:
    /fail làm job hiện ra là Lỗi và VẪN được giao lại cho máy khác theo
    max_attempts — tức lệnh huỷ của người dùng bị lật ngược.

    Trả reason nếu 409. 'canceled' = dashboard vừa huỷ trước — hai bên cùng muốn
    một thứ, không phải lỗi."""
    return _post_or_conflict(f"/api/worker/jobs/{job_id}/cancel",
                             {"claim_token": claim_token, "reason": str(reason)[:500]})


def list_my_jobs():
    """Những job akali cho rằng máy này đang giữ (mục 3.6) — dùng để đối soát.
    Không cần bridge nhớ gì, chỉ cần worker_id của chính mình."""
    r = requests.get(_base_url() + "/api/worker/jobs", headers=_headers(),
                     params={"worker_id": _worker_id()}, timeout=15)
    r.raise_for_status()
    return (r.json() or {}).get("jobs", [])


def complete(job_id, claim_token, output_url, report=None):
    """Trả reason nếu 409. Job đã bị huỷ thì akali trả 409 reason=canceled và KHÔNG
    ghi nhận kết quả (mục 3.3) — caller phải dọn như nhánh H, không thử lại.

    report (tuỳ chọn): kết quả từng dòng, docs/doi-chieu-drive.md mục 4.1."""
    payload = {"claim_token": claim_token, "output_url": output_url}
    if report is not None:
        payload["report"] = report
    return _post_or_conflict(f"/api/worker/jobs/{job_id}/complete", payload)


def fail(job_id, claim_token, error, retryable):
    """Trả reason nếu 409 — job không còn của máy này, không có gì để báo nữa."""
    return _post_or_conflict(
        f"/api/worker/jobs/{job_id}/fail",
        {"claim_token": claim_token, "error": str(error)[:2000], "retryable": bool(retryable)})


# ---------------------------------------------------------------- idempotency (mục 6)

def _connect():
    con = sqlite3.connect(db.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _init_batches_table():
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS akali_batches (
                akali_job_id  INTEGER PRIMARY KEY,
                claim_token   TEXT NOT NULL,
                batch_id      TEXT NOT NULL,
                excel_stem    TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'running',
                created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            )
            """
        )
        # Cờ huỷ Ở CẤP BATCH, thêm sau nên phải ALTER cho DB cũ (cùng cách
        # database.init_db() migrate cột render config). Thiếu cờ này thì bridge
        # phải ĐOÁN ý định người dùng từ trạng thái từng dòng, mà đoán thì không
        # phân biệt được "huỷ 1 video" với "huỷ cả batch" — xem _wait_for_batch().
        existing = {r["name"] for r in con.execute("PRAGMA table_info(akali_batches)")}
        if "cancel_requested" not in existing:
            con.execute("ALTER TABLE akali_batches ADD COLUMN "
                        "cancel_requested INTEGER NOT NULL DEFAULT 0")
        # Link thư mục Drive đã gửi sớm qua heartbeat — lưu bền để bridge khởi động
        # lại giữa chừng không phải gọi Drive API dựng lại link.
        if "output_url" not in existing:
            con.execute("ALTER TABLE akali_batches ADD COLUMN output_url TEXT")
        # Dòng Excel bị process_excel() loại ở bước 7 (JSON list {"row","error"}): phải giữ
        # tới bước 13 để gửi trong `report` (docs/doi-chieu-drive.md mục 4.2) — kể cả khi
        # bridge khởi động lại giữa chừng.
        if "excel_errors" not in existing:
            con.execute("ALTER TABLE akali_batches ADD COLUMN excel_errors TEXT")


def request_batch_cancel(akali_job_id=None):
    """Đánh dấu huỷ Ở CẤP BATCH. akali_job_id=None -> mọi batch đang chạy.

    Trả list (akali_job_id, excel_stem) đã đánh dấu, để caller dừng luôn render
    job của chúng thay vì đợi bridge phát hiện ở vòng poll kế tiếp.

    Chỉ ĐẶT CỜ, không tự gọi /cancel: chỉ bridge mới giữ claim_token hợp lệ, và
    akali bắt buộc có token đúng mới cho huỷ (mục 3.5 — không có fencing thì một
    máy đi lạc huỷ được job của máy khác).
    """
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        q = "SELECT akali_job_id, excel_stem FROM akali_batches WHERE status = 'running'"
        args = ()
        if akali_job_id is not None:
            q += " AND akali_job_id = ?"
            args = (akali_job_id,)
        rows = con.execute(q, args).fetchall()
        for row in rows:
            con.execute("UPDATE akali_batches SET cancel_requested = 1 WHERE akali_job_id = ?",
                        (row["akali_job_id"],))
        return [(row["akali_job_id"], row["excel_stem"]) for row in rows]


def _batch_cancel_requested(akali_job_id):
    with _connect() as con:
        row = con.execute(
            "SELECT cancel_requested FROM akali_batches WHERE akali_job_id = ?", (akali_job_id,)
        ).fetchone()
        return bool(row and row["cancel_requested"])


def _get_batch(akali_job_id):
    with _connect() as con:
        row = con.execute(
            "SELECT * FROM akali_batches WHERE akali_job_id = ?", (akali_job_id,)
        ).fetchone()
        return dict(row) if row else None


def _save_batch(akali_job_id, claim_token, batch_id, excel_stem, excel_errors=None):
    """upsert, không phải INSERT thuần: akali có thể giao LẠI cùng akali_job_id sau
    khi lần trước đã 'reported'/'abandoned' (mục 7.4 — akali retry cả batch), lúc đó
    đây là một lượt chạy mới với batch_id mới nhưng cùng khoá chính — INSERT thuần
    sẽ vi phạm PRIMARY KEY."""
    with _connect() as con:
        con.execute(
            "INSERT INTO akali_batches (akali_job_id, claim_token, batch_id, excel_stem, excel_errors) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(akali_job_id) DO UPDATE SET "
            "claim_token = excluded.claim_token, batch_id = excluded.batch_id, "
            "excel_stem = excluded.excel_stem, excel_errors = excluded.excel_errors, status = 'running', "
            # Phải xoá cờ huỷ của LƯỢT TRƯỚC: không xoá thì lượt chạy mới
            # (akali giao lại cùng job id) bị huỷ oan ngay ở vòng lặp đầu tiên.
            # Link sớm cũng xoá: lượt mới chỉ gửi link khi chính nó đã có video lên Drive.
            "cancel_requested = 0, output_url = NULL",
            (akali_job_id, claim_token, batch_id, excel_stem,
             json.dumps(excel_errors, ensure_ascii=False) if excel_errors else None),
        )


def _batch_excel_errors(akali_job_id):
    with _connect() as con:
        row = con.execute(
            "SELECT excel_errors FROM akali_batches WHERE akali_job_id = ?", (akali_job_id,)
        ).fetchone()
    try:
        return json.loads(row["excel_errors"]) if row and row["excel_errors"] else []
    except ValueError:
        return []


def _mark_batch(akali_job_id, status):
    with _connect() as con:
        con.execute(
            "UPDATE akali_batches SET status = ? WHERE akali_job_id = ?", (status, akali_job_id)
        )


def _update_claim_token(akali_job_id, claim_token):
    """akali giao LẠI đúng job đang 'running' (lease cũ hết hạn rồi máy này claim lại)
    kèm claim_token MỚI. Không lưu token mới thì lần khởi động sau
    _resume_pending_batches() heartbeat bằng token cũ -> 409 lease_lost -> bỏ oan
    một batch vẫn đang là của máy này."""
    with _connect() as con:
        con.execute(
            "UPDATE akali_batches SET claim_token = ? WHERE akali_job_id = ?",
            (claim_token, akali_job_id),
        )


def _has_running_batches():
    with _connect() as con:
        return con.execute(
            "SELECT 1 FROM akali_batches WHERE status = 'running' LIMIT 1"
        ).fetchone() is not None


def _batch_output_url(akali_job_id):
    with _connect() as con:
        row = con.execute(
            "SELECT output_url FROM akali_batches WHERE akali_job_id = ?", (akali_job_id,)
        ).fetchone()
        return row["output_url"] if row else None


def _set_batch_output_url(akali_job_id, output_url):
    with _connect() as con:
        con.execute(
            "UPDATE akali_batches SET output_url = ? WHERE akali_job_id = ?",
            (output_url, akali_job_id),
        )


# ---------------------------------------------------------------- tải + nhận diện file (mục 4, 5 bước 4-6)

def _download_batch_folder(akali_job_id, drive_file_id):
    dest = _workdir() / str(akali_job_id)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        gdrive.download_folder(drive_file_id, dest)
    except Exception as e:
        raise BridgeFailure(f"tải folder Drive lỗi: {e}", retryable=True) from e
    return dest


def _identify_files(folder):
    """Đúng 1 .xlsx + 1 video (mục 4). Raise BridgeFailure(retryable=False) nếu sai."""
    xlsx = [p for p in folder.iterdir() if p.suffix.lower() == ".xlsx"]
    videos = [p for p in folder.iterdir() if p.suffix.lower() in _VIDEO_EXTS]
    if len(xlsx) != 1:
        raise BridgeFailure(f"cần đúng 1 file .xlsx trong folder, thấy {len(xlsx)}", retryable=False)
    if len(videos) != 1:
        raise BridgeFailure(f"cần đúng 1 file video trong folder, thấy {len(videos)}", retryable=False)
    return xlsx[0], videos[0]


def _fill_voice_placeholders(xlsx_path):
    """Điền placeholder (khác rỗng, giá trị thật không quan trọng — bị đè ở bước 8)
    vào 2 cột tts_provider/tts_voice nếu Excel akali gửi để trống, để process_excel
    không văng dòng đó vào `errors` trước khi bridge kịp đè (xem mục 4)."""
    df = pd.read_excel(xlsx_path)
    changed = False
    for col, placeholder in (("tts_provider", _PLACEHOLDER_PROVIDER), ("tts_voice", _PLACEHOLDER_VOICE)):
        if col not in df.columns:
            df[col] = placeholder
            changed = True
            continue
        blank = df[col].isna() | (df[col].astype(str).str.strip() == "")
        if blank.any():
            # Cột toàn NaN (akali không gửi voice per-row) suy ra dtype float64 —
            # gán thẳng chuỗi vào đó là incompatible-dtype (pandas cảnh báo, tương
            # lai sẽ raise). Ép về object trước để gán chuỗi luôn hợp lệ.
            df[col] = df[col].astype(object)
            df.loc[blank, col] = placeholder
            changed = True
    if changed:
        df.to_excel(xlsx_path, index=False)


# ---------------------------------------------------------------- chuẩn bị + nộp batch (mục 5 bước 6-9)

# akali gửi tts_speed trong 1–2 (bước 0.05, mặc định 1.2): kẹp lại phòng giá trị lạ.
_TTS_SPEED_RANGE = (1.0, 2.0)


def _tts_speed(params):
    """params.tts_speed -> float đã kẹp trong _TTS_SPEED_RANGE, None nếu thiếu hoặc sai dạng
    (job cũ: dòng đọc theo TTS_SPEED của máy như trước)."""
    try:
        value = float(params.get("tts_speed"))
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    lo, hi = _TTS_SPEED_RANGE
    return round(min(hi, max(lo, value)), 2)


def _prepare_and_submit(akali_job_id, folder, params):
    xlsx_path, video_path = _identify_files(folder)

    # Bước 6 — đổi tên Excel để khớp thư mục Drive theo excel_stem (mục 2.2), và để
    # 2 batch trùng tên file akali gửi không đổ chung 1 thư mục.
    excel_stem = f"{xlsx_path.stem}__job{akali_job_id}"
    renamed = xlsx_path.with_name(f"{excel_stem}.xlsx")
    xlsx_path.rename(renamed)

    _fill_voice_placeholders(renamed)

    # Bước 7
    ready_rows, errors = xi.process_excel(
        str(renamed),
        default_videos=[{"name": video_path.stem, "path": str(video_path)}],
    )
    if not ready_rows:
        raise BridgeFailure(
            f"process_excel không có dòng hợp lệ nào ({len(errors)} lỗi): {errors[:3]}",
            retryable=False,
        )

    # Bước 8 — đè voice: mọi dòng dùng đúng voice akali chỉ định, bất kể Excel ghi gì.
    # Cùng tốc độ đọc của job (params.tts_speed); thiếu thì dòng đọc theo TTS_SPEED của máy.
    tts_speed = _tts_speed(params)
    for r in ready_rows:
        r["tts_provider"] = params.get("tts_provider")
        r["tts_voice"] = params.get("voice_id")
        r["tts_speed"] = tts_speed

    # Bước 9 — ánh xạ cấu hình render cho cả batch.
    render_config = {
        k: params.get(k) for k in
        ("model_res", "out_res", "guidance", "steps", "seed",
         "enhance_mouth", "enhance_region", "input_type", "engine")
        if params.get(k) is not None
    }

    batch_id = uuid.uuid4().hex[:12]
    try:
        _enqueued, _warnings, batch_id, _skipped = xi.submit_jobs(
            ready_rows, batch_id=batch_id, excel_path=str(renamed), render_config=render_config,
        )
    except Exception as e:
        raise BridgeFailure(f"submit_jobs lỗi: {e}", retryable=True) from e

    return batch_id, excel_stem, _report_excel_errors(errors)


# Dòng không có câu trả lời: akali đếm riêng thành expected_skipped, KHÔNG tính vào số video
# phải có (docs/doi-chieu-drive.md mục 1) — báo nó là "lỗi" sẽ làm lệch phần đối chiếu.
_SKIPPED_ROW_ERROR = "subText rỗng"


def _report_excel_errors(errors):
    return [{"row": e["row"], "error": str(e["error"])} for e in errors
            if str(e.get("error")) != _SKIPPED_ROW_ERROR]


# ------------------------------------------- engine wan2 = Wan-Animate-2 (doc_api/AKALI_WAN2.md)
#
# Một job akali = 1 ảnh nhân vật + 1 video mẫu = 1 render job (engine wan2), không Excel/TTS.
# Kết quả đẩy vào folder Drive riêng "wan2__job<id>" chỉ chứa đúng video thành phẩm: akali trừ
# point theo tổng độ dài video trong folder output_url (§3.3).

def _wan2_folder_name(akali_job_id):
    return f"wan2__job{akali_job_id}"


def _identify_wan2_files(folder):
    """(ảnh nhân vật, video mẫu, ảnh nền | None), nhận diện theo đuôi file (§2): akali đặt tên
    nhan_vat.* / video_mau.* / background.*, nhưng folder người dùng tự dựng cũng phải chạy được.
    File khác (vd .xlsx) bị bỏ qua. Raise BridgeFailure(retryable=False) nếu sai số lượng."""
    files = sorted(p for p in folder.iterdir() if p.is_file())
    images = [p for p in files if p.suffix.lower() in _IMAGE_EXTS]
    backgrounds = [p for p in images if p.stem.lower() == "background"]
    refs = [p for p in images if p not in backgrounds]
    videos = [p for p in files if p.suffix.lower() in _VIDEO_EXTS]
    if len(refs) != 1:
        raise BridgeFailure(f"cần đúng 1 ảnh nhân vật (.png/.jpg/.webp, không tính background.*), thấy {len(refs)}",
                            retryable=False)
    if len(videos) != 1:
        raise BridgeFailure(f"cần đúng 1 video mẫu trong folder, thấy {len(videos)}", retryable=False)
    if len(backgrounds) > 1:
        raise BridgeFailure(f"chỉ được 1 ảnh background.*, thấy {len(backgrounds)}", retryable=False)
    return refs[0], videos[0], (backgrounds[0] if backgrounds else None)


def _flag(params, key, default):
    value = params.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _wan2_options(params):
    """params akali -> kwargs của db.add_wan2_job (§3.1). Thiếu khoá thì dùng mặc định; giá trị
    sai thì BridgeFailure(retryable=False) — job khác máy cũng sai y hệt. Cả 4 preset vẫn hợp lệ (nay
    cùng số bước); sharp_hands vẫn nhận và lưu nhưng không còn tác dụng."""
    preset = params.get("preset") or db.WAN2_DEFAULT_PRESET
    if preset not in db.WAN2_PRESETS:
        raise BridgeFailure(f"preset không hợp lệ: {preset!r} (dùng {', '.join(db.WAN2_PRESETS)})", retryable=False)
    seed = params.get("seed")
    try:
        seed = db.WAN2_DEFAULT_SEED if seed in (None, "") else int(seed)
    except (TypeError, ValueError):
        raise BridgeFailure(f"seed không hợp lệ: {seed!r}", retryable=False) from None
    table = params.get("table_line")
    try:
        table = None if table in (None, "") or float(table) == 0 else float(table)
    except (TypeError, ValueError):
        raise BridgeFailure(f"table_line không hợp lệ: {table!r}", retryable=False) from None
    if table is not None and not 1 <= table <= 99:
        raise BridgeFailure(f"table_line phải trong 1–99 (% chiều cao) hoặc null, nhận {table!r}", retryable=False)
    return {
        "preset": preset, "seed": seed,
        "keep_background": _flag(params, "keep_background", True),
        "auto_background": _flag(params, "auto_background", True),
        "table_line": None if table is None else table / 100,
        "sharp_hands": _flag(params, "sharp_hands", True),
        "face_lock": _flag(params, "face_lock", True),
    }


def _result_folder_id(folder_name):
    return gdrive.ensure_folder(gdrive.get_service(), folder_name, gdrive.default_folder_id())


def _prepare_and_submit_wan2(akali_job_id, folder, params):
    """F1–F5: nhận diện file, kiểm params, dọn folder kết quả, đưa 1 render job vào hàng đợi.
    Trả (batch_id, tên folder kết quả) để lưu vào akali_batches như batch Excel."""
    image, video, background = _identify_wan2_files(folder)
    options = _wan2_options(params)
    if not gdrive.drive_enabled():
        # Không có Drive thì không có output_url -> không bao giờ /complete được. Để máy khác làm.
        raise BridgeFailure("máy render chưa bật upload Google Drive", retryable=True)

    folder_name = _wan2_folder_name(akali_job_id)
    # F3 — "Chạy lại" trên akali giữ nguyên akali_job_id, nên folder có thể còn video của lần
    # trước (máy này hoặc máy khác cùng tài khoản Drive). Để lại thì akali tính point 2 lần.
    try:
        trashed = gdrive.trash_folder_contents(_result_folder_id(folder_name))
    except Exception as e:
        raise BridgeFailure(f"không dọn được folder kết quả {folder_name} trên Drive: {e}", retryable=True) from e
    if trashed:
        _log(f"job #{akali_job_id}: folder {folder_name} còn {len(trashed)} file cũ — đã chuyển vào thùng rác")

    try:
        render_job_id = db.add_wan2_job(f"wan2_job{akali_job_id}", image, video, background_path=background,
                                         drive_folder=folder_name, **options)
    except ValueError as e:
        raise BridgeFailure(f"tham số Wan2 không hợp lệ: {e}", retryable=False) from e
    _log(f"job #{akali_job_id}: Wan2 render job #{render_job_id} ({image.name} + {video.name}, "
         f"preset={options['preset']}) -> Drive/{folder_name}")
    return f"{_WAN2_BATCH_PREFIX}{render_job_id}", folder_name, None


def _wan2_progress(row):
    """progress 0-100 cho heartbeat. jobs.progress của job wan2 đã gồm cả giai đoạn nạp model / vẽ
    nền (FireRed ~8.5 phút lần đầu) / căn khung nhân vật (render_job.WAN2_STAGE_PROGRESS), không đứng
    yên ở 0 suốt ~10 phút đầu."""
    if row["status"] == db.STATUS_DONE:
        return _WAN2_UPLOADING_PROGRESS
    if row["status"] == db.STATUS_RENDERING:
        return int((row.get("progress") or 0) * 100)
    return 0


def _is_drive_quota_error(error):
    text = str(error or "").lower()
    return "storagequotaexceeded" in text or "storage quota has been exceeded" in text


def _wait_for_wan2(akali_job_id, claim_token, render_job_id):
    """Heartbeat tới khi render job có kết quả cuối. Trả (outcome, row):
    done | failed | cancelled | cancel_requested | drive_quota | drive_failed | missing | stopped,
    hoặc reason của 409 ('canceled' | 'lease_lost' | 'not_found' | 'unknown').

    Upload Drive do hàng chờ của queue_worker lo (đẩy lần lượt, hỏng thì thử lại 3 lần).
    Video còn drive_pending mà chưa có lỗi = đang xếp hàng / đang đẩy -> cứ đợi. Có
    drive_error = cả đợt đã hỏng (worker hẹn 5 tiếng sau) -> không giữ lease 5 tiếng, báo
    akali để máy khác làm (xem _finish_wan2)."""
    next_heartbeat = 0.0
    while _RUNNING:
        row = db.get_job(render_job_id)
        if _batch_cancel_requested(akali_job_id):
            return "cancel_requested", row
        if row is None:
            return "missing", None
        now = time.monotonic()
        if now >= next_heartbeat:
            reason = heartbeat(akali_job_id, claim_token, _wan2_progress(row))
            if reason:
                return reason, row
            next_heartbeat = now + _heartbeat_seconds()

        status = row["status"]
        if status in (db.STATUS_FAILED, db.STATUS_CANCELLED):
            return status, row
        if status == db.STATUS_DONE:
            if row.get("drive_link"):
                return "done", row
            error = row.get("drive_error")
            if error:
                return ("drive_quota" if _is_drive_quota_error(error) else "drive_failed"), row
            if not row.get("drive_pending"):
                return "drive_failed", row  # máy tắt Drive lúc job xong -> không bao giờ lên
        time.sleep(min(5.0, _heartbeat_seconds()))
    return "stopped", None


def _finish_wan2(akali_job_id, claim_token, batch_id, folder_name):
    """Bước 6–9 của nhánh F (§5.1) — dùng chung cho job mới và job nối lại lúc khởi động."""
    render_job_id = int(batch_id[len(_WAN2_BATCH_PREFIX):])
    outcome, row = _wait_for_wan2(akali_job_id, claim_token, render_job_id)

    if outcome in _CONFLICT_REASONS:
        _drop_on_conflict(akali_job_id, batch_id, folder_name, outcome, "/heartbeat")
        return
    if outcome == "stopped":
        _log(f"job #{akali_job_id}: bridge đang tắt — lần chạy sau nối tiếp qua akali_batches")
        return
    if outcome in ("cancel_requested", db.STATUS_CANCELLED):  # huỷ ở máy render (nhánh U)
        _report_local_cancel(akali_job_id, claim_token, "người dùng dừng job ở máy render")
        _abandon_batch(akali_job_id, batch_id, folder_name, "huỷ ở máy render")
        return

    failure = None
    if outcome == "missing":
        failure = (f"render job #{render_job_id} không còn trên máy render", True)
    elif outcome == db.STATUS_FAILED:
        error = row.get("error") or "render lỗi"
        # render_job.py in "[render_job] REJECTED: ..." khi đầu vào hỏng (không thấy người, file
        # hỏng): máy khác cũng hỏng y hệt. Lỗi khác (GPU, server chết) thì để máy khác thử.
        failure = (error, "REJECTED:" not in error)
    elif outcome == "drive_quota":
        failure = (f"Drive máy render hết dung lượng — dọn Drive rồi bấm Chạy lại ({row.get('drive_error')})", False)
    elif outcome == "drive_failed":
        failure = (f"upload Drive lỗi: {row.get('drive_error') or 'video không vào hàng chờ Drive'}. "
                   f"Video vẫn ở máy render: {row.get('output_path')}", True)
    if outcome in ("drive_quota", "drive_failed"):
        # Rút khỏi hàng chờ: akali giao job cho máy khác rồi, video máy này đẩy lên sau
        # 5 tiếng sẽ nằm chung folder wan2__job<id> -> akali trừ point 2 lần (§3.3).
        db.cancel_drive_upload(job_id=render_job_id)
    if failure:
        _log(f"job #{akali_job_id}: /fail retryable={failure[1]} — {failure[0]}")
        reason = fail(akali_job_id, claim_token, failure[0], retryable=failure[1])
        if reason:
            _log(f"job #{akali_job_id}: /fail 409 reason={reason} — job đã không còn của máy này")
        _mark_batch(akali_job_id, "abandoned")
        return

    # F6 — ngay trước /complete: folder chỉ được còn đúng video của render job này (một upload
    # dở của máy khác vừa mất lease có thể lên sau F3 — akali sẽ trừ point gấp đôi).
    try:
        keep = gdrive.file_id_from_link(row["drive_link"])
        if not keep:
            raise RuntimeError(f"không đọc được file id từ {row['drive_link']}")
        folder_id = _result_folder_id(folder_name)
        trashed = gdrive.trash_folder_contents(folder_id, keep_file_id=keep)
        if trashed:
            _log(f"job #{akali_job_id}: folder kết quả có thêm {len(trashed)} file lạ — đã chuyển vào thùng rác: {trashed}")
        output_url = f"https://drive.google.com/drive/folders/{folder_id}"
    except Exception as e:
        _log(f"job #{akali_job_id}: chưa dọn được folder kết quả (còn giữ lease, thử lại vòng sau) — {e}")
        return
    _report_complete(akali_job_id, claim_token, batch_id, folder_name, output_url)


# ---------------------------------------------------------------- 409 + báo kết quả (mục 3.2-3.5)

_CONFLICT_REASONS = ("canceled", "lease_lost", "not_found", "unknown")


def _drop_on_conflict(akali_job_id, batch_id, excel_stem, reason, where):
    """Xử 409 từ BẤT KỲ endpoint nào (mục 3.2): job không còn của máy này.

    'canceled' -> nhánh H, đủ 6 bước mục 4.1 (kể cả xoá dòng còn lại khỏi tts_jobs).
    Còn lại -> chỉ đánh dấu abandoned: để 'running' thì mọi lần khởi động sau đều
    heartbeat lại một job không còn của mình (đúng lỗi job 80). Không dọn hàng chờ
    nội bộ — 'lease_lost' nghĩa là máy khác đang làm, dòng tts_jobs của máy này cứ
    để chạy nốt. Cả hai nhánh đều KHÔNG gọi /complete hay /fail nữa."""
    if reason == "canceled":
        _abandon_batch(akali_job_id, batch_id, excel_stem, f"akali báo canceled ({where})")
        return
    _mark_batch(akali_job_id, "abandoned")
    if batch_id.startswith(_VEO_BATCH_PREFIX):
        # Job veo đã sang máy khác: source của máy này không được lên folder veo__job<id> nữa.
        _stop_veo_job(int(batch_id[len(_VEO_BATCH_PREFIX):]), f"akali báo {reason}")
    if batch_id.startswith(_WAN2_BATCH_PREFIX):
        # Job wan2 đã sang máy khác: video của máy này mà vẫn lên folder wan2__job<id> thì
        # folder có 2 video, trái cam kết "đúng 1 mp4" (doc_api/AKALI_WAN2.md §4.4). Dừng render
        # và rút khỏi hàng chờ Drive. (Batch Excel thì để chạy nốt như cũ.)
        stopped = db.request_cancel_by_drive_folder(excel_stem)
        unqueued = db.cancel_drive_upload(drive_folder=excel_stem)
        _log(f"job #{akali_job_id}: wan2 đã sang máy khác — dừng {len(stopped)} render job, "
             f"rút {unqueued} video khỏi hàng chờ Drive")
    _log(f"job #{akali_job_id}: {where} 409 reason={reason} — ngừng theo dõi vĩnh viễn, "
         f"KHÔNG gọi /complete hay /fail")


def _report_local_cancel(akali_job_id, claim_token, reason):
    """Nhánh U (mục 3.5, 4.2) — /cancel chứ KHÔNG /fail. 409 canceled = dashboard vừa
    huỷ trước, không phải lỗi. Lỗi mạng chỉ log: batch vẫn bị dọn ở máy này, akali
    sẽ thấy lệch ở vòng đối soát/lease hết hạn."""
    try:
        conflict = cancel(akali_job_id, claim_token, reason)
    except requests.RequestException as e:
        _log(f"job #{akali_job_id}: /cancel lỗi — {e}")
        return
    if conflict and conflict != "canceled":
        _log(f"job #{akali_job_id}: /cancel 409 reason={conflict} — job đã không còn của máy này")


def _report_complete(akali_job_id, claim_token, batch_id, excel_stem, output_url, report=None):
    try:
        # wan2 không đối chiếu số video (docs/doi-chieu-drive.md mục 1) -> không kèm report.
        extra = {"report": report} if report is not None else {}
        conflict = complete(akali_job_id, claim_token, output_url, **extra)
    except requests.HTTPError as e:
        _log(f"job #{akali_job_id}: /complete lỗi — {e} (job vẫn 'running', thử lại vòng sau)")
        return
    if conflict:
        # Mục 3.3: job đã huỷ thì akali không ghi nhận kết quả về muộn.
        _drop_on_conflict(akali_job_id, batch_id, excel_stem, conflict, "/complete")
        return
    _mark_batch(akali_job_id, "reported")
    _log(f"job #{akali_job_id}: DONE -> {output_url}")


# ---------------------------------------------------------------- dọn batch bị huỷ (mục 4.1)

_ABANDON_RESWEEP_SECONDS = 15   # > thời gian tts_worker kẹt giữa add_job() và mark_done()


def _abandon_batch(akali_job_id, batch_id, excel_stem, reason):
    """6 bước ở mục 4.1 khi job bị huỷ: bỏ khỏi danh sách theo dõi, dừng render,
    xoá dòng chưa chạy khỏi tts_jobs, xoá workdir, đánh dấu abandoned, KHÔNG gọi
    /complete và KHÔNG gọi /fail.

    Đánh dấu 'abandoned' TRƯỚC khi dọn là có chủ đích: chết giữa chừng thì batch
    đã bị loại khỏi danh sách heartbeat vĩnh viễn (đúng chỗ chặn lỗi job 80 —
    heartbeat một job đã huỷ suốt 4 ngày), phần rác còn lại để vòng đối soát dọn
    nốt. Làm ngược lại thì crash giữa chừng là kẹt 'running' mãi mãi.
    """
    _mark_batch(akali_job_id, "abandoned")

    if batch_id.startswith(_VEO_BATCH_PREFIX):
        _stop_veo_job(int(batch_id[len(_VEO_BATCH_PREFIX):]), f"huỷ ({reason})")
        shutil.rmtree(_workdir() / str(akali_job_id), ignore_errors=True)
        return

    removed = tts_db.delete_unstarted_in_batch(batch_id)
    cancelled = db.request_cancel_by_drive_folder(excel_stem)
    # Video đã render xong nhưng còn xếp hàng chờ Drive cũng phải rút ra: mục 4.1 —
    # không video nào của batch đã huỷ được đẩy lên Drive sau thời điểm huỷ.
    unqueued = db.cancel_drive_upload(drive_folder=excel_stem)
    _log(f"job #{akali_job_id}: huỷ ({reason}) — xoá {removed} dòng TTS chưa chạy, "
         f"huỷ {len(cancelled)} render job, rút {unqueued} video khỏi hàng chờ Drive")

    # Quét lại: một dòng đang 'submitting' lúc nãy có thể vừa kịp tạo render job
    # SAU lượt quét đầu (tts_worker gọi add_job trước mark_done). Không quét lại
    # thì đúng job đó tiếp tục đốt GPU và đẩy video của batch đã huỷ lên Drive.
    deadline = time.monotonic() + _ABANDON_RESWEEP_SECONDS
    while _RUNNING and time.monotonic() < deadline:
        time.sleep(1.0)
    late = db.request_cancel_by_drive_folder(excel_stem)
    late_uploads = db.cancel_drive_upload(drive_folder=excel_stem)
    if late or late_uploads:
        _log(f"job #{akali_job_id}: quét lại bắt thêm {len(late)} render job sinh muộn, "
             f"{late_uploads} video vừa vào hàng chờ Drive")

    workdir = _workdir() / str(akali_job_id)
    shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- theo dõi tới khi xong (mục 5 bước 10-11)

# Voice lỗi trong lúc batch còn chạy: bridge đẩy lại dòng đó về hàng chờ TTS, tối đa
# _TTS_REQUEUE_ROUNDS vòng mỗi dòng, mỗi vòng cách lần lỗi trước ít nhất
# _TTS_REQUEUE_DELAY giây. Batch chỉ báo xong khi dòng lỗi đã hết vòng.
_TTS_REQUEUE_ROUNDS = 3
_TTS_REQUEUE_DELAY = 60


def _tts_rounds_left(row):
    return max(0, _TTS_REQUEUE_ROUNDS - int(row.get("bridge_requeues") or 0))


def _requeue_failed_tts(akali_job_id, batch_id):
    try:
        n = tts_db.requeue_failed_in_batch(batch_id, _TTS_REQUEUE_ROUNDS, _TTS_REQUEUE_DELAY)
    except Exception as e:
        _log(f"job #{akali_job_id}: không đẩy lại được voice lỗi, thử lại nhịp sau — {e}")
        return 0
    if n:
        _log(f"job #{akali_job_id}: đẩy lại {n} dòng tạo voice lỗi vào hàng chờ TTS")
    return n


def _row_finished(tts_status, render_status, job_row, tts_rounds_left=0):
    """True nếu dòng này không còn gì để đợi nữa — thành công (đã có drive_link/
    drive_error), thất bại hẳn (TTS lỗi và đã hết vòng đẩy lại, render fail), hoặc
    đã bị huỷ.

    'cancelled' phải nằm ở đây: thiếu nó thì một dòng bị huỷ khiến finished < total
    vĩnh viễn, bridge treo trên batch đó cho tới khi mất lease."""
    if tts_status in ("failed_permanent", "failed_retryable"):
        return tts_rounds_left <= 0
    if render_status in ("failed", "cancelled"):
        return True
    if render_status == "done":
        # drive_error = cả đợt đẩy (1 + 3 lần thử lại) đã hỏng, worker hẹn 5 tiếng sau
        # đẩy lại VÀO ĐÚNG thư mục batch — link thư mục báo akali vẫn đúng, không giữ
        # lease cả 5 tiếng. Không còn drive_pending mà chưa có link = máy không bật Drive.
        return bool(job_row and (job_row.get("drive_link") or job_row.get("drive_error")
                                 or not job_row.get("drive_pending")))
    return False


def _batch_snapshot(batch_id):
    """(total, finished, succeeded, cancelled, uploaded) — cancelled tách riêng để phân
    biệt 'batch hỏng' với 'batch bị người dùng dừng ở máy render' (nhánh U, mục 6).
    uploaded = số dòng đã THẬT SỰ lên Drive (có drive_link), không phải chỉ render
    xong: upload chạy ở thread nền sau mark_done."""
    results = tts_db.results_for_batch(batch_id)
    finished = succeeded = cancelled = uploaded = 0
    for r in results.values():
        job_row = db.get_job(r["render_job_id"]) if r.get("render_job_id") else None
        if job_row and job_row.get("drive_link"):
            uploaded += 1
        if _row_finished(r["tts_status"], r["render_status"], job_row, _tts_rounds_left(r)):
            finished += 1
            if r["render_status"] == "done":
                succeeded += 1
            elif r["render_status"] == "cancelled":
                cancelled += 1
    return len(results), finished, succeeded, cancelled, uploaded


def _batch_folder_url(excel_stem):
    """Link thư mục batch, dựng ĐÚNG như bước 13 (_export_and_upload): cùng excel_stem
    + cùng thư mục gốc -> ensure_folder() trả cùng folder_id với chỗ queue_worker
    đang upload video vào."""
    service = gdrive.get_service()
    folder_id = gdrive.ensure_folder(service, excel_stem, gdrive.default_folder_id())
    return f"https://drive.google.com/drive/folders/{folder_id}"


def _early_output_url(akali_job_id, excel_stem, uploaded):
    """Link thư mục để gửi kèm heartbeat, hoặc None nếu chưa có video nào lên Drive.

    Lỗi Drive API KHÔNG được làm hỏng heartbeat: heartbeat trễ có thể làm hết lease
    và job bị giao cho máy khác. Lỗi thì trả None, nhịp sau thử lại."""
    url = _batch_output_url(akali_job_id)
    if url or not uploaded:
        return url
    try:
        url = _batch_folder_url(excel_stem)
    except Exception as e:
        _log(f"job #{akali_job_id}: chưa dựng được link thư mục Drive, thử lại nhịp sau — {e}")
        return None
    _set_batch_output_url(akali_job_id, url)
    _log(f"job #{akali_job_id}: đã có video trên Drive — gửi link thư mục sớm {url}")
    return url


def _wait_for_batch(akali_job_id, claim_token, batch_id, excel_stem):
    """Trả (outcome, succeeded, cancelled) — outcome: 'done' | 'stopped' | reason
    của 409 ('canceled' | 'lease_lost' | 'not_found' | 'unknown').

    progress là **phần trăm 0-100** (mục 11 của tài liệu đã chốt: backend ghi
    thẳng vào cột, dashboard vẽ `width: ${progress}%`).
    """
    next_heartbeat = 0.0
    while _RUNNING:
        if not _batch_cancel_requested(akali_job_id):
            _requeue_failed_tts(akali_job_id, batch_id)
        total, finished, succeeded, cancelled, uploaded = _batch_snapshot(batch_id)
        # Nhánh U (mục 4.2) — có người bấm huỷ ở phía máy render. Kiểm cờ TRƯỚC
        # heartbeat để không báo tiến độ cho một batch vừa bị huỷ.
        if _batch_cancel_requested(akali_job_id):
            return "cancel_requested", succeeded, cancelled
        if time.monotonic() >= next_heartbeat:
            progress = int(finished * 100 / total) if total else 0
            output_url = _early_output_url(akali_job_id, excel_stem, uploaded)
            reason = heartbeat(akali_job_id, claim_token, progress, output_url)
            if reason:
                return reason, succeeded, cancelled
            next_heartbeat = time.monotonic() + _heartbeat_seconds()
        if total and finished >= total:
            return "done", succeeded, cancelled
        time.sleep(min(5.0, _heartbeat_seconds()))
    return "stopped", succeeded, cancelled


# ---------------------------------------------------------------- báo xong (mục 5 bước 12-13)

def _export_and_upload(batch_id, excel_stem):
    """export_results() rồi upload file kết quả vào ĐÚNG thư mục batch trên Drive
    (excel_stem — mục 2.2), trả link thư mục (mục 5 bước 13: upload_file() không
    trả folder id nên phải ensure_folder() riêng)."""
    out_path, _filled, _total = xi.export_results(batch_id)
    output_url = _batch_folder_url(excel_stem)
    gdrive.upload_file(out_path, folder_id=gdrive.default_folder_id(), subfolder=excel_stem)
    return output_url


# ---------------------------------------------------------------- xử lý 1 job akali (mục 5, toàn bộ)

def _finish_batch(akali_job_id, claim_token, batch_id, excel_stem):
    """Theo dõi tới khi xong (bước 10-11) rồi báo kết quả (bước 12-13) — dùng
    chung cho batch mới nộp lẫn batch cũ nối lại lúc khởi động (_resume_pending_batches)."""
    if batch_id.startswith(_WAN2_BATCH_PREFIX):
        _finish_wan2(akali_job_id, claim_token, batch_id, excel_stem)
        return
    if batch_id.startswith(_VEO_BATCH_PREFIX):
        _finish_veo(akali_job_id, claim_token, batch_id, excel_stem)
        return
    outcome, succeeded, cancelled = _wait_for_batch(akali_job_id, claim_token, batch_id, excel_stem)

    if outcome in _CONFLICT_REASONS:
        # 'canceled' = nhánh H (mục 4.1), người dùng bấm Huỷ trên dashboard.
        _drop_on_conflict(akali_job_id, batch_id, excel_stem, outcome, "/heartbeat")
        return
    if outcome == "stopped":
        _log(f"job #{akali_job_id}: bridge đang tắt giữa chừng — để nguyên, lần chạy sau nối tiếp qua akali_batches")
        return

    if outcome == "cancel_requested" or (cancelled and succeeded == 0):
        # Nhánh U (mục 4.2) — huỷ ở phía máy render. Dùng /cancel chứ KHÔNG /fail,
        # vì /fail sẽ khiến akali giao lại đúng batch này cho máy khác chạy tiếp.
        #
        # Cờ cấp batch thắng số dòng đã xong: huỷ lúc đã render được 5/10 thì ý
        # người dùng vẫn là HUỶ, không phải "xong một nửa" — báo /complete lúc đó
        # sẽ hiện Xong trên dashboard, sai hẳn ý định. Điều kiện
        # `cancelled and succeeded == 0` giữ lại làm lưới đỡ cho batch bị huỷ hết
        # từng dòng qua UI cũ (không đi qua cờ).
        _log(f"job #{akali_job_id}: batch bị huỷ ở máy render "
             f"({succeeded} dòng đã xong, {cancelled} dòng bị huỷ) — /cancel")
        _report_local_cancel(akali_job_id, claim_token, "người dùng dừng batch ở máy render")
        _abandon_batch(akali_job_id, batch_id, excel_stem, "huỷ ở máy render")
        return

    if succeeded == 0:
        _log(f"job #{akali_job_id}: không dòng nào ra video — /fail (mục 10 giai đoạn 3)")
        conflict = fail(akali_job_id, claim_token, "Không có dòng nào render thành công", retryable=False)
        if conflict:
            _drop_on_conflict(akali_job_id, batch_id, excel_stem, conflict, "/fail")
            return
        _mark_batch(akali_job_id, "abandoned")
        return

    try:
        output_url = _export_and_upload(batch_id, excel_stem)
    except Exception as e:
        _log(f"job #{akali_job_id}: lỗi export/upload kết quả (còn giữ lease, thử lại vòng sau) — {e}")
        return

    try:
        report = _build_report(akali_job_id, batch_id)
    except Exception as e:  # report là tuỳ chọn — lỗi dựng report không được chặn /complete
        _log(f"job #{akali_job_id}: không dựng được report, gửi /complete không kèm — {e}")
        report = None
    _report_complete(akali_job_id, claim_token, batch_id, excel_stem, output_url, report)


_REPORT_MAX_FAILED = 100   # akali chỉ lấy tối đa 100 dòng lỗi
_REPORT_ERROR_CHARS = 300  # akali cắt câu lỗi còn 300 ký tự


def _build_report(akali_job_id, batch_id):
    """`report` cho /complete (docs/doi-chieu-drive.md mục 4.1-4.2): mỗi dòng Excel không
    có video trên Drive kèm bước hỏng (excel | tts | render | upload) và câu lỗi."""
    failed = [{"row": e["row"], "stage": "excel", "error": e["error"]}
              for e in _batch_excel_errors(akali_job_id)]
    results = tts_db.results_for_batch(batch_id)
    done = 0
    for excel_row in sorted(results, key=lambda r: (r is None, r)):
        r = results[excel_row]
        if r.get("drive_link"):
            done += 1
            continue
        tts_status, render_status = r.get("tts_status"), r.get("render_status")
        if tts_status in ("failed_permanent", "failed_retryable"):
            stage, error = "tts", r.get("tts_error") or "không tạo được giọng"
        elif render_status == "failed":
            stage, error = "render", r.get("render_error") or "render lỗi"
        elif render_status == "cancelled":
            stage, error = "render", "video bị huỷ ở máy render"
        elif render_status == "done":
            stage, error = "upload", r.get("drive_error") or "chưa lên được Drive"
        else:
            stage, error = "render", f"không có video (tts={tts_status}, render={render_status})"
        failed.append({"row": excel_row, "stage": stage, "error": error})
    failed.sort(key=lambda f: (f["row"] is None, f["row"]))
    for f in failed:
        f["error"] = str(f["error"])[:_REPORT_ERROR_CHARS]
    return {"total": len(results) + len(_batch_excel_errors(akali_job_id)),
            "done": done, "failed": failed[:_REPORT_MAX_FAILED]}


def _fail_unsaved(akali_job_id, claim_token, error, retryable):
    """/fail cho job chưa kịp có batch nội bộ (lỗi ở bước 4-9) — không có gì để dọn,
    409 (vd vừa bị huỷ trên dashboard) chỉ cần log rồi xoá workdir."""
    conflict = fail(akali_job_id, claim_token, error, retryable=retryable)
    if conflict:
        _log(f"job #{akali_job_id}: /fail 409 reason={conflict} — job đã không còn của máy này")
    shutil.rmtree(_workdir() / str(akali_job_id), ignore_errors=True)


# ---------------------------------------------------------------- engine veo (doc_api/AKALI_VEO.md)

def _veo_jobs_dir():
    return ROOT / "uploads" / "veo"


def _veo_folder_name(akali_job_id):
    return f"veo__job{akali_job_id}"


def _veo_worker_running():
    from veo_source import flow
    try:
        return flow._pid_alive(int((ROOT / ".veo_worker.lock").read_text().strip()))
    except (OSError, ValueError):
        return False


# Công tắc "Nhận job Veo từ akali" (tab Tạo source Veo3). Lưu trong jobs.db (app_config) chứ không trong .env:
# bản app cài từ .deb không có chỗ sửa .env, và mỗi máy tự quyết theo tài khoản Flow của nó. Mặc định tắt.
VEO_CONFIG_KEY = "akali_veo_enabled"


def veo_enabled():
    return db.get_config(VEO_CONFIG_KEY, "0") == "1"


def set_veo_enabled(on):
    db.set_config(VEO_CONFIG_KEY, "1" if on else "0")


def _veo_unavailable():
    """None nếu máy nhận job veo được ngay (§1), không thì lý do. Chỉ khi người vận hành bật "Nhận job Veo từ
    akali" ở tab Tạo source Veo3 (veo_enabled)."""
    if not veo_enabled():
        return "chưa bật nhận job Veo từ akali"
    try:
        import playwright  # noqa: F401
    except ImportError:
        return "chưa cài Playwright"
    from veo_source import db as vdb, flow
    browser = flow.browser_status()
    if not browser["chrome"]:
        return "máy không có Google Chrome"
    if not _veo_worker_running():
        return "veo_worker không chạy"
    if browser["logged_in"] is not True:
        return "trình duyệt Veo chưa đăng nhập Google"
    if flow.credits_out():
        return "tài khoản Flow hết tín dụng"
    if not gdrive.drive_enabled():
        return "máy chưa bật upload Google Drive"
    if vdb.queue_busy():
        return "hàng chờ Veo của máy đang có job"
    return None


def _identify_veo_image(folder):
    """Đúng 1 ảnh người mẫu (§3), nhận theo đuôi file; file khác bỏ qua."""
    images = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS)
    if len(images) != 1:
        raise BridgeFailure(f"cần đúng 1 ảnh người mẫu (.png/.jpg/.webp), thấy {len(images)}", retryable=False)
    return images[0]


def _veo_options(params):
    """params akali (§4.1) -> kwargs của veo_source.jobs.create. Mặc định = cách đang dùng ở máy render: nối tiếp
    bằng khung cuối, clip nối tiếp Veo 3.1 Lite (giữ khung đầu sát ảnh nối: lệch 1,5-1,9; Omni vẽ lại, lệch 2,9-4,1 —
    job 41 chỗ nối giật gấp 4 lần chuyển động thường), cứ 3 clip thì clip thứ 3 quay về ảnh gốc bằng Omni 1.2 Flash
    (khung "Kết thúc"; sớm hơn nếu ảnh nối hỏng mặt), agent Antigravity chọn ảnh nối / tả động tác / chọn cách cắt
    chỗ nối, không sửa ảnh nối bằng Nano Banana (mặt đổi ở chỗ nối nhìn như biến hình, job 38), xuất 24 FPS. Giá trị
    sai: BridgeFailure(retryable=False) — máy khác cũng sai y hệt."""
    def number(key, default, kind=float):
        value = params.get(key)
        if value in (None, ""):
            return default
        try:
            return kind(value)
        except (TypeError, ValueError):
            raise BridgeFailure(f"{key} không hợp lệ: {value!r}", retryable=False) from None

    if params.get("target_seconds") in (None, ""):
        raise BridgeFailure("thiếu params.target_seconds", retryable=False)
    model = params.get("model") or "lite"
    return {
        "target_seconds": number("target_seconds", 90),
        "options": {"gioi_tinh": params.get("gioi_tinh"), "tu_the": params.get("tu_the"),
                    "cam_san_pham": _flag(params, "cam_san_pham", False), "nhay_cam": _flag(params, "nhay_cam", False),
                    "ghi_chu": str(params.get("ghi_chu") or "")[:1000]},
        "prompt": params.get("prompt") or "",
        "aspect": params.get("aspect") or "9:16",
        "model": model,
        "final_model": params.get("final_model") or "omni",
        "mode": params.get("mode") if params.get("mode") in ("pool", "loop") else "continuation",
        "reset_every": number("reset_every", 3, int),  # 2 clip nối tiếp + 1 clip quay về ảnh gốc
        "interpolate": False,  # xuất 24 FPS như Veo; bỏ qua params.interpolate
        "clean_logo": _flag(params, "clean_logo", False),
        "regen_frames": _flag(params, "regen_frames", False),
        "seam_agent": _flag(params, "seam_agent", True),
        "lite_only": _flag(params, "lite_only", True) and model == "lite",  # mặc định toàn Lite, không Omni
        "agent_cuts": _flag(params, "agent_cuts", False),  # thử nghiệm: agy quyết định hết chỗ cắt
    }


def _prepare_and_submit_veo(akali_job_id, folder, params):
    """Nhận ảnh, kiểm params, dọn folder kết quả, tạo 1 job Veo. Trả (batch_id, tên folder kết quả, None)."""
    from veo_source import db as vdb, jobs

    image = _identify_veo_image(folder)
    options = _veo_options(params)
    if not gdrive.drive_enabled():
        raise BridgeFailure("máy render chưa bật upload Google Drive", retryable=True)

    folder_name = _veo_folder_name(akali_job_id)
    try:  # "Chạy lại" giữ nguyên id: folder có thể còn source của lần trước -> akali tính point 2 lần (§4.5)
        trashed = gdrive.trash_folder_contents(_result_folder_id(folder_name))
    except Exception as e:
        raise BridgeFailure(f"không dọn được folder kết quả {folder_name} trên Drive: {e}", retryable=True) from e
    if trashed:
        _log(f"job #{akali_job_id}: folder {folder_name} còn {len(trashed)} file cũ — đã chuyển vào thùng rác")

    vdb.init_db()
    try:
        job = jobs.create(_veo_jobs_dir(), image.read_bytes(), image.suffix, name=f"veo_job{akali_job_id}",
                          stem=image.stem, drive_folder=folder_name, **options)
    except jobs.JobError as e:
        raise BridgeFailure(f"tham số Veo không hợp lệ: {e}", retryable=False) from e
    _log(f"job #{akali_job_id}: Veo job #{job['id']} ({image.name}, {job['settings'].get('mode')}, "
         f"{job['target_seconds']:g}s, cần {job['clips_needed']} clip) -> Drive/{folder_name}")
    return f"{_VEO_BATCH_PREFIX}{job['id']}", folder_name, None


def _veo_progress(job):
    """§4.2: 1 mở Flow, 2→90 theo clip đạt / clip cần, 90→96 ghép, 97 đẩy Drive."""
    status = job["status"]
    if status == "done":
        return _VEO_UPLOADING_PROGRESS
    if status in ("assembling", "reassemble"):
        return 93
    if status == "running":
        good = sum(1 for c in job.get("clips") or [] if c.get("use", True) and (c.get("qa") or {}).get("ok", True))
        return 2 + int(88 * min(1.0, good / max(1, job.get("clips_needed") or 1)))
    return 1


def _wait_for_veo(akali_job_id, claim_token, veo_job_id):
    """Heartbeat tới khi job Veo có kết quả cuối. Trả (outcome, job): done | failed | cancelled |
    cancel_requested | login | no_worker | drive_quota | drive_failed | missing | stopped, hoặc reason của 409."""
    from veo_source import db as vdb, flow

    next_heartbeat, worker_gone = 0.0, None
    while _RUNNING:
        job = vdb.get_job(veo_job_id)
        if _batch_cancel_requested(akali_job_id):
            return "cancel_requested", job
        if job is None:
            return "missing", None
        now = time.monotonic()
        if now >= next_heartbeat:
            reason = heartbeat(akali_job_id, claim_token, _veo_progress(job))
            if reason:
                return reason, job
            next_heartbeat = now + _heartbeat_seconds()

        status = job["status"]
        if status in ("failed", "cancelled"):
            return status, job
        if status == "pending" and flow.browser_status().get("logged_in") is False:
            return "login", job  # worker để job chờ đăng nhập lại — không giữ lease, akali giao máy khác
        if status != "done" and not _veo_worker_running():
            worker_gone = worker_gone or now
            if now - worker_gone >= _VEO_WORKER_GRACE:
                return "no_worker", job
        else:
            worker_gone = None
        if status == "done":
            if job.get("drive_link"):
                return "done", job
            error = job.get("drive_error")
            if error:
                return ("drive_quota" if _is_drive_quota_error(error) else "drive_failed"), job
            if not job.get("drive_pending"):
                return "drive_failed", job
        time.sleep(min(5.0, _heartbeat_seconds()))
    return "stopped", None


def _veo_report(job):
    """§4.4 — gửi kèm /complete."""
    info = job.get("output_info") or {}
    clips = job.get("clips") or []
    return {
        "engine": VEO_ENGINE,
        "duration": info.get("duration"),
        "width": info.get("width"),
        "height": info.get("height"),
        "clips_generated": len(clips),
        "clips_used": sum(1 for c in clips if c.get("use", True)),
        "clips_rejected": sum(1 for c in clips if not (c.get("qa") or {}).get("ok", True)),
        "generations": job.get("generations"),
        "policy_rejections": job.get("policy_failures"),
        "model": job["settings"].get("model"),
        "mode": job["settings"].get("mode"),
        "source_check": info.get("check"),
    }


def _stop_veo_job(veo_job_id, why):
    """Job Veo không còn là của máy này (huỷ, sang máy khác, đã /fail): dừng tạo clip và rút source khỏi hàng
    chờ Drive — source lên folder veo__job<id> sau đó thì folder có 2 video, akali tính point 2 lần."""
    from veo_source import db as vdb
    job = vdb.get_job(veo_job_id)
    if job is None:
        return
    if job["status"] not in ("done", "failed", "cancelled"):
        vdb.request_cancel(veo_job_id)
    if job.get("drive_pending"):
        vdb.drive_upload_give_up(veo_job_id, f"bỏ đẩy Drive: {why}")
    _log(f"Veo job #{veo_job_id}: dừng ({why})")


def _finish_veo(akali_job_id, claim_token, batch_id, folder_name):
    veo_job_id = int(batch_id[len(_VEO_BATCH_PREFIX):])
    outcome, job = _wait_for_veo(akali_job_id, claim_token, veo_job_id)

    if outcome in _CONFLICT_REASONS:
        _drop_on_conflict(akali_job_id, batch_id, folder_name, outcome, "/heartbeat")
        return
    if outcome == "stopped":
        _log(f"job #{akali_job_id}: bridge đang tắt — lần chạy sau nối tiếp qua akali_batches")
        return
    if outcome in ("cancel_requested", "cancelled"):
        _report_local_cancel(akali_job_id, claim_token, "người dùng dừng job ở máy render")
        _abandon_batch(akali_job_id, batch_id, folder_name, "huỷ ở máy render")
        return

    failure = None
    if outcome == "missing":
        failure = (f"job Veo #{veo_job_id} không còn trên máy render", True)
    elif outcome == "failed":
        retryable = job.get("error_retryable")
        failure = (job.get("error") or "tạo source Veo lỗi", retryable is None or bool(retryable))
    elif outcome == "login":
        failure = ("Trình duyệt Veo trên máy render mất đăng nhập Google", True)
    elif outcome == "no_worker":
        failure = ("veo_worker trên máy render không chạy", True)
    elif outcome == "drive_quota":
        failure = (f"Drive máy render hết dung lượng — dọn Drive rồi bấm Chạy lại ({job.get('drive_error')})", False)
    elif outcome == "drive_failed":
        failure = (f"upload Drive lỗi: {job.get('drive_error') or 'source không vào hàng chờ Drive'}. "
                   f"Source vẫn ở máy render: {job.get('output_path')}", True)
    if failure:
        _stop_veo_job(veo_job_id, f"/fail — {failure[0]}")
        _log(f"job #{akali_job_id}: /fail retryable={failure[1]} — {failure[0]}")
        reason = fail(akali_job_id, claim_token, failure[0], retryable=failure[1])
        if reason:
            _log(f"job #{akali_job_id}: /fail 409 reason={reason} — job đã không còn của máy này")
        _mark_batch(akali_job_id, "abandoned")
        return

    # Ngay trước /complete: folder chỉ được còn đúng source của job này (§4.5).
    try:
        keep = gdrive.file_id_from_link(job["drive_link"])
        if not keep:
            raise RuntimeError(f"không đọc được file id từ {job['drive_link']}")
        folder_id = _result_folder_id(folder_name)
        trashed = gdrive.trash_folder_contents(folder_id, keep_file_id=keep)
        if trashed:
            _log(f"job #{akali_job_id}: folder kết quả có thêm {len(trashed)} file lạ — đã chuyển vào thùng rác: {trashed}")
        output_url = f"https://drive.google.com/drive/folders/{folder_id}"
    except Exception as e:
        _log(f"job #{akali_job_id}: chưa dọn được folder kết quả (còn giữ lease, thử lại vòng sau) — {e}")
        return
    try:
        report = _veo_report(job)
    except Exception as e:  # report là tuỳ chọn
        _log(f"job #{akali_job_id}: không dựng được report, gửi /complete không kèm — {e}")
        report = None
    _report_complete(akali_job_id, claim_token, batch_id, folder_name, output_url, report)


def _resync_veo(akali_job_id, batch):
    """Đẩy lại source Veo còn trên máy (job đã xong) — như _resync_one cho render job."""
    from veo_source import db as vdb
    job = vdb.get_job(int(batch["batch_id"][len(_VEO_BATCH_PREFIX):]))
    path = (job or {}).get("output_path")
    if not job or job["status"] != "done" or not path or not Path(path).is_file():
        report_resync(akali_job_id, "unavailable", error="source không còn trên máy render")
        return
    if job.get("drive_link"):
        report_resync(akali_job_id, "done", uploaded=0)
        return
    if report_resync(akali_job_id, "uploading"):
        return
    vdb.update(job["id"], **vdb.drive_queue_fields(job.get("drive_folder") or batch["excel_stem"]))
    deadline = time.monotonic() + _RESYNC_WAIT_SECONDS
    while _RUNNING and time.monotonic() < deadline:
        job = vdb.get_job(job["id"]) or {}
        if job.get("drive_link") or job.get("drive_error") or not job.get("drive_pending"):
            break
        time.sleep(5)
    if not _RUNNING:
        return
    if job.get("drive_link"):
        report_resync(akali_job_id, "done", uploaded=1)
    else:
        report_resync(akali_job_id, "failed", uploaded=0,
                      error=job.get("drive_error") or "chưa đẩy xong (veo_worker có đang chạy?)")


def _handle_job(job):
    akali_job_id = job["id"]
    claim_token = job["claim_token"]
    params = job.get("params") or {}

    existing = _get_batch(akali_job_id)
    if existing and existing["status"] == "running":
        _log(f"job #{akali_job_id}: batch {existing['batch_id']} đã có (idempotency, mục 6) — theo dõi tiếp")
        batch_id, excel_stem = existing["batch_id"], existing["excel_stem"]
        if existing["claim_token"] != claim_token:
            _update_claim_token(akali_job_id, claim_token)
    else:
        try:
            folder = _download_batch_folder(akali_job_id, job.get("drive_file_id"))
            if params.get("engine") == WAN2_ENGINE:
                batch_id, excel_stem, excel_errors = _prepare_and_submit_wan2(akali_job_id, folder, params)
            elif params.get("engine") == VEO_ENGINE:
                batch_id, excel_stem, excel_errors = _prepare_and_submit_veo(akali_job_id, folder, params)
            else:
                batch_id, excel_stem, excel_errors = _prepare_and_submit(akali_job_id, folder, params)
        except BridgeFailure as e:
            _log(f"job #{akali_job_id}: {e} (retryable={e.retryable})")
            _fail_unsaved(akali_job_id, claim_token, str(e), e.retryable)
            return
        except Exception as e:
            _log(f"job #{akali_job_id}: lỗi không lường trước lúc chuẩn bị batch — {e}")
            _fail_unsaved(akali_job_id, claim_token, str(e), True)
            return
        _save_batch(akali_job_id, claim_token, batch_id, excel_stem, excel_errors)

    _finish_batch(akali_job_id, claim_token, batch_id, excel_stem)


def _reconcile():
    """Đối soát hai chiều với akali (mục 3.6 + 4.3) — lưới an toàn cho trường hợp
    heartbeat không cứu được: bridge mất trí nhớ (khởi động lại, tiến trình chết)
    hoặc akali đã sang tay job cho máy khác.

    Chạy lúc khởi động (TRƯỚC khi claim) và định kỳ lúc rảnh. Không chạy khi đang
    ôm batch — bridge đơn luồng nên chỉ cần đặt lời gọi ở vòng lặp chính là đủ;
    lúc đang chạy batch thì 409 của heartbeat đã lo phần việc tương đương.
    """
    remote = {j["id"]: j for j in list_my_jobs()}
    with _connect() as con:
        local = {r["akali_job_id"]: dict(r) for r in con.execute(
            "SELECT * FROM akali_batches WHERE status = 'running'"
        )}

    # akali nghĩ máy này đang giữ, nhưng máy không còn theo dõi -> trả lại để akali giao máy khác.
    for job_id in remote.keys() - local.keys():
        _log(f"đối soát: job #{job_id} akali giao cho máy này nhưng bridge không theo dõi — /fail retryable")
        try:
            conflict = fail(job_id, remote[job_id].get("claim_token"), "bridge mất dấu job", retryable=True)
            if conflict:
                _log(f"đối soát: /fail job #{job_id} 409 reason={conflict} — akali đã tự thu hồi")
        except requests.HTTPError as e:
            _log(f"đối soát: /fail job #{job_id} lỗi — {e}")

    # Máy còn theo dõi, akali thì không -> job đã bị huỷ hoặc sang tay. Dọn như bị huỷ.
    for job_id in local.keys() - remote.keys():
        row = local[job_id]
        _log(f"đối soát: job #{job_id} không còn ở akali — dọn hàng chờ nội bộ")
        _abandon_batch(job_id, row["batch_id"], row["excel_stem"], "không còn ở akali")


def _resume_pending_batches():
    """Chủ động nối lại MỌI batch còn 'running' bằng claim_token đã lưu — KHÔNG chờ
    akali cấp lại đúng job đó qua /claim. Vòng lặp chính gọi hàm này mỗi khi còn
    batch 'running' (lúc khởi động, hoặc batch trước dừng ở "thử lại vòng sau")
    và KHÔNG claim job mới cho tới khi hết — mục 6 bước 1: rảnh = không có batch
    running. Thiếu bước này thì một batch đã render xong hết trong lúc bridge
    tắt/restart sẽ bị bỏ quên vĩnh viễn nếu akali chưa kịp thu hồi lease để cấp
    lại (gặp thật: job #80 render xong 10/10, upload Drive xong xuôi, nhưng
    không ai gọi /complete vì bridge quay lại claim job #81 mới trước khi lease
    #80 hết hạn). Nếu lease đã hết hạn thật, _wait_for_batch phát hiện ngay ở
    heartbeat đầu tiên (409 -> lost_lease) và bỏ qua, không lặp vô hạn."""
    with _connect() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM akali_batches WHERE status = 'running'"
        ).fetchall()]
    for row in rows:
        if not _RUNNING:
            return
        _log(f"job #{row['akali_job_id']}: batch {row['batch_id']} còn dở từ lần chạy trước — nối lại theo dõi")
        _finish_batch(row["akali_job_id"], row["claim_token"], row["batch_id"], row["excel_stem"])


# ---------------------------------------------------------------- đồng bộ lại lên Drive (docs/doi-chieu-drive.md mục 5)
#
# akali thấy thư mục kết quả của một job ĐÃ XONG thiếu video -> nhờ chính máy đã render nó
# đẩy lại những video còn trên ổ. Không render lại, không có claim_token (job đã xong):
# akali rào bằng worker_id.

_RESYNC_WAIT_SECONDS = 25 * 60  # akali giao lại sau 30 phút 'uploading' không báo


def list_resync_jobs():
    """Job akali nhờ máy này đẩy lại. [] nếu akali bản cũ chưa có endpoint (404/405)."""
    r = requests.get(_base_url() + "/api/worker/resync", headers=_headers(),
                     params={"worker_id": _worker_id()}, timeout=15)
    if r.status_code in (404, 405):
        return []
    r.raise_for_status()
    return (r.json() or {}).get("jobs", [])


def report_resync(job_id, status, uploaded=None, error=None):
    """status: uploading | done | unavailable | failed. Trả reason nếu 409
    ('not_requested' = không còn yêu cầu cho máy này, bỏ qua)."""
    payload = {"worker_id": _worker_id(), "status": status}
    if uploaded is not None:
        payload["uploaded"] = int(uploaded)
    if error:
        payload["error"] = str(error)[:2000]
    return _post_or_conflict(f"/api/worker/jobs/{job_id}/resync", payload)


def _batch_render_jobs(batch):
    """Mọi render job (dict của bảng jobs) thuộc batch akali — Excel hay wan2."""
    batch_id = batch["batch_id"]
    if batch_id.startswith(_WAN2_BATCH_PREFIX):
        ids = [int(batch_id[len(_WAN2_BATCH_PREFIX):])]
    else:
        ids = [r["render_job_id"] for r in tts_db.results_for_batch(batch_id).values()
               if r.get("render_job_id")]
    return [row for row in (db.get_job(i) for i in ids) if row]


def _resync_one(job):
    akali_job_id = job["id"]
    batch = _get_batch(akali_job_id)
    if batch is None:
        report_resync(akali_job_id, "unavailable", error="máy render không còn dữ liệu batch của job này")
        return
    if batch["status"] == "running":
        # Job lại đang chạy trên máy này (akali giao lại): vòng chờ batch tự đẩy Drive và
        # /complete sẽ xoá yêu cầu. Để yên, không báo gì.
        return
    if batch["batch_id"].startswith(_VEO_BATCH_PREFIX):
        _resync_veo(akali_job_id, batch)
        return
    # Chỉ video đã render xong mà chưa có trên Drive. Dòng render hỏng thì không có gì
    # để đẩy — phần đó phải "Chạy lại". Dòng đã có drive_link thì không đẩy lại (ra video trùng).
    missing = [r for r in _batch_render_jobs(batch)
               if r["status"] == db.STATUS_DONE and not r.get("drive_link")]
    on_disk = [r for r in missing if r.get("output_path") and Path(r["output_path"]).is_file()]
    if not on_disk:
        if missing:
            report_resync(akali_job_id, "unavailable",
                          error=f"{len(missing)} video chưa lên Drive nhưng file không còn trên máy render")
        else:
            # Không thiếu gì ở phía máy này (hàng chờ Drive có thể đã tự đẩy xong sau
            # /complete) — báo done để akali đếm lại.
            report_resync(akali_job_id, "done", uploaded=0)
        return

    if report_resync(akali_job_id, "uploading"):
        return  # 409 not_requested — yêu cầu đã bị rút
    ids = [r["id"] for r in on_disk]
    db.requeue_drive_upload(ids)
    _log(f"resync job #{akali_job_id}: đưa {len(ids)} video lên đầu hàng chờ Drive")

    deadline = time.monotonic() + _RESYNC_WAIT_SECONDS
    while _RUNNING and time.monotonic() < deadline:
        rows = [db.get_job(i) or {} for i in ids]
        # Xong khi mỗi video đã lên, hoặc đã hỏng hết một đợt (worker hẹn 5 tiếng sau).
        if all(r.get("drive_link") or r.get("drive_error") or not r.get("drive_pending") for r in rows):
            break
        time.sleep(5)
    if not _RUNNING:
        return  # akali tự giao lại sau 30 phút; lần chạy sau làm tiếp

    rows = [db.get_job(i) or {} for i in ids]
    uploaded = sum(1 for r in rows if r.get("drive_link"))
    errors = sorted({r.get("drive_error") or "chưa đẩy xong (hàng chờ Drive của queue_worker có đang chạy?)"
                     for r in rows if not r.get("drive_link")})
    status = "done" if uploaded or not errors else "failed"
    report_resync(akali_job_id, status, uploaded=uploaded, error="; ".join(errors) or None)
    _log(f"resync job #{akali_job_id}: {status}, đẩy được {uploaded}/{len(ids)} video")


def _resync():
    for job in list_resync_jobs():
        if not _RUNNING:
            return
        try:
            _resync_one(job)
        except requests.RequestException:
            raise
        except Exception as e:
            _log(f"resync job #{job.get('id')}: lỗi — {e}")
            try:
                report_resync(job["id"], "failed", error=e)
            except requests.RequestException as e2:
                _log(f"resync job #{job.get('id')}: không báo được failed — {e2}")


def _sleep_running(seconds):
    deadline = time.monotonic() + seconds
    while _RUNNING and time.monotonic() < deadline:
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def _resync_loop():
    """Luồng riêng cho đồng bộ lại Drive (docs/doi-chieu-drive.md mục 5.1), chạy SONG SONG với
    batch đang render: máy nhận job 24/24 thì vòng lặp chính không bao giờ rảnh, video thiếu của
    job đã xong sẽ không bao giờ được đẩy lại. Resync không cần lease (akali rào bằng worker_id)
    và không đụng GPU: chỉ đưa video lên đầu hàng chờ Drive của queue_worker (đẩy từng cái một,
    không trùng) rồi chờ — vòng lặp chính vẫn heartbeat batch của nó như thường."""
    while _RUNNING:
        try:
            _resync()
        except Exception as e:
            _log(f"resync lỗi (thử lại nhịp sau): {e}")
        _sleep_running(_resync_seconds())


# ---------------------------------------------------------------- single-instance lock (giống queue_worker.py)

def _acquire_worker_lock():
    global _LOCK_FILE
    lock_file = open(WORKER_LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.seek(0)
        owner = lock_file.read().strip() or "unknown"
        lock_file.close()
        _log(f"another akali_bridge is already running (pid={owner}); exiting")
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
    _log("shutdown signal received; finishing current cycle...")


# ---------------------------------------------------------------- vòng lặp chính

def main():
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    if not _acquire_worker_lock():
        return
    # Node key = "đăng nhập" của máy. Chưa kích hoạt thì không claim job của akali.
    if not dashboard_reporter.wait_until_activated(lambda: _RUNNING, _log):
        return
    if not bridge_enabled():
        _log("thiếu AKALI_URL/AKALI_WORKER_KEY trong .env — dừng (xem mục 8)")
        return

    db.init_db()
    tts_db.init_db()
    _init_batches_table()
    try:
        from veo_source import db as vdb
        vdb.init_db()
    except Exception as e:  # thiếu thư viện Veo: chỉ không nhận engine veo
        _log(f"không mở được bảng job Veo ({e}) — không nhận engine veo")
    _log(f"bridge started; worker_id={_worker_id()} url={_base_url()}")

    # Bước 0 (mục 6) — đối soát TRƯỚC khi claim, rồi mới nối lại batch còn dở.
    # Thứ tự này quan trọng: đối soát dọn sạch những batch akali không còn công
    # nhận, để _resume_pending_batches() không đi heartbeat đúng mấy job đó.
    threading.Thread(target=_resync_loop, name="akali-resync", daemon=True).start()
    next_reconcile = 0.0
    while _RUNNING:
        try:
            if time.monotonic() >= next_reconcile:
                _reconcile()
                next_reconcile = time.monotonic() + _reconcile_seconds()

            # Bước 1 (phần 1) — còn batch 'running' thì chưa rảnh: nối lại nó trước.
            # Trước đây batch dừng ở "thử lại vòng sau" (export/upload/complete lỗi)
            # phải đợi tới lượt đối soát kế (5 phút) mới được thử lại, trong lúc đó
            # bridge đi claim job mới và ôm nó hàng giờ -> lease batch cũ cháy.
            if _has_running_batches():
                _resume_pending_batches()
                if _has_running_batches():
                    time.sleep(_poll_seconds())
                continue

            # Bước 1 — rảnh? Máy 1 GPU, đừng claim khi queue_worker đang render job
            # tay (mục 8.5: claim bấm giờ lease ngay, xếp hàng chờ là cháy lease).
            if db.worker_busy():
                time.sleep(_poll_seconds())
                continue

            # Máy sắp tự cập nhật (app_updater.py) và đã ngừng nhận render: claim lúc này
            # thì job nằm chờ tới khi khởi động lại xong, tốn lease vô ích.
            if app_updater.update_pending():
                time.sleep(_poll_seconds())
                continue

            job = claim()
            if job is None:
                time.sleep(_poll_seconds())
                continue

            _log(f"claimed job #{job['id']}")
            _handle_job(job)
        except requests.RequestException as e:
            _log(f"lỗi mạng gọi akali (tiếp tục vòng sau): {e}")
            time.sleep(_poll_seconds())
        except Exception as e:
            _log(f"loop error (continuing): {e}")
            time.sleep(_poll_seconds())

    _log("bridge stopped.")


if __name__ == "__main__":
    main()
