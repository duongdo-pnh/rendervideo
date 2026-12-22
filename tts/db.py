"""Durable TTS queue + global rate limiter (SQLite, dùng chung jobs.db với render queue).

Tách bước TTS ra khỏi submit_jobs: Excel chỉ ENQUEUE vào tts_jobs; một daemon
(tts_worker.py) gọi TTS có rate-limit + retry rồi tạo render job. Mỗi dòng có state
riêng nên không bao giờ "mất dòng" vì lỗi tạm thời, và resume được sau khi crash.

State của tts_jobs:
  pending           - chờ xử lý
  submitting        - worker đang gọi TTS (claim)
  retry_wait        - lỗi tạm thời, chờ tới next_attempt_at để thử lại
  done              - đã tạo audio + đẩy render job (render_job_id)
  failed_retryable  - dead-letter: hết lượt retry mà vẫn lỗi tạm thời
  failed_permanent  - lỗi cứng (payload/voice/quyền), không thử lại

tts_rate_limit: 1 dòng/provider, điều phối chung mọi process qua BEGIN IMMEDIATE.
"""
import time
from pathlib import Path

import sqlite3

from core.database import DB_PATH


def _connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init_db():
    """Tạo bảng tts_jobs + tts_rate_limit nếu chưa có. Idempotent."""
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tts_jobs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id        TEXT,
                excel_row       INTEGER,
                text            TEXT    NOT NULL,
                provider        TEXT,
                voice_id        TEXT,
                product         TEXT,
                video_path      TEXT    NOT NULL,
                video_type      TEXT,
                question_type   TEXT,
                status          TEXT    NOT NULL DEFAULT 'pending',
                attempt_count   INTEGER NOT NULL DEFAULT 0,
                last_error      TEXT,
                audio_path      TEXT,
                render_job_id   INTEGER,
                next_attempt_at REAL    NOT NULL DEFAULT 0,
                created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_tts_status_next ON tts_jobs(status, next_attempt_at, id)"
        )
        # Migrate: cấu hình render + metadata FAQ lưu kèm mỗi job.
        cols = {r["name"] for r in con.execute("PRAGMA table_info(tts_jobs)")}
        for col in ("render_config", "keyword", "question_text", "other_key"):
            if col not in cols:
                con.execute(f"ALTER TABLE tts_jobs ADD COLUMN {col} TEXT")
        # Migrate: số vòng akali_bridge đã đẩy lại dòng TTS lỗi trong lúc batch còn chạy.
        if "bridge_requeues" not in cols:
            con.execute("ALTER TABLE tts_jobs ADD COLUMN bridge_requeues INTEGER NOT NULL DEFAULT 0")
        # Migrate: tốc độ đọc riêng của dòng (akali params.tts_speed). NULL = TTS_SPEED của máy.
        if "tts_speed" not in cols:
            con.execute("ALTER TABLE tts_jobs ADD COLUMN tts_speed REAL")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tts_batch (
                batch_id    TEXT PRIMARY KEY,
                excel_path  TEXT,
                created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            )
            """
        )
        # Migrate: model (engine) áp cho CẢ file Excel — dashboard's "model" field on
        # POST /api/ingest/node/batches (doc_api/API_INTEGRATION.md), sent once per batch.
        batch_cols = {r["name"] for r in con.execute("PRAGMA table_info(tts_batch)")}
        if "model" not in batch_cols:
            con.execute("ALTER TABLE tts_batch ADD COLUMN model TEXT")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tts_rate_limit (
                provider        TEXT PRIMARY KEY,
                last_request_at REAL NOT NULL DEFAULT 0,
                throttle_until  REAL NOT NULL DEFAULT 0,
                interval_until  REAL NOT NULL DEFAULT 0,
                recent_429      INTEGER NOT NULL DEFAULT 0
            )
            """
        )


# ------------------------------------------------------------------ batch (ghi ngược Excel)

def save_batch(batch_id, excel_path, model=None):
    """Nhớ file Excel gốc của batch để sau xuất lại (điền video_done), và model
    (engine) áp cho cả file — None nếu chưa biết (INSERT OR REPLACE thì sẽ ghi đè
    về NULL, nhưng submit_jobs() luôn có render_config nên trong thực tế không
    xảy ra; giữ tham số optional cho lời gọi cũ/test không truyền model)."""
    with _connect() as con:
        con.execute("INSERT OR REPLACE INTO tts_batch(batch_id, excel_path, model) VALUES (?,?,?)",
                    (batch_id, str(excel_path) if excel_path else None, model))


def get_batch_excel(batch_id):
    with _connect() as con:
        r = con.execute("SELECT excel_path FROM tts_batch WHERE batch_id=?", (batch_id,)).fetchone()
        return r["excel_path"] if r else None


def batch_filenames(batch_ids):
    """batch_id -> tên file Excel gốc (basename) — dùng để nhóm job theo file khi hiển thị."""
    ids = [b for b in {*batch_ids} if b]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with _connect() as con:
        rows = con.execute(
            f"SELECT batch_id, excel_path FROM tts_batch WHERE batch_id IN ({placeholders})", ids,
        ).fetchall()
    return {r["batch_id"]: (Path(r["excel_path"]).name if r["excel_path"] else r["batch_id"]) for r in rows}


def batches_for_render_jobs(render_job_ids):
    """render_job_id -> {"batch_id","excel_file"} cho render job sinh ra từ 1 batch Excel/TTS."""
    ids = [i for i in {*render_job_ids} if i]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with _connect() as con:
        rows = con.execute(
            f"""SELECT t.render_job_id, t.batch_id, b.excel_path
                FROM tts_jobs t JOIN tts_batch b ON b.batch_id = t.batch_id
                WHERE t.render_job_id IN ({placeholders})""",
            ids,
        ).fetchall()
    return {
        r["render_job_id"]: {
            "batch_id": r["batch_id"],
            "excel_file": Path(r["excel_path"]).name if r["excel_path"] else r["batch_id"],
        }
        for r in rows
    }


def latest_batch():
    with _connect() as con:
        r = con.execute("SELECT batch_id, excel_path FROM tts_batch ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
        return dict(r) if r else None


def results_for_batch(batch_id):
    """Map excel_row -> {tts_status, render_status, output_path, name, ...} (join sang jobs render).

    tts_error / render_error / drive_link / drive_error: để akali_bridge dựng `report`
    lý do từng dòng hỏng khi báo /complete (docs/doi-chieu-drive.md mục 4.2)."""
    with _connect() as con:
        rows = con.execute(
            """SELECT t.excel_row, t.status AS tts_status, t.render_job_id, t.last_error AS tts_error,
                      t.bridge_requeues,
                      j.status AS render_status, j.output_path, j.name,
                      j.error AS render_error, j.drive_link, j.drive_error
                 FROM tts_jobs t LEFT JOIN jobs j ON t.render_job_id = j.id
                WHERE t.batch_id = ?""",
            (batch_id,),
        ).fetchall()
        return {r["excel_row"]: dict(r) for r in rows}


# ------------------------------------------------------------------ enqueue / claim

def enqueue(batch_id, excel_row, text, provider, voice_id,
            product, video_path, video_type, question_type, render_config=None,
            keyword=None, question_text=None, other_key=None, tts_speed=None):
    """tts_speed: tốc độ đọc riêng của dòng này, None = TTS_SPEED chung của máy."""
    with _connect() as con:
        cur = con.execute(
            """
            INSERT INTO tts_jobs (batch_id, excel_row, text, provider, voice_id,
                                  product, video_path, video_type, question_type, render_config,
                                  keyword, question_text, other_key, tts_speed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, excel_row, text, provider, voice_id,
             product, str(video_path), video_type, question_type, render_config,
             keyword, question_text, other_key, tts_speed),
        )
        return cur.lastrowid


# Chống "bấm trùng / re-import" khi job cùng nội dung vẫn đang trong hàng đợi.
# Không chặn job đã done để người dùng vẫn có thể cố tình render lại khi tắt dedup.
# Bỏ failed_* để import lại dòng từng lỗi.
DEDUP_STATUSES = ("pending", "submitting", "retry_wait")


def find_duplicate(product, video_type, question_type, text, statuses=DEDUP_STATUSES, other_key=None,
                   excel_path=None):
    """Trả id tts_job trùng (cùng sản phẩm + loại + other_key + text) ĐANG trong hàng đợi,
    VÀ đến từ cùng file Excel nguồn (excel_path, qua tts_batch).

    Không giới hạn theo excel_path thì 2 file KHÁC NHAU nhưng tình cờ có cùng nội dung
    (vd câu trả lời chung ASK_QUALITY/ASK_SHIPPING... dùng lại giữa nhiều lô sản phẩm)
    sẽ bị coi là trùng và lô sau bị lọc mất trong lúc lô trước còn đang chờ TTS — đúng
    kiểu "thiếu câu trả lời từ excel thứ 2" chứ không phải bấm trùng file. So theo
    excel_path (không phải batch_id) vì submit_jobs() luôn sinh batch_id MỚI mỗi lần
    gọi kể cả cùng 1 file — so theo batch_id sẽ không bắt được ca double-click nộp lại
    đúng file đó."""
    ph = ",".join("?" * len(statuses))
    with _connect() as con:
        r = con.execute(
            f"""SELECT t.id FROM tts_jobs t
                 JOIN tts_batch b ON b.batch_id = t.batch_id
                 WHERE COALESCE(t.product,'')=COALESCE(?,'')
                   AND COALESCE(t.video_type,'')=COALESCE(?,'')
                   AND COALESCE(t.question_type,'')=COALESCE(?,'')
                   AND COALESCE(t.other_key,'')=COALESCE(?,'')
                   AND t.text=? AND t.status IN ({ph})
                   AND COALESCE(b.excel_path,'')=COALESCE(?,'')
                 LIMIT 1""",
            (product, video_type, question_type, other_key, text, *statuses, excel_path),
        ).fetchone()
        return r["id"] if r else None


def claim_next():
    """Atomically lấy job pending/retry_wait đã tới hạn (next_attempt_at<=now) -> 'submitting'."""
    now = time.time()
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """
            UPDATE tts_jobs
               SET status='submitting', updated_at=datetime('now','localtime')
             WHERE id = (
                   SELECT id FROM tts_jobs
                    WHERE status IN ('pending','retry_wait') AND next_attempt_at <= ?
                    ORDER BY next_attempt_at, id
                    LIMIT 1
             )
            RETURNING *
            """,
            (now,),
        ).fetchone()
        con.commit()
        return dict(row) if row else None
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def mark_done(job_id, audio_path, render_job_id):
    with _connect() as con:
        con.execute(
            "UPDATE tts_jobs SET status='done', audio_path=?, render_job_id=?, last_error=NULL, "
            "updated_at=datetime('now','localtime') WHERE id=?",
            (str(audio_path), int(render_job_id), job_id),
        )


def schedule_retry(job_id, error, delay_seconds):
    """Lỗi tạm thời -> retry_wait, tăng attempt_count, hẹn next_attempt_at = now + delay."""
    with _connect() as con:
        con.execute(
            "UPDATE tts_jobs SET status='retry_wait', attempt_count=attempt_count+1, "
            "last_error=?, next_attempt_at=?, updated_at=datetime('now','localtime') WHERE id=?",
            (str(error)[:2000], time.time() + max(0.0, delay_seconds), job_id),
        )


def mark_failed(job_id, error, permanent):
    """permanent=True -> failed_permanent (lỗi cứng); False -> failed_retryable (hết lượt retry)."""
    status = "failed_permanent" if permanent else "failed_retryable"
    with _connect() as con:
        con.execute(
            "UPDATE tts_jobs SET status=?, attempt_count=attempt_count+1, last_error=?, "
            "updated_at=datetime('now','localtime') WHERE id=?",
            (status, str(error)[:2000], job_id),
        )


def reset_stuck():
    """Đưa job 'submitting' (worker chết giữa chừng) về 'pending' để chạy lại. Trả số dòng."""
    with _connect() as con:
        cur = con.execute(
            "UPDATE tts_jobs SET status='pending', next_attempt_at=0, "
            "updated_at=datetime('now','localtime') WHERE status='submitting'"
        )
        return cur.rowcount


def delete_unstarted_in_batch(batch_id):
    """Xoá mọi dòng CHƯA CHẠY của một batch khỏi hàng chờ TTS. Trả số dòng đã xoá.

    Dùng khi cả batch bị huỷ (akali_bridge nhận 409 reason=canceled — xem
    doc_api/APi_RENDER_QUEUE.md mục 4.1 bước 3). Chỉ xoá 3 trạng thái còn sinh
    việc về sau; 'done' và 'failed_*' là lịch sử, giữ nguyên để còn tra được
    batch đã chạy tới đâu trước khi bị huỷ.

    KHÔNG đủ để dừng hẳn batch: một dòng đang 'submitting' có thể đã gọi
    db.add_job() xong mà chưa kịp mark_done() (tts_worker.py chạy add_job TRƯỚC
    mark_done), nên render job của nó vẫn nằm trong hàng đợi GPU dù dòng tts_jobs
    đã biến mất. Caller phải quét nốt bảng jobs theo drive_folder — xem
    database.request_cancel_by_drive_folder().
    """
    with _connect() as con:
        cur = con.execute(
            "DELETE FROM tts_jobs WHERE batch_id=? AND status IN (?, ?, ?)",
            (batch_id, *DEDUP_STATUSES),
        )
        return cur.rowcount


# ------------------------------------------------------------------ views (UI/CLI)

def status_counts(batch_id=None):
    q = "SELECT status, COUNT(*) c FROM tts_jobs"
    args = ()
    if batch_id:
        q += " WHERE batch_id=?"
        args = (batch_id,)
    q += " GROUP BY status"
    with _connect() as con:
        return {r["status"]: r["c"] for r in con.execute(q, args)}


def list_jobs(limit=200, status=None):
    q = "SELECT * FROM tts_jobs"
    args = []
    if status:
        q += " WHERE status=?"
        args.append(status)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with _connect() as con:
        return [dict(r) for r in con.execute(q, args)]


def list_rate_limits():
    """Trạng thái rate-limit hiện tại của từng provider — dùng để push lên dashboard
    fleet (xem doc_api/API_INTEGRATION.md), không phải để điều phối request thật
    (đó là _ensure_provider/note_rate_limited ở dưới)."""
    now = time.time()
    with _connect() as con:
        rows = con.execute("SELECT * FROM tts_rate_limit").fetchall()
    out = []
    for r in rows:
        throttled = r["throttle_until"] > now or r["interval_until"] > now
        note = f"{r['recent_429']} lỗi 429 gần đây" if r["recent_429"] else None
        out.append({"provider": r["provider"], "throttled": bool(throttled), "note": note})
    return out


def list_batch_ids():
    with _connect() as con:
        return [r["batch_id"] for r in con.execute(
            "SELECT batch_id FROM tts_batch ORDER BY created_at DESC"
        )]


def batch_progress(batch_id):
    """total/done/failed/pending cho PHẦN của batch này (không phải tổng cả file nếu
    nhiều node cùng xử lý) — dùng để push % hoàn thành lên dashboard fleet. 'done' cần
    cả TTS lẫn render xong; 'failed' tính cả lỗi cứng TTS lẫn render fail.

    'model' đi kèm là engine áp cho CẢ file (lưu 1 lần lúc submit_jobs() tạo batch,
    xem save_batch()) — None nếu batch cũ tạo trước khi cột này tồn tại."""
    rows = results_for_batch(batch_id).values()
    total = len(rows)
    done = failed = 0
    for r in rows:
        if r["tts_status"] == "failed_permanent" or r["render_status"] == "failed":
            failed += 1
        elif r["render_status"] == "done":
            done += 1
    with _connect() as con:
        row = con.execute("SELECT model FROM tts_batch WHERE batch_id=?", (batch_id,)).fetchone()
    model = row["model"] if row else None
    return {"total": total, "done": done, "failed": failed, "pending": total - done - failed,
            "model": model}


def batch_is_active(batch_id):
    """True nếu batch này ĐANG thực sự có dòng nào node xử lý ngay lúc gọi — TTS đang
    submit hoặc render đang chạy. Đây là tín hiệu tức thời (không lưu DB, không cache
    như model) — dùng cho field 'active' khi push /api/ingest/node/batches, xem
    doc_api/API_INTEGRATION.md mục 5."""
    with _connect() as con:
        row = con.execute(
            """
            SELECT 1 FROM tts_jobs t LEFT JOIN jobs j ON t.render_job_id = j.id
             WHERE t.batch_id = ? AND (t.status = 'submitting' OR j.status = 'rendering')
             LIMIT 1
            """,
            (batch_id,),
        ).fetchone()
        return row is not None


def requeue_dead_letter(batch_id=None):
    """Đưa failed_retryable (dead-letter) về pending để chạy lại có kiểm soát. Trả số dòng."""
    q = ("UPDATE tts_jobs SET status='pending', next_attempt_at=0, attempt_count=0, "
         "updated_at=datetime('now','localtime') WHERE status='failed_retryable'")
    args = ()
    if batch_id:
        q += " AND batch_id=?"
        args = (batch_id,)
    with _connect() as con:
        return con.execute(q, args).rowcount


def requeue_failed_in_batch(batch_id, max_rounds, min_age_seconds):
    """akali_bridge: đẩy lại MỌI dòng TTS lỗi (failed_retryable lẫn failed_permanent)
    của batch về hàng chờ, mỗi dòng tối đa max_rounds vòng, và chỉ khi đã lỗi được
    ít nhất min_age_seconds (cho lỗi tạm thời phía nhà cung cấp kịp hết).

    next_attempt_at=now -> xếp SAU các dòng pending đang chờ, không chen hàng.
    Trả số dòng đã đẩy lại."""
    with _connect() as con:
        return con.execute(
            "UPDATE tts_jobs SET status='pending', attempt_count=0, next_attempt_at=?, "
            "bridge_requeues=bridge_requeues+1, updated_at=datetime('now','localtime') "
            "WHERE batch_id=? AND status IN ('failed_retryable','failed_permanent') "
            "AND bridge_requeues < ? "
            "AND updated_at <= datetime('now','localtime', ?)",
            (time.time(), batch_id, int(max_rounds), f"-{int(min_age_seconds)} seconds"),
        ).rowcount


def requeue_failed_permanent(ids):
    """Thử lại tay các dòng failed_permanent (lỗi cứng: voice/quyền/payload) theo id.

    Không tự động/bulk-toàn-bộ như dead-letter vì nguyên nhân thường không tự hết
    (sai cấu hình, thiếu quyền...) — nhiều dòng lỗi cứng trong cùng batch có thể vẫn
    còn sai, retry hết sẽ chỉ tốn công. Người dùng chọn đúng dòng đã sửa nguyên nhân
    gốc (vd. đổi voice, cấp lại quyền) rồi mới đẩy lại — ids rỗng thì không làm gì.
    """
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    q = (f"UPDATE tts_jobs SET status='pending', next_attempt_at=0, attempt_count=0, "
         f"updated_at=datetime('now','localtime') "
         f"WHERE status='failed_permanent' AND id IN ({placeholders})")
    with _connect() as con:
        return con.execute(q, ids).rowcount


def requeue_by_ids(ids):
    """Thử lại tay các dòng lỗi (failed_retryable lẫn failed_permanent) theo id cụ thể —
    dùng cho nút retry theo 1 video/1 file trên UI (người dùng đã khoanh đúng phạm vi
    muốn thử lại, khác với requeue_dead_letter() bulk-toàn-batch)."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    q = (f"UPDATE tts_jobs SET status='pending', next_attempt_at=0, attempt_count=0, "
         f"updated_at=datetime('now','localtime') "
         f"WHERE status IN ('failed_retryable','failed_permanent') AND id IN ({placeholders})")
    with _connect() as con:
        return con.execute(q, ids).rowcount


# ------------------------------------------------------------------ global rate limiter

def _ensure_provider(con, provider):
    con.execute("INSERT OR IGNORE INTO tts_rate_limit(provider) VALUES (?)", (provider,))


def reserve_slot(provider, base_interval, throttled_interval):
    """Thử giữ chỗ gửi request kế tiếp cho provider (điều phối qua toàn bộ process).

    Trả 0.0 nếu được phép gọi NGAY (đã ghi nhận thời điểm); ngược lại trả số GIÂY caller
    cần ngủ rồi gọi lại. Trong cửa sổ throttle/widen thì giãn nhịp tự động (adaptive).
    """
    now = time.time()
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        _ensure_provider(con, provider)
        r = con.execute(
            "SELECT last_request_at, throttle_until, interval_until FROM tts_rate_limit WHERE provider=?",
            (provider,),
        ).fetchone()
        last, throttle_until, interval_until = r["last_request_at"], r["throttle_until"], r["interval_until"]
        interval = throttled_interval if now < interval_until else base_interval
        ready_at = max(throttle_until, last + interval)
        if now < ready_at:
            con.commit()
            return ready_at - now
        con.execute("UPDATE tts_rate_limit SET last_request_at=? WHERE provider=?", (now, provider))
        con.commit()
        return 0.0
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def note_rate_limited(provider, widen_window=60.0, pause_threshold=3, pause_seconds=180.0):
    """Gặp 429: giãn nhịp trong widen_window giây; nếu dồn >=pause_threshold lần thì pause lâu."""
    now = time.time()
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        _ensure_provider(con, provider)
        r = con.execute("SELECT recent_429 FROM tts_rate_limit WHERE provider=?", (provider,)).fetchone()
        recent = (r["recent_429"] if r else 0) + 1
        throttle_add = 0.0
        if recent >= pause_threshold:
            throttle_add = pause_seconds
            recent = 0
        con.execute(
            "UPDATE tts_rate_limit SET recent_429=?, interval_until=?, "
            "throttle_until=MAX(throttle_until, ?) WHERE provider=?",
            (recent, now + widen_window, now + throttle_add, provider),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def note_success(provider):
    """Thành công: hạ dần bộ đếm 429 (thoát chế độ giãn nhịp khi API ổn lại)."""
    with _connect() as con:
        _ensure_provider(con, provider)
        con.execute("UPDATE tts_rate_limit SET recent_429=MAX(0, recent_429-1) WHERE provider=?", (provider,))
