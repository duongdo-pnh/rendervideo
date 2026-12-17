"""Tự kiểm tra clip Veo trước khi ghép (thay cho việc người xem từng clip / từng mối nối).

Source ghép xuôi + ngược chỉ mượt khi:
  1. Clip BẮT ĐẦU ĐÚNG ẢNH GỐC. Mối nối giữa hai cặp là khung đầu clip này nối khung đầu clip kia
     (cặp nào cũng bắt đầu và kết thúc ở khung đầu của clip), nên chỉ cần mọi khung đầu giống nhau.
  2. Đoạn giữ lại (keep_seconds đầu clip) KHÔNG CẮT CẢNH / NHẢY HÌNH. Đoạn đó phát xuôi rồi ngược,
     nên một cú nhảy hình hiện ra hai lần.
  3. Clip CÓ CHUYỂN ĐỘNG (Veo đôi khi trả video đứng hình).
Điểm quay đầu (xuôi -> ngược) liền về HÌNH vì hai bên là cùng một khung, nhưng CHUYỂN ĐỘNG đảo chiều đột ngột:
tay đang đưa sang phải bỗng giật sang trái. Cắt cứng ở 7:19 thì 8 clip thật đều quay đầu khi người mẫu đang cử
động ở tốc độ trung bình (100%, tệ nhất 145%) -> thấy khựng. `pick_turn` chọn cho từng clip khoảnh khắc chậm nhất
trong [turn_min_seconds, keep_seconds] để quay đầu: còn ~40% (tệ nhất 62%), trông như một nhịp ngừng tự nhiên.
Đổi lại mỗi clip ngắn hơn ~1,2 s (source 120 s cần 10 clip thay vì 8). Mối nối giữa hai cặp không cần chọn: Veo
bắt đầu từ ảnh tĩnh nên khung đầu clip nào cũng gần đứng yên (13–23% tốc độ thường).

Mọi phép đo làm trên ảnh xám nhỏ (cạnh dài 128 px, cắt giữa khung như Flow cắt ảnh), giá trị là độ
lệch trung bình mỗi điểm ảnh (0–255):
  - khung đầu so với ảnh mẫu
  - "bước": độ lệch giữa hai khung liền nhau (ffmpeg tblend + signalstats, không cần numpy)
Ảnh mẫu (để so khung đầu) là khung "ở giữa" nhất trong {ảnh gốc, khung đầu mọi clip}: ảnh gốc bình
thường thắng; nếu Flow đặt ảnh khác cách app cắt (ví dụ thêm viền) thì các clip giống nhau tự thắng,
và chỉ clip lạc loài bị loại.

Ngưỡng đo trên 8 clip Veo 3.1 Lite thật (17/12/2026, 720x1280 24 fps) và clip lỗi dựng lại:
  khung đầu – ảnh gốc: clip tốt 0,90–0,96; bắt đầu sai tư thế 7,6        -> START_MAX = 3
  bước lớn nhất:       clip tốt <= 2,7; cắt cảnh cùng người 7,4; zoom 32,9 -> CUT_MIN = 5 (và >= 6 x trung vị)
  bước trung vị:       clip tốt 0,6–0,9; đứng hình 0                      -> STILL_MAX = 0,08
"""
import re
import subprocess

from veo_source import assemble

START_MAX = 3.0
CUT_MIN = 5.0
CUT_RATIO = 6.0
STILL_MAX = 0.08
LONG_SIDE = 128


def small_size(width, height):
    """Kích thước nhỏ để đo, giữ tỉ lệ clip, số chẵn."""
    if width >= height:
        w, h = LONG_SIDE, LONG_SIDE * height / max(1, width)
    else:
        w, h = LONG_SIDE * width / max(1, height), LONG_SIDE
    return max(2, int(round(w / 2)) * 2), max(2, int(round(h / 2)) * 2)


def _gray_filter(size):
    w, h = size
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},format=gray"


def first_frame(path, size):
    """Khung đầu (ảnh hoặc video) dạng bytes xám w*h."""
    r = subprocess.run([assemble.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                        "-vf", _gray_filter(size), "-frames:v", "1", "-f", "rawvideo", "-"],
                       capture_output=True)
    data = r.stdout
    if r.returncode != 0 or len(data) < size[0] * size[1]:
        raise assemble.AssembleError(f"Không đọc được khung đầu: {path}")
    return data[: size[0] * size[1]]


def diff(a, b):
    n = min(len(a), len(b))
    return sum(abs(a[i] - b[i]) for i in range(n)) / max(1, n)


_YAVG = re.compile(r"lavfi\.signalstats\.YAVG=([\d.]+)")


def frame_steps(path, size, max_frames=None):
    """Độ lệch giữa từng cặp khung liền nhau trong `max_frames` khung đầu."""
    vf = _gray_filter(size)
    if max_frames:
        vf += f",trim=end_frame={int(max_frames)}"
    vf += ",tblend=all_mode=difference,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-"
    r = subprocess.run([assemble.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                        "-vf", vf, "-f", "null", "-"], capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-1:] or [""]
        raise assemble.AssembleError(f"Không đo được chuyển động: {tail[0]}")
    return [float(v) for v in _YAVG.findall(r.stdout or "")]


def _median(values):
    s = sorted(values)
    if not s:
        return 0.0
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def _reference(frames):
    """Khung có tổng độ lệch tới các khung còn lại nhỏ nhất (phần tử 'giữa' của nhóm)."""
    if len(frames) <= 2:
        return frames[0]
    best, best_cost = frames[0], None
    for i, a in enumerate(frames):
        cost = sum(diff(a, b) for j, b in enumerate(frames) if j != i)
        if best_cost is None or cost < best_cost:
            best, best_cost = a, cost
    return best


def smooth(steps, radius=2):
    """Tốc độ làm mượt (trung bình trượt 2*radius+1 bước) — bớt nhiễu nén video."""
    n = len(steps)
    out = []
    for i in range(n):
        win = steps[max(0, i - radius): i + radius + 1]
        out.append(sum(win) / len(win))
    return out


def auto_turn(keep_seconds, turn_min_seconds):
    """Có tự chọn điểm quay đầu không (turn_min 0 / None / >= keep: cắt cứng ở keep_seconds như CapCut)."""
    return bool(turn_min_seconds) and 0 < float(turn_min_seconds) < float(keep_seconds)


def pick_turn(steps, fps, keep_seconds, turn_min_seconds):
    """Số khung giữ lại của một clip (khung cuối = điểm quay đầu).

    `steps` là bước giữa các khung trong `keep_seconds` đầu clip. Cắt cứng: giữ hết. Tự chọn: khung có tốc độ
    (đã làm mượt) nhỏ nhất trong [turn_min_seconds, keep_seconds].
    """
    keep_max = len(steps) + 1
    if not steps or not auto_turn(keep_seconds, turn_min_seconds):
        return keep_max
    sm = smooth(steps)
    lo = max(1, min(keep_max - 1, int(round(float(turn_min_seconds) * fps)) - 1))
    best = min(range(lo, keep_max), key=lambda t: (sm[min(t, len(sm) - 1)], -t))
    return best + 1


def judge_steps(steps, fps):
    """(bước lớn nhất, giây xảy ra, trung vị, lỗi | None) cho một dãy bước."""
    if not steps:
        return 0.0, 0.0, 0.0, "Không đọc được khung nào"
    med = _median(steps)
    peak = max(steps)
    at = round((steps.index(peak) + 1) / fps, 2)
    if peak >= max(CUT_MIN, CUT_RATIO * med):
        return peak, at, med, f"Nhảy hình / cắt cảnh ở giây {at:.1f}"
    if med <= STILL_MAX:
        return peak, at, med, "Đứng hình (gần như không chuyển động)"
    return peak, at, med, None


def check_clips(paths, image, keep_seconds, only=None, turn_min_seconds=None, turn_picker=None):
    """Kiểm từng clip trong `paths` (chỉ các chỉ số trong `only` nếu có).

    Trả về {chỉ số: {"ok", "problem", "start", "jump", "jump_at", "motion", "turn", "turn_speed", "turn_min"}}.
    turn = giây quay đầu đã chọn; turn_speed = tốc độ lúc quay đầu / tốc độ thường của clip (%). Nhảy hình chỉ
    tính trong đoạn được dùng (trước điểm quay đầu). Ảnh mẫu dựng từ ảnh gốc + khung đầu của TẤT CẢ clip, nên
    clip cũ cũng góp phần xác định khung đầu chuẩn.
    """
    paths = [str(p) for p in paths]
    if not paths:
        return {}
    info = assemble.probe(paths[0])
    size = small_size(info["width"], info["height"])
    firsts = [first_frame(p, size) for p in paths]
    voters = list(firsts)
    try:
        voters.insert(0, first_frame(image, size))
    except assemble.AssembleError:
        pass
    ref = _reference(voters)
    out = {}
    for i, p in enumerate(paths):
        if only is not None and i not in only:
            continue
        fps = assemble.probe(p)["fps"] or info["fps"]
        start = round(diff(firsts[i], ref), 2)
        steps = frame_steps(p, size, int(round(keep_seconds * fps)))
        chosen = turn_picker(p, steps, fps, turn_min_seconds) if turn_picker else None
        keep = chosen or pick_turn(steps, fps, keep_seconds, turn_min_seconds)
        used = steps[: max(1, keep - 1)]
        peak, at, med, problem = judge_steps(used, fps)
        if start > START_MAX:
            problem = f"Khung đầu lệch ảnh gốc ({start:.1f}) — mối nối sẽ giật"
        sm = smooth(steps) if steps else [0.0]
        speed = sm[min(keep - 1, len(sm) - 1)] / med if med > 0 else 0.0
        out[i] = {"ok": problem is None, "problem": problem, "start": start,
                  "jump": round(peak, 2), "jump_at": at, "motion": round(med, 2),
                  "turn": round(keep / fps, 3), "turn_speed": round(speed * 100),
                  "turn_min": float(turn_min_seconds or 0)}
        if turn_picker:
            out[i]["tracking"] = chosen is not None
    return out


def check_source(path):
    """Kiểm source đã ghép: tìm chỗ nhảy hình (mối nối, điểm quay đầu, trong clip)."""
    info = assemble.probe(path)
    steps = frame_steps(path, small_size(info["width"], info["height"]))
    peak, at, med, problem = judge_steps(steps, info["fps"])
    if problem and problem.startswith("Đứng hình"):
        problem = None  # source luôn có chuyển động nếu clip có; đừng báo nhầm khi clip rất tĩnh
    return {"ok": problem is None, "problem": problem, "jump": round(peak, 2), "jump_at": at,
            "motion": round(med, 2)}
