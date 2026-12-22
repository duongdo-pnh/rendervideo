"""Bảng job tạo source Veo + mẫu prompt (dùng chung jobs.db, giống tts_db).

Trạng thái veo_jobs:
  pending     - chờ worker (mới tạo, bấm Thử lại, hoặc chờ đăng nhập Google)
  running     - worker đang tạo clip trên Flow
  assembling  - đang ghép source (sau khi đủ clip, hoặc người dùng bấm Ghép lại)
  reassemble  - người dùng đổi lựa chọn clip, chờ worker ghép lại (không tạo thêm clip)
  done        - có source
  failed      - lỗi (message nói lý do; debug = ảnh chụp bước hỏng)
  cancelled   - đã huỷ
"""
import json
import sqlite3

from core.database import DB_PATH

from . import prompts

ACTIVE = ("running", "assembling")

# Đẩy source lên Google Drive (veo_worker.drive_upload_loop), như job render (core/database.py): xong job thì vào
# hàng chờ, đẩy LẦN LƯỢT; hỏng thì hẹn thử lại. Ghép lại -> đẩy lại bản mới.
EXTRA_COLUMNS = {
    # Job lỗi: máy khác chạy lại có thể được không (bridge akali gửi /fail retryable). 0 = lỗi do ảnh/prompt
    # (Veo từ chối chính sách, mọi clip đều lỗi) — máy khác cũng hỏng y hệt.
    "error_retryable": "INTEGER",
    "drive_link": "TEXT",
    "drive_error": "TEXT",
    "drive_folder": "TEXT",       # thư mục con trong folder Drive chính (ngày xong job, dd-mm-yyyy)
    "drive_pending": "INTEGER NOT NULL DEFAULT 0",
    "drive_next_at": "TEXT",      # NULL = đẩy ngay khi tới lượt; có giá trị = chưa tới giờ thử lại
    "drive_attempts": "INTEGER NOT NULL DEFAULT 0",
}
DRIVE_COLUMNS = {k: v for k, v in EXTRA_COLUMNS.items() if k.startswith("drive_")}


def _connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init_db():
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS veo_jobs (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                name             TEXT    NOT NULL,
                status           TEXT    NOT NULL DEFAULT 'pending',
                image_path       TEXT    NOT NULL,
                options          TEXT    NOT NULL DEFAULT '{}',
                prompt           TEXT    NOT NULL,
                template_id      INTEGER,
                target_seconds   REAL    NOT NULL,
                settings         TEXT    NOT NULL DEFAULT '{}',
                clips_needed     INTEGER NOT NULL,
                clips            TEXT    NOT NULL DEFAULT '[]',
                output_path      TEXT,
                output_info      TEXT,
                policy_failures  INTEGER NOT NULL DEFAULT 0,
                generations      INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                message          TEXT,
                error            TEXT,
                debug            TEXT,
                created_at       TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at       TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_veo_status ON veo_jobs(status, id)")
        have = {r[1] for r in con.execute("PRAGMA table_info(veo_jobs)")}
        for name, kind in EXTRA_COLUMNS.items():
            if name not in have:
                con.execute(f"ALTER TABLE veo_jobs ADD COLUMN {name} {kind}")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS veo_prompts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                body        TEXT    NOT NULL,
                is_default  INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            )
            """
        )
        if con.execute("SELECT COUNT(*) FROM veo_prompts").fetchone()[0] == 0:
            con.execute("INSERT INTO veo_prompts(name, body, is_default) VALUES (?, ?, 1)",
                        (prompts.DEFAULT_TEMPLATE_NAME, prompts.DEFAULT_TEMPLATE))
        # Mẫu thêm sau (vd. mẫu bán hàng cho Omni, 21/12/2026): thêm đúng một lần và đặt làm mặc định lúc thêm. Ghi
        # lại đã thêm, nên team xoá hay đổi mặc định về mẫu khác thì lần khởi động sau không bị thêm/đổi lại.
        con.execute("CREATE TABLE IF NOT EXISTS veo_prompt_seeds (name TEXT PRIMARY KEY)")
        for name, body in ((prompts.SALES_TEMPLATE_NAME, prompts.SALES_TEMPLATE),):
            if con.execute("SELECT 1 FROM veo_prompt_seeds WHERE name=?", (name,)).fetchone():
                continue
            con.execute("UPDATE veo_prompts SET is_default=0")
            con.execute("INSERT INTO veo_prompts(name, body, is_default) VALUES (?, ?, 1)", (name, body))
            con.execute("INSERT INTO veo_prompt_seeds(name) VALUES (?)", (name,))


# ---------------------------------------------------------------- mẫu prompt

def list_prompts():
    with _connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM veo_prompts ORDER BY is_default DESC, name")]


def get_prompt(prompt_id):
    with _connect() as con:
        r = con.execute("SELECT * FROM veo_prompts WHERE id=?", (prompt_id,)).fetchone()
        return dict(r) if r else None


def default_prompt():
    with _connect() as con:
        r = con.execute("SELECT * FROM veo_prompts ORDER BY is_default DESC, id LIMIT 1").fetchone()
        return dict(r) if r else None


def save_prompt(name, body, prompt_id=None, is_default=False):
    with _connect() as con:
        if is_default:
            con.execute("UPDATE veo_prompts SET is_default=0")
        if prompt_id:
            con.execute("UPDATE veo_prompts SET name=?, body=?, is_default=?, updated_at=datetime('now','localtime') "
                        "WHERE id=?", (name, body, 1 if is_default else 0, prompt_id))
            new_id = prompt_id
        else:
            new_id = con.execute("INSERT INTO veo_prompts(name, body, is_default) VALUES (?, ?, ?)",
                                 (name, body, 1 if is_default else 0)).lastrowid
    return get_prompt(new_id)


def delete_prompt(prompt_id):
    with _connect() as con:
        if con.execute("SELECT COUNT(*) FROM veo_prompts").fetchone()[0] <= 1:
            return False
        con.execute("DELETE FROM veo_prompts WHERE id=?", (prompt_id,))
        if con.execute("SELECT COUNT(*) FROM veo_prompts WHERE is_default=1").fetchone()[0] == 0:
            con.execute("UPDATE veo_prompts SET is_default=1 WHERE id=(SELECT MIN(id) FROM veo_prompts)")
    return True


# ---------------------------------------------------------------- job

_JSON_COLS = ("options", "settings", "clips", "output_info")


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for col in _JSON_COLS:
        try:
            d[col] = json.loads(d[col]) if d[col] else ({} if col != "clips" else [])
        except ValueError:
            d[col] = {} if col != "clips" else []
    return d


def create_job(name, image_path, options, prompt, template_id, target_seconds, settings, clips_needed):
    with _connect() as con:
        job_id = con.execute(
            "INSERT INTO veo_jobs(name, image_path, options, prompt, template_id, target_seconds, settings, "
            "clips_needed, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, str(image_path), json.dumps(options, ensure_ascii=False), prompt, template_id, target_seconds,
             json.dumps(settings), clips_needed, "Chờ tạo clip"),
        ).lastrowid
    return get_job(job_id)


def get_job(job_id):
    with _connect() as con:
        return _row(con.execute("SELECT * FROM veo_jobs WHERE id=?", (job_id,)).fetchone())


def list_jobs(limit=50):
    with _connect() as con:
        return [_row(r) for r in con.execute("SELECT * FROM veo_jobs ORDER BY id DESC LIMIT ?", (limit,))]


def update(job_id, **fields):
    if not fields:
        return
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        vals.append(json.dumps(v, ensure_ascii=False) if k in _JSON_COLS and v is not None else v)
    vals.append(job_id)
    with _connect() as con:
        con.execute(f"UPDATE veo_jobs SET {', '.join(sets)}, updated_at=datetime('now','localtime') WHERE id=?",
                    vals)


def claim_next():
    """Lấy job tiếp theo cho worker: ưu tiên ghép lại (nhanh), rồi job chờ tạo clip."""
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        r = con.execute(
            "SELECT * FROM veo_jobs WHERE status IN ('reassemble','pending') AND cancel_requested=0 "
            "ORDER BY CASE status WHEN 'reassemble' THEN 0 ELSE 1 END, id LIMIT 1").fetchone()
        if r is None:
            return None
        status = "assembling" if r["status"] == "reassemble" else "running"
        con.execute("UPDATE veo_jobs SET status=?, error=NULL, updated_at=datetime('now','localtime') WHERE id=?",
                    (status, r["id"]))
        job = _row(r)
        job["status"] = status
        return job


def recover_interrupted():
    """Worker khởi động lại (cập nhật app, mất điện): job đang dở quay về hàng chờ. Clip đã tải vẫn
    giữ, nên job chỉ tạo tiếp phần còn thiếu."""
    with _connect() as con:
        con.execute("UPDATE veo_jobs SET status='pending', message='Tiếp tục sau khi khởi động lại' "
                    "WHERE status='running'")
        con.execute("UPDATE veo_jobs SET status='reassemble' WHERE status='assembling'")
        con.execute("UPDATE veo_jobs SET status='cancelled', message='Đã huỷ' "
                    "WHERE cancel_requested=1 AND status IN ('pending','reassemble')")


def cancel_requested(job_id):
    with _connect() as con:
        r = con.execute("SELECT cancel_requested FROM veo_jobs WHERE id=?", (job_id,)).fetchone()
        return bool(r and r[0])


def request_cancel(job_id):
    """Job chưa chạy thì huỷ ngay; đang chạy thì đánh dấu để worker dừng ở bước kế tiếp."""
    with _connect() as con:
        con.execute("UPDATE veo_jobs SET cancel_requested=1 WHERE id=?", (job_id,))
        con.execute("UPDATE veo_jobs SET status='cancelled', message='Đã huỷ', updated_at=datetime('now','localtime') "
                    "WHERE id=? AND status IN ('pending','reassemble')", (job_id,))
    return get_job(job_id)


def requeue(job_id, status="pending", message="Chờ tạo clip"):
    update(job_id, status=status, cancel_requested=0, error=None, debug=None, message=message)
    return get_job(job_id)


def delete_job(job_id):
    with _connect() as con:
        con.execute("DELETE FROM veo_jobs WHERE id=?", (job_id,))


def queue_busy():
    """Có job Veo đang chờ hoặc đang chạy (bridge akali chỉ nhận job veo khi hàng chờ trống)."""
    with _connect() as con:
        return con.execute("SELECT COUNT(*) FROM veo_jobs WHERE status IN "
                           "('pending','running','assembling','reassemble')").fetchone()[0] > 0


def any_active():
    with _connect() as con:
        return con.execute(f"SELECT COUNT(*) FROM veo_jobs WHERE status IN {ACTIVE}").fetchone()[0] > 0


# ---------------------------------------------------------------- hàng chờ đẩy Drive

def drive_queue_fields(folder):
    """Các cột đưa job vào hàng chờ Drive (ghi cùng lệnh với status='done'); folder None = máy không bật Drive."""
    if folder is None:
        return {"drive_pending": 0}
    return {"drive_pending": 1, "drive_folder": str(folder), "drive_next_at": None, "drive_attempts": 0,
            "drive_link": None, "drive_error": None}


def next_drive_upload():
    with _connect() as con:
        r = con.execute(
            "SELECT * FROM veo_jobs WHERE drive_pending=1 AND status='done' "
            "AND (drive_next_at IS NULL OR drive_next_at <= datetime('now','localtime')) "
            "ORDER BY updated_at, id LIMIT 1").fetchone()
        return _row(r) if r else None


def is_drive_pending(job_id):
    with _connect() as con:
        r = con.execute("SELECT drive_pending FROM veo_jobs WHERE id=? AND status='done'", (job_id,)).fetchone()
        return bool(r and r[0])


def drive_upload_succeeded(job_id, link, attempts):
    with _connect() as con:
        con.execute("UPDATE veo_jobs SET drive_link=?, drive_error=NULL, drive_pending=0, drive_next_at=NULL, "
                    "drive_attempts=drive_attempts+? WHERE id=?", (link, attempts, job_id))


def drive_upload_round_failed(job_id, error, attempts, retry_after_seconds):
    with _connect() as con:
        con.execute("UPDATE veo_jobs SET drive_error=?, drive_attempts=drive_attempts+?, "
                    "drive_next_at=datetime('now','localtime',?) WHERE id=? AND drive_pending=1",
                    (str(error)[:500], attempts, f"+{int(retry_after_seconds)} seconds", job_id))


def drive_upload_give_up(job_id, error):
    with _connect() as con:
        con.execute("UPDATE veo_jobs SET drive_error=?, drive_pending=0, drive_next_at=NULL WHERE id=?",
                    (str(error)[:500], job_id))
