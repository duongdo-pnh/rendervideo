"""Tạo source người mẫu bằng Veo 3 (Google Flow): mẫu prompt, job, trình duyệt đăng nhập.

Job do veo_worker.py chạy; router này chỉ tạo/đọc/điều khiển job và phục vụ file (ảnh, clip, source).
"""
import json
import math
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from veo_source import assemble, continuation, flow, prompts
from veo_source import db as vdb

router = APIRouter(prefix="/api/veo", tags=["veo"])

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "uploads" / "veo"
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ASPECTS = ("9:16", "16:9")
# lite = Veo 3.1 Lite, omni = Omni 1.2 Flash (Flow); fast/quality cho gói có Veo Fast/Quality.
MODELS = ("lite", "fast", "quality", "omni")
MIN_SECONDS, MAX_SECONDS = 10, 600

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
        raise HTTPException(409, "Máy chưa cài Playwright — chờ app cập nhật xong thư viện rồi thử lại.")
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
    if body:
        return body
    tpl = _db().get_prompt(template_id) if template_id else _db().default_prompt()
    if not tpl:
        raise HTTPException(404, "Không tìm thấy mẫu prompt.")
    return tpl["body"]


@router.post("/prompt/preview")
def preview_prompt(body: PreviewIn):
    """Prompt dựng từ mẫu + tuỳ chọn, và bản thực gửi lên Flow ở lượt đầu (có câu chính sách nếu nhạy cảm)."""
    text = prompts.base_prompt(_template_body(body.template_id, body.body), body.options)
    return {"prompt": text, "first_send": prompts.final_prompt(text, prompts.policy_level_for(body.options))}


# ---------------------------------------------------------------- job

def _clean_name(value, fallback):
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", value or "").strip()
    return (name or fallback)[:120]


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
    outputs: int = Form(2),
    keep_seconds: float = Form(assemble.KEEP_SECONDS),
    blend_frames: int = Form(assemble.BLEND_FRAMES),
    turn_min_seconds: float = Form(assemble.TURN_MIN_SECONDS),
    mode: str = Form("reverse"),
    interpolate: bool = Form(False),
    clean_logo: bool = Form(False),
):
    ext = Path(image.filename or "").suffix.lower()
    if ext not in _IMAGE_EXTS:
        raise HTTPException(422, f"Ảnh: định dạng không hỗ trợ ({', '.join(sorted(_IMAGE_EXTS))}).")
    if not MIN_SECONDS <= target_seconds <= MAX_SECONDS:
        raise HTTPException(422, f"Thời lượng source phải trong khoảng {MIN_SECONDS}–{MAX_SECONDS} giây.")
    if mode not in ("original", "reverse", "continuation", "hybrid"):
        raise HTTPException(422, "Chế độ ghép không hợp lệ.")
    if mode == "hybrid":
        turn_min_seconds, keep_seconds = 4.0, 8.0
    if aspect not in ASPECTS:
        raise HTTPException(422, "Tỉ lệ khung chỉ nhận 9:16 hoặc 16:9.")
    if model not in MODELS or (final_model and final_model not in MODELS):
        raise HTTPException(422, f"Model chỉ nhận: {', '.join(MODELS)}.")
    if not 1 <= outputs <= 4:
        raise HTTPException(422, "Số video mỗi lượt phải từ 1 đến 4.")
    if mode == "continuation":
        outputs = 1
    if not 3 <= keep_seconds <= 8:
        raise HTTPException(422, "Giữ mỗi clip phải từ 3 đến 8 giây.")
    if not 0 <= blend_frames <= 12:
        raise HTTPException(422, "Số khung hoà trộn ở mối nối phải từ 0 đến 12.")
    _check_turn_min(turn_min_seconds)
    try:
        opts = prompts.options_from(json.loads(options or "{}"))
    except ValueError:
        raise HTTPException(422, "Tuỳ chọn prompt không hợp lệ.") from None
    text = prompt.strip() or prompts.base_prompt(_template_body(template_id, None), opts)
    if len(text) > 5000:
        raise HTTPException(422, "Prompt quá dài (tối đa 5000 ký tự).")

    data = await image.read()
    if not data:
        raise HTTPException(422, "Ảnh rỗng.")
    stem = Path(image.filename or "anh").stem
    settings = {"aspect": aspect, "model": model, "outputs": outputs, "keep_seconds": keep_seconds,
                "blend_frames": blend_frames, "turn_min_seconds": turn_min_seconds}
    settings.update(mode=mode, interpolate=interpolate, clean_logo=clean_logo)
    if mode == "continuation" and final_model and final_model != model:
        settings["final_model"] = final_model
    # Veo chỉ tạo source tối đa assemble.SOURCE_MAX_SECONDS (60 s); video dài hơn thì lặp source khi ghép.
    source = assemble.source_seconds(target_seconds)
    if mode == "hybrid":
        # Bắt đầu từ số tối thiểu, tăng dần theo thời lượng thực đã phân tích.
        needed = assemble.pairs_needed(source, 8, 24.0, blend_frames)
    elif mode == "continuation":
        needed = math.ceil((source * 24 - 1) / 191)
    elif mode == "original":
        needed = math.ceil(source / continuation.ANCHOR_CLIP_SECONDS)
    else:
        needed = assemble.pairs_needed(source, keep_seconds, 24.0, blend_frames, turn_min_seconds)
    staging = JOBS_DIR / f".new-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    img_name = f"input{ext}"
    (staging / img_name).write_bytes(data)
    job = _db().create_job(_clean_name(name, stem), staging / img_name, opts, text, template_id, target_seconds,
                           settings, needed)
    final = _job_dir(job["id"])
    if final.exists():
        shutil.rmtree(final, ignore_errors=True)  # thư mục sót lại của một job cũ cùng số (DB bị xoá)
    staging.rename(final)
    _db().update(job["id"], image_path=str(final / img_name))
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
    """0 = cắt cứng ở keep_seconds (7:19 như CapCut); 3–8 = tự chọn điểm quay đầu chậm nhất từ giây đó."""
    if not (value == 0 or 3 <= value <= 8):
        raise HTTPException(422, "Điểm quay đầu sớm nhất phải là 0 (cắt cứng) hoặc từ 3 đến 8 giây.")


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
    for key in ("interpolate", "clean_logo"):
        if getattr(body, key) is not None:
            settings[key] = getattr(body, key)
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
        if not MIN_SECONDS <= body.target_seconds <= MAX_SECONDS:
            raise HTTPException(422, f"Thời lượng source phải trong khoảng {MIN_SECONDS}–{MAX_SECONDS} giây.")
        fields["target_seconds"] = body.target_seconds
    _db().update(job_id, **fields)
    return _public(_db().requeue(job_id, status="reassemble", message="Chờ ghép lại"))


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
