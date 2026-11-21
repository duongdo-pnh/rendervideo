"""Tab Cài đặt > Cập nhật: trạng thái tự cập nhật (app_updater.py), bật/tắt tự động, kiểm tra và
cập nhật ngay. Backend chỉ ghi yêu cầu (file .update-request / APP_AUTO_UPDATE trong .env);
app_updater.py — tiến trình nền riêng — mới là thứ tải và cài."""
from fastapi import APIRouter, HTTPException

import app_updater

from .models import UpdateSettings, UpdateStatus

router = APIRouter(prefix="/api/update", tags=["update"])


def _status():
    return UpdateStatus(**app_updater.status())


@router.get("", response_model=UpdateStatus)
def update_status():
    return _status()


@router.post("/settings", response_model=UpdateStatus)
def update_settings(body: UpdateSettings):
    app_updater.set_auto(body.auto)
    return _status()


def _request(action):
    ok, reason = app_updater.enabled()
    if not ok:
        raise HTTPException(409, f"Máy này không tự cập nhật: {reason}")
    if not app_updater.updater_running():
        raise HTTPException(409, "Tiến trình cập nhật chưa chạy — mở lại app hoặc khởi động lại máy.")
    app_updater.request(action)
    return _status()


@router.post("/check", response_model=UpdateStatus)
def check_now():
    return _request("check")


@router.post("/install", response_model=UpdateStatus)
def install_now():
    st = app_updater.status()
    if st["state"] in ("downloading", "waiting", "applying"):
        return _status()
    return _request("install")
