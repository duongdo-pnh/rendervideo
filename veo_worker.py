"""Daemon tạo source Veo 3: lấy job trong veo_jobs, tạo clip trên Google Flow rồi ghép source.

Khởi động:  ./venv/bin/python -u veo_worker.py   (backend/workers.py tự bật cùng các worker khác)

Job mới dùng continuation (nối tiếp), loop (về ảnh gốc) hoặc pool (ghép đoạn).
Worker vẫn hỗ trợ chạy tiếp và ghép lại job cũ dùng original, reverse hoặc hybrid.
Clip đã tải được giữ lại: job bị ngắt giữa chừng (cập nhật app, mất điện) chạy tiếp phần còn thiếu.

Cấu hình (env, đều có mặc định):
  VEO_MAX_POLICY_RETRIES = 4    (số lần liên tiếp Veo từ chối vì chính sách thì dừng job)
  VEO_MAX_ERRORS         = 3    (số lỗi khác liên tiếp — giao diện, mạng — thì dừng job)
  VEO_MAX_BAD_CLIPS      = 6    (số clip lỗi tối đa mỗi job; quá thì thôi tạo bù, ghép bằng clip đạt)
  VEO_GENERATE_TIMEOUT   = 900  (giây chờ mỗi lượt tạo)
"""
import fcntl
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import unicodedata
from datetime import datetime
from pathlib import Path

_envbin = os.path.dirname(sys.executable)
if _envbin and _envbin not in os.environ.get("PATH", "").split(os.pathsep):
    os.environ["PATH"] = _envbin + os.pathsep + os.environ.get("PATH", "")

import app_updater
from core import database as db_main
from veo_source import assemble, flow, prompts, quality
from veo_source import db, continuation, jobs, pool, render, seam_agent, seams as seam_review

# Đẩy source lên Google Drive là tuỳ chọn (như job render): thiếu thư viện google-* thì worker vẫn chạy.
try:
    from core import google_drive_upload as gdrive
except Exception as _gdrive_err:
    gdrive = None
    _GDRIVE_IMPORT_ERROR = _gdrive_err

ROOT = Path(__file__).resolve().parent
JOBS_DIR = ROOT / "uploads" / "veo"
WORKER_LOCK_PATH = ROOT / ".veo_worker.lock"
_WORKER_LOCK_FILE = None
POLL_SECONDS = 3
LOGIN_RETRY_SECONDS = 60


def _log(msg):
    print(f"[veo-worker {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _int_env(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _acquire_worker_lock():
    global _WORKER_LOCK_FILE
    lock_file = open(WORKER_LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.seek(0)
        owner = lock_file.read().strip() or "unknown"
        lock_file.close()
        _log(f"another veo worker is already running (pid={owner}); exiting")
        return False
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    _WORKER_LOCK_FILE = lock_file
    return True


class Cancelled(Exception):
    pass


def job_dir(job_id):
    return JOBS_DIR / str(job_id)


def _existing_clips(job):
    """Clip đã tải của job (bỏ mục mà file đã mất)."""
    return [c for c in job["clips"] if (job_dir(job["id"]) / "clips" / c["file"]).is_file()]


def _good(clips):
    return sum(1 for c in clips if c.get("use", True))


def _bad(clips):
    return sum(1 for c in clips if c.get("qa") and not c["qa"].get("ok", True))


def _turn_min(settings):
    """Job cũ (trước khi có tuỳ chọn này) cũng dùng điểm quay đầu tự chọn."""
    return float(settings.get("turn_min_seconds", assemble.TURN_MIN_SECONDS) or 0)


def _keep(settings):
    return float(settings.get("keep_seconds", assemble.KEEP_SECONDS))


def _turns(clips, settings):
    """Điểm quay đầu đã đo lúc tự kiểm (chỉ dùng khi đo cùng chế độ với cài đặt hiện tại)."""
    tm = _turn_min(settings)
    return [c["qa"]["turn"] if c.get("qa", {}).get("turn") and c["qa"].get("turn_min") == tm else None
            for c in clips]


def _covered(clips, settings, fps=24.0):
    """Thời lượng source ghép được từ các clip đang dùng (theo điểm quay đầu đã đo)."""
    use = [c for c in clips if c.get("use", True)]
    if settings.get("mode") == "continuation":
        return (sum(c["qa"]["keep_frames"] for c in use) + sum(_join_for(c) or -1 for c in use[1:])) / fps
    if settings.get("mode") in ("original", "loop"):
        kept = [c["qa"]["keep_frames"] for c in use if c.get("qa")]
        join = LOOP_JOIN_FRAMES if settings.get("mode") == "loop" else JOIN_FRAMES
        return (sum(kept) + join * max(0, len(kept) - 1)) / fps
    if settings.get("mode") == "pool":  # chất liệu: tổng phần dùng được (khi ghép có thể dùng lại / bỏ bớt)
        return sum(c["qa"]["keep_frames"] for c in use if c.get("qa")) / fps
    default = assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
    keeps = [max(2, int(round((t or default) * fps))) for t in _turns(use, settings)]
    return assemble.covered_seconds(keeps, fps, int(settings.get("blend_frames", assemble.BLEND_FRAMES)))


# Mỗi clip nối tiếp góp tối đa chừng này (n-1 khung của clip 8 giây 24 FPS).
CHAIN_CLIP_SECONDS = 191 / 24
# Bước điều khiển giao diện Flow (lỗi ở đây tính vào bộ đếm đổi giao diện cũ <-> Tác nhân Flow).
UI_STEPS = {"open", "settings", "frame", "prompt", "submit", "generate"}
UI_NAMES = {"classic": "cũ", "agent": "Tác nhân Flow (/animate)"}
# Chế độ từ ảnh gốc / chỗ bắt đầu lại từ ảnh gốc khi nối tiếp: số khung nội suy giữa hai clip, 24 FPS.
JOIN_FRAMES = _int_env("VEO_JOIN_FRAMES", 12)
# Vòng Omni: hai bên chỗ nối đều gần đúng ảnh gốc (lệch 0,037 ~ 4 khung chuyển động) -> chỉ vài khung chuyển tiếp.
# 12 khung nội suy ở đây thành nửa giây đứng hình.
LOOP_JOIN_FRAMES = _int_env("VEO_LOOP_JOIN_FRAMES", 4)
LOOP_START_MAX = 6.0     # khung đầu Omni lệch ảnh gốc 3–4 (vẽ lại); trên 6 là clip khác hẳn
LOOP_EARLIEST = 7.0      # điểm cắt tìm trong giây cuối: clip phải tự về ảnh gốc ở cuối, không cắt giữa chừng
LOOP_DRIFT_MAX = 0.10    # khung cắt lệch ảnh gốc quá chừng này: chỗ nối lộ (Omni về đúng: 0,05) -> loại, tạo bù
LOOP_REVIEW_GRACE = 12   # agy cho dùng được tới trước khung cắt chừng này khung vẫn tính là đạt (giây cuối đang về)


def _previous(job, clips):
    """Khung đầu + gợi ý chuyển động cho clip nối tiếp sau: khung nối của clip đang dùng gần nhất, đã xoá chữ
    Veo và chỉnh màu về ảnh gốc (gửi thẳng khung Veo tạo thì chữ Veo phóng to và màu trôi dần qua các clip)."""
    for clip in reversed(clips):
        if clip.get("use", True):
            path = job_dir(job["id"]) / "clips" / clip["file"]
            if not continuation.anchor(path).exists():
                continuation.restore_anchor(path, clip["qa"]["keep_frames"])
            image = continuation.next_image(path)
            if not image.exists():
                image = continuation.prepare_next(path, job["image_path"])
            return image, clip["qa"]["next_prompt"]
    return job["image_path"], ""


def _regen_start(job, image, progress):
    """Ảnh nối `image` (clip_NN.next.png) -> (ảnh khung đầu gửi Veo, thông tin sửa | None). Bật regen_frames: sửa
    ảnh nối bằng Nano Banana trên Flow (0 tín dụng) — giữ tư thế/vị trí, đưa mặt, chi tiết và màu về ảnh gốc — trong
    một dự án Flow riêng. Ảnh sửa lệch bố cục (chỗ nối sẽ biến hình) hoặc Flow lỗi: dùng ảnh nối cũ, không làm hỏng
    job. Kết quả lưu cạnh clip, lượt tạo lại sau dùng lại."""
    image = Path(image)
    if not job["settings"].get("regen_frames") or not image.name.endswith(".next.png"):
        return image, None
    clip = image.with_name(image.name[:-len(".next.png")] + ".mp4")
    out = continuation.regen_name(clip)
    note = out.with_suffix(".json")
    if note.exists():
        info = json.loads(note.read_text(encoding="utf-8"))
        return (out if info.get("ok") and out.exists() else image), info
    tries = []
    for attempt in range(continuation.REGEN_TRIES):
        _check_cancel(job["id"])
        progress("Sửa ảnh nối bằng Nano Banana: giữ tư thế, đưa mặt và màu về ảnh gốc"
                 + (f" (thử lại lần {attempt + 1})" if attempt else ""))
        raw = out.with_name(out.stem + (".raw.jpg" if not attempt else f".raw{attempt + 1}.jpg"))
        mouth = any(("miệng" in t.get("problem", "") or "mặt dài" in t.get("problem", "")) for t in tries)
        prompt = (continuation.REGEN_PROMPT + (continuation.REGEN_RETRY_LINE if attempt and not mouth else "")
                  + (continuation.REGEN_MOUTH_LINE if mouth else ""))
        try:
            with flow.FlowSession(job_dir(job["id"]) / "debug", log=_log) as s:
                s.open_project()
                if s.ui != "classic":
                    raise flow.FlowError("giao diện Tác nhân Flow chưa hỗ trợ tạo ảnh", step="image")
                model = s.generate_image([image, job["image_path"]], prompt, raw,
                                         aspect=job["settings"].get("aspect", "9:16"))
            ok, info = continuation.regen_check(raw, image, job["image_path"], out)
            info["model"] = model
        except (Cancelled, flow.NotLoggedIn):
            raise
        except Exception as e:
            ok, info = False, {"problem": str(e)[:300]}
            tries.append(info)
            break  # Flow lỗi: không thử lại, dùng ảnh nối cũ
        tries.append(info)
        if ok:
            break
    info = dict(tries[-1], ok=ok, tries=len(tries))
    if len(tries) > 1:
        info["first"] = tries[0]
    note.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    if ok:
        _log(f"job {job['id']}: sửa ảnh nối {clip.name} (lần {info['tries']}): lệch ảnh nối {info['layout']}, "
             f"lệch ảnh gốc {info['before']} -> {info['drift']}, giống mặt gốc {info.get('face_before')} -> "
             f"{info.get('face')}")
        return out, info
    _log(f"job {job['id']}: không dùng ảnh nối sửa cho {clip.name}: {info}")
    return image, info


def _lite_only(settings):
    """Toàn bộ Lite (không Omni): chỗ cần quay về ảnh gốc thì cắt clip trước ở khung gần ảnh gốc nhất và bắt đầu lại
    từ ảnh gốc (nối bằng nội suy)."""
    return bool(settings.get("lite_only")) and settings.get("model") == "lite"


def _model_for(settings, final):
    """Model của lượt tạo: clip quay về ảnh gốc dùng model riêng — Omni bám khung "Kết thúc", Veo 3.1 Lite thì bỏ
    qua khung đó (nên không bao giờ dùng Lite cho clip quay về). Toàn bộ Lite: luôn Lite."""
    model = settings.get("model", "fast")
    if not final or _lite_only(settings):
        return model
    final_model = settings.get("final_model") or model
    return "omni" if final_model == "lite" else final_model


def _last_clip(job, clips):
    """Clip tiếp theo là clip cuối video (chỉ còn thiếu một clip). Video không lặp lại nên clip cuối không cần quay
    về ảnh gốc."""
    short = assemble.source_seconds(job["target_seconds"]) - _covered(clips, job["settings"])
    return short <= CHAIN_CLIP_SECONDS


# Chỗ nối vào clip có khung đầu bị model vẽ lại (Omni): giữ khung đầu và chuyển mượt chừng này khung (24 FPS).
REPAINT_JOIN_FRAMES = _int_env("VEO_REPAINT_JOIN_FRAMES", 6)


def _repaints(clip):
    """Model vẽ lại khung đầu thay vì giữ nguyên ảnh gửi vào (Omni)."""
    return "omni" in str(clip.get("model") or "").lower()


def _join_for(clip):
    """Số khung nội suy trước clip nối tiếp: bắt đầu lại từ ảnh gốc / khung đầu bị vẽ lại; 0 = nối thẳng (khung
    đầu clip là khung cuối clip trước)."""
    if clip.get("restart"):
        return JOIN_FRAMES
    if clip.get("regen"):  # khung đầu = ảnh nối đã sửa bằng Nano Banana: mặt/chi tiết khác khung cuối clip trước
        return REPAINT_JOIN_FRAMES
    start = (clip.get("qa") or {}).get("start")
    return REPAINT_JOIN_FRAMES if _repaints(clip) and start and start > quality.START_MAX else 0


def _reset_every(settings):
    """Nối tiếp: cứ N clip thì clip thứ N quay về ảnh gốc (model clip cuối) và clip sau bắt đầu lại từ ảnh gốc.
    0 = tắt (job cũ: nối tiếp suốt)."""
    n = int(settings.get("reset_every") or 0)
    return n if n >= 2 else 0


def _cycle(job, clips):
    """(thứ tự clip tiếp theo trong chu kỳ: 0, 1, …; số chu kỳ đã xong) theo các clip đang dùng. Chu kỳ khép ở clip
    quay về ảnh gốc ("returns"): đúng clip thứ N, hoặc sớm hơn khi ảnh nối hỏng mặt / mặt trôi xa (cả khi tắt chu
    kỳ: nối tiếp suốt video); clip sau là 0 (từ ảnh gốc)."""
    good = [c for c in clips if c.get("use", True)]
    returns = [i for i, c in enumerate(good) if c.get("returns") or c.get("restart_cut")]
    return (len(good) - returns[-1] - 1 if returns else len(good)), len(returns)


# Mặt trôi qua các clip (job 39, Lite: giống mặt gốc 0,51 -> 0,30; job 41, Omni: 0,55 -> 0,26; job 42 clip 2 Lite
# nối tiếp: 0,36 -> 0,26, nhìn rõ là người khác). Sàn = max(FACE_FLOOR_MIN, FACE_FLOOR_RATIO x giống mặt gốc của
# clip đầu). Đo lại 21/12 trên job 29-42: chỉ loại đúng các clip đã trôi thật (37 clip 5, 39 clip 4, 41 clip 4, 42 clip
# 2), không loại clip nào của job 29, 31, 32, 38.
#  - clip có giống mặt gốc (trung vị) dưới sàn: loại, và lượt tạo bù là clip Omni quay về ảnh gốc từ cùng ảnh nối
#    (tạo lại Lite từ ảnh nối đó thì mặt lại trôi như vậy);
#  - ảnh nối của clip vừa đạt dưới sàn + FACE_RETURN_MARGIN (Lite thường tụt thêm 0,1-0,2 trong một clip): clip sau
#    quay về ảnh gốc luôn, cả khi bật chu kỳ (quay về sớm hơn clip thứ N).
FACE_FLOOR_MIN = 0.3
FACE_FLOOR_RATIO = 0.6
FACE_RETURN_MARGIN = 0.15


def _face_floor(clips):
    """Sàn giống mặt gốc cho các clip sau clip đầu, None khi chưa đo được mặt clip đầu."""
    for c in clips:
        q = c.get("qa") or {}
        if c.get("use", True) and q.get("ok") and q.get("face_median") is not None:
            return max(FACE_FLOOR_MIN, FACE_FLOOR_RATIO * q["face_median"])
    return None


def _face_drifted(clips, settings=None):
    """Lời giải thích nếu clip sau nên quay về ảnh gốc vì mặt: clip vừa tạo bị loại vì trôi mặt, hoặc mặt ở ảnh nối
    của clip đang dùng cuối cùng đã gần sàn. None nếu không. Toàn bộ Lite: sàn là FACE_CUT_RATIO x clip đầu (như khi
    cắt clip theo mặt), không cộng thêm: ảnh nối dưới sàn đó thì clip nối tiếp bị cắt/loại ngay từ đầu."""
    if clips and not clips[-1].get("use", True) and (clips[-1].get("qa") or {}).get("face_low"):
        return f"clip {clips[-1]['file']} trôi mặt ({clips[-1]['qa']['problem']})"
    good = [c for c in clips if c.get("use", True) and c.get("qa")]
    floor, margin = _face_floor(clips), FACE_RETURN_MARGIN
    if settings and _lite_only(settings) and floor is not None:
        base = next(c["qa"]["face_median"] for c in clips if c.get("use", True) and (c.get("qa") or {}).get("ok")
                    and c["qa"].get("face_median") is not None)  # có vì floor không None
        floor, margin = FACE_CUT_RATIO * base, 0.0
    face = good[-1]["qa"].get("face") if good else None
    if floor is None or face is None or face >= floor + margin:
        return None
    return f"mặt ở ảnh nối chỉ còn giống mặt gốc {face:.2f} (sàn {floor:.2f})"


def _anchor_advisor(job, clips, i, returns):
    """Agent chọn ảnh nối + tả động tác cho clip i (seam_agent.ask_anchor), hoặc None khi không cần: clip quay về
    ảnh gốc (clip sau bắt đầu từ ảnh gốc), clip cuối video, tắt agent, không có agy."""
    settings = job["settings"]
    if returns or not settings.get("seam_agent", True):
        return None
    if clips[i + 1:]:
        return None  # đã có clip sau bắt đầu từ ảnh nối cũ: không được đổi điểm cắt
    if assemble.source_seconds(job["target_seconds"]) - _covered(clips[:i], settings) <= CHAIN_CLIP_SECONDS:
        return None  # clip cuối: ảnh nối không dùng
    if not seam_agent.available():
        return None
    name = Path(clips[i]["file"]).stem

    def advisor(context, candidates, info=None):
        _check_cancel(job["id"])
        db.update(job["id"], message=f"Agent Antigravity đang chọn ảnh nối và đọc động tác cuối clip {i + 1}")
        return seam_agent.ask_anchor(job_dir(job["id"]) / "work" / "anchors" / name, context, candidates,
                                     log=lambda msg: _log(f"job {job['id']}: {msg}"), info=info)
    return advisor


def _agent_cuts(settings):
    """Agent agy quyết định hết (thử nghiệm): chỗ cắt, ảnh nối, động tác, clip đạt hay tạo lại, khi nào bắt đầu lại
    từ ảnh gốc. Máy không chấm điểm (MediaPipe, điểm mặt, chỗ nối, đoạn khựng), chỉ xử lý hình."""
    return (bool(settings.get("agent_cuts")) and settings.get("seam_agent", True)
            and settings.get("mode") == "continuation")


def _agent_clip(job, clips, i, path):
    """qa của clip i theo agent duyệt clip, hoặc None khi agent không trả lời (chấm trên máy như cũ)."""
    review = _clip_review(job, clips, i, path)
    if not review:
        return None
    n, good, minimum = review["frames"], review["good_until"], round(REVIEW_MIN_SECONDS * 24)
    end = clips[i].get("returns")
    keep = review["closest"] if end else review["cut"]  # clip quay về: khung giống ảnh gốc nhất
    ok = keep >= minimum and (good >= keep - REVIEW_STEP_GRACE if end else good >= minimum)
    when = lambda frames: round((frames - 1) / 24, 2)
    problem = None if ok else (f"Agent: clip hỏng từ giây {when(good):.1f}: "
                               f"{review['problem'] or 'mặt/tay/sản phẩm biến dạng'}")
    if ok:
        continuation.restore_anchor(path, keep)
    motion = review["motion"] or "Người mẫu tiếp tục cử động nhẹ nhàng, tự nhiên theo động tác đang làm."
    _log(f"job {job['id']}: agent duyệt {clips[i]['file']}: đúng tới giây {when(good)}/{n / 24:.1f}, cắt ở giây "
         f"{when(keep)}, gần ảnh gốc nhất giây {when(review['closest'])}"
         + (", clip sau bắt đầu lại từ ảnh gốc" if review["restart"] else "")
         + (f"; lỗi: {review['problem']}" if review["problem"] else "") + f" ({review['reason']})")
    return {"ok": ok, "problem": problem, "keep_frames": keep if ok else min(good, n), "by_agent": True,
            "next_prompt": continuation.continue_prompt(motion), "restart_next": review["restart"],
            "closest": review["closest"],
            "review": {"good_until": when(good), "cut": when(review["cut"]), "closest": when(review["closest"]),
                       "restart": review["restart"], "problem": review["problem"], "reason": review["reason"]}}


def _agent_restart(clips):
    """Agent: clip sau bắt đầu lại từ ảnh gốc? Lời giải thích hoặc None."""
    if clips and not clips[-1].get("use", True):
        q = clips[-1].get("qa") or {}
        if q.get("by_agent") and q.get("restart_next"):
            return f"agent: {clips[-1]['file']} hỏng ({q.get('problem')})"
    good = [c for c in clips if c.get("use", True) and c.get("qa")]
    if good and good[-1]["qa"].get("by_agent") and good[-1]["qa"].get("restart_next"):
        return f"agent: mặt ở chỗ cắt {good[-1]['file']} không còn giống ảnh gốc"
    return None


def _cut_for_restart(job, clips, why):
    """Toàn bộ Lite: clip sau bắt đầu lại từ ảnh gốc -> cắt clip đạt cuối cùng ở khung gần ảnh gốc nhất (trong 3 giây
    cuối phần đang giữ, không ngắn hơn REVIEW_MIN_SECONDS) để đoạn nội suy sang ảnh gốc ngắn nhất."""
    good = [c for c in clips if c.get("use", True) and (c.get("qa") or {}).get("ok")]
    if not good:
        return
    c = good[-1]
    path = job_dir(job["id"]) / "clips" / c["file"]
    before = c["qa"]["keep_frames"]
    if c["qa"].get("by_agent") and c["qa"].get("closest"):
        keep, gone = min(before, c["qa"]["closest"]), None  # agent chọn khung giống ảnh gốc nhất
    else:
        keep, gone = continuation.loop_cut(path, job["image_path"], before)
    if keep < REVIEW_MIN_SECONDS * 24 <= before:  # cắt thì clip ngắn quá: giữ nguyên
        keep, gone = before, None
    c["qa"].update(keep_frames=keep, **({"restart_drift": round(gone, 3)} if gone is not None else {}))
    c["restart_cut"] = True
    db.update(job["id"], clips=clips)
    _log(f"job {job['id']}: {why} -> clip sau bắt đầu lại từ ảnh gốc (Lite); {c['file']} cắt ở khung {keep} "
         f"(trước {before}" + (f", lệch ảnh gốc {gone:.2f})" if gone is not None else ")"))


# Toàn bộ Lite: máy phán mặt (agent không phân biệt được mặt nhỏ — job 44: agent cho qua clip giống mặt gốc 0,2-0,36).
# Clip chỉ dùng tới trước chỗ giống mặt gốc tụt dưới FACE_CUT_RATIO x clip đầu suốt FACE_CUT_HOLD khung.
FACE_CUT_RATIO = 0.8
FACE_CUT_HOLD = 12


def _face_cut(job, clips, i, path, check):
    """(số khung giữ được theo mặt | None, ngưỡng). None: mặt không tụt, hoặc chưa có clip đầu để so."""
    base = next((c["qa"]["face_median"] for c in clips[:i] if c.get("use", True)
                 and (c.get("qa") or {}).get("ok") and c["qa"].get("face_median") is not None), None)
    if base is None:
        return None, None
    floor = round(FACE_CUT_RATIO * base, 3)
    points = continuation.face_points(path, job["image_path"], 10 ** 6, check)
    for k, (frame, score) in enumerate(points):
        # tụt dưới sàn và còn dưới sàn suốt FACE_CUT_HOLD khung sau đó (một khung chớp mắt/nghiêng đầu thì bỏ qua)
        run = [s for f, s in points[k:] if f < frame + FACE_CUT_HOLD]
        if score < floor and len(run) >= 2 and all(s < floor for s in run):
            return frame, floor
    return None, floor


# Agent duyệt cả clip (seam_agent.review_clip): tới giây nào mặt, mắt, tay, sản phẩm còn đúng và nên cắt ở đâu. Clip
# chỉ dùng tới chỗ còn đúng: ảnh nối là khung đầu clip sau, lỗi ở đó (mặt đổi, tay méo) bị chép sang và nặng dần.
# Phần còn đúng ngắn hơn REVIEW_MIN_SECONDS thì loại clip, tạo lại (giới hạn VEO_MAX_BAD_CLIPS).
REVIEW_MIN_SECONDS = 4.0
REVIEW_CUT_MARGIN = 3  # khung sau điểm cắt agent chọn máy vẫn được xét (agent nhìn khung cách nhau 1/3 s)
REVIEW_STEP_GRACE = 8  # clip quay về: hỏng chỉ trong khoảng một bước khung agent xem trước điểm cắt thì bỏ qua


def _clip_review(job, clips, i, path, anywhere=False):
    """Agent duyệt clip i, hoặc None khi tắt agent, không có agy, hay đã có clip sau (không được đổi điểm cắt).
    anywhere: chế độ ghép đoạn — clip không nối vào clip nào, duyệt cả khi đã có clip sau."""
    if not job["settings"].get("seam_agent", True) or (clips[i + 1:] and not anywhere) \
            or not seam_agent.available():
        return None
    _check_cancel(job["id"])
    db.update(job["id"], message=f"Agent Antigravity đang duyệt clip {i + 1}: mặt, mắt, tay, sản phẩm, chỗ cắt")
    return seam_agent.review_clip(job_dir(job["id"]) / "work" / "review" / Path(clips[i]["file"]).stem, path,
                                  job["image_path"], log=lambda msg: _log(f"job {job['id']}: {msg}"))


POOL_MIN_FRAMES = 48  # chế độ ghép đoạn: clip dùng được dưới 2 s thì loại


def _frame_total(path):
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    finally:
        cap.release()


def review_clips(job, clips):
    """Tự kiểm các clip chưa kiểm; clip lỗi bị bỏ chọn. Lưu kết quả vào DB. Trả về số clip lỗi mới."""
    todo = {i for i, c in enumerate(clips) if "qa" not in c}
    if not todo:
        return 0
    paths = [job_dir(job["id"]) / "clips" / c["file"] for c in clips]
    if job["settings"].get("mode") == "pool":
        # Mọi clip từ ảnh gốc, ghép theo đoạn: chỉ cần biết phần nào dùng được (agent: trước chỗ méo / đổi mặt).
        for i in sorted(todo):
            n = _frame_total(paths[i])
            review = _clip_review(job, clips, i, paths[i], anywhere=True)
            usable = min(n, review["good_until"]) if review else n
            ok = usable >= POOL_MIN_FRAMES
            clips[i]["qa"] = {"ok": ok, "keep_frames": usable,
                              "problem": None if ok else (f"Agent: clip hỏng từ giây {(usable - 1) / 24:.1f}: "
                                                          f"{(review or {}).get('problem') or 'biến dạng'}"),
                              **({"review": {"good_until": round((review["good_until"] - 1) / 24, 2),
                                             "problem": review["problem"], "reason": review["reason"]}}
                                 if review else {})}
            if review:
                _log(f"job {job['id']}: agent duyệt {clips[i]['file']}: dùng được tới giây {usable / 24:.1f}/"
                     f"{n / 24:.1f}" + (f"; lỗi: {review['problem']}" if review["problem"] else ""))
            if not ok:
                clips[i]["use"] = False
                _log(f"job {job['id']}: {clips[i]['file']} bị loại: {clips[i]['qa']['problem']}")
            db.update(job["id"], clips=clips)
        return sum(not clips[i]["qa"]["ok"] for i in todo)
    if job["settings"].get("mode") in ("original", "loop"):
        looped = job["settings"].get("mode") == "loop"
        for i in sorted(todo):
            db.update(job["id"], message=f"Đang tìm điểm cắt giống ảnh gốc nhất của clip {i+1}")
            result = continuation.anchor_check(paths[i], job["image_path"], lambda: _check_cancel(job["id"]),
                                               **({"start_max": LOOP_START_MAX, "earliest": LOOP_EARLIEST,
                                                   "drift_max": LOOP_DRIFT_MAX}
                                                  if looped else {}))
            if looped and result["ok"]:
                # Vòng Omni không cắt giữa clip được (chỗ nối phải là ảnh gốc): agy thấy méo / đổi mặt trước khung cắt
                # thì loại cả clip và tạo bù.
                review = _clip_review(job, clips, i, paths[i], anywhere=True)
                if review:
                    result["review"] = {"good_until": round((review["good_until"] - 1) / 24, 2),
                                        "problem": review["problem"], "reason": review["reason"]}
                    _log(f"job {job['id']}: agent duyệt {clips[i]['file']}: đúng tới giây "
                         f"{review['good_until'] / 24:.1f}" + (f"; lỗi: {review['problem']}" if review["problem"] else ""))
                    if review["good_until"] < result["keep_frames"] - LOOP_REVIEW_GRACE:
                        result.update(ok=False, problem=f"Agent: clip hỏng từ giây {(review['good_until'] - 1) / 24:.1f}: "
                                                        f"{review['problem'] or 'biến dạng'}")
            clips[i]["qa"] = result
            if not result["ok"]:
                clips[i]["use"] = False
                _log(f"job {job['id']}: {clips[i]['file']} bị loại: {result.get('problem')}")
            db.update(job["id"], clips=clips)
        return sum(not clips[i]["qa"]["ok"] for i in todo)
    if job["settings"].get("mode") == "continuation":
        for i in sorted(todo):
            if _agent_cuts(job["settings"]):
                result = _agent_clip(job, clips, i, paths[i])
                if result is not None:
                    clips[i]["qa"] = result
                    if not result["ok"]:
                        clips[i]["use"] = False
                        _log(f"job {job['id']}: {clips[i]['file']} bị loại: {result['problem']}")
                    db.update(job["id"], clips=clips)
                    continue
                _log(f"job {job['id']}: agent không duyệt được {clips[i]['file']}: chấm trên máy như cũ")
            image = clips[i].get("start") or _previous(job, clips[:i])[0]  # ảnh đã gửi làm khung đầu
            db.update(job["id"], message=f"MediaPipe đang phân tích cuối clip {i+1}")
            check = lambda: _check_cancel(job["id"])
            end = clips[i].get("returns")
            review = _clip_review(job, clips, i, paths[i])
            advisor, until, motion, short = _anchor_advisor(job, clips, i, end), None, None, False
            if review:
                _log(f"job {job['id']}: agent duyệt {clips[i]['file']}: đúng tới giây "
                     f"{(review['good_until'] - 1) / 24:.2f}/{review['frames'] / 24:.1f}, cắt ở giây "
                     f"{(review['cut'] - 1) / 24:.2f}" + (f"; lỗi: {review['problem']}" if review["problem"] else "")
                     + f" ({review['reason']})")
                advisor = None  # agent đã chọn chỗ cắt và tả động tác ở bước duyệt
                short = review["good_until"] < REVIEW_MIN_SECONDS * 24
                if not end and not short:
                    floor = round(REVIEW_MIN_SECONDS * 24)
                    until = min(review["good_until"], max(review["cut"] + REVIEW_CUT_MARGIN, floor))
                    until = None if until >= review["frames"] else until
                    motion = review["motion"] or None
            face_at, face_floor, face_short = None, None, False
            if _lite_only(job["settings"]) and not end:
                db.update(job["id"], message=f"Đang chấm mặt từng nửa giây của clip {i + 1}")
                face_at, face_floor = _face_cut(job, clips, i, paths[i], check)
                if face_at is not None:
                    face_short = face_at < REVIEW_MIN_SECONDS * 24
                    if not face_short and not short:
                        if until is not None and until - face_at > REVIEW_STEP_GRACE:
                            motion = None  # agent tả động tác ở điểm cắt muộn hơn: không còn đúng
                        until = face_at if until is None else min(until, face_at)
                        advisor = advisor if review is None else None
            result = continuation.analyze(paths[i], image, check, original=job["image_path"],
                                          repaint=_repaints(clips[i]), advisor=advisor,
                                          until=None if face_short else until, motion=motion)
            if face_at is not None:
                result["face_cut"] = {"at": round(face_at / 24, 2), "floor": face_floor}
                _log(f"job {job['id']}: {clips[i]['file']}: mặt tụt dưới {face_floor:.2f} từ giây {face_at / 24:.1f}")
                if face_short and result["ok"]:
                    result.update(ok=False, face_low=True,
                                  problem=f"Mặt trôi khỏi mặt gốc từ giây {face_at / 24:.1f} (dưới {face_floor:.2f})")
            if review:
                result["review"] = {"good_until": round((review["good_until"] - 1) / 24, 2),
                                    "cut": round((review["cut"] - 1) / 24, 2), "problem": review["problem"],
                                    "reason": review["reason"], "limited": until is not None}
                if short and result["ok"]:
                    result.update(ok=False, review_short=True,
                                  problem=f"Agent thấy clip hỏng từ giây {(review['good_until'] - 1) / 24:.1f}: "
                                          f"{review['problem'] or 'mặt/tay/sản phẩm biến dạng'}")
            if result.get("anchor_agent"):
                a = result["anchor_agent"]
                _log(f"job {job['id']}: ảnh nối {clips[i]['file']}: agent chọn C{a['choice']}/{a['options']} "
                     f"({a['reason']}); động tác: {a['motion']}")
            if end:
                # Clip quay về ảnh gốc: cắt ở khung giống khung "Kết thúc" nhất thay vì điểm MediaPipe chọn.
                db.update(job["id"], message=f"Đang tìm khung giống ảnh gốc nhất cuối clip {i+1}")
                keep, gone = continuation.return_cut(paths[i], end, check)
                result.update(keep_frames=keep, return_drift=round(gone, 3))
                if review and result["ok"] and review["good_until"] < keep - REVIEW_STEP_GRACE:
                    result.update(ok=False, review_short=True,
                                  problem=f"Agent thấy clip hỏng từ giây {(review['good_until'] - 1) / 24:.1f}, "
                                          f"trước khi quay về ảnh gốc: {review['problem'] or 'biến dạng'}")
                if result["ok"] and gone > continuation.RETURN_DRIFT_MAX:
                    result.update(ok=False, problem=f"Không quay về gần ảnh gốc (lệch {gone:.2f}), chỗ bắt đầu "
                                                    f"lại từ ảnh gốc sẽ trông như biến hình")
            floor = _face_floor(clips[:i])
            median = result.get("face_median")
            if result["ok"] and None not in (floor, median) and median < floor:
                result.update(ok=False, face_low=True,
                              problem=f"Mặt trôi xa mặt gốc: giống {median:.2f}, dưới sàn {floor:.2f}")
            clips[i]["qa"] = result
            if not result["ok"]:
                clips[i]["use"] = False
                _log(f"job {job['id']}: {clips[i]['file']} bị loại: {result.get('problem')}")
            db.update(job["id"], clips=clips)
        return sum(not clips[i]["qa"]["ok"] for i in todo)
    extra = {}
    if job["settings"].get("mode") == "hybrid":
        def picker(path, steps, fps, earliest):
            db.update(job["id"], message=f"MediaPipe đang chọn điểm đảo chiều {Path(path).name}")
            return continuation.hybrid_turn(path, steps, fps, earliest, lambda: _check_cancel(job["id"]))
        extra["turn_picker"] = picker
    try:
        results = quality.check_clips(paths, job["image_path"], _keep(job["settings"]), only=todo,
                                      turn_min_seconds=_turn_min(job["settings"]), **extra)
    except Exception as e:  # không kiểm được thì vẫn dùng clip, chỉ ghi lại để biết
        if extra or isinstance(e, Cancelled):
            raise
        _log(f"job {job['id']}: quality check failed: {e}")
        results = {i: {"ok": True, "problem": None, "error": str(e)} for i in todo}
    new_bad = 0
    for i, r in results.items():
        clips[i]["qa"] = r
        if not r.get("ok", True):
            clips[i]["use"] = False
            new_bad += 1
            _log(f"job {job['id']}: {clips[i]['file']} bị loại: {r['problem']}")
    db.update(job["id"], clips=clips)
    return new_bad


def _check_size(path, settings):
    """(rộng, cao) nếu clip nhỏ hơn 720p của job, None nếu đủ."""
    want = assemble.target_size(settings.get("aspect", "9:16"))
    info = assemble.probe(path)
    got = (info["width"], info["height"])
    return got if got[0] < want[0] or got[1] < want[1] else None


def _fetch(s, src, dst, settings, job_id, attempts=3):
    """Tải clip; nếu Flow trả bản xem trước nhỏ hơn 720p thì lấy lại link gốc (không tốn credit). Vẫn nhỏ thì
    phóng lên 720p để ghép được. Trả về kích thước cũ "WxH" khi đã phóng, None khi clip đủ 720p."""
    for attempt in range(1, attempts + 1):
        s.download(src, dst)
        got = _check_size(dst, settings)
        if got is None:
            return None
        _log(f"job {job_id}: {dst.name} tải về chỉ {got[0]}x{got[1]} (link {src[:90]}…) — "
             f"lấy lại link gốc ({attempt}/{attempts})")
        src = s.refetch_src(src) or src
    small = assemble.fit_size(dst, *assemble.target_size(settings.get("aspect", "9:16")))
    _log(f"job {job_id}: {dst.name} Flow chỉ trả {small} — đã phóng lên 720p")
    return small


def _fit_clips(job, clips, use):
    """Clip cũ tải nhầm bản nhỏ (trước khi có _fetch): phóng lên 720p trước khi ghép."""
    for c in use:
        path = job_dir(job["id"]) / "clips" / c["file"]
        if _check_size(path, job["settings"]) is not None:
            c["upscaled_from"] = assemble.fit_size(path, *assemble.target_size(job["settings"].get("aspect", "9:16")))
            _log(f"job {job['id']}: {c['file']} chỉ {c['upscaled_from']} — đã phóng lên 720p")
            db.update(job["id"], clips=clips)


def _check_cancel(job_id):
    if db.cancel_requested(job_id):
        raise Cancelled()


def generate_clips(job):
    """Tạo cho tới khi đủ clips_needed clip. Trả về danh sách clip (đã lưu vào DB sau mỗi clip)."""
    job_id = job["id"]
    settings = job["settings"]
    chain = settings.get("mode") == "continuation"
    from_original = settings.get("mode") in ("original", "pool", "loop")
    pooled = settings.get("mode") == "pool"
    looped = settings.get("mode") == "loop"  # Omni: Bắt đầu = Kết thúc = ảnh gốc
    outputs = 1 if chain else int(settings.get("outputs", 2))
    clips = _existing_clips(job)
    review_clips(job, clips)
    needed = job["clips_needed"]
    max_bad = _int_env("VEO_MAX_BAD_CLIPS", 6)

    target = assemble.source_seconds(job["target_seconds"])  # đủ cả thời lượng (trừ khi đặt VEO_SOURCE_MAX_SECONDS)

    def finished():
        """Đủ số clip và đủ thời lượng (theo điểm quay đầu thật), hoặc đã quá nhiều clip lỗi."""
        nonlocal needed
        if from_original:
            short = target - _covered(clips, settings)
            if short <= 0 or _bad(clips) >= max_bad:
                return True
            per = (jobs.POOL_CLIP_SECONDS if pooled else jobs.LOOP_CLIP_SECONDS if looped
                   else continuation.ANCHOR_CLIP_SECONDS)
            needed = _good(clips) + math.ceil(short / per)
            db.update(job_id, clips_needed=needed)
            return False
        if chain:
            short = target - _covered(clips, settings)
            if short <= 0:
                return True
            if _bad(clips) >= max_bad:
                raise assemble.AssembleError("Đã đạt giới hạn clip lỗi. Kiểm tra chuỗi trước khi tạo tiếp.")
            needed = _good(clips) + math.ceil(short / CHAIN_CLIP_SECONDS)
            db.update(job_id, clips_needed=needed)
            return False
        if _bad(clips) >= max_bad:
            return True
        if _good(clips) < needed:
            return False
        short = target - _covered(clips, settings)
        if short <= 0:
            return True
        # Clip quay đầu sớm nên ngắn hơn dự tính: tăng số clip cần (hiện trên giao diện) rồi tạo tiếp.
        per_clip = 2 * assemble.expected_keep_seconds(_keep(settings), _turn_min(settings))
        if settings.get("mode") == "hybrid":
            per_clip = 16
        needed = _good(clips) + max(1, math.ceil(short / per_clip))
        db.update(job_id, clips_needed=needed)
        _log(f"job {job_id}: thiếu {short:.1f}s -> cần {needed} clip")
        return False

    if finished():
        if not _good(clips):
            raise assemble.AssembleError("Không còn clip đạt để ghép.")
        return clips
    clips_dir = job_dir(job_id) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    image, hint, final, end, restart = job["image_path"], "", False, None, False  # final: clip quay về ảnh gốc
    policy_failures = job["policy_failures"]
    policy_streak, errors = 0, 0
    max_policy = _int_env("VEO_MAX_POLICY_RETRIES", 4)
    max_errors = _int_env("VEO_MAX_ERRORS", 3)
    generations = job["generations"]

    def progress(msg):
        db.update(job_id, message=msg)

    while not finished():
        _check_cancel(job_id)
        if chain:
            position, cycle = _cycle(job, clips)
            last = _last_clip(job, clips)
            # Clip cuối video không quay về (không có clip sau): dùng model thường, đỡ tín dụng Omni.
            closing = bool(_reset_every(settings) and position >= _reset_every(settings) - 1 and not last)
            restart = bool(position == 0 and _good(clips))
            problem = None
            if restart:  # chu kỳ mới: bắt đầu lại từ ảnh gốc, không kế thừa mặt/màu/nền đã trôi
                image, hint = job["image_path"], continuation.restart_hint(cycle)
            else:
                image, hint = _previous(job, clips)
                image, _ = _regen_start(job, image, progress)
                # Ảnh nối vẫn há miệng / mặt dài (sửa bằng Nano Banana không được): quay về ảnh gốc — không để mặt
                # dài dồn qua các clip sau.
                if _agent_cuts(settings):
                    problem = _agent_restart(clips)
                else:
                    problem = (continuation.start_face_problem(image, job["image_path"])
                               if Path(image) != Path(job["image_path"]) else None)
                # Mặt trôi gần sàn / clip vừa tạo bị loại vì trôi mặt: quay về luôn (cả khi bật chu kỳ).
                if not problem and not _agent_cuts(settings):
                    problem = _face_drifted(clips, settings)
                if problem:
                    # Clip này quay về ảnh gốc (Omni, khung Kết thúc = ảnh gốc) — mặt về đúng bằng chuyển động thật
                    # trong clip. Nhảy về ảnh gốc rồi nội suy chỗ nối thì mặt bị "nắn" từ mặt này sang mặt kia, nhìn
                    # như biến hình (job 38, 21/12).
                    if not closing:
                        _log(f"job {job_id}: ảnh nối {Path(image).name} {problem} -> clip này quay về ảnh gốc (Omni)")
                        progress(f"Ảnh nối {problem}: clip này quay về ảnh gốc")
                    closing = True
            if closing and _lite_only(settings) and _good(clips):
                # Lite bỏ qua khung "Kết thúc": thay clip quay về bằng cắt clip trước ở khung gần ảnh gốc nhất và
                # bắt đầu lại từ ảnh gốc (nối bằng nội suy).
                _cut_for_restart(job, clips, problem or f"hết chu kỳ {_reset_every(settings)} clip")
                closing, restart = False, True
                image, hint = job["image_path"], continuation.restart_hint(cycle)
            # Clip quay về: chậm dần cho khớp khung kết thúc; clip khác: giữ nhịp đều tới hết (không khựng ở chỗ nối).
            hint = "\n".join(x for x in (hint, continuation.RETURN_LINE if closing else continuation.PACE_LINE,
                                          continuation.FACE_LINE) if x)
            # Clip cuối chu kỳ: khung "Kết thúc" = ảnh gốc, nơi clip sau bắt đầu lại.
            end = job["image_path"] if closing else None
            final = closing  # dùng model clip quay về (Omni bám khung "Kết thúc")
        progress(f"Mở Google Flow ({_good(clips)}/{needed} clip đạt)"
                 + (" · quay về ảnh gốc" if final else " · bắt đầu lại từ ảnh gốc" if restart else ""))
        ui = flow.preferred_ui()
        try:
            with flow.FlowSession(job_dir(job_id) / "debug", log=_log) as s:
                s.open_project()
                ui = s.ui or ui
                flow_info = s.apply_settings(aspect=settings.get("aspect", "9:16"), outputs=outputs,
                                             model=_model_for(settings, final)) or {}
                if chain and s.frame_attached():
                    raise flow.FlowError("Flow còn giữ ảnh cũ, cần mở dự án mới.", step="frame")
                while not finished():
                    _check_cancel(job_id)
                    level = prompts.policy_level_for(job["options"], policy_failures)
                    if from_original:  # về lại tư thế ảnh gốc; chuyển động đổi theo lượt
                        hint = (continuation.pool_hint(generations) if pooled
                                else continuation.loop_hint(generations) if looped
                                else continuation.anchor_hint(generations))
                        end = job["image_path"] if looped else None
                    text = prompts.final_prompt((hint + "\n\n" if hint else "") + job["prompt"], level)
                    generations += 1
                    db.update(job_id, generations=generations)
                    progress(f"Lượt {generations}: đang tạo trên Flow ({_good(clips)}/{needed} clip đạt)")

                    def waiting(seconds, got, n=generations, have=_good(clips)):
                        _check_cancel(job_id)
                        db.update(job_id, message=f"Lượt {n}: Veo đang tạo… {seconds // 60}:{seconds % 60:02d} "
                                                  f"({have + got}/{needed} clip)")

                    try:
                        srcs = s.generate(text, image, expected=outputs, on_wait=waiting, end_image_path=end)
                    except flow.PolicyRejected as e:
                        policy_failures += 1
                        policy_streak += 1
                        db.update(job_id, policy_failures=policy_failures, debug=e.debug)
                        _log(f"job {job_id}: policy rejection #{policy_streak}")
                        if policy_streak >= max_policy:
                            raise flow.FlowError(
                                f"Veo 3 từ chối {policy_streak} lần liên tiếp vì chính sách, kể cả khi đã thêm câu "
                                f"khẳng định mục đích quảng cáo. Thử sửa prompt hoặc ảnh rồi bấm Thử lại.",
                                step="policy", debug=e.debug, retryable=False)
                        progress(f"Veo báo vi phạm chính sách — gửi lại với câu khẳng định mục đích "
                                 f"(lần {policy_streak}/{max_policy})")
                        continue
                    policy_streak = 0
                    for src in srcs[:outputs]:
                        number = len(clips) + 1
                        while (clips_dir / f"clip_{number:02d}.mp4").exists():
                            number += 1
                        name = f"clip_{number:02d}.mp4"
                        small = _fetch(s, src, clips_dir / name, settings, job_id)
                        clips.append({"file": name, "use": True, "generation": generations,
                                      **({"upscaled_from": small} if small else {}),
                                      "policy_level": level, "model": flow_info.get("model"),
                                      "created": time.time(), "motion_prompt": hint, "final": final,
                                      # bắt đầu từ ảnh gốc hoặc khung nối đã xử lý (prepare_next): màu và
                                      # vị trí đầu clip đã đúng ảnh gốc, nên clip trước được kéo dần về đó
                                      "prepared": chain,
                                      # ảnh đầu vào gửi Flow: đo màu khung đầu lệch bao nhiêu (Omni đổi màu)
                                      **({"start": str(image)} if chain or from_original else {}),
                                      # clip quay về khung "Kết thúc" (cắt ở khung giống nó nhất) / clip bắt đầu
                                      # lại từ ảnh gốc (nội suy chỗ nối, không coi khung đầu là khung cuối clip trước)
                                      **({"returns": str(end)} if chain and end else {}),
                                      **({"restart": True} if chain and restart else {}),
                                      # khung đầu là ảnh nối đã sửa bằng Nano Banana (nội suy chỗ nối)
                                      **({"regen": True} if chain and str(image).endswith(".regen.png") else {})})
                        db.update(job_id, clips=clips)
                    progress(f"Lượt {generations}: đang tự kiểm clip")
                    if review_clips(job, clips):
                        progress(f"Lượt {generations}: {_bad(clips)} clip lỗi đã bị loại, tạo bù "
                                 f"({_good(clips)}/{needed} clip đạt)")
                    errors = 0
                    flow.ui_result(ui, True)
                    flow.remember_credits(False)
                    if chain:
                        break  # Flow giữ ảnh cũ, mở dự án riêng cho khung mới
        except (Cancelled, flow.NotLoggedIn):
            raise
        except flow.FlowError as e:
            if not e.retryable:
                raise
            errors += 1
            db.update(job_id, debug=e.debug)
            _log(f"job {job_id}: flow error #{errors} at {e.step} ({ui}): {e}")
            # Lỗi ở bước điều khiển giao diện: đủ UI_FAIL_LIMIT lần liên tiếp thì đổi sang giao diện kia
            # (cũ <-> Tác nhân Flow) và cho job thêm lượt thử.
            if e.step in UI_STEPS:
                switched = flow.ui_result(ui, False)
                if switched:
                    _log(f"job {job_id}: giao diện {ui} lỗi {flow.UI_FAIL_LIMIT} lần, chuyển sang {switched}")
                    progress(f"Giao diện Flow {UI_NAMES[ui]} lỗi liên tiếp — chuyển sang {UI_NAMES[switched]}")
                    errors = 0
                    time.sleep(5)
                    continue
            if errors >= max_errors:
                raise
            progress(f"Lỗi Flow ({e}); thử lại lần {errors + 1}/{max_errors}")
            time.sleep(10)
    if not _good(clips):
        raise flow.FlowError(
            f"Cả {len(clips)} clip Veo tạo ra đều lỗi (khung đầu lệch ảnh, nhảy hình hoặc đứng hình). "
            f"Xem lý do dưới từng clip; có thể chọn lại clip rồi Ghép lại, hoặc sửa prompt/ảnh rồi Thử lại.",
            step="quality", retryable=False)
    return clips


def _ramps(path, clip, job):
    """(màu, vị trí) kéo khung cuối được giữ của clip về ảnh gốc: ((gain, shift) | None, ma trận 2x3 | None)."""
    try:
        anchor = continuation.anchor(path)
        if not anchor.exists():
            continuation.restore_anchor(path, clip["qa"]["keep_frames"])
        frame = continuation.read_image(anchor)
        target = job["image_path"]
        return (continuation.color_transfer(frame, continuation.read_image(target)),
                continuation.body_transform(frame, target))
    except Exception as e:
        _log(f"job {job['id']}: không chỉnh được màu/vị trí {Path(path).name}: {e}")
        return None, None


def _start_ramp(path, clip, job, default=None):
    """(gain, shift) đưa màu khung đầu clip về ảnh đầu vào đã gửi Flow. Veo 3.1 Lite giữ nguyên ảnh đó (gần như
    không chỉnh), Omni vẽ lại cả khung đầu (vd. ngả đỏ): không chỉnh thì chỗ nối nhảy màu. None nếu không đo được."""
    start = clip.get("start") or default
    if not start or not Path(start).is_file():
        return None
    try:
        return continuation.color_transfer(continuation.read_image(path), continuation.read_image(start))
    except Exception as e:
        _log(f"job {job['id']}: không đo được màu khung đầu {Path(path).name}: {e}")
        return None


def assemble_job(job, clips):
    job_id = job["id"]
    use = [c for c in clips if c.get("use", True)]
    if not use:
        raise assemble.AssembleError("Chưa chọn clip nào để ghép.")
    settings = job["settings"]
    out = job_dir(job_id) / "source.mp4"
    chain = settings.get("mode") == "continuation"
    post = settings.get("interpolate") or settings.get("clean_logo")
    db.update(job_id, status="assembling", message=f"Đang ghép {len(use)} clip")

    def progress(done, total):
        _check_cancel(job_id)
        db.update(job_id, message=f"Đang ghép: cặp {done}/{total}")

    def encoding(done, total):
        _check_cancel(job_id)
        db.update(job_id, message=f"Xuất video trên CPU · {done}/{total} khung")

    smart = settings.get("smart_seams") and settings.get("mode") in ("continuation", "loop", "pool")
    reports, planned_parts = [], []

    def choose(parts):
        if not smart or len(parts) < 2:
            return parts
        def scan(i, total):
            db.update(job_id, message=f"CPU đang dựng thử mối nối {i}/{total}")

        def ask(views):
            if not seam_agent.available():
                return {}
            db.update(job_id, message=f"AGY đang so sánh {len(views)} mối nối")
            return seam_agent.ask(job_dir(job_id) / "work" / "seams", views, log=_log)

        target = round(assemble.source_seconds(job["target_seconds"]) * 24)
        tuned, rows = seam_review.plan(parts, settings, target, lambda: _check_cancel(job_id),
                                       ask if settings.get("seam_agent", True) else None,
                                       scan, bool(job.get("options", {}).get("cam_san_pham")))
        reports.extend(rows)
        planned_parts.extend(tuned)
        return tuned

    _fit_clips(job, clips, use)
    paths = [job_dir(job_id) / "clips" / c["file"] for c in use]
    if settings.get("mode") == "pool":
        # Ghép đoạn: tìm chỗ hai khung giống nhau (tư thế + hướng chuyển động) giữa mọi clip, dò chuỗi đoạn đủ thời
        # lượng, không theo thứ tự tạo; thiếu chất liệu thì dùng lại đoạn đã có ở chỗ nối êm (veo_source.pool).
        db.update(job_id, message=f"Đang tìm chỗ nối êm giữa {len(use)} clip")
        target_frames = round(assemble.source_seconds(job["target_seconds"]) * 24)
        parts, report = pool.build([(path, 0, c["qa"]["keep_frames"]) for path, c in zip(paths, use)],
                                   target_frames, lambda: _check_cancel(job_id))
        _log(f"job {job_id}: ghép đoạn: {len(report.get('segments') or [])} đoạn, nhảy lớn nhất "
             f"{report.get('worst_jump')} lần bước thường, dùng lại {report.get('reused_seconds')} s"
             + (f", bỏ clip trùng {report['duplicates']}" if report.get("duplicates") else ""))
        info = render.render(choose(parts), out, settings, encoding, intermediate=True)
        info["pool"] = report
        db.update(job_id, message="Đang làm đều nhịp chuyển động")
        info["pace"] = pace = render.even_pace(out, lambda: _check_cancel(job_id), encoding,
                                               min_frames=target_frames, seams=info.get("seams_at") or ())
        if pace.get("frames"):
            info.update(frames=pace["frames"], duration=pace["duration"])
    elif settings.get("mode") in ("original", "loop"):
        # Mọi clip bắt đầu từ ảnh gốc: màu mỗi clip chỉnh về ảnh gốc ở khung đầu và khung cắt (Veo đẩy màu nhẹ
        # trong mỗi clip), giữa hai clip là JOIN_FRAMES khung nội suy (vòng Omni: LOOP_JOIN_FRAMES, hai bên đều là ảnh
        # gốc). Video không lặp lại về đầu.
        parts = [(path, c["qa"]["keep_frames"], _ramps(path, c, job)[0], None,
                  _start_ramp(path, c, job, default=job["image_path"]))
                 for path, c in zip(paths, use)]
        join = LOOP_JOIN_FRAMES if settings.get("mode") == "loop" else JOIN_FRAMES
        if smart:
            parts = choose([(*p, join if i else 0, 0) for i, p in enumerate(parts)])
            info = render.render(parts, out, settings, encoding)
        else:
            info = render.render(parts, out, settings, encoding, join_frames=join)
    elif chain:
        # Màu mỗi clip được kéo dần về ảnh gốc tới khung nối, khớp với ảnh nối đã chỉnh màu mà clip sau bắt đầu.
        # Chỉ kéo màu/vị trí một clip về ảnh gốc khi clip sau bắt đầu từ khung đã xử lý (job cũ: khung thô, kéo
        # thì chỗ nối nhảy). Clip cuối video: chỉ kéo màu (không có clip sau để khớp vị trí). Video không lặp lại.
        # Clip bắt đầu lại từ ảnh gốc (chu kỳ quay về) hoặc khung đầu bị Omni vẽ lại: giữ khung đầu, nội suy từ
        # khung cắt clip trước (_join_for).
        parts = [(path, c["qa"]["keep_frames"],
                  *((_ramps(path, c, job)[0], None) if i == len(use) - 1 else
                    _ramps(path, c, job) if use[i + 1].get("prepared") else (None, None)),
                  _start_ramp(path, c, job) if i else None,
                  _join_for(c) if i else 0)
                 for i, (path, c) in enumerate(zip(paths, use))]
        if smart:
            parts = choose(parts)
            seams = reports
        else:
            # Rà chỗ nối: agent Antigravity (agy trên máy, đã đăng nhập) xem khung quanh từng chỗ nối và quyết định
            # cắt bao nhiêu khung cuối/đầu, chèn bao nhiêu khung nội suy. Không có agy: chỗ nào giật hơn 2,5 lần
            # chuyển động thường thì tự bỏ vài khung / chèn khung nội suy.
            advisor = None
            if _agent_cuts(settings):
                db.update(job_id, message="Agent đã chọn chỗ cắt từng clip: ghép thẳng, không chấm chỗ nối")
            elif settings.get("seam_agent", True) and seam_agent.available():
                db.update(job_id, message=f"Agent Antigravity đang xem {len(parts) - 1} chỗ nối giữa clip")

                def advisor(views):
                    _check_cancel(job_id)
                    return seam_agent.ask(job_dir(job_id) / "work" / "seams", views,
                                          log=lambda msg: _log(f"job {job_id}: {msg}"))
            else:
                db.update(job_id, message="Đang rà các chỗ nối giữa clip")
            parts, seams = ((parts, []) if _agent_cuts(settings) else
                            render.tune_seams(parts, lambda: _check_cancel(job_id), advisor))
            for x in seams:
                agent = (f"agent chọn cách {x['option']}/{x['options']}: {x['reason']}" if x.get("by") == "agent" else
                         f"{x['options']} cách đạt, agent không chọn" if x.get("options") else "")
                if x.get("changed"):
                    _log(f"job {job_id}: chỗ nối vào {x['clip']}: bước {x['before']} -> {x['after']} lần chuyển động "
                         f"thường, gia tốc {x['motion_before']} -> {x['motion_after']} lần thường (bỏ {x['cut_tail']} "
                         f"khung cuối, {x['cut_head']} khung đầu, thêm {x['added_frames']} khung nội suy"
                         f"{'; ' + agent if agent else ''})")
                elif agent:
                    _log(f"job {job_id}: chỗ nối vào {x['clip']}: giữ nguyên ({agent})")
        info = render.render(parts, out, settings, encoding, intermediate=True)  # even_pace xuất bản cuối
        info["seams"] = seams
        # Cắt bớt đoạn khựng (người gần đứng yên) rồi làm đều nhịp: bỏ nhịp nhích 8 khung của Veo và nhịp
        # "dừng rồi chạy" ở chỗ nối.
        db.update(job_id, message="Đang cắt đoạn khựng và làm đều nhịp chuyển động")
        info["pace"] = pace = render.even_pace(out, lambda: _check_cancel(job_id), encoding,
                                               min_frames=round(float(job["target_seconds"]) * 24),
                                               seams=info.get("seams_at") or (),
                                               cut_stalls=not _agent_cuts(settings))
        if pace.get("frames"):
            info.update(frames=pace["frames"], duration=pace["duration"])
        for a, b in pace.get("stalls", []):
            _log(f"job {job_id}: đoạn khựng giây {a}-{b}")
        # Bảng điểm giống mặt gốc (face_id): ảnh khung đầu / trung vị cả clip / điểm cắt — thấy mặt trôi ở clip nào.
        faces = [{"clip": c["file"], "start": c["qa"].get("face_ref"), "median": c["qa"].get("face_median"),
                  "end": c["qa"].get("face")} for c in use]
        if any(f["end"] is not None for f in faces):
            info["faces"] = faces
    else:
        raw = out.with_name("source.raw.mp4") if post else out
        info = assemble.assemble(paths, raw, target_seconds=assemble.source_seconds(job["target_seconds"]),
                                 keep_seconds=_keep(settings),
                                 blend_frames=int(settings.get("blend_frames", assemble.BLEND_FRAMES)),
                                 work_dir=str(job_dir(job_id) / "work"), progress=progress,
                                 turn_min_seconds=_turn_min(settings), turns=_turns(use, settings))
        if post:
            try:
                result = render.render([(raw, info["frames"])], out, settings, encoding)
                info.update({k: v for k, v in result.items() if k not in ("pairs", "clips_used")})
            finally:
                raw.unlink(missing_ok=True)
    if reports:
        info["seams"] = reports
        db.update(job_id, message="Đo lại mối nối trên video đã xuất")
        seam_review.verify(out, info, lambda: _check_cancel(job_id))
        if any(row.get("warning") and row.get("backup") for row in reports):
            db.update(job_id, message="Thử lại mối nối chưa đạt với phương án dự phòng")
            info = seam_review.retry_output(planned_parts, info, out, settings, lambda: _check_cancel(job_id),
                                            encoding, round(assemble.source_seconds(job["target_seconds"])*24))
            reports = info["seams"]
        for row in reports:
            _log(f"job {job_id} → {row['clip']}: {row['by']} · {row.get('seconds')}s · "
                 f"{row.get('warning') or row.get('final')}")
    _check_cancel(job_id)
    note = f"Xong: source {info['duration']:.1f}s từ {info['clips_used']} clip"
    target = float(job["target_seconds"])
    if info["duration"] < target - 0.05 and (chain or settings.get("mode") in ("original", "pool", "loop")):
        note += f" · ngắn hơn mục tiêu {target:g}s (không lặp lại video)"  # vd. đã bỏ chọn bớt clip rồi ghép lại
    elif info["duration"] < target - 0.05:
        db.update(job_id, message=f"Lặp source {info['duration']:.1f}s cho đủ {target:g}s")
        looped = out.with_name("source.loop.mp4")
        assemble.loop_to(out, looped, target)
        os.replace(looped, out)
        info.update(source_seconds=info["duration"], duration=round(target, 3), looped=True)
        note += f" · lặp lại cho đủ {target:g}s"
    if info.get("pace", {}).get("cut_frames"):
        note += f" · cắt {info['pace']['cut_frames']} khung ở {len(info['pace']['stalls'])} đoạn khựng"
    ends = [f["end"] for f in info.get("faces", []) if f["end"] is not None]
    if ends:
        note += f" · giống mặt gốc thấp nhất {min(ends):.2f}"
    if settings.get("clean_logo"):
        note += f" · xử lý nền xanh {info['cleaned_frames']} khung"
    if info["pairs"] > len(use):
        note += f" (thiếu clip nên dùng lặp lại — {info['pairs']} cặp)"
    bad = _bad(clips)
    if bad:
        note += f" · đã tự loại {bad} clip lỗi"
    fixed = [x for x in info.get("seams") or [] if x.get("changed")]
    if fixed:
        note += f" · đã làm mượt {len(fixed)}/{len(info['seams'])} chỗ nối"
    asked = [x for x in info.get("seams") or [] if x.get("by") == "agent"]
    if asked:
        note += f" · agent Antigravity chọn cách cắt {len(asked)} chỗ nối"
    db.update(job_id, message="Đang kiểm tra source")
    try:
        info["check"] = quality.check_source(out)
        warnings = [r for r in reports if r.get("warning")]
        if warnings:
            msg = f"{len(warnings)} mối nối cần xem lại"
            old = info["check"].get("problem")
            info["check"].update(ok=False, problem=f"{old} · {msg}" if old else msg)
        if not info["check"]["ok"]:
            note += f" · CẦN XEM LẠI: {info['check']['problem']}"
    except Exception as e:
        _log(f"job {job_id}: source check failed: {e}")
    _check_cancel(job_id)
    folder = _drive_folder()
    if folder and job.get("drive_folder"):
        folder = job["drive_folder"]  # job akali: folder kết quả veo__job<id>; job tay: thư mục ngày xong lần đầu
    db.update(job_id, status="done", output_path=str(out), output_info=info, message=note, error=None,
              error_retryable=None, **db.drive_queue_fields(folder))
    _DRIVE_WAKE.set()


def run_job(job):
    job_id = job["id"]
    try:
        if job["status"] == "running":
            clips = generate_clips(job)
        else:
            clips = _existing_clips(job)
            if job["settings"].get("mode") in ("continuation", "original", "pool", "loop"):
                review_clips(job, clips)
        _check_cancel(job_id)
        assemble_job(db.get_job(job_id) or job, clips)
        _log(f"job {job_id}: done")
        return True
    except Cancelled:
        db.update(job_id, status="cancelled", message="Đã huỷ")
    except flow.NotLoggedIn as e:
        db.update(job_id, status="pending", message=str(e), debug=e.debug)
        return False
    except flow.FlowError as e:
        if isinstance(e, flow.OutOfCredits):
            flow.remember_credits(True)
        # Veo từ chối chính sách / mọi clip đều lỗi: máy khác cùng ảnh và prompt cũng hỏng y hệt.
        db.update(job_id, status="failed", error=str(e), message=str(e), debug=e.debug,
                  error_retryable=int(e.step not in ("policy", "quality")))
    except assemble.AssembleError as e:
        db.update(job_id, status="failed", error=str(e), message=str(e), error_retryable=0)
    except Exception as e:  # lỗi không lường trước: không để worker chết, ghi lại để xem log
        traceback.print_exc()
        db.update(job_id, status="failed", error=f"Lỗi không xác định: {e}", message=f"Lỗi không xác định: {e}",
                  error_retryable=1)
    return True


# ---------------------------------------------------------------- đẩy source lên Google Drive
# Như queue_worker (job render): một thread đẩy LẦN LƯỢT, 1 lần + thử lại sau 10/30/60 s, vẫn hỏng thì hẹn 5 tiếng.
# Hàng chờ nằm trong DB nên tắt/bật worker giữa chừng không mất video. Chạy ngoài vòng tạo clip: mạng chậm không
# giữ Flow chờ.
DRIVE_RETRY_DELAYS = (10, 30, 60)
DRIVE_RETRY_LATER_SECONDS = 5 * 3600
DRIVE_POLL_SECONDS = 5
_DRIVE_WAKE = threading.Event()


def _drive_folder():
    """Thư mục con trên Drive (ngày xong job, dd-mm-yyyy — như job render), None nếu máy không bật Drive."""
    if gdrive is None:
        _log(f"không đẩy Drive (thiếu thư viện google: {_GDRIVE_IMPORT_ERROR})")
        return None
    if not gdrive.drive_enabled():
        return None
    return datetime.now().strftime("%d-%m-%Y")


def _drive_name(job):
    """Tên file trên Drive: tên source (chỉ ASCII) + số job, vd. "Nguoi_mau_ao_do_veo12.mp4"."""
    ascii_name = unicodedata.normalize("NFKD", str(job["name"]).replace("đ", "d").replace("Đ", "D"))
    stem = re.sub(r"[^A-Za-z0-9]+", "_", ascii_name.encode("ascii", "ignore").decode("ascii")).strip("_")
    return f"{stem[:120] or 'source'}_veo{job['id']}.mp4"


def _sleep_while(is_running, seconds):
    deadline = time.monotonic() + seconds
    while is_running() and time.monotonic() < deadline:
        time.sleep(min(1.0, deadline - time.monotonic()))
    return is_running()


def _upload_one(job, is_running):
    job_id, path, folder = job["id"], job.get("output_path"), job.get("drive_folder")
    if not path or not Path(path).is_file():
        db.drive_upload_give_up(job_id, f"không còn file source để đẩy lên Drive: {path}")
        _log(f"job {job_id}: bỏ đẩy Drive, không còn file ({path})")
        return
    last_error, attempts = None, 0
    for delay in (0, *DRIVE_RETRY_DELAYS):
        if delay:
            _log(f"job {job_id}: đẩy Drive thử lại {attempts}/{len(DRIVE_RETRY_DELAYS)} sau {delay}s")
            if not _sleep_while(is_running, delay):
                return
            if not db.is_drive_pending(job_id):  # đang ghép lại hoặc đã xoá job
                return
        attempts += 1
        try:
            if gdrive is None or not gdrive.drive_enabled():
                raise RuntimeError("máy chưa bật upload Google Drive")
            info = gdrive.upload_file(path, name=_drive_name(job), subfolder=folder)
        except Exception as e:
            last_error = e
            _log(f"job {job_id}: đẩy Drive lỗi (lần {attempts}) [{folder}]: {e}")
            continue
        db.drive_upload_succeeded(job_id, info.get("webViewLink"), attempts)
        _log(f"job {job_id}: đã đẩy Drive [{folder}] -> {info.get('webViewLink')}")
        return
    db.drive_upload_round_failed(job_id, last_error, attempts, DRIVE_RETRY_LATER_SECONDS)
    _log(f"job {job_id}: đẩy Drive hỏng {attempts} lần liền, hẹn {DRIVE_RETRY_LATER_SECONDS // 3600} tiếng sau")


def drive_upload_loop(is_running=lambda: True):
    while is_running():
        try:
            if app_updater.update_pending():
                _sleep_while(is_running, DRIVE_POLL_SECONDS)
                continue
            job = db.next_drive_upload()
            if job is None:
                _DRIVE_WAKE.wait(DRIVE_POLL_SECONDS)
                _DRIVE_WAKE.clear()
                continue
            with app_updater.drive_uploading():
                _upload_one(job, is_running)
        except Exception as e:  # không để thread đẩy Drive chết
            _log(f"lỗi vòng đẩy Drive (chạy tiếp): {e}")
            _sleep_while(is_running, DRIVE_POLL_SECONDS)


def main():
    if not _acquire_worker_lock():
        return
    db_main.init_db()
    db.init_db()
    db.recover_interrupted()
    threading.Thread(target=drive_upload_loop, daemon=True, name="veo-drive-upload").start()
    _log("started")
    login_wait_until = 0.0
    while True:
        if app_updater.update_pending():
            time.sleep(POLL_SECONDS)
            continue
        if time.time() < login_wait_until:
            time.sleep(POLL_SECONDS)
            continue
        job = db.claim_next()
        if job is None:
            time.sleep(POLL_SECONDS)
            continue
        _log(f"job {job['id']} ({job['status']}): {job['name']}")
        if not run_job(job):
            # Chưa đăng nhập Google: job đã quay về hàng chờ; đợi rồi thử lại (người dùng đăng nhập trong lúc đó).
            login_wait_until = time.time() + LOGIN_RETRY_SECONDS


if __name__ == "__main__":
    main()
