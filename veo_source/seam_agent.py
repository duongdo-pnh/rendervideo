"""Nhờ agent Antigravity (CLI `agy`, đã đăng nhập tài khoản Google trên máy) nhìn ảnh ở hai chỗ máy đo không thấy:

1. ask_anchor — cuối mỗi clip nối tiếp: chọn ảnh nối trong vài khung ứng viên analyze đã lọc (mặt giống, miệng
   khép, ít nhoè) và tả bằng lời động tác đang làm dở ở khung đó, để prompt clip sau làm tiếp đúng đà. Veo chỉ thấy
   một ảnh tĩnh nên không biết tay đang đi lên hay xuống: job 37 clip sau đảo chiều ngay sau chỗ nối; MediaPipe chỉ
   tả được "đầu dịch nhẹ sang phải".
2. ask — lúc ghép: mỗi chỗ nối có vài cách cắt render.tune_seams đã chấm điểm (gia tốc, bước điểm ảnh); agent xem
   từng cách (khung cuối clip trước, khung giữa đoạn nội suy, khung đầu clip sau) rồi chọn một. Trước 21/12 agent tự
   nghĩ số khung cắt chỉ dựa vào tốc độ ghi trên ảnh nhỏ: job 41 cả 3 đề xuất đều làm chỗ nối xấu hơn và bị bỏ.
   Agent có thể từ chối cả nhóm nếu mọi phương án đều có lỗi nhìn thấy được.

Agent mở ảnh bằng công cụ đọc file của nó (chạy trong thư mục chứa ảnh) và trả JSON theo schema. Không có agy / chưa
đăng nhập / hết hạn mức / lỗi / quá giờ: trả None hoặc {}, app dùng lựa chọn tốt nhất theo điểm như cũ."""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

TIMEOUT = 600        # giây cho một lượt hỏi
THUMB_W = 200        # khung trong tờ chỗ nối (đủ thấy tay đang ở đâu; 160 trước đây quá nhỏ)
CONTEXT_W = 160      # khung ngữ cảnh trong tờ ảnh nối
CANDIDATE_W = 300    # khung ứng viên trong tờ ảnh nối
# Mọi ô chỉ cắt vùng đang cử động (người mẫu), chung một vùng cho cả tờ: cảnh toàn thân 720x1280 thu về 200 px rộng
# thì tay chỉ còn vài điểm ảnh (job 39). Vùng = chỗ điểm ảnh đổi nhiều qua các khung, nới FOCUS_PAD mỗi phía, không
# nhỏ hơn FOCUS_MIN cạnh khung.
FOCUS_PAD = 0.12
FOCUS_MIN = 0.4
COLS = 8
SEAM_TAIL = 4        # khung cuối clip trước mỗi cách cắt cho agent xem
SEAM_HEAD = 4        # khung đầu clip sau
EFFORT_SEAMS = os.environ.get("VEO_AGENT_EFFORT_SEAMS", "low")      # chọn trong vài cách đã chấm: việc nhẹ
EFFORT_ANCHOR = os.environ.get("VEO_AGENT_EFFORT_ANCHOR", "medium")  # đọc động tác qua nhiều khung rồi viết lời
MOTION_MAX_CHARS = 400
QUOTA_PAUSE = 3600  # hết hạn mức mà không đọc được giờ mở lại: thôi hỏi chừng này giây

SEAM_PROMPT = """You are a video editor joining consecutive AI-generated clips (24 fps) of the same model, who is
presenting/selling something to the camera, into one continuous shot. There are {count} joins, one image each in the
current directory:
{files}
Open each image with your file viewing tool and look at it carefully. Do not run commands, do not write or edit
files, do not use any other tool.

Option 1 is the CPU preference. Jump and acceleration are relative motion estimates.
Check the actual images for visual defects even when these numbers look good.
What only you can see, and what decides the choice:
- the head, both hands and the product move on smoothly from A-{tail}..A-1 into B1..B{head}: the same direction,
  no hand or head jumping to another place, no gesture reversing or restarting,
- the in-between frame (marked "+N", N in-between frames; "direct" = none) is clean: no double image, no ghost or
  extra fingers, no melting face or product,
- hands and fingers look natural, eyes are open, the face is the same person on both sides, the product does not
  disappear or change, no text or logo pops up.

Each image shows the OPTIONS for one join, one option per row (big number on the left). In a row, from left to
right: the last {tail} frames of clip A (A-{tail} ... A-1), the middle in-between frame, then the first {head} frames
of clip B (B1 ... B{head}). These are previews before final encoding and retiming. Additional detail rows, if present, show close-ups for that option.
{facts}
Choose a higher option only when you see a concrete problem in option 1 (name it) that the other option does not
have. If they look equally good, choose 1. If ALL options have visible defects that make the
join unacceptable (e.g. a warped face or product), return option 0 and explain the defect.
Do not choose 0 for uncertainty. Write the reason in Vietnamese.
Answer only with the JSON object: "joins" lists one entry per image, with "image" set to its file name, "option"
the chosen option number, and a short "reason" naming what you saw."""

ANCHOR_PROMPT = """The image {file} in the current directory shows the end of an AI-generated video clip (24 fps)
of a model presenting/selling something to the camera. Open it with your file viewing tool and look at it carefully.
Do not run commands, do not write or edit files, do not use any other tool.

Top rows: frames from the last {seconds:.1f} s of the clip in time order, each labelled with its time; frames that
are candidates are also labelled C1, C2, ... Next row: the {count} candidates C1 ... C{count} enlarged.{face_rows}
The next clip will start from ONE candidate frame. The AI video model will only see that single still frame, so it
does not know which way the body is moving: you will tell it in words. Whatever is wrong in that frame (a changed
face, half-closed eyes, a deformed hand) is copied into the whole next clip and gets worse from there.

1. Choose the best start frame among the candidates:{face_rule}
   - sharp (no motion blur, no morphing), both hands clearly visible with natural fingers, eyes fully open, mouth
     closed or a closed-lip smile, the product (if any) clearly held,
   - a pose that is easy to continue naturally, ideally the moment one gesture is finishing.
   If the candidates are about equally good, choose C1 (the best by automatic measures).
2. Describe in Vietnamese, in one or two short sentences, ONLY the movement you can actually see in the frames up
   to the chosen frame: which body part is moving (đầu, tay ở bên trái khung hình, tay ở bên phải khung hình, thân
   người, sản phẩm) and in which direction (lên, xuống, sang trái/phải khung hình, ra phía trước, vào gần người), and
   that it keeps going smoothly the same way for a moment (for example: "Tay ở bên phải khung hình đang hạ dần từ
   ngang ngực xuống, tiếp tục hạ êm thêm một chút theo cùng hướng."). Do not invent a new gesture or say what comes
   next, and never ask the model to stand still, hold or pause. Name hands by their side in the image ("bên
   trái/phải khung hình"), never as the model's own left/right. Only describe movement: not the clothes, background
   or face, no speaking or lip movement. If almost nothing moves, say only which body part moves slightly and in
   which direction.
Answer only with the JSON object: "choice" = the chosen candidate number (1 for C1), "motion" = the Vietnamese
description, "reason" = a short reason for the choice."""

FACE_ROWS = """
Bottom row: face close-ups. REF = the original photo of this model (the identity that must be kept), then the face
of each candidate with its automatic face-similarity score to REF (1.00 = identical; this small face only reaches
about 0.6-0.7 even when correct; below about 0.45 the face is drifting to another person)."""
FACE_RULE = """
   - the face looks most like REF: same face shape, jaw and cheeks, eyes, nose and mouth (the most important rule:
     the face drifts a little in every clip, so start each clip from the frame closest to REF),"""

REVIEW_PROMPT = """The image {file} in the current directory shows a whole AI-generated video clip (24 fps, {seconds:.1f}
s) of a model presenting/selling something to the camera. Open it with your file viewing tool and look at it
carefully. Do not run commands, do not write or edit files, do not use any other tool.

Top rows: frames of the clip in time order, every {step:.2f} s, each labelled with its time in seconds. Bottom rows:
face close-ups. Each face row starts with REF = the original photo of this model (the identity that must be kept),
then the face at the labelled time with its automatic face-similarity score to REF (1.00 = identical; this small face
only reaches about 0.6-0.7 even when correct; a clear drop compared with the start of the clip, or below about 0.45,
means the face is changing).

This clip is one piece of a longer video: we keep it from the start up to a cut point, and the next clip starts
from the frame at the cut point, copying everything in that frame. AI video often deforms over time. Find where it
goes wrong so we cut before it.

1. "good_until": the time label of the LAST frame up to which everything is still right. Something is wrong when:
   the face turns into a different person (compare with REF: face shape, jaw, cheeks, eyes, nose, mouth), eyes are
   closed or half-closed for more than a blink, the mouth opens wide, a hand or fingers are deformed, melting, merged
   or extra, an arm or the body bends unnaturally, the product or clothes change, disappear or morph, text or a logo
   appears, the head turns away so that the face is in profile or hidden for more than half a second, or the person
   suddenly jumps to another place. Lighting or tiny texture changes are fine. If nothing goes wrong, give the time
   of the last frame.
2. "cut": the time label (not later than good_until) of the best frame to cut at and start the next clip from:
   the face looks most like REF, eyes fully open, mouth closed or a closed-lip smile, both hands clearly visible
   with natural fingers, the product clearly held, sharp, ideally the moment one gesture is finishing. Prefer later
   frames when they are about equally good (a longer clip is better), but never a frame with any problem above.
3. "motion": in Vietnamese, one or two short sentences describing ONLY the movement you can see in the frames
   just before the cut: which body part moves (đầu, tay ở bên trái khung hình, tay ở bên phải khung hình, thân
   người, sản phẩm) and in which direction (lên, xuống, sang trái/phải khung hình, ra phía trước, vào gần người),
   and that it keeps going smoothly the same way for a moment. Do not invent a new gesture, never ask the model to
   stand still, hold or pause. Name hands by their side in the image, never as the model's own left/right. Only
   movement: not clothes, background or face, no speaking.
4. "problem": a short description of the first thing that goes wrong and when, or "" if nothing goes wrong.
5. "closest": the time label (not later than good_until) of the frame whose whole pose (head, both hands, body)
   AND face are closest to REF. If the next clip has to start again from the original photo, the video jumps from
   that frame to REF, so the closer it is, the less the jump shows.
6. "restart": true if the next clip should start again from the original photo instead of continuing from the cut
   frame: the face at the cut frame no longer clearly looks like the same person as REF (even if it changed only
   slowly and is not "wrong" yet), or the clip had to be stopped early because it went wrong. Otherwise false.
Answer only with the JSON object with "good_until", "cut", "motion", "problem", "closest", "restart" and a short
"reason"."""
REVIEW_SCHEMA = {"type": "object",
                 "properties": {"good_until": {"type": "number"}, "cut": {"type": "number"},
                                "motion": {"type": "string"}, "problem": {"type": "string"},
                                "closest": {"type": "number"}, "restart": {"type": "boolean"},
                                "reason": {"type": "string"}},
                 "required": ["good_until", "cut", "motion", "problem", "closest", "restart", "reason"]}
REVIEW_STEP = 8        # khung (1/3 s) giữa hai khung trong tờ duyệt clip
REVIEW_FACE_STEP = 12  # khung (0,5 s) giữa hai ảnh mặt
REVIEW_COLS = 8
FACE_W = 140
EFFORT_REVIEW = os.environ.get("VEO_AGENT_EFFORT_REVIEW", "medium")


_SEAM_ENTRY = {"type": "object",
               "properties": {"image": {"type": "string"}, "option": {"type": "integer"},
                              "reason": {"type": "string"}},
               "required": ["image", "option", "reason"]}
SEAM_SCHEMA = {"type": "object", "properties": {"joins": {"type": "array", "items": _SEAM_ENTRY}},
               "required": ["joins"]}
ANCHOR_SCHEMA = {"type": "object",
                 "properties": {"choice": {"type": "integer"}, "motion": {"type": "string"},
                                "reason": {"type": "string"}},
                 "required": ["choice", "motion", "reason"]}

_status = {"at": 0.0, "ok": False}


def binary():
    found = shutil.which("agy")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "agy"
    return str(local) if local.exists() else None


def available():
    """Có agy, đã đăng nhập (`agy login --status` = 0) và không đang hết hạn mức. Nhớ kết quả 10 phút."""
    if time.time() < _status.get("paused_until", 0):
        return False
    if time.time() - _status["at"] < 600:
        return _status["ok"]
    exe, ok = binary(), False
    if exe:
        try:
            ok = subprocess.run([exe, "login", "--status"], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
    _status.update(at=time.time(), ok=ok)
    return ok


def _pause_on_quota(error):
    """`Individual quota reached ... Resets in 38h45m14s.` -> thôi hỏi tới lúc mở lại hạn mức."""
    if "quota" not in error.lower() and "RESOURCE_EXHAUSTED" not in error:
        return
    m = re.search(r"Resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", error)
    wait = (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)) if m else 0
    _status["paused_until"] = time.time() + (wait or QUOTA_PAUSE)


def _run(work_dir, prompt, schema, effort, log):
    """Một lượt hỏi agy trong work_dir. Trả câu trả lời (dict theo schema) hoặc None. Lưu nguyên văn vào agent.json."""
    exe = binary()
    if not exe:
        return None
    try:
        run = subprocess.run([exe, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(schema),
                              "--effort", effort, "--print-timeout", f"{TIMEOUT}s"],
                             cwd=work_dir, capture_output=True, text=True, timeout=TIMEOUT + 30)
        (Path(work_dir) / "agent.json").write_text(run.stdout or "", encoding="utf-8")
        result = json.loads(run.stdout.strip().splitlines()[-1]) if run.stdout.strip() else {}
        if not isinstance(result, dict):
            return None
        if result.get("status") != "SUCCESS":
            error = result.get("error") or run.stderr.strip()[-300:] or f"mã thoát {run.returncode}"
            _pause_on_quota(error)
            log(f"agent Antigravity lỗi: {error}")
            return None
        answer = result.get("structured_output") or json.loads(result.get("response") or "{}")
        return answer if isinstance(answer, dict) else None
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as e:
        log(f"agent Antigravity không trả lời được: {e}")
        return None


def focus_box(frames):
    """(x0, y0, x1, y1) vùng đang cử động qua các khung, theo tỉ lệ 0-1; không thấy cử động: cả khung."""
    import cv2
    import numpy as np
    if len(frames) < 2:
        return 0.0, 0.0, 1.0, 1.0
    small = np.stack([cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (90, 160) if f.shape[0] >= f.shape[1]
                                 else (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32) for f in frames])
    spread = small.std(axis=0)
    level = np.percentile(spread, 99)
    if level < 2.0:
        return 0.0, 0.0, 1.0, 1.0
    mask = cv2.morphologyEx((spread > 0.25 * level).astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return 0.0, 0.0, 1.0, 1.0
    h, w = spread.shape
    box = []
    for lo, hi, size in ((xs.min() / w, (xs.max() + 1) / w, None), (ys.min() / h, (ys.max() + 1) / h, None)):
        lo, hi = max(0.0, lo - FOCUS_PAD), min(1.0, hi + FOCUS_PAD)
        if hi - lo < FOCUS_MIN:
            mid = min(max((lo + hi) / 2, FOCUS_MIN / 2), 1 - FOCUS_MIN / 2)
            lo, hi = mid - FOCUS_MIN / 2, mid + FOCUS_MIN / 2
        box.append((lo, hi))
    (x0, x1), (y0, y1) = box
    return x0, y0, x1, y1


def _crop(frame, box):
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = box
    return frame[round(y0 * h):max(round(y0 * h) + 1, round(y1 * h)), round(x0 * w):max(round(x0 * w) + 1,
                                                                                          round(x1 * w))]


def _cell(frame, text, colour, width, label=22, scale=0.5):
    import cv2
    import numpy as np
    h0, w0 = frame.shape[:2]
    th = round(width * h0 / w0)
    img = np.full((th + label, width, 3), 255, np.uint8)
    img[label:] = cv2.resize(frame, (width, th), interpolation=cv2.INTER_AREA)
    cv2.putText(img, text, (4, label - 6), cv2.FONT_HERSHEY_SIMPLEX, scale, colour, 1, cv2.LINE_AA)
    return img


def _blank(like, text=""):
    import cv2
    import numpy as np
    img = np.full_like(like, 235)
    if text:
        cv2.putText(img, text, (8, img.shape[0] // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (90, 90, 90), 2, cv2.LINE_AA)
    return img


def _write(img, out):
    import cv2
    if not cv2.imwrite(str(out), img):
        raise OSError(f"không ghi được {out}")
    return out


def seam_sheet(options, out):
    """Tờ ảnh một chỗ nối: mỗi hàng một cách cắt — số thứ tự, SEAM_TAIL khung cuối clip A, khung giữa đoạn nội suy,
    SEAM_HEAD khung đầu clip B."""
    import cv2
    import numpy as np
    box = focus_box([f for o in options for f in o["tail"] + o["head"]])
    cut = lambda f: _crop(f, box)
    rows = []
    for k, o in enumerate(options, 1):
        tail = [_cell(cut(f), f"A-{len(o['tail']) - i}", (160, 60, 0), THUMB_W) for i, f in enumerate(o["tail"])]
        head = [_cell(cut(f), f"B{i + 1}", (0, 110, 230), THUMB_W) for i, f in enumerate(o["head"])]
        mid = (_cell(cut(o["mid"]), f"+{o['bridge']}", (0, 140, 0), THUMB_W) if o.get("mid") is not None
               else _blank(tail[-1], "direct"))
        cells = tail + [mid] + head
        number = np.full((cells[0].shape[0], 110, 3), 255, np.uint8)
        cv2.putText(number, str(k), (12, number.shape[0] // 2 + 15), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 3,
                    cv2.LINE_AA)
        if o.get("step") is not None:
            for y, text in ((number.shape[0] // 2 + 45, f"jump {o['step']:.1f}"),
                            (number.shape[0] // 2 + 68, f"accel {o['motion']:.1f}")):
                cv2.putText(number, text, (6, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA)
        rows.append(np.hstack([number] + cells))
        # Ảnh cận cùng tọa độ qua biên, kể cả khi vùng chuyển động chính ở nơi khác.
        boxes = [b for name, b in o.get("boxes", {}).items() if name != "ảnh"]
        if boxes:
            seq = [o["tail"][-1], o.get("mid") if o.get("mid") is not None else o["head"][0], o["head"][-1]]
            crops = [cv2.resize(_crop(f, b), (138, 138)) for b in boxes for f in seq]
            strip = np.hstack(crops)
            if strip.shape[1] > rows[-1].shape[1]:
                strip = cv2.resize(strip, (rows[-1].shape[1], 138))
            rows.append(cv2.copyMakeBorder(strip, 0, 0, 0, rows[-1].shape[1]-strip.shape[1], cv2.BORDER_CONSTANT))
        rows.append(np.full((8, rows[-1].shape[1], 3), (0, 0, 200), np.uint8))
    return _write(np.vstack(rows[:-1]), out)


def anchor_sheet(context, candidates, out, faces=None):
    """Tờ ảnh nối: các khung ngữ cảnh theo thời gian (nhãn giây, khung ứng viên ghi thêm Ck), rồi hàng ứng viên phóng
    to. context: [(khung, giây, nhãn ứng viên | "")]; candidates: [(khung, giây)]."""
    import numpy as np
    box = focus_box([f for f, _, _ in context])
    cut = lambda f: _crop(f, box)
    cells = [_cell(cut(f), f"{t:.2f}s {mark}".strip(), (0, 0, 200) if mark else (60, 60, 60), CONTEXT_W)
             for f, t, mark in context]
    cells += [_blank(cells[0])] * (-len(cells) % COLS)
    rows = [np.hstack(cells[i:i + COLS]) for i in range(0, len(cells), COLS)]
    width = rows[0].shape[1]
    big = [_cell(cut(f), f"C{i + 1}  {t:.2f}s", (0, 0, 200), CANDIDATE_W, label=30, scale=0.8)
           for i, (f, t) in enumerate(candidates)]
    strip = np.hstack(big)
    if strip.shape[1] < width:
        strip = np.hstack([strip, np.full((strip.shape[0], width - strip.shape[1], 3), 255, np.uint8)])
    elif strip.shape[1] > width:
        rows = [np.hstack([r, np.full((r.shape[0], strip.shape[1] - width, 3), 255, np.uint8)]) for r in rows]
        width = strip.shape[1]
    gap = np.full((10, width, 3), (0, 0, 200), np.uint8)
    parts = rows + [gap, strip]
    if faces is not None:
        if faces.shape[1] > width:
            parts = [np.hstack([r, np.full((r.shape[0], faces.shape[1] - width, 3), 255, np.uint8)]) for r in parts]
            width = faces.shape[1]
        elif faces.shape[1] < width:
            faces = np.hstack([faces, np.full((faces.shape[0], width - faces.shape[1], 3), 255, np.uint8)])
        parts += [np.full((10, width, 3), (0, 0, 200), np.uint8), faces]
    return _write(np.vstack(parts), out)


def seam_facts(names, views):
    """Số đo từng cách cắt, cho agent đọc cùng ảnh (đúng như in bên trái mỗi hàng)."""
    lines = []
    for name, i in names.items():
        options = views[i]
        handoff = " (detail handover)" if any(o.get("handoff") for o in options) else ""
        lines.append(f"{name}{handoff}:")
        for k, o in enumerate(options, 1):
            cut = []
            if o.get("cut_tail"):
                cut.append(f"drops the last {o['cut_tail']} frame(s) of A")
            if o.get("cut_head"):
                cut.append(f"drops the first {o['cut_head']} frame(s) of B")
            cut.append(f"{o['bridge']} in-between frame(s)" if o.get("bridge") else "direct cut")
            numbers = (f"jump {o['step']:.1f}, accel {o['motion']:.1f}; " if o.get("step") is not None else "")
            lines.append(f"  {k}: {numbers}{', '.join(cut)}")
    return "\n".join(lines) + "\n"


def _face_crop(frame, size):
    """Ảnh mặt lớn nhất (vuông, size px) hoặc None."""
    import cv2
    from . import face_id
    b = face_id.box(frame)
    if b is None:
        return None
    x0, y0, x1, y1 = b
    cx, cy, half = (x0 + x1) / 2, (y0 + y1) / 2, max(x1 - x0, y1 - y0) * 0.8
    h, w = frame.shape[:2]
    x0, x1 = int(max(0, cx - half)), int(min(w, cx + half))
    y0, y1 = int(max(0, cy - half)), int(min(h, cy + half))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return cv2.resize(frame[y0:y1, x0:x1], (size, size), interpolation=cv2.INTER_CUBIC)


def face_strip(original, candidates, scores, width):
    """Hàng ảnh mặt: REF (ảnh gốc) rồi mặt từng ứng viên kèm điểm giống; None nếu không tìm được mặt."""
    import cv2
    import numpy as np
    ref = cv2.imread(str(original)) if original else None
    if ref is None:
        return None
    crops = []
    for frame, label in [(ref, "REF")] + [(f, f"C{i + 1}" + (f" {s:.2f}" if s is not None else ""))
                                          for i, ((f, _), s) in enumerate(zip(candidates, scores))]:
        face = _face_crop(frame, 240)
        if face is None:
            if label == "REF":
                return None
            crops.append(_blank(crops[0], f"{label}: no face"))
            continue
        crops.append(_cell(face, label, (0, 120, 0) if label == "REF" else (0, 0, 200), 240, label=30, scale=0.8))
    strip = np.hstack(crops)
    if strip.shape[1] < width:
        strip = np.hstack([strip, np.full((strip.shape[0], width - strip.shape[1], 3), 255, np.uint8)])
    return strip


def ask(work_dir, views, log=lambda msg: None):
    """Chọn cách cắt cho mọi chỗ nối trong MỘT lần gọi (mỗi lần gọi agy tốn ~12k token khởi động).
    views: {i: [cách cắt {"tail": [khung], "mid": khung | None, "head": [khung], "bridge": số khung nội suy}, ...]}
    — chỉ chỗ nối có từ 2 cách. Trả về {i: {"option": chỉ số (0 = cách đầu), "reason"}}; lỗi thì {}."""
    views = {i: v for i, v in views.items() if len(v) >= 2}
    if not binary() or not views:
        return {}
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        names = {}
        for i, options in sorted(views.items()):
            names[f"seam_{i:02d}.png"] = i
            seam_sheet(options, work_dir / f"seam_{i:02d}.png")
    except (OSError, ValueError, KeyError, IndexError) as e:
        log(f"agent Antigravity: không dựng được ảnh chỗ nối: {e}")
        return {}
    prompt = SEAM_PROMPT.format(count=len(names), files="\n".join(f"- {f}" for f in names), tail=SEAM_TAIL,
                                head=SEAM_HEAD, facts=seam_facts(names, views))
    answer = _run(work_dir, prompt, SEAM_SCHEMA, EFFORT_SEAMS, log) or {}
    out = {}
    for entry in answer.get("joins", []) if isinstance(answer.get("joins"), list) else []:
        if not isinstance(entry, dict):
            continue
        i = names.get(str(entry.get("image", "")).strip())
        if i is None or i in out:
            continue
        option = entry.get("option")
        if type(option) is not int or not isinstance(entry.get("reason"), str):
            continue
        reason = entry["reason"].strip()[:300]
        if option == 0 and reason:
            out[i] = {"reject": True, "reason": reason}
        elif 1 <= option <= len(views[i]):
            out[i] = {"option": option-1, "reason": reason}
    return out


def ask_anchor(work_dir, context, candidates, log=lambda msg: None, info=None):
    """Chọn ảnh nối trong `candidates` [(khung, giây)] (cái đầu = tốt nhất theo analyze) và tả động tác đang làm dở.
    context: [(khung, giây, nhãn ứng viên | "")] theo thời gian. Trả {"choice": chỉ số, "motion": lời tả,
    "reason"} hoặc None."""
    if not binary() or not candidates or not context:
        return None
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    info = info or {}
    faces = None
    try:
        faces = face_strip(info.get("original"), candidates,
                           list(info.get("faces") or []) + [None] * len(candidates), CANDIDATE_W * len(candidates))
    except Exception as e:  # ảnh mặt chỉ là phần thêm: lỗi thì hỏi như cũ
        log(f"agent Antigravity: không dựng được hàng ảnh mặt: {e}")
    try:
        anchor_sheet(context, candidates, work_dir / "anchor.png", faces)
    except (OSError, ValueError, IndexError) as e:
        log(f"agent Antigravity: không dựng được ảnh ứng viên: {e}")
        return None
    seconds = context[-1][1] - context[0][1] + 1 / 24
    prompt = ANCHOR_PROMPT.format(file="anchor.png", seconds=seconds, count=len(candidates),
                                  face_rows=FACE_ROWS if faces is not None else "",
                                  face_rule=FACE_RULE if faces is not None else "")
    answer = _run(work_dir, prompt, ANCHOR_SCHEMA, EFFORT_ANCHOR, log)
    if not answer:
        return None
    try:
        k = int(answer.get("choice")) - 1
    except (TypeError, ValueError):
        return None
    motion = " ".join(str(answer.get("motion") or "").split())[:MOTION_MAX_CHARS]
    if not 0 <= k < len(candidates):
        return None
    if motion and motion[-1] not in ".!?":
        motion += "."
    return {"choice": k, "motion": motion, "reason": str(answer.get("reason", ""))[:300]}


def review_sheet(frames, faces, ref_face, out):
    """Tờ duyệt clip: frames [(khung, giây)] theo thời gian (cắt vùng cử động), rồi các hàng ảnh mặt, mỗi hàng bắt
    đầu bằng REF. faces: [(ảnh mặt | None, giây, điểm giống | None)]."""
    import numpy as np
    box = focus_box([f for f, _ in frames])
    cells = [_cell(_crop(f, box), f"{t:.2f}s", (60, 60, 60), CONTEXT_W) for f, t in frames]
    cells += [_blank(cells[0])] * (-len(cells) % REVIEW_COLS)
    rows = [np.hstack(cells[i:i + REVIEW_COLS]) for i in range(0, len(cells), REVIEW_COLS)]
    width = rows[0].shape[1]
    if ref_face is not None and faces:
        per = max(1, width // FACE_W - 1)
        ref = _cell(ref_face, "REF", (0, 120, 0), FACE_W)
        for k in range(0, len(faces), per):
            row = [ref]
            for face, t, score in faces[k:k + per]:
                text = f"{t:.1f}s" + (f" {score:.2f}" if score is not None else "")
                row.append(_cell(face, text, (0, 0, 200), FACE_W) if face is not None else _blank(ref, "no face"))
            row += [_blank(ref)] * (per + 1 - len(row))
            strip = np.hstack(row)
            if strip.shape[1] < width:
                strip = np.hstack([strip, np.full((strip.shape[0], width - strip.shape[1], 3), 255, np.uint8)])
            rows += [np.full((6, width, 3), (0, 0, 200), np.uint8), strip[:, :width]]
    return _write(np.vstack(rows), out)


def review_clip(work_dir, path, original, log=lambda msg: None, fps=24):
    """Agent duyệt cả clip: tới đâu còn đúng (mặt, mắt, tay, sản phẩm), cắt ở đâu, động tác lúc cắt.
    Trả {"good_until": số khung còn đúng, "cut": số khung giữ, "motion", "problem", "reason"} hoặc None."""
    import cv2
    from . import face_id
    if not binary():
        return None
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    frames, faces = [], []
    cap = cv2.VideoCapture(str(path))
    try:
        i = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if i % REVIEW_STEP == 0:
                frames.append((frame, i / fps))
            if i % REVIEW_FACE_STEP == 0:
                faces.append((frame, i / fps))
            i += 1
    finally:
        cap.release()
    n = i
    if n < fps or not frames:
        return None
    if (n - 1) % REVIEW_STEP:
        tail = frame_at(path, n - 1)
        if tail is not None:
            frames.append((tail, (n - 1) / fps))
    ref = cv2.imread(str(original)) if original else None
    ref_face = None
    try:
        ref_face = _face_crop(ref, FACE_W) if ref is not None else None
        faces = [(_face_crop(f, FACE_W), t, face_id.similarity(f, original)) for f, t in faces] if ref_face is not None \
            else []
        review_sheet(frames, faces, ref_face, work_dir / "clip.png")
    except (OSError, ValueError, IndexError) as e:
        log(f"agent Antigravity: không dựng được ảnh duyệt clip: {e}")
        return None
    prompt = REVIEW_PROMPT.format(file="clip.png", seconds=n / fps, step=REVIEW_STEP / fps)
    answer = _run(work_dir, prompt, REVIEW_SCHEMA, EFFORT_REVIEW, log)
    if not answer:
        return None
    try:
        good = float(answer["good_until"])
        cut = float(answer["cut"])
    except (KeyError, TypeError, ValueError):
        return None
    last = (n - 1) / fps
    good = min(max(good, 0.0), last)
    cut = min(max(cut, 0.0), good)
    motion = " ".join(str(answer.get("motion") or "").split())[:MOTION_MAX_CHARS]
    if motion and motion[-1] not in ".!?":
        motion += "."
    try:
        closest = min(max(float(answer.get("closest", cut)), 0.0), good)
    except (TypeError, ValueError):
        closest = cut
    return {"good_until": round(good * fps) + 1, "cut": round(cut * fps) + 1, "frames": n, "motion": motion,
            "closest": round(closest * fps) + 1, "restart": answer.get("restart") is True,
            "problem": str(answer.get("problem") or "")[:300], "reason": str(answer.get("reason", ""))[:300]}


def frame_at(path, index):
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, index)
        ok, frame = cap.read()
        return frame if ok else None
    finally:
        cap.release()
