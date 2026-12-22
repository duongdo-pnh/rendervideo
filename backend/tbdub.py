"""TBDub lip-sync engine endpoints (key "tbdub"): availability and its automatic install.

Jobs use the normal lip-sync endpoints (POST /api/jobs, /api/excel) with engine="tbdub"; this router only reports
whether the engine can run here and lets the UI follow / retry install/setup_tbdub.sh (tbdub_setup).
"""
from fastapi import APIRouter, HTTPException

from tbdub_engine import adapter as tbdub_adapter
from tbdub_engine import installer as tbdub_setup

from .models import TbdubInfo, Wan2InstallStatus

router = APIRouter(prefix="/api/engines/tbdub", tags=["tbdub"])


@router.get("", response_model=TbdubInfo)
def info():
    reason, missing = tbdub_adapter.unavailable_reason()
    return TbdubInfo(supported=tbdub_setup.gpu_supported(), available=reason is None, reason=reason,
                     missing=missing, install=Wan2InstallStatus(**tbdub_setup.status()))


@router.post("/install", response_model=Wan2InstallStatus)
def install():
    """(Re)start the background install; it also starts by itself at app start."""
    if tbdub_setup.running():
        return Wan2InstallStatus(**tbdub_setup.status())
    if tbdub_setup.installed():
        raise HTTPException(409, "TBDub đã được cài đầy đủ.")
    code, reason = tbdub_setup.preflight()
    if code != 0:
        raise HTTPException(422, reason)
    tbdub_setup.PAUSED.unlink(missing_ok=True)  # installing by hand lifts a pause of the automatic install
    return Wan2InstallStatus(**tbdub_setup.start())
