"""Tạo source người mẫu bằng Veo 3 (Google Flow): mẫu prompt, job, trình duyệt đăng nhập.

Job do veo_worker.py chạy; router này chỉ tạo/đọc/điều khiển job và phục vụ file (ảnh, clip, source).
"""
import json
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from veo_source import assemble, flow, jobs, prompts
from veo_source import db as vdb

router = APIRouter(prefix="/api/veo", tags=["veo"])

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "uploads" / "veo"

_db_ready = False


def _db():
    global _db_ready
    if not _db_ready:
        vdb.init_db()
        _db_ready = True
    return vdb


def _job_dir(job_id):
    return JOBS_DIR / str(job_id)


def _file_url(job_id, kind, name):
    return f"/api/veo/jobs/{job_id}/files/{kind}/{name}"


def _public(job):
    """Job cho giao diện: thêm đường dẫn file, bỏ đường dẫn tuyệt đối trên máy."""
    jid = job["id"]
    clips_dir = _job_dir(jid) / "clips"
    clips = [dict(c, url=_file_url(jid, "clip", c["file"])) for c in job["clips"] if (clips_dir / c["file"]).is_file()]
    out = job.get("output_path")
    return {
        "id": jid,
        "name": job["name"],
        "status": job["status"],
        "message": job.get("message"),
        "error": job.get("error"),
        "options": job["options"],
        "prompt": job["prompt"],
        "template_id": job.get("template_id"),
        "target_seconds": job["target_seconds"],
        "settings": job["settings"],
        "clips_needed": job["clips_needed"],
        "clips": clips,
        "policy_failures": job["policy_failures"],
        "generations": job["generations"],
        "image_url": _file_url(jid, "image", Path(job["image_path"]).name),
        "output_url": _file_url(jid, "source", "source.mp4") if out and Path(out).is_file() else None,
        "output_info": job.get("output_info") or None,
        "debug_url": _file_url(jid, "debug", job["debug"]) if job.get("debug") else None,
        "drive_link": job.get("drive_link"),
        "drive_error": job.get("drive_error"),
        "drive_pending": bool(job.get("drive_pending")),
        "drive_next_at": job.get("drive_next_at"),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }


def _get(job_id):
    job = _db().get_job(job_id)
    if not job:
        raise HTTPException(404, "Không tìm thấy job Veo.")
    return job


# ---------------------------------------------------------------- trạng thái & trình duyệt

def _playwright_ready():
    try:
        import importlib

        importlib.invalidate_caches()  # vừa được backend tự pip install (app_updater.ensure_requirements)
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _worker_running():
    try:
        pid = int((ROOT / ".veo_worker.lock").read_text().strip())
        return flow._pid_alive(pid)
    except (OSError, ValueError):
        return False


@router.get("/status")
def status():
    return {
        "browser": flow.browser_status(),
        "playwright": _playwright_ready(),
        "worker": _worker_running(),
        "flow_url": flow.FLOW_URL,
        "akali": _akali_status(),
        "defaults": {
            "target_seconds": 90,
            "aspect": "9:16",
            "model": "lite",
            "outputs": 2,
            "keep_seconds": round(assemble.KEEP_SECONDS, 3),
            "turn_min_seconds": assemble.TURN_MIN_SECONDS,
            "blend_frames": assemble.BLEND_FRAMES,
        },
    }


def _akali_status():
    """Nhận job Veo từ akali: công tắc + lý do máy chưa nhận được (None = lần claim sau nhận được)."""
    import akali_bridge

    try:
        reason = akali_bridge._veo_unavailable()
        if reason is None and not akali_bridge.bridge_enabled():
            reason = "máy chưa kết nối akali (tab akali)"
    except Exception as e:
        reason = f"không kiểm tra được: {e}"
    return {"enabled": akali_bridge.veo_enabled(), "reason": reason}


class AkaliIn(BaseModel):
    enabled: bool


@router.post("/akali")
def set_akali(body: AkaliIn):
    import akali_bridge

    akali_bridge.set_veo_enabled(body.enabled)
    return status()


@router.post("/browser/open")
def open_browser():
    """Mở cửa sổ Chrome của Veo ở trang Flow để người dùng tự đăng nhập Google."""
    try:
        flow.ensure_browser(visible=True)
    except flow.FlowError as e:
        raise HTTPException(422, str(e)) from None
    return status()


@router.post("/browser/check")
def check_browser():
    if not _playwright_ready():
        raise HTTPException(409, "Máy chưa cài Playwright — app đang tự cài thư viện điều khiển Chrome, chờ vài phút rồi thử lại.")
    try:
        if flow.check_login() and not _db().any_active():
            flow.go_background()  # đăng nhập xong: đóng cửa sổ, Chrome chạy nền (ẩn) cho các job
    except flow.FlowError as e:
        raise HTTPException(422, str(e)) from None
    except Exception as e:
        raise HTTPException(502, f"Không kiểm tra được Flow: {e}") from None
    return status()


@router.post("/browser/close")
def close_browser():
    if _db().any_active():
        raise HTTPException(409, "Đang có job Veo chạy — chờ xong hoặc huỷ trước khi đóng trình duyệt.")
    flow.stop_browser()
    return status()


# ---------------------------------------------------------------- mẫu prompt

class PromptIn(BaseModel):
    id: Optional[int] = None
    name: str
    body: str
    is_default: bool = False


class PreviewIn(BaseModel):
    template_id: Optional[int] = None
    body: Optional[str] = None
    options: dict = {}


@router.get("/prompts")
def list_prompts():
    return {"prompts": _db().list_prompts(), "placeholders": [
        {"key": "{Nguoi}", "note": "Cô / Anh (theo giới tính)"},
        {"key": "{nguoi}", "note": "cô / anh (viết thường)"},
        {"key": "{doan_tay}", "note": "Đoạn mô tả tay — tự đổi sang cầm sản phẩm khi bật Cầm sản phẩm"},
        {"key": "{doan_cu_chi}", "note": "Cử chỉ giới thiệu bán hàng tự nhiên — tự đổi sang cầm sản phẩm khi bật "
                                         "Cầm sản phẩm"},
        {"key": "{doan_tu_the}", "note": "Câu tư thế đứng / ngồi"},
    ], "policy_notes": list(prompts.POLICY_NOTES)}


@router.post("/prompts")
def save_prompt(body: PromptIn):
    name, text = body.name.strip(), body.body.strip()
    if not name or not text:
        raise HTTPException(422, "Mẫu prompt cần có tên và nội dung.")
    if body.id and not _db().get_prompt(body.id):
        raise HTTPException(404, "Không tìm thấy mẫu prompt.")
    return _db().save_prompt(name, text, prompt_id=body.id, is_default=body.is_default)


@router.delete("/prompts/{prompt_id}")
def delete_prompt(prompt_id: int):
    if not _db().delete_prompt(prompt_id):
        raise HTTPException(409, "Phải giữ lại ít nhất một mẫu prompt.")
    return {"ok": True}


def _template_body(template_id, body):
    _db()
    try:
        return jobs.template_body(template_id, body)
    except jobs.JobError as e:
        raise HTTPException(e.status, str(e)) from None


@router.post("/prompt/preview")
def preview_prompt(body: PreviewIn):
    """Prompt dựng từ mẫu + tuỳ chọn, và bản thực gửi lên Flow ở lượt đầu (có câu chính sách nếu nhạy cảm)."""
    text = prompts.base_prompt(_template_body(body.template_id, body.body), body.options)
    return {"prompt": text, "first_send": prompts.final_prompt(text, prompts.policy_level_for(body.options))}


# ---------------------------------------------------------------- job

_clean_name = jobs.clean_name


@router.post("/jobs", status_code=201)
async def create_job(
    image: UploadFile,
    name: str = Form(""),
    target_seconds: float = Form(90),
    options: str = Form("{}"),
    prompt: str = Form(""),
    template_id: Optional[int] = Form(None),
    aspect: str = Form("9:16"),
    model: str = Form("lite"),
    final_model: str = Form(""),
    reset_every: int = Form(0),
    outputs: int = Form(2),
    keep_seconds: float = Form(assemble.KEEP_SECONDS),
    blend_frames: int = Form(assemble.BLEND_FRAMES),
    turn_min_seconds: float = Form(assemble.TURN_MIN_SECONDS),
    mode: str = Form("continuation"),
    interpolate: bool = Form(False),
    clean_logo: bool = Form(False),
    regen_frames: bool = Form(False),
    seam_agent: bool = Form(True),
    lite_only: bool = Form(False),
    agent_cuts: bool = Form(False),
):
    try:
        opts = json.loads(options or "{}")
    except ValueError:
        raise HTTPException(422, "Tuỳ chọn prompt không hợp lệ.") from None
    data = await image.read()
    _db()
    try:
        job = jobs.create(JOBS_DIR, data, Path(image.filename or "").suffix, name=name,
                          stem=Path(image.filename or "anh").stem, target_seconds=target_seconds, options=opts,
                          prompt=prompt, template_id=template_id, aspect=aspect, model=model,
                          final_model=final_model, reset_every=reset_every, outputs=outputs,
                          keep_seconds=keep_seconds, blend_frames=blend_frames, turn_min_seconds=turn_min_seconds,
                          mode=mode, interpolate=interpolate, clean_logo=clean_logo, regen_frames=regen_frames,
                          seam_agent=seam_agent, lite_only=lite_only, agent_cuts=agent_cuts)
    except jobs.JobError as e:
        raise HTTPException(e.status, str(e)) from None
    return _public(_get(job["id"]))


@router.get("/jobs")
def list_jobs():
    return {"jobs": [_public(j) for j in _db().list_jobs()]}


@router.get("/jobs/{job_id}")
def get_job(job_id: int):
    return _public(_get(job_id))


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: int):
    job = _get(job_id)
    if job["status"] in ("done", "failed", "cancelled"):
        raise HTTPException(409, "Job đã kết thúc.")
    return _public(_db().request_cancel(job_id))


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: int):
    """Chạy lại job lỗi/đã huỷ: giữ clip đã tải, chỉ tạo phần còn thiếu."""
    job = _get(job_id)
    if job["status"] not in ("failed", "cancelled", "done"):
        raise HTTPException(409, "Job đang chạy hoặc đang chờ.")
    _db().update(job_id, policy_failures=0)
    return _public(_db().requeue(job_id))


class MoreIn(BaseModel):
    count: int = 2


@router.post("/jobs/{job_id}/more")
def more_clips(job_id: int, body: MoreIn):
    """Tạo thêm clip cho job đã xong (ví dụ bỏ bớt clip xấu mà còn thiếu)."""
    job = _get(job_id)
    if job["status"] not in ("done", "failed", "cancelled"):
        raise HTTPException(409, "Job đang chạy hoặc đang chờ.")
    if not 1 <= body.count <= 20:
        raise HTTPException(422, "Số clip thêm phải từ 1 đến 20.")
    # Đếm clip đang dùng (clip lỗi đã bị tự loại / người dùng bỏ chọn không tính) — worker tạo tới khi đủ.
    have = len([c for c in job["clips"] if c.get("use", True) and (_job_dir(job_id) / "clips" / c["file"]).is_file()])
    _db().update(job_id, clips_needed=have + body.count, policy_failures=0)
    return _public(_db().requeue(job_id, message=f"Chờ tạo thêm {body.count} clip"))


class AssembleIn(BaseModel):
    use: list[str]
    target_seconds: Optional[float] = None
    keep_seconds: Optional[float] = None
    blend_frames: Optional[int] = None
    turn_min_seconds: Optional[float] = None
    interpolate: Optional[bool] = None
    clean_logo: Optional[bool] = None


def _check_turn_min(value):
    try:
        jobs.check_turn_min(value)
    except jobs.JobError as e:
        raise HTTPException(e.status, str(e)) from None


@router.post("/jobs/{job_id}/assemble")
def reassemble(job_id: int, body: AssembleIn):
    """Ghép lại với các clip được chọn (bỏ clip xấu), có thể đổi thời lượng / cách cắt."""
    job = _get(job_id)
    if job["status"] not in ("done", "failed", "cancelled"):
        raise HTTPException(409, "Job đang chạy hoặc đang chờ.")
    files = {c["file"] for c in job["clips"]}
    use = set(body.use)
    if not use or not use <= files:
        raise HTTPException(422, "Chọn ít nhất một clip của job này để ghép.")
    settings = dict(job["settings"])
    settings["interpolate"] = False  # đã bỏ nội suy 30 FPS: ghép lại job cũ cũng xuất 24 FPS
    if body.clean_logo is not None:
        settings["clean_logo"] = body.clean_logo
    if body.keep_seconds is not None:
        if not 3 <= body.keep_seconds <= 8:
            raise HTTPException(422, "Giữ mỗi clip phải từ 3 đến 8 giây.")
        settings["keep_seconds"] = body.keep_seconds
    if body.blend_frames is not None:
        if not 0 <= body.blend_frames <= 12:
            raise HTTPException(422, "Số khung hoà trộn ở mối nối phải từ 0 đến 12.")
        settings["blend_frames"] = body.blend_frames
    if body.turn_min_seconds is not None:
        _check_turn_min(body.turn_min_seconds)
        settings["turn_min_seconds"] = body.turn_min_seconds
    fields = {"clips": [dict(c, use=c["file"] in use) for c in job["clips"]], "settings": settings}
    if body.target_seconds is not None:
        if not jobs.MIN_SECONDS <= body.target_seconds <= jobs.MAX_SECONDS:
            raise HTTPException(422, f"Thời lượng source phải trong khoảng {jobs.MIN_SECONDS}–{jobs.MAX_SECONDS} giây.")
        fields["target_seconds"] = body.target_seconds
    _db().update(job_id, **fields)
    return _public(_db().requeue(job_id, status="reassemble", message="Chờ ghép lại"))


@router.post("/jobs/{job_id}/drive")
def push_to_drive(job_id: int):
    """Đưa source vào hàng chờ đẩy Drive (job xong trước khi có tính năng này, hoặc đã bỏ đẩy vì lỗi)."""
    from datetime import datetime

    import google_drive_upload as gdrive

    job = _get(job_id)
    out = job.get("output_path")
    if job["status"] != "done" or not out or not Path(out).is_file():
        raise HTTPException(409, "Job chưa có source để đẩy lên Drive.")
    if not gdrive.drive_enabled():
        raise HTTPException(409, "Máy chưa bật đẩy Google Drive (bật ở trang Google Drive).")
    _db().update(job_id, **vdb.drive_queue_fields(datetime.now().strftime("%d-%m-%Y")))
    return _public(_get(job_id))


@router.delete("/jobs/{job_id}")
def delete_job(job_id: int):
    job = _get(job_id)
    if job["status"] in vdb.ACTIVE:
        raise HTTPException(409, "Job đang chạy — huỷ trước rồi xoá.")
    _db().delete_job(job_id)
    shutil.rmtree(_job_dir(job_id), ignore_errors=True)
    return {"ok": True}


_KINDS = {"image": "", "clip": "clips", "source": "", "debug": "debug"}


@router.get("/jobs/{job_id}/files/{kind}/{name}")
def job_file(job_id: int, kind: str, name: str):
    if kind not in _KINDS or not re.fullmatch(r"[\w.-]+", name) or name.startswith("."):
        raise HTTPException(404, "Không có file này.")
    job = _get(job_id)
    if kind == "image" and name != Path(job["image_path"]).name:
        raise HTTPException(404, "Không có file này.")
    if kind == "source" and name != "source.mp4":
        raise HTTPException(404, "Không có file này.")
    path = _job_dir(job_id) / _KINDS[kind] / name
    if not path.is_file():
        raise HTTPException(404, "Không có file này.")
    if kind == "source":
        stamp = time.strftime("%Y%m%d", time.localtime(path.stat().st_mtime))
        fname = f"{_clean_name(job['name'], 'source')}_{stamp}.mp4"
        return FileResponse(path, media_type="video/mp4", filename=fname)
    return FileResponse(path)
