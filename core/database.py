"""SQLite job store shared by the old Gradio web_ui.py (producer) and queue_worker.py (consumer).

WAL mode + busy_timeout lets the web UI read while the worker writes. The only
contended operation is claim_next_job(), which MUST be atomic so two workers
never grab the same job — see that function for the BEGIN IMMEDIATE pattern.
"""
if __name__ == "__main__":  # chạy trực tiếp: import package từ gốc repo, không từ thư mục core/
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[0] = str(_Path(__file__).resolve().parents[1])

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).parents[1] / "jobs.db"

# Nơi xuất video đã render — đặt TRÊN DESKTOP cho dễ tìm/nhìn. Cả "Render ngay" (web_ui)
# lẫn worker nền (queue_worker) đều ghi kết quả ra đây.
RENDERS_DIR = Path.home() / "Desktop" / "Renders"

# Maps the user's model choice (256/512) -> (config, checkpoint). Kept in sync with
# the MODELS dict in LatentSync's gradio_app.py. We persist the resolved paths per job so a later
# config change never retroactively rewrites what an already-queued job renders with.
MODELS = {
    "512": ("configs/unet/stage2_512.yaml", "checkpoints/latentsync_unet.pt"),
    "256": ("configs/unet/stage2.yaml", "checkpoints/v1.5/latentsync_unet.pt"),
}

STATUS_QUEUED = "queued"
STATUS_RENDERING = "rendering"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

MAX_RETRIES = 2  # render attempts beyond the first before a job is marked failed


def _connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")     # concurrent reader (web) + writer (worker)
    con.execute("PRAGMA busy_timeout=5000")    # wait, don't error, on a momentary write lock
    con.execute("PRAGMA foreign_keys=ON")
    return con


# Render config columns added after the first schema version, with their SQL defaults.
# init_db() ALTERs them in for older DBs so upgrades never lose existing jobs.
_CONFIG_COLUMNS = {
    "engine":         "TEXT    NOT NULL DEFAULT 'musetalk'",
    "guidance":       "REAL    NOT NULL DEFAULT 1.5",
    "steps":          "INTEGER NOT NULL DEFAULT 24",
    "seed":           "INTEGER NOT NULL DEFAULT 1247",
    "enhance_mouth":  "INTEGER NOT NULL DEFAULT 1",
    "enhance_region": "TEXT    NOT NULL DEFAULT 'mouth'",
    "out_res":        "TEXT    NOT NULL DEFAULT '720'",
    "input_type":     "TEXT    NOT NULL DEFAULT 'real'",
    # Google Drive auto-upload (queue_worker đẩy lên sau khi job done)
    "drive_link":     "TEXT",
    "drive_error":    "TEXT",
    "drive_folder":   "TEXT",   # tên thư mục con trong folder Drive chính (job từ Excel = tên file Excel); NULL = lên thẳng folder chính
    # Hàng chờ đẩy Drive (queue_worker.drive_upload_loop): đẩy LẦN LƯỢT theo finished_at.
    "drive_pending":  "INTEGER NOT NULL DEFAULT 0",  # 1 = còn phải đẩy (kể cả đang chờ thử lại sau 5 tiếng)
    "drive_next_at":  "TEXT",     # NULL = đẩy ngay khi tới lượt; có giá trị = chưa tới giờ thử lại
    "drive_attempts": "INTEGER NOT NULL DEFAULT 0",  # tổng số lần đã thử đẩy (mọi đợt)
    # (không có drive_name: file trên Drive luôn giữ đúng tên file đã lưu ở máy)
    "priority":       "INTEGER NOT NULL DEFAULT 0",  # lớn hơn = chạy trước
    # Backend (FastAPI) và worker (queue_worker.py) là 2 tiến trình khác nhau — backend
    # không thể kill trực tiếp subprocess core/render_job.py của worker. Đặt cờ này, worker tự
    # kiểm tra ở mỗi vòng poll (_run_render) rồi tự dừng subprocess của chính nó.
    "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
    # 0..1 while rendering (written by wan2_adapter; other engines leave it NULL).
    "progress":         "REAL",
    # engine == 'wan2' (character animation: ref image + driving video, no audio; FireRed + Wan-Animate-2).
    # See docs/WAN2_INTEGRATION_PLAN.md.
    # video_path is the driving video, audio_path is ''.
    "ref_image_path":   "TEXT",
    "background_path":  "TEXT",   # optional clean plate uploaded by the user (skips FireRed)
    "wan2_preset":     "TEXT",   # fast | balanced | natural | natural_light (= a step count; all 6 now)
    "keep_background":  "INTEGER NOT NULL DEFAULT 1",
    "auto_background":  "INTEGER NOT NULL DEFAULT 1",
    "table_line":       "REAL",   # 0..1 of the height; NULL = automatic
    "person_box":       "TEXT",   # JSON [x0, y0, x1, y1], fractions of the 5:9 frame; NULL = the whole picture
    "sharp_hands":      "INTEGER NOT NULL DEFAULT 0",  # stored as asked; no effect with Wan-Animate-2
    "face_lock":        "INTEGER NOT NULL DEFAULT 1",  # put the reference's face identity back (wan2/faceswap.py)
    # Successful render timing, the history core/render_limits.py averages (per engine + GPU model).
    "media_seconds":    "REAL",   # length of the video rendered (lip-sync: its audio; wan2: the driving video)
    "render_seconds":   "REAL",   # wall time of the render subprocess alone
    "gpu_name":         "TEXT",
}

ENGINES = ("musetalk", "latentsync", "wan2", "tbdub")
# All four stay accepted (old jobs, akali params); the server maps each to its Wan-Animate-2 step count
# (wan2/graph.PRESET_STEPS) and the UI lists only the validated one (backend/engines.PRESETS).
WAN2_PRESETS = ("fast", "balanced", "natural", "natural_light")
WAN2_DEFAULT_PRESET = "natural"
WAN2_DEFAULT_SEED = 42


def _ensure_app_config_table(con):
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS app_config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )


def get_config(key, default=None):
    """Per-install key/value state (e.g. the Drive OAuth refresh token).

    Lives in jobs.db, not .env: jobs.db is created fresh on every install and
    never bundled into the .deb, while .env can end up copied wholesale
    between machines (dev checkout copies, config backups) — which would
    silently carry the machine that built the app's Google account over to
    every install instead of each one authorizing its own.
    """
    with _connect() as con:
        _ensure_app_config_table(con)
        row = con.execute("SELECT value FROM app_config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_config(key, value):
    with _connect() as con:
        _ensure_app_config_table(con)
        con.execute(
            "INSERT INTO app_config (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def init_db():
    """Create the jobs table if missing + migrate config columns. Idempotent."""
    with _connect() as con:
        _ensure_app_config_table(con)
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT    NOT NULL,
                video_path      TEXT    NOT NULL,
                audio_path      TEXT    NOT NULL,
                model_res       TEXT    NOT NULL,
                config_path     TEXT    NOT NULL,
                checkpoint_path TEXT    NOT NULL,
                status          TEXT    NOT NULL DEFAULT 'queued',
                retries         INTEGER NOT NULL DEFAULT 0,
                error           TEXT,
                output_path     TEXT,
                created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                started_at      TEXT,
                finished_at     TEXT
            )
            """
        )
        # Migrate render-config columns onto pre-existing tables (no-op on fresh DBs).
        existing = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
        _migrate_legacy_engine(con, existing)
        existing = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
        for col, decl in _CONFIG_COLUMNS.items():
            if col not in existing:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
        # Speeds up claim_next_job: trạng thái + ưu tiên giảm dần + thứ tự tạo.
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority_created ON jobs(status, priority DESC, created_at, id)"
        )
        # next_drive_upload() quét mỗi vài giây.
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_drive_pending ON jobs(drive_pending, finished_at, id)"
        )


_LEGACY_ENGINE = "fun" + "5b"  # the character-animation engine's key before it was renamed wan2


def _migrate_legacy_engine(con, existing):
    """The character-animation engine's old key and column (before it was renamed wan2) carried over: its jobs keep
    their history and their preset under the new names. No-op once done."""
    old_col = f"{_LEGACY_ENGINE}_preset"
    if old_col in existing and "wan2_preset" not in existing:
        con.execute(f"ALTER TABLE jobs RENAME COLUMN {old_col} TO wan2_preset")
    if "engine" in existing:
        con.execute("UPDATE jobs SET engine = 'wan2' WHERE engine = ?", (_LEGACY_ENGINE,))


def add_job(name, video_path, audio_path, model_res, guidance=1.5, steps=24, seed=1247,
            enhance_mouth=1, enhance_region="mouth", out_res="720", input_type="real",
            drive_folder=None, engine="musetalk"):
    """Insert a new render job with its full render config."""
    engine = str(engine)
    if engine == "wan2":
        raise ValueError("engine 'wan2' jobs are created with add_wan2_job()")
    if engine not in ENGINES:
        raise ValueError(f"unknown engine {engine!r} (expected 'musetalk', 'latentsync' or 'tbdub')")
    model_res = str(model_res)
    if engine in ("latentsync", "tbdub"):
        # LatentSync 1.6 only (the 256 / v1.5 checkpoint is no longer shipped); TBDub always
        # generates a 512x512 face and ignores the LatentSync config/checkpoint stored with the job.
        model_res = "512"
    if model_res not in MODELS:
        raise ValueError(f"unknown model_res {model_res!r} (expected one of {list(MODELS)})")
    config_path, checkpoint_path = MODELS[model_res]
    with _connect() as con:
        cur = con.execute(
            """
            INSERT INTO jobs (name, video_path, audio_path, model_res, config_path, checkpoint_path, engine,
                              guidance, steps, seed, enhance_mouth, enhance_region, out_res, input_type,
                              drive_folder)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, str(video_path), str(audio_path), model_res, config_path, checkpoint_path, str(engine),
             float(guidance), int(steps), int(seed), int(bool(enhance_mouth)),
             str(enhance_region), str(out_res), "ai" if input_type == "ai" else "real",
             str(drive_folder) if drive_folder else None),
        )
        return cur.lastrowid


PERSON_BOX_MIN = 0.05  # person_box: each side at least this share of the frame (wan2.crop.PERSON_BOX_MIN)


def person_box_from_percent(value):
    """A person_box as the UI and akali send it ([x0, y0, x1, y1] in % of the 5:9 frame, or None/empty) -> fractions
    for add_wan2_job, or None. ValueError with a readable reason when it is not a box inside the frame."""
    if value is None or value == "" or value == []:
        return None
    try:
        box = [float(v) for v in value]
    except (TypeError, ValueError):
        raise ValueError(f"person_box phải là [x0, y0, x1, y1] trong 0–100, nhận {value!r}") from None
    if len(box) != 4:
        raise ValueError(f"person_box phải là [x0, y0, x1, y1] trong 0–100, nhận {value!r}")
    return _person_box([v / 100 for v in box], value)


def _person_box(box, shown):
    import math

    if len(box) != 4 or not all(math.isfinite(v) for v in box):
        raise ValueError(f"person_box phải là [x0, y0, x1, y1] trong 0–100, nhận {shown!r}")
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError(f"person_box phải là [x0, y0, x1, y1] trong 0–100 với x0 < x1, y0 < y1, nhận {shown!r}")
    if min(x1 - x0, y1 - y0) < PERSON_BOX_MIN - 1e-9:  # 1e-9: 15% - 10% is 0.0499.. in floats, akali allows 5%
        raise ValueError(f"person_box quá nhỏ: mỗi cạnh phải ≥ {PERSON_BOX_MIN * 100:.0f}%, nhận {shown!r}")
    return [round(v, 4) for v in box]


def add_wan2_job(name, ref_image_path, video_path, preset=WAN2_DEFAULT_PRESET, seed=WAN2_DEFAULT_SEED,
                  keep_background=True, auto_background=True, table_line=None, sharp_hands=True, face_lock=True,
                  background_path=None, drive_folder=None, person_box=None):
    """Insert a character-animation job (engine 'wan2', Wan-Animate-2): `ref_image_path` performs the
    motion of `video_path`.

    The lip-sync columns (audio_path, model_res, config/checkpoint) are NOT NULL in the original
    schema, so they get neutral values; queue_worker never reads them for this engine."""
    preset = str(preset)
    if preset not in WAN2_PRESETS:
        raise ValueError(f"unknown preset {preset!r} (expected one of {list(WAN2_PRESETS)})")
    if table_line is not None:
        table_line = float(table_line)
        if not 0 < table_line < 1:
            raise ValueError("table_line must be between 0 and 1 (exclusive), or None for automatic")
    if person_box is not None:  # fractions [x0, y0, x1, y1] (person_box_from_percent for the % form)
        person_box = json.dumps(_person_box([float(v) for v in person_box], person_box))
    with _connect() as con:
        cur = con.execute(
            """
            INSERT INTO jobs (name, video_path, audio_path, model_res, config_path, checkpoint_path, engine,
                              seed, enhance_mouth, out_res, drive_folder, ref_image_path, background_path,
                              wan2_preset, keep_background, auto_background, table_line, sharp_hands,
                              face_lock, person_box)
            VALUES (?, ?, '', '', '', '', 'wan2', ?, 0, '720', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, str(video_path), int(seed), str(drive_folder) if drive_folder else None,
             str(ref_image_path), str(background_path) if background_path else None, preset,
             int(bool(keep_background)), int(bool(auto_background)), table_line, int(bool(sharp_hands)),
             int(bool(face_lock)), person_box),
        )
        return cur.lastrowid


def set_progress(job_id, progress):
    """Render progress 0..1 of a rendering job (None clears it)."""
    value = None if progress is None else min(max(float(progress), 0.0), 1.0)
    with _connect() as con:
        con.execute("UPDATE jobs SET progress = ? WHERE id = ?", (value, job_id))


def claim_next_job():
    """Atomically grab the oldest queued job and flip it to 'rendering'. Returns a dict or None.

    BEGIN IMMEDIATE takes the write lock up front, so the SELECT-then-UPDATE pair can't
    interleave with another worker's claim. The single UPDATE...RETURNING does the flip and
    hands back the full row in one statement — no separate read that could see a stale status.
    """
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """
            UPDATE jobs
               SET status = 'rendering',
                   started_at = datetime('now','localtime'),
                   progress = NULL,
                   finished_at = NULL,
                   error = NULL
             WHERE id = (
                   SELECT id FROM jobs
                    WHERE status = 'queued'
                    ORDER BY priority DESC, created_at, id
                    LIMIT 1
             )
            RETURNING *
            """
        ).fetchone()
        con.commit()
        return dict(row) if row else None
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def has_completed_matching_avatar(anchor):
    """True after one successful MuseTalk render has warmed this avatar/resolution."""
    if anchor.get("engine") != "musetalk":
        return False
    with _connect() as con:
        return con.execute(
            "SELECT 1 FROM jobs WHERE status='done' AND engine='musetalk' "
            "AND video_path=? AND out_res=? LIMIT 1",
            (anchor["video_path"], anchor["out_res"]),
        ).fetchone() is not None


def claim_matching_jobs(anchor, limit=2):
    """Atomically claim queued MuseTalk jobs that can share the anchor avatar."""
    if limit <= 0 or anchor.get("engine") != "musetalk":
        return []
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(
            "SELECT id FROM jobs WHERE status=\x27queued\x27 AND engine=\x27musetalk\x27 "
            "AND video_path=? AND out_res=? ORDER BY created_at,id LIMIT ?",
            (anchor["video_path"], anchor["out_res"], int(limit)),
        ).fetchall()
        claimed = []
        for row in rows:
            item = con.execute(
                "UPDATE jobs SET status=\x27rendering\x27, progress=NULL, started_at=datetime(\x27now\x27,\x27localtime\x27), "
                "finished_at=NULL,error=NULL WHERE id=? AND status=\x27queued\x27 RETURNING *",
                (row["id"],),
            ).fetchone()
            if item:
                claimed.append(dict(item))
        con.commit()
        return claimed
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def record_render_timing(job_id, media_seconds, render_seconds, gpu_name):
    with _connect() as con:
        con.execute("UPDATE jobs SET media_seconds=?, render_seconds=?, gpu_name=? WHERE id=?",
                    (float(media_seconds), float(render_seconds), gpu_name or "", job_id))


def render_rates(engine, gpu_name, limit=30):
    """Render seconds per video second of the last `limit` successful renders of `engine` on `gpu_name`."""
    with _connect() as con:
        rows = con.execute(
            "SELECT render_seconds / media_seconds AS rate FROM jobs "
            "WHERE status='done' AND engine=? AND gpu_name=? AND media_seconds > 0 AND render_seconds > 0 "
            "ORDER BY finished_at DESC, id DESC LIMIT ?",
            (engine, gpu_name or "", int(limit)),
        ).fetchall()
    return [r["rate"] for r in rows]


def mark_done(job_id, output_path, drive_subfolder=None):
    """drive_subfolder khác None = đưa video vào hàng chờ Drive NGAY TRONG CÙNG lệnh
    UPDATE: không có khoảnh khắc nào job 'done' mà chưa 'drive_pending', nên
    akali_bridge không bao giờ tưởng nhầm là video không cần lên Drive."""
    with _connect() as con:
        if drive_subfolder is None:
            con.execute(
                "UPDATE jobs SET status='done', output_path=?, error=NULL, progress=1, "
                "finished_at=datetime('now','localtime') WHERE id=?",
                (str(output_path), job_id),
            )
            return
        con.execute(
            "UPDATE jobs SET status='done', output_path=?, error=NULL, progress=1, "
            "finished_at=datetime('now','localtime'), "
            "drive_folder=COALESCE(drive_folder, ?), drive_pending=1, drive_next_at=NULL, "
            "drive_attempts=0, drive_link=NULL, drive_error=NULL WHERE id=?",
            (str(output_path), str(drive_subfolder), job_id),
        )


# ---------------------------------------------------------------- hàng chờ đẩy Drive

def next_drive_upload():
    """Video kế tiếp cần đẩy: render xong TRƯỚC thì đẩy TRƯỚC (finished_at, id).
    Video đang chờ thử lại sau 5 tiếng bị bỏ qua cho tới giờ hẹn, không chặn các
    video khác phía sau."""
    with _connect() as con:
        row = con.execute(
            "SELECT * FROM jobs WHERE drive_pending=1 AND status='done' "
            "AND (drive_next_at IS NULL OR drive_next_at <= datetime('now','localtime')) "
            "ORDER BY finished_at, id LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def is_drive_pending(job_id):
    with _connect() as con:
        row = con.execute("SELECT drive_pending FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row and row["drive_pending"])


def drive_upload_succeeded(job_id, link, attempts):
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET drive_link=?, drive_error=NULL, drive_pending=0, drive_next_at=NULL, "
            "drive_attempts=drive_attempts+? WHERE id=?",
            (link, int(attempts), job_id),
        )


def drive_upload_round_failed(job_id, error, attempts, retry_after_seconds):
    """Hết một đợt (1 lần + 3 lần thử lại) vẫn hỏng: ghi lỗi, hẹn đợt sau.
    `drive_pending=1` trong WHERE: nếu vừa bị huỷ giữa đợt (batch akali bị huỷ) thì
    không được bật lại."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET drive_error=?, drive_attempts=drive_attempts+?, "
            "drive_next_at=datetime('now','localtime',?) WHERE id=? AND drive_pending=1",
            (str(error)[:2000], int(attempts), f"+{int(retry_after_seconds)} seconds", job_id),
        )


def drive_upload_give_up(job_id, error):
    """Bỏ hẳn, không thử lại nữa (vd file video đã bị dọn khỏi ổ đĩa)."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET drive_error=?, drive_pending=0, drive_next_at=NULL WHERE id=?",
            (str(error)[:2000], job_id),
        )


def requeue_drive_upload(job_ids):
    """Đưa lại các video CHƯA lên Drive vào hàng chờ, đẩy ngay (bỏ giờ hẹn 5 tiếng) —
    akali yêu cầu đồng bộ lại (docs/doi-chieu-drive.md mục 5). Đi qua đúng hàng chờ
    của queue_worker chứ không tự upload, để không bao giờ có 2 nơi cùng đẩy 1 video
    (ra video trùng). Bỏ qua video đã có drive_link. Trả số dòng đã đưa vào."""
    ids = [int(i) for i in job_ids]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    with _connect() as con:
        return con.execute(
            f"UPDATE jobs SET drive_pending=1, drive_next_at=NULL, drive_error=NULL "
            f"WHERE id IN ({marks}) AND status='done' AND drive_link IS NULL",
            ids,
        ).rowcount


def cancel_drive_upload(job_id=None, drive_folder=None):
    """Rút video khỏi hàng chờ Drive (theo id, hoặc cả batch theo drive_folder) —
    batch akali bị huỷ thì không được đẩy thêm video nào lên Drive (mục 4.1).
    Không dừng được lượt upload ĐANG chạy dở. Trả số dòng đã rút."""
    if job_id is None and drive_folder is None:
        raise ValueError("cần job_id hoặc drive_folder")
    col, val = ("id", job_id) if job_id is not None else ("drive_folder", str(drive_folder))
    with _connect() as con:
        return con.execute(
            f"UPDATE jobs SET drive_pending=0, drive_next_at=NULL WHERE {col}=? AND drive_pending=1",
            (val,),
        ).rowcount


def mark_failed(job_id, error):
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET status='failed', error=?, "
            "finished_at=datetime('now','localtime') WHERE id=?",
            (str(error)[:2000], job_id),
        )


def mark_cancelled(job_id, error=None):
    """Worker gọi sau khi thật sự dừng xong subprocess của 1 job 'rendering' bị hủy."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET status='cancelled', error=?, cancel_requested=0, "
            "finished_at=datetime('now','localtime') WHERE id=?",
            (str(error) if error else "Đã hủy theo yêu cầu người dùng.", job_id),
        )


def request_cancel(job_id):
    """Hủy 1 job theo yêu cầu người dùng.

    'queued' -> hủy NGAY (chưa render gì, không cần worker). 'rendering' -> chỉ đặt cờ
    cancel_requested; worker tự phát hiện ở vòng poll kế tiếp (tối đa vài giây) rồi mới
    thật sự dừng subprocess và gọi mark_cancelled(). Job đã done/failed/cancelled thì
    không còn gì để hủy — raise ValueError.

    Trả về status TRƯỚC khi hủy ('queued' hoặc 'rendering'), để caller biết hủy ngay hay
    phải chờ worker.
    """
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError(f"Không thấy job #{job_id}.")
        status = row["status"]
        if status == STATUS_QUEUED:
            con.execute(
                "UPDATE jobs SET status='cancelled', error='Đã hủy theo yêu cầu người dùng.', "
                "finished_at=datetime('now','localtime') WHERE id=?",
                (job_id,),
            )
        elif status == STATUS_RENDERING:
            con.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
        else:
            raise ValueError(f"Job #{job_id} đã ở trạng thái '{status}' — không có gì để hủy.")
        return status


def request_cancel_by_drive_folder(drive_folder):
    """Huỷ MỌI render job đang queued/rendering của một batch, tìm theo drive_folder.
    Trả list id đã tác động. Không raise nếu không có gì để huỷ.

    drive_folder là tên file Excel bỏ đuôi (tts_worker.py đặt lúc tạo render job),
    và akali_bridge chèn '__job<akali_job_id>' vào tên Excel nên nó là khoá DUY NHẤT
    cho một batch akali. Dùng khoá này thay vì đi từ tts_jobs vì nó bắt được cả
    render job "mồ côi": tts_worker gọi add_job() TRƯỚC mark_done(), nên một dòng
    tts_jobs bị xoá đúng lúc worker kẹt giữa hai lệnh đó vẫn để lại render job mà
    không còn dòng nào trỏ tới — đi từ tts_jobs sẽ bỏ sót đúng job đang đốt GPU.

    Cùng quy ước với request_cancel(): 'queued' huỷ ngay tại chỗ, 'rendering' chỉ
    đặt cờ để queue_worker tự dừng subprocess của chính nó ở vòng poll kế tiếp.
    """
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(
            "SELECT id, status FROM jobs WHERE drive_folder=? AND status IN (?, ?)",
            (drive_folder, STATUS_QUEUED, STATUS_RENDERING),
        ).fetchall()
        for row in rows:
            if row["status"] == STATUS_QUEUED:
                con.execute(
                    "UPDATE jobs SET status='cancelled', error='Batch bị huỷ từ akali.', "
                    "finished_at=datetime('now','localtime') WHERE id=?",
                    (row["id"],),
                )
            else:
                con.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (row["id"],))
        return [row["id"] for row in rows]


def is_cancel_requested(job_id):
    with _connect() as con:
        row = con.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row and row["cancel_requested"])


def cancel_all_active():
    """Hủy TẤT CẢ job đang chờ (ngay lập tức) + đặt cờ cho job đang render (worker tự dừng).

    Trả về (n_queued, n_rendering) — số job hủy ngay và số job vừa được đặt cờ.
    """
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        n_queued = con.execute(
            "UPDATE jobs SET status='cancelled', error='Đã hủy theo yêu cầu người dùng.', "
            "finished_at=datetime('now','localtime') WHERE status='queued'"
        ).rowcount
        n_rendering = con.execute(
            "UPDATE jobs SET cancel_requested=1 WHERE status='rendering' AND cancel_requested=0"
        ).rowcount
        return n_queued, n_rendering


def set_drive_result(job_id, link=None, error=None):
    """Ghi kết quả upload Google Drive của 1 job done: link khi thành công, error khi hỏng."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET drive_link=?, drive_error=? WHERE id=?",
            (link, str(error)[:2000] if error else None, job_id),
        )


def requeue_for_retry(job_id, error):
    """Bump retry count and put the job back to 'queued' so the worker picks it up again."""
    with _connect() as con:
        con.execute(
            "UPDATE jobs SET status='queued', retries=retries+1, error=?, progress=NULL, "
            "started_at=NULL WHERE id=?",
            (str(error)[:2000], job_id),
        )


def prioritize_job(job_id):
    """Đưa một job đang chờ lên đầu queue. Job đang render hoặc đã xong bị từ chối."""
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError(f"Không thấy job #{job_id}.")
        if row["status"] != STATUS_QUEUED:
            raise ValueError(
                f"Job #{job_id} không ở trạng thái chờ (hiện tại: {row['status']})."
            )
        next_priority = con.execute(
            "SELECT COALESCE(MAX(priority), 0) + 1 FROM jobs WHERE status=?",
            (STATUS_QUEUED,),
        ).fetchone()[0]
        con.execute("UPDATE jobs SET priority=? WHERE id=?", (next_priority, job_id))
        return {**dict(row), "priority": next_priority}


def prioritize_jobs(job_ids):
    """Xếp nhiều job queued theo thứ tự truyền vào; phần tử đầu chạy trước."""
    ordered_ids = list(dict.fromkeys(int(job_id) for job_id in (job_ids or [])))
    if not ordered_ids:
        raise ValueError("Hãy chọn ít nhất một job đang chờ.")
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in ordered_ids)
        rows = con.execute(
            f"SELECT id, status FROM jobs WHERE id IN ({placeholders})", ordered_ids
        ).fetchall()
        found = {row["id"]: row["status"] for row in rows}
        missing = [job_id for job_id in ordered_ids if job_id not in found]
        if missing:
            raise ValueError(f"Không thấy job: {missing}.")
        invalid = [job_id for job_id in ordered_ids if found[job_id] != STATUS_QUEUED]
        if invalid:
            raise ValueError(f"Job không còn ở trạng thái chờ: {invalid}.")
        base = con.execute(
            "SELECT COALESCE(MAX(priority), 0) FROM jobs WHERE status=?",
            (STATUS_QUEUED,),
        ).fetchone()[0]
        total = len(ordered_ids)
        for position, job_id in enumerate(ordered_ids):
            con.execute(
                "UPDATE jobs SET priority=? WHERE id=?",
                (base + total - position, job_id),
            )
    return ordered_ids


def retry_job(job_id):
    """Đưa 1 job 'failed' về 'queued' để worker thử lại — reset retries về 0 vì đây là
    lần thử mới do người dùng chủ động yêu cầu (thường sau khi đã sửa nguyên nhân gốc,
    vd. thiếu checkpoint), không phải tiếp tục đếm retry tự động cũ."""
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError(f"Không thấy job #{job_id}.")
        if row["status"] != STATUS_FAILED:
            raise ValueError(f"Job #{job_id} không ở trạng thái lỗi (hiện tại: {row['status']}).")
        updated = con.execute(
            "UPDATE jobs SET status='queued', retries=0, error=NULL, progress=NULL, "
            "started_at=NULL, finished_at=NULL WHERE id=? RETURNING *",
            (job_id,),
        ).fetchone()
        return dict(updated)


def get_job(job_id):
    with _connect() as con:
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(limit=200):
    with _connect() as con:
        rows = con.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def list_rendering_jobs():
    """Job(s) actually in progress right now — queried by status directly, not by
    recency, because list_jobs(limit=N)'s `ORDER BY id DESC` can push a long-running
    render out of the window once N+ newer 'queued' rows land from a big Excel batch
    (single GPU means the in-progress job is usually the OLDEST 'rendering'/'queued'
    row, not a recent one)."""
    with _connect() as con:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id", (STATUS_RENDERING,)
        ).fetchall()
        return [dict(r) for r in rows]


def list_done_jobs(limit=200):
    with _connect() as con:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status='done' AND output_path IS NOT NULL "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def stats_summary():
    """done/failed hôm nay/7 ngày/tháng này/năm nay + trend 14 ngày gần nhất — dùng để
    push lên dashboard fleet (xem doc_api/API_INTEGRATION.md). Dashboard tự cộng dồn
    qua mọi node nên đây chỉ cần đúng số liệu của MÁY NÀY."""
    def _count(con, where_extra, args=()):
        rows = con.execute(
            f"SELECT status, COUNT(*) c FROM jobs WHERE status IN ('done','failed') "
            f"AND finished_at IS NOT NULL {where_extra} GROUP BY status",
            args,
        ).fetchall()
        counts = {"done": 0, "failed": 0}
        for r in rows:
            counts[r["status"]] = r["c"]
        return counts

    with _connect() as con:
        today = _count(con, "AND date(finished_at) = date('now','localtime')")
        this_week = _count(con, "AND date(finished_at) >= date('now','localtime','-6 days')")
        this_month = _count(con, "AND strftime('%Y-%m', finished_at) = strftime('%Y-%m','now','localtime')")
        this_year = _count(con, "AND strftime('%Y', finished_at) = strftime('%Y','now','localtime')")
        trend_rows = con.execute(
            "SELECT date(finished_at) d, status, COUNT(*) c FROM jobs "
            "WHERE status IN ('done','failed') AND finished_at IS NOT NULL "
            "AND date(finished_at) >= date('now','localtime','-13 days') "
            "GROUP BY d, status"
        ).fetchall()

    by_date = {}
    for r in trend_rows:
        by_date.setdefault(r["d"], {"done": 0, "failed": 0})[r["status"]] = r["c"]
    today_date = datetime.now().date()
    daily_trend = []
    for i in range(13, -1, -1):
        d = today_date - timedelta(days=i)
        entry = by_date.get(d.isoformat(), {"done": 0, "failed": 0})
        daily_trend.append({"date": d.strftime("%d/%m"), "done": entry["done"], "failed": entry["failed"]})

    return {
        "today": today, "this_week": this_week, "this_month": this_month, "this_year": this_year,
        "daily_trend": daily_trend,
    }


def list_stale_done_jobs(older_than_days):
    """Job 'done' đã render xong quá `older_than_days` ngày (theo finished_at) và còn
    output_path — dùng để dọn video cũ khỏi ổ đĩa định kỳ (queue_worker.cleanup_old_renders)."""
    with _connect() as con:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status='done' AND output_path IS NOT NULL "
            "AND finished_at IS NOT NULL "
            "AND finished_at < datetime('now', 'localtime', ?)",
            (f"-{int(older_than_days)} days",),
        ).fetchall()
        return [dict(r) for r in rows]


def list_stale_upload_jobs(older_than_days):
    """Job đã kết thúc (done/failed/cancelled) quá `older_than_days` ngày (theo
    finished_at) — dùng để dọn file input đã upload khỏi ổ đĩa định kỳ
    (queue_worker.cleanup_old_uploads). failed/cancelled cũng tính vào đây: retry
    chỉ còn tự động khi job vẫn 'queued' (MAX_RETRIES đã dùng hết mới thành
    'failed' thật sự), nút Retry thủ công trên 1 job failed lâu ngày vẫn hoạt
    động nhưng sẽ báo lỗi thiếu file input nếu bấm sau khi hạn này đã qua."""
    with _connect() as con:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled') "
            "AND finished_at IS NOT NULL "
            "AND finished_at < datetime('now', 'localtime', ?)",
            (f"-{int(older_than_days)} days",),
        ).fetchall()
        return [dict(r) for r in rows]


def active_audio_paths():
    """audio_path của job còn 'queued'/'rendering' — file giọng chúng vẫn cần để render
    (queue_worker.cleanup_old_tts_audio không được xóa)."""
    with _connect() as con:
        rows = con.execute(
            "SELECT audio_path FROM jobs WHERE status IN ('queued','rendering') "
            "AND audio_path IS NOT NULL AND audio_path != ''"
        ).fetchall()
        return [r[0] for r in rows]


def clear_output_path(job_id):
    """Gỡ tham chiếu output_path sau khi file đã bị dọn khỏi đĩa — job vẫn giữ 'done',
    chỉ không còn trỏ tới file không còn tồn tại."""
    with _connect() as con:
        con.execute("UPDATE jobs SET output_path=NULL WHERE id=?", (job_id,))


def reset_stuck_jobs():
    """On worker startup, requeue jobs left in 'rendering' by a previous crash/restart."""
    with _connect() as con:
        cur = con.execute(
            "UPDATE jobs SET status='queued', started_at=NULL, progress=NULL WHERE status='rendering'"
        )
        return cur.rowcount


def worker_busy():
    """True nếu worker đang render 1 job trong queue (status='rendering').
    web_ui dùng để KHÔNG 'Render ngay' song song với worker (tránh tranh GPU)."""
    with _connect() as con:
        return con.execute(
            "SELECT 1 FROM jobs WHERE status='rendering' LIMIT 1"
        ).fetchone() is not None


def delete_job(job_id):
    """Xóa 1 job. TỪ CHỐI job đang 'rendering' (worker đang giữ nó).
    Trả về dict của hàng đã xóa (kèm đường dẫn file) để caller dọn file; None nếu không tìm thấy."""
    with _connect() as con:
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        if row["status"] == STATUS_RENDERING:
            raise ValueError(f"Job #{job_id} đang render — không thể xóa (chờ xong hoặc dừng worker).")
        con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        return dict(row)


def clear_jobs(status):
    """Xóa hàng loạt job theo trạng thái (không cho xóa 'rendering'). Trả về list các hàng đã xóa."""
    if status == STATUS_RENDERING:
        raise ValueError("Không thể xóa hàng loạt job đang render.")
    with _connect() as con:
        rows = con.execute("SELECT * FROM jobs WHERE status=?", (status,)).fetchall()
        con.execute("DELETE FROM jobs WHERE status=?", (status,))
        return [dict(r) for r in rows]


if __name__ == "__main__":
    init_db()
    print(f"Initialized {DB_PATH}")
