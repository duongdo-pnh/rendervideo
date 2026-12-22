"""Character-animation engine endpoints (key "wan2"): availability, the resident render server,
saved clean plates.

Job creation is POST /api/jobs/animate (backend/jobs.py); this router is everything around it.
The engine is FireRed (clean plate) + Wan-Animate-2 on ComfyUI, run by wan2_render_server in
engines/Wan2/.venv. Nothing here imports wan2's heavy modules, only wan2_adapter (paths, socket client) and wan2.plate_key (stdlib only).
"""
import io
import json
import re
from datetime import datetime
from pathlib import Path

import numpy as np
from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageOps

from core import database as db
from wan2 import adapter as wan2_adapter
from wan2 import installer as wan2_setup
from wan2 import plate_key

from .models import (
    DeletedJobsResponse, Wan2Defaults, Wan2Info, Wan2InstallStatus, Wan2Plate, Wan2PlateLookup, Wan2Preset,
    Wan2ServerStatus, Wan2StopResponse,
)

router = APIRouter(prefix="/api/engines/wan2", tags=["wan2"])

# Only Wan-Animate-2 at 6 steps (WanAnimate2Cache int4) is validated, so the UI offers one preset; the
# other db.WAN2_PRESETS keys stay accepted (old jobs, akali) and map to the same steps in the server.
# ~600 s / 10 s measured on the RTX 3090, plus FireRed (~8.5 min) the first time an image is used.
PRESETS = [
    Wan2Preset(key="natural", label="Wan-Animate-2", steps=6, seconds_per_10s=600,
                note="FireRed nền sạch + Wan-Animate-2; ~7–12 phút / 10 s trên RTX 3090"),
]
_PLATE_ID = re.compile(r"^[0-9a-f]{32}$")


def unavailable_reason():
    """Why the engine cannot run on this machine (None = it can), and the missing files."""
    return wan2_adapter.unavailable_reason()


@router.get("", response_model=Wan2Info)
def info():
    reason, missing = unavailable_reason()
    return Wan2Info(
        supported=wan2_setup.gpu_supported(), available=reason is None, reason=reason, missing=missing,
        plate_available=wan2_adapter.plate_available(), presets=PRESETS,
        defaults=Wan2Defaults(preset=db.WAN2_DEFAULT_PRESET, seed=db.WAN2_DEFAULT_SEED,
                               keep_background=True, auto_background=True, sharp_hands=True,
                               face_lock=True),
        install=Wan2InstallStatus(**wan2_setup.status()),
    )


@router.post("/install", response_model=Wan2InstallStatus)
def install():
    """(Re)start the background install (install/setup_wan2.sh); it also starts by itself at app start."""
    if wan2_setup.running():
        return Wan2InstallStatus(**wan2_setup.status())
    if wan2_setup.installed():
        raise HTTPException(409, "Wan2 đã được cài đầy đủ.")
    code, reason = wan2_setup.preflight()
    if code != 0:
        raise HTTPException(422, reason)
    return Wan2InstallStatus(**wan2_setup.start())


@router.get("/server", response_model=Wan2ServerStatus)
def server():
    status = wan2_adapter.server_status()
    if status is None:
        return Wan2ServerStatus(running=False)
    return Wan2ServerStatus(running=True, **{k: status.get(k) for k in (
        "loaded", "busy", "job_id", "vram_mb", "gpu_free_mb", "gpu_total_mb")})


@router.post("/server/stop", response_model=Wan2StopResponse)
def stop_server():
    status = wan2_adapter.server_status()
    if status and status.get("busy"):
        raise HTTPException(409, f"Server đang render job #{status.get('job_id')} — huỷ job trước.")
    if not wan2_adapter.stop_server():
        raise HTTPException(409, "Đang có job Wan2 chạy — huỷ job trước.")
    return Wan2StopResponse(stopped=True, message="Đã tắt server Wan-Animate-2 (ComfyUI); model vẫn giữ trên ổ đĩa.")


def _plate_path(plate_id, suffix=".png"):
    if not _PLATE_ID.match(plate_id):
        raise HTTPException(404, "Không tìm thấy nền này.")
    return wan2_adapter.PLATE_DIR / f"{plate_id}{suffix}"


def _meta(plate_id):
    try:
        return json.loads(_plate_path(plate_id, ".json").read_text())
    except (OSError, ValueError):
        return {}


@router.get("/plates", response_model=list[Wan2Plate])
def list_plates():
    plates = []
    for path in wan2_adapter.PLATE_DIR.glob("*.png") if wan2_adapter.PLATE_DIR.is_dir() else []:
        if not _PLATE_ID.match(path.stem):
            continue
        meta = _meta(path.stem)
        fallback = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        plates.append(Wan2Plate(
            id=path.stem, source_name=meta.get("source_name"),
            created_at=meta.get("created_at") or fallback, last_used=meta.get("last_used") or fallback,
            size_kb=round(path.stat().st_size / 1024),
            has_source=_plate_path(path.stem, "_source.jpg").is_file(),
        ))
    plates.sort(key=lambda p: p.last_used or "", reverse=True)
    return plates


@router.get("/plates/{plate_id}/image")
def plate_image(plate_id: str, kind: str = "plate"):
    path = _plate_path(plate_id, "_source.jpg" if kind == "source" else ".png")
    if not path.is_file():
        raise HTTPException(404, "Không có ảnh này.")
    return FileResponse(path, media_type="image/jpeg" if kind == "source" else "image/png")


@router.delete("/plates/{plate_id}", response_model=DeletedJobsResponse)
def delete_plate(plate_id: str):
    paths = [_plate_path(plate_id, s) for s in (".png", "_source.jpg", ".json")]
    if not paths[0].is_file():
        raise HTTPException(404, "Không tìm thấy nền này.")
    for p in paths:
        p.unlink(missing_ok=True)
    return DeletedJobsResponse(deleted=1, message="Đã xoá nền đã lưu. Lần sau dùng ảnh này sẽ vẽ lại (~8–9 phút).")


def fitted_reference_key(image_bytes):
    """plate_key of an uploaded image, fitted exactly as wan2_render_server does."""
    try:
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        raise HTTPException(422, "Không đọc được ảnh nhân vật.") from None
    fitted = np.asarray(ImageOps.fit(image, (plate_key.RENDER_W, plate_key.RENDER_H), Image.LANCZOS))
    return plate_key.cache_key(fitted.tobytes())


@router.post("/plates/lookup", response_model=Wan2PlateLookup)
async def lookup_plate(image: UploadFile):
    """Whether this character image already has a saved clean background (no FireRed wait)."""
    key = fitted_reference_key(await image.read())
    return Wan2PlateLookup(id=key, cached=Path(_plate_path(key)).is_file())
