"""Ghép các clip Veo thành một source dài, đúng quy trình CapCut của team nhưng không khựng.

Với mỗi clip (cùng bắt đầu từ ảnh gốc):
  xuôi  = clip cắt tới điểm quay đầu: mặc định là khoảnh khắc người mẫu chậm nhất trong
          [turn_min_seconds, keep_seconds] (quay đầu lúc gần đứng yên -> không giật, xem quality.pick_turn);
          turn_min_seconds = 0 thì cắt cứng ở `keep_seconds` như CapCut (bỏ phần cuối hay bị méo / trôi)
  ngược = bản đảo ngược của đoạn xuôi, BỎ khung đầu (trùng khung cuối của đoạn xuôi -> hết khựng
          ở điểm quay đầu)
  cặp   = xuôi + ngược: bắt đầu và kết thúc ở ảnh gốc.
Các cặp nối với nhau: khung cuối cặp trước ~ khung đầu cặp sau (đều là ảnh gốc). Hai khung đó gần
giống nhưng không trùng tuyệt đối, nên hoà trộn `blend_frames` khung (xfade) cho mượt; blend 0 thì
chỉ bỏ khung đầu trùng của cặp sau.

Video ra: fps và khung hình của clip đầu, H.264, không tiếng (prompt đã dặn Veo không nhạc/không
nói; tiếng đảo ngược cũng vô nghĩa).
"""
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

KEEP_SECONDS = 7 + 19 / 30  # "7:19" trên timeline CapCut 30 fps = 7,633 giây
TURN_MIN_SECONDS = 6.0      # điểm quay đầu tự chọn trong [6,0 s, 7,633 s]; 0 = cắt cứng ở KEEP_SECONDS
BLEND_FRAMES = 2
# Mặc định tạo đủ clip cho cả thời lượng đã chọn (0 = không giới hạn). Đặt > 0 thì source chỉ dài tối đa chừng
# đó, video dài hơn thì lặp lại source (loop_to) cho đủ.
SOURCE_MAX_SECONDS = float(os.environ.get("VEO_SOURCE_MAX_SECONDS", "0"))


def source_seconds(target_seconds):
    """Thời lượng source cần tạo trên Veo cho một video dài `target_seconds`."""
    if SOURCE_MAX_SECONDS > 0:
        return min(float(target_seconds), SOURCE_MAX_SECONDS)
    return float(target_seconds)


class AssembleError(RuntimeError):
    pass


def ffmpeg_bin():
    env = os.environ.get("FFMPEG_BIN")
    if env:
        return env
    binary = shutil.which("ffmpeg") or os.path.join(os.path.dirname(sys.executable), "ffmpeg")
    if os.path.isfile(binary):
        return binary
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join((r.stderr or "").strip().splitlines()[-6:])
        raise AssembleError(f"ffmpeg lỗi (mã {r.returncode}): {tail}")
    return r


def probe(path):
    """fps, rộng, cao, thời lượng (giây) — đọc từ `ffmpeg -i` (máy nào có ffmpeg cũng chạy, kể cả
    không có ffprobe)."""
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    err = r.stderr or ""
    video = next((line for line in err.splitlines() if "Video:" in line), None)
    if video is None:
        raise AssembleError(f"Không đọc được video: {os.path.basename(str(path))}")
    size = re.search(r",\s*(\d{2,5})x(\d{2,5})", video)
    fps = re.search(r"([\d.]+)\s*fps", video) or re.search(r"([\d.]+)\s*tbr", video)
    dur = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    if not (size and fps and dur):
        raise AssembleError(f"Không đọc được thông số video: {os.path.basename(str(path))}")
    h, m, s = dur.groups()
    return {
        "fps": float(fps.group(1)),
        "width": int(size.group(1)),
        "height": int(size.group(2)),
        "duration": int(h) * 3600 + int(m) * 60 + float(s),
    }


def target_size(aspect):
    """Kích thước video Veo 720p theo tỉ lệ khung (rộng, cao)."""
    return (1280, 720) if str(aspect).strip() == "16:9" else (720, 1280)


def fit_size(path, width, height):
    """Phóng clip về đúng (width, height) bằng lanczos, ghi đè file. Trả về kích thước cũ "WxH",
    hoặc None nếu đã đúng."""
    path = Path(path)
    info = probe(path)
    if (info["width"], info["height"]) == (width, height):
        return None
    tmp = path.with_name(path.stem + ".fit.mp4")
    _run([ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(path),
          "-vf", f"scale={width}:{height}:flags=lanczos,setsar=1", "-c:v", "libx264", "-preset", "medium",
          "-crf", "12", "-pix_fmt", "yuv420p", "-c:a", "copy", str(tmp)])
    os.replace(tmp, path)
    return f"{info['width']}x{info['height']}"


def has_xfade():
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-filters"], capture_output=True, text=True)
    return re.search(r"\bxfade\b", r.stdout or "") is not None


def _fps_arg(fps):
    """24 / 25 / 30 giữ nguyên; 23.976, 29.97 viết dạng phân số cho ffmpeg."""
    for num, den in ((24000, 1001), (30000, 1001), (60000, 1001)):
        if abs(fps - num / den) < 0.01:
            return f"{num}/{den}"
    return str(round(fps, 3)).rstrip("0").rstrip(".")


def keep_frames(clip_seconds, keep_seconds, fps):
    """Số khung giữ lại của mỗi clip: tối đa `keep_seconds`, không vượt độ dài clip."""
    frames = int(round(min(keep_seconds, clip_seconds) * fps))
    if frames < 2:
        raise AssembleError("Clip quá ngắn để ghép xuôi/ngược.")
    return frames


def pair_frames(keep):
    """Một cặp xuôi + ngược (bỏ khung trùng ở điểm quay đầu)."""
    return 2 * keep - 1


def total_frames(pairs, keep, blend):
    """Tổng khung của source khi nối `pairs` cặp, mỗi mối nối mất `blend` khung (blend 0: mất 1 khung trùng)."""
    if pairs <= 0:
        return 0
    lost = blend if blend > 0 else 1
    return pairs * pair_frames(keep) - (pairs - 1) * lost


def expected_keep_seconds(keep_seconds, turn_min_seconds=None):
    """Độ dài trung bình mỗi clip được giữ — để ước số clip trước khi tạo.

    Tự chọn điểm quay đầu: đo trên 8 clip Veo thật, điểm chậm nhất rơi trung bình ở khoảng 1/4 đầu đoạn
    [turn_min, keep] (6,0–6,7 s, trung bình ~6,3 s) -> lấy 30% cho dư một chút.
    """
    keep = float(keep_seconds)
    if turn_min_seconds and 0 < float(turn_min_seconds) < keep:
        return float(turn_min_seconds) + 0.3 * (keep - float(turn_min_seconds))
    return keep


def covered_seconds(keeps, fps, blend=BLEND_FRAMES):
    """Thời lượng source ghép được từ các clip (mỗi clip dùng một lần), `keeps` = số khung giữ của từng clip."""
    if not keeps:
        return 0.0
    lost = blend if blend > 0 else 1
    return (sum(pair_frames(k) for k in keeps) - (len(keeps) - 1) * lost) / fps


def pairs_needed(target_seconds, keep_seconds, fps=24.0, blend=BLEND_FRAMES, turn_min_seconds=None):
    """Số clip cần (ước tính) để source dài ít nhất `target_seconds`."""
    keep = max(2, int(round(expected_keep_seconds(keep_seconds, turn_min_seconds) * fps)))
    need = max(1, int(target_seconds * fps + 0.999))
    pairs = 1
    while total_frames(pairs, keep, blend) < need:
        pairs += 1
    return pairs


def make_pair(src, dst, keep, fps, width, height):
    """Một file cặp xuôi + ngược, cùng fps/khung hình với cả source."""
    graph = (
        f"[0:v]fps={_fps_arg(fps)},scale={width}:{height}:flags=lanczos,setsar=1,format=yuv420p,"
        f"trim=end_frame={keep},setpts=PTS-STARTPTS,split[f][b];"
        f"[b]reverse,trim=start_frame=1,setpts=PTS-STARTPTS[r];"
        f"[f][r]concat=n=2:v=1:a=0[out]"
    )
    _run([ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
          "-filter_complex", graph, "-map", "[out]", "-an",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "10", "-pix_fmt", "yuv420p", str(dst)])


def join_pairs(pairs, dst, fps, lengths, blend):
    """Nối các file cặp (`lengths` = số khung của từng cặp). blend > 0: xfade `blend` khung ở mỗi mối nối;
    0: bỏ khung đầu trùng."""
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error"]
    for p in pairs:
        cmd += ["-i", str(p)]
    n = len(pairs)
    if n == 1:
        graph = "[0:v]null[out]"
    elif blend > 0:
        d = blend / fps
        parts, last, length = [], "[0:v]", lengths[0]
        for i in range(1, n):
            out = f"[x{i}]" if i < n - 1 else "[out]"
            offset = (length - blend) / fps
            parts.append(f"{last}[{i}:v]xfade=transition=fade:duration={d:.6f}:offset={offset:.6f}{out}")
            last, length = out, length + lengths[i] - blend
        graph = ";".join(parts)
    else:
        trims = [f"[{i}:v]trim=start_frame=1,setpts=PTS-STARTPTS[t{i}]" for i in range(1, n)]
        chain = "[0:v]" + "".join(f"[t{i}]" for i in range(1, n))
        graph = ";".join(trims + [f"{chain}concat=n={n}:v=1:a=0[out]"])
    cmd += ["-filter_complex", graph, "-map", "[out]", "-an", "-r", _fps_arg(fps),
            "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(dst)]
    _run(cmd)


def clip_keep(clip, fps, keep_seconds, turn_min_seconds=None, turn=None):
    """Số khung giữ của một clip: điểm quay đầu đã đo (`turn`, giây), tự đo, hoặc cắt cứng."""
    keep_max = keep_frames(probe(clip)["duration"], keep_seconds, fps)
    if turn:
        return max(2, min(keep_max, int(round(float(turn) * fps))))
    from veo_source import quality  # tránh vòng import (quality dùng assemble)
    if not quality.auto_turn(keep_seconds, turn_min_seconds):
        return keep_max
    info = probe(clip)
    steps = quality.frame_steps(clip, quality.small_size(info["width"], info["height"]), keep_max)
    return max(2, min(keep_max, quality.pick_turn(steps, fps, keep_seconds, turn_min_seconds)))


def assemble(clips, output, target_seconds, keep_seconds=KEEP_SECONDS, blend_frames=BLEND_FRAMES,
             work_dir=None, progress=None, turn_min_seconds=None, turns=None):
    """Ghép `clips` (theo thứ tự) thành `output` dài ít nhất `target_seconds`.

    Mỗi clip giữ tới điểm quay đầu riêng: `turns[i]` (giây, đã đo lúc tự kiểm) nếu có, không thì tự đo theo
    `turn_min_seconds` (None / 0 = cắt cứng ở `keep_seconds`). Đủ clip thì dùng lần lượt; thiếu thì quay vòng
    lại từ clip đầu (vẫn liền mạch vì cặp nào cũng bắt đầu/kết thúc ở ảnh gốc). Trả về dict thông số source.
    """
    clips = [str(c) for c in clips]
    if not clips:
        raise AssembleError("Chưa có clip nào để ghép.")
    first = probe(clips[0])
    fps, width, height = first["fps"], first["width"], first["height"]
    width, height = width - width % 2, height - height % 2
    blend = max(0, int(blend_frames))
    if blend and not has_xfade():
        blend = 0  # ffmpeg quá cũ (< 4.3): bỏ hoà trộn, vẫn bỏ khung trùng ở mối nối

    turns = list(turns or [])
    keeps = [clip_keep(c, fps, keep_seconds, turn_min_seconds, turns[i] if i < len(turns) else None)
             for i, c in enumerate(clips)]
    blend = min(blend, min(keeps) - 1)
    lost = blend if blend > 0 else 1
    need = max(1, int(target_seconds * fps + 0.999))
    order, total = [], 0
    while not order or total < need:
        i = len(order) % len(clips)
        total += pair_frames(keeps[i]) - (lost if order else 0)
        order.append(i)

    own_tmp = work_dir is None
    work = work_dir or tempfile.mkdtemp(prefix="veo-assemble-")
    os.makedirs(work, exist_ok=True)
    try:
        cache, pairs = {}, []
        for n, i in enumerate(order):
            if i not in cache:
                dst = os.path.join(work, f"pair_{i:02d}.mp4")
                make_pair(clips[i], dst, keeps[i], fps, width, height)
                cache[i] = dst
            pairs.append(cache[i])
            if progress:
                progress(n + 1, len(order))
        tmp_out = f"{output}.part.mp4"
        join_pairs(pairs, tmp_out, fps, [pair_frames(keeps[i]) for i in order], blend)
        os.replace(tmp_out, output)
    finally:
        if own_tmp:
            shutil.rmtree(work, ignore_errors=True)
    used = sorted(set(order))
    return {
        "fps": fps, "width": width, "height": height, "pairs": len(order), "clips_used": len(used),
        "keep_frames": min(keeps[i] for i in used), "turn_seconds": [round(keeps[i] / fps, 2) for i in used],
        "blend_frames": blend, "frames": total, "duration": round(total / fps, 2),
    }


def loop_to(src, dst, seconds):
    """Lặp `src` liên tục cho tới đủ `seconds` giây (source loop: khung cuối nối liền khung đầu)."""
    _run([ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-stream_loop", "-1", "-i", str(src),
          "-t", f"{float(seconds):.3f}", "-an", "-c:v", "libx264", "-crf", "15", "-preset", "veryfast",
          "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)])
