"""Tạo job Veo — dùng chung cho giao diện (backend/veo.py) và bridge akali (akali_bridge.py, engine `veo`).

Lỗi tham số: JobError (thông báo tiếng Việt cho người dùng / akali), `status` = mã HTTP tương ứng.
"""
import math
import re
import shutil
import uuid
from pathlib import Path

from . import assemble, continuation, prompts
from . import db as vdb

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ASPECTS = ("9:16", "16:9")
# lite = Veo 3.1 Lite, omni = Omni 1.2 Flash (Flow); fast/quality cho gói có Veo Fast/Quality.
MODELS = ("lite", "fast", "quality", "omni")
# Job mới chỉ còn nối tiếp bằng MediaPipe. Các cách ghép cũ (original/reverse/hybrid) giữ trong worker để job đã tạo
# bằng chúng vẫn xem và ghép lại được.
MODES = ("continuation", "pool", "loop")  # loop: mỗi clip Omni bắt đầu và kết thúc đúng ảnh gốc  # pool: mọi clip từ ảnh gốc, ghép đoạn giống nhau không theo thứ tự (veo_source.pool)
POOL_CLIP_SECONDS = 6.0
LOOP_CLIP_SECONDS = 7.9  # vòng Omni: cả clip 8 s (khung cuối = ảnh gốc), chỗ nối chỉ vài khung  # ước tính mỗi clip của chế độ ghép đoạn góp chừng này giây dùng được
MIN_SECONDS, MAX_SECONDS = 10, 600


class JobError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def clean_name(value, fallback):
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", value or "").strip()
    return (name or fallback)[:120]


def template_body(template_id, body=None):
    if body:
        return body
    tpl = vdb.get_prompt(template_id) if template_id else vdb.default_prompt()
    if not tpl:
        raise JobError("Không tìm thấy mẫu prompt.", status=404)
    return tpl["body"]


def check_turn_min(value):
    """0 = cắt cứng ở keep_seconds (7:19 như CapCut); 3–8 = tự chọn điểm quay đầu chậm nhất từ giây đó."""
    if not (value == 0 or 3 <= value <= 8):
        raise JobError("Điểm quay đầu sớm nhất phải là 0 (cắt cứng) hoặc từ 3 đến 8 giây.")


def check_seconds(value):
    if not MIN_SECONDS <= value <= MAX_SECONDS:
        raise JobError(f"Thời lượng source phải trong khoảng {MIN_SECONDS}–{MAX_SECONDS} giây.")


def create(jobs_dir, data, ext, *, name="", stem="anh", target_seconds=90, options=None, prompt="",
           template_id=None, aspect="9:16", model="lite", final_model="", reset_every=0, outputs=2,
           keep_seconds=assemble.KEEP_SECONDS, blend_frames=assemble.BLEND_FRAMES,
           turn_min_seconds=assemble.TURN_MIN_SECONDS, mode="continuation", interpolate=False, clean_logo=False,
           regen_frames=False, seam_agent=True, lite_only=False, agent_cuts=False, drive_folder=None):
    """Kiểm tham số, lưu ảnh vào `jobs_dir/<id>/input<ext>` và tạo job chờ worker. Trả về job (dict).
    drive_folder: thư mục con trên Drive cho source (job akali: `veo__job<id>`); None = thư mục ngày lúc xong."""
    ext = (ext or "").lower()
    if ext not in IMAGE_EXTS:
        raise JobError(f"Ảnh: định dạng không hỗ trợ ({', '.join(sorted(IMAGE_EXTS))}).")
    check_seconds(target_seconds)
    if mode not in MODES:
        raise JobError("Cách ghép: continuation (nối tiếp), loop (vòng Omni) hoặc pool (ghép đoạn từ ảnh gốc).")
    if mode == "hybrid":
        turn_min_seconds, keep_seconds = 4.0, 8.0
    if aspect not in ASPECTS:
        raise JobError("Tỉ lệ khung chỉ nhận 9:16 hoặc 16:9.")
    if model not in MODELS or (final_model and final_model not in MODELS):
        raise JobError(f"Model chỉ nhận: {', '.join(MODELS)}.")
    if not 1 <= outputs <= 4:
        raise JobError("Số video mỗi lượt phải từ 1 đến 4.")
    if mode == "continuation":
        outputs = 1
    if reset_every and not 2 <= reset_every <= 10:
        raise JobError("Quay về ảnh gốc: cứ 2 đến 10 clip một lần (0 = tắt).")
    if not 3 <= keep_seconds <= 8:
        raise JobError("Giữ mỗi clip phải từ 3 đến 8 giây.")
    if not 0 <= blend_frames <= 12:
        raise JobError("Số khung hoà trộn ở mối nối phải từ 0 đến 12.")
    check_turn_min(turn_min_seconds)
    opts = prompts.options_from(options)
    text = (prompt or "").strip() or prompts.base_prompt(template_body(template_id), opts)
    if len(text) > 5000:
        raise JobError("Prompt quá dài (tối đa 5000 ký tự).")
    if not data:
        raise JobError("Ảnh rỗng.")

    if mode == "loop" and model == "lite":
        model = "omni"  # vòng Omni cần model bám khung "Kết thúc"; Veo 3.1 Lite bỏ qua khung đó
    settings = {"aspect": aspect, "model": model, "outputs": outputs, "keep_seconds": keep_seconds,
                "blend_frames": blend_frames, "turn_min_seconds": turn_min_seconds}
    # Không nội suy 24 -> 30 FPS: 4/5 khung xuất là khung nội suy (trộn hai khung), mờ hơn khung Veo thật. `interpolate`
    # giữ trong chữ ký cho lời gọi cũ, bỏ qua.
    settings.update(mode=mode, interpolate=False, clean_logo=clean_logo)
    if mode == "continuation" and regen_frames:
        settings["regen_frames"] = True  # sửa ảnh nối bằng Nano Banana trước mỗi clip nối tiếp
    if mode == "continuation" and agent_cuts and seam_agent:
        settings["agent_cuts"] = True  # thử nghiệm: agent agy quyết định hết chỗ cắt, máy không chấm điểm
    if mode in ("continuation", "loop", "pool") and not seam_agent:
        settings["seam_agent"] = False  # không hỏi agent Antigravity (ảnh nối, động tác, chỗ nối)
    if mode == "continuation" and reset_every:
        settings["reset_every"] = reset_every
    # Toàn bộ Lite (không Omni): chỗ cần quay về ảnh gốc thì cắt clip ở khung gần ảnh gốc nhất và bắt đầu clip Lite
    # mới từ ảnh gốc (nối bằng nội suy) thay vì clip Omni bám khung "Kết thúc".
    if mode == "continuation" and lite_only and model == "lite":
        settings["lite_only"] = True
        final_model = model
    # Clip quay về ảnh gốc (cứ N clip, hoặc khi mặt trôi xa / ảnh nối hỏng mặt — cả khi tắt chu kỳ) phải bám khung
    # "Kết thúc": Veo 3.1 Lite bỏ qua khung này, Omni thì không.
    if mode == "continuation" and not settings.get("lite_only") and (not final_model or final_model == "lite"):
        final_model = "omni" if final_model or model == "lite" or reset_every else model
    if mode == "continuation" and final_model != model:
        settings["final_model"] = final_model
    # Tạo đủ clip cho cả thời lượng (VEO_SOURCE_MAX_SECONDS > 0 thì giới hạn source và lặp lại khi ghép).
    source = assemble.source_seconds(target_seconds)
    if mode == "hybrid":
        # Bắt đầu từ số tối thiểu, tăng dần theo thời lượng thực đã phân tích.
        needed = assemble.pairs_needed(source, 8, 24.0, blend_frames)
    elif mode == "continuation":
        needed = math.ceil((source * 24 - 1) / 191)
    elif mode == "pool":
        needed = math.ceil(source / POOL_CLIP_SECONDS)
    elif mode == "loop":
        needed = math.ceil(source / LOOP_CLIP_SECONDS)
    elif mode == "original":
        needed = math.ceil(source / continuation.ANCHOR_CLIP_SECONDS)
    else:
        needed = assemble.pairs_needed(source, keep_seconds, 24.0, blend_frames, turn_min_seconds)

    jobs_dir = Path(jobs_dir)
    staging = jobs_dir / f".new-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    img_name = f"input{ext}"
    (staging / img_name).write_bytes(data)
    job = vdb.create_job(clean_name(name, stem), staging / img_name, opts, text, template_id, target_seconds,
                         settings, needed)
    final = jobs_dir / str(job["id"])
    if final.exists():
        shutil.rmtree(final, ignore_errors=True)  # thư mục sót lại của một job cũ cùng số (DB bị xoá)
    staging.rename(final)
    vdb.update(job["id"], image_path=str(final / img_name),
               **({"drive_folder": str(drive_folder)} if drive_folder else {}))
    return vdb.get_job(job["id"])
