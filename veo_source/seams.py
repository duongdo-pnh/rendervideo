"""Rà từng cặp clip trước khi xuất. Giữ nguyên thứ tự và giới hạn đoạn do pool/AGY chọn."""
import math
from pathlib import Path

from . import face_id, render, seam_agent


def regions(frame, pose, product=False):
    """Vùng đo tương đối, theo tư thế ở cuối A. Nếu mất dấu vẫn kiểm tra toàn ảnh."""
    import cv2
    import numpy as np
    boxes = {"ảnh": (0., 0., 1., 1.)}
    if pose is None:
        return boxes
    h, w = frame.shape[:2]
    size = np.array([w, h])
    small = cv2.resize(frame, tuple(np.rint(size * 512 / max(size)).astype(int)))
    result = pose.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)).pose_landmarks
    if not result:
        return boxes
    pts = result.landmark
    xy = np.array([[p.x, p.y] for p in pts]) * size
    shoulder = np.linalg.norm(xy[11] - xy[12])
    if min(pts[11].visibility, pts[12].visibility) < .5 or shoulder < 8:
        return boxes

    def add(name, center, radius):
        lo, hi = np.clip([(center-radius)/size, (center+radius)/size], 0, 1)
        if min(hi-lo) > .03:
            boxes[name] = (*lo, *hi)

    for k, name in [(0, "mặt"), (15, "tay trái"), (16, "tay phải")]:
        if pts[k].visibility > .5:
            add(name, xy[k], shoulder * (.44 if k == 0 else .29))
    if product and min(pts[15].visibility, pts[16].visibility) > .5:
        add("vật cầm", (xy[15]+xy[16])/2, max(shoulder*.38, np.linalg.norm(xy[15]-xy[16])*.6))
    return boxes


def measure(tail, middle, lead, boxes):
    """Bước lớn nhất trên khung đã dựng so với nhịp từng vùng, có sàn cho nền tĩnh."""
    import numpy as np
    stack = np.stack([render._flow_gray(f) for f in tail + middle + lead]).astype(np.float32)
    delta = np.abs(np.diff(stack, axis=0))
    a, b = len(tail)-1, len(tail)+len(middle)
    metrics = {}
    for label, box in boxes.items():
        vals = np.array([seam_agent._crop(d, box).mean() for d in delta])
        normal = np.median(np.r_[vals[:a], vals[b:]])
        peak = vals[a:b].max()
        metrics[label] = round(float(peak / max(normal, 1.25 if label == "ảnh" else 2.5)), 2)
    return metrics


def _flow_error(a, b, boxes):
    """Sai số khứ hồi tại 5% điểm khó nhất của từng vùng, tính ở ảnh nhỏ."""
    import cv2
    import numpy as np
    x, y = render._flow_gray(a), render._flow_gray(b)
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    forward, backward = dis.calc(x, y, None), dis.calc(y, x, None)
    grid = np.indices(x.shape, dtype=np.float32)[::-1].transpose(1, 2, 0)
    back = cv2.remap(backward, grid+forward, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    error = np.linalg.norm(forward+back, axis=2)
    return round(max(float(np.percentile(seam_agent._crop(error, box), 95)) for box in boxes.values()), 2)


def _preview(pa, pb, left, right, cut, levels, boxes, clean):
    """Dựng cả đoạn cầu bằng cùng phép biến đổi với render._frames."""
    import cv2
    m, n, bridge, facts = cut
    end, start = pa[1]-m, pb[6]+n
    def prepared(frame, k, keep, part, detail):
        frame = render.adjust_detail(render._grade(frame, k, keep, part), detail)
        if clean:
            frame = frame.copy()
            render.clean_green(frame)
        return frame
    tail = [prepared(left[k], k, end, pa, levels[0]) for k in range(end-5, end)]
    lead = [prepared(right[k], k, pb[1], pb, levels[1]) for k in range(start, start+5)]
    last = tail[-1]
    h, w = last.shape[:2]
    interp = render.Interpolator(w, h)
    follow = render._handoff(interp, tail[-2], last, lead[0]) if bridge < render.HANDOFF_JOIN_MAX else None
    middle = [render._bridge_frame(interp, last, lead[0], k/(bridge+1), follow)
              for k in range(1, bridge+1)]
    raw = measure(tail, [], lead, boxes)
    flow_error = _flow_error(last, lead[0], boxes) if bridge or follow else 0.
    same_face = None
    if face_id.available():
        sources = [last, lead[0]] + ([middle[len(middle)//2]] if middle else [])
        vectors = [face_id.embedding(frame) for frame in sources]
        if all(v is not None for v in vectors):
            same_face = round(min(float(vectors[0] @ v) for v in vectors[1:]), 3)
    if follow is not None and (follow or not bridge):
        lead = [render._handed(interp, last, follow, f, j) for j, f in enumerate(lead)]
    metrics = measure(tail, middle, lead, boxes)
    # Không để việc chia bước cho số khung chèn che giấu hai tư thế khác hẳn nhau.
    risk = max(max(metrics.values())/3, max(raw.values())/6, facts[1]/3, flow_error/2.5)
    if same_face is not None and same_face < .30:
        risk = max(risk, 2.)
    cost = risk + .035*(m+n) + .055*bridge
    def thumb(frame):
        s = min(1, 480/max(h, w))
        return cv2.resize(frame, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    view = dict(tail=[thumb(f) for f in tail[-4:]], head=[thumb(f) for f in lead[:4]],
                mid=thumb(middle[len(middle)//2]) if middle else None, bridge=bridge,
                cut_tail=m, cut_head=n, step=metrics["ảnh"], motion=round(facts[1], 2),
                handoff=follow is not None, regions=metrics, boxes=boxes)
    return dict(cost=round(cost, 4), valid=risk <= 1, cut_tail=m, cut_head=n, bridge=bridge,
                regions=metrics, raw=raw, motion=round(facts[1], 2), view=view,
                flow_error=flow_error, same_face=same_face)


def _options(pa, pb, sa, sb, levels, boxes, clean, budget, check):
    """Lọc nhanh theo chuyển động, sau đó dựng một số điểm cắt khác nhau."""
    import numpy as np
    seam = render._SeamMotion(pa, pb, sa, sb, pb[6])
    original = (0, 0, pb[5])
    ranked = []
    # Quét một giây ở mỗi phía trên ảnh nhỏ, chỉ đo DIS cho nhóm tốt nhất.
    left = {m: render._small(render._grade(sa[1][pa[1]-1-m], pa[1]-1-m, pa[1]-m, pa))
            for m in range(min(24, pa[1]-pa[6]-14)+1) if pa[1]-1-m in sa[1]}
    right = {n: render._small(render._grade(sb[1][pb[6]+n], pb[6]+n, pb[1], pb))
             for n in range(min(24, pb[1]-pb[6]-5)+1) if pb[6]+n in sb[1]}
    pairs = sorted((render._step(a, b)/max(.5, seam.normal) + .04*(m+n), m, n)
                   for m, a in left.items() for n, b in right.items()
                   if m+n <= budget+max(0, 3-pb[5]))
    keys = [(0, 0)] + [(m, n) for _, m, n in pairs if m or n][:10]
    for m, n in keys:
        check()
        for bridge in sorted({0, 1, 2, 3, pb[5]}):
            if m+n+pb[5]-bridge > budget:
                continue
            score = seam.score(m, n, bridge)
            if score is None or not np.isfinite(score).all():
                continue
            cost = score[0] + .1*score[1] + .05*(m+n) + .08*bridge
            ranked.append((cost, (m, n, bridge), score))
    ranked.sort()
    base = next((r for r in ranked if r[1] == original), None)
    if not base or min(pa[1]-pa[6], pb[1]-pb[6]) < 5:
        return []
    # Luôn giữ đối chứng và phương án cắt thẳng tốt nhất nếu đủ thời lượng.
    chosen = [base]
    direct = next((r for r in ranked if not r[1][2]), None)
    if direct and direct != base:
        chosen.append(direct)
    short = next((r for r in ranked if 1 <= r[1][2] <= 3), None)
    if short and short not in chosen:
        chosen.append(short)
    for row in ranked:
        if len(chosen) >= 6:
            break
        if not any(row[1][:2] == other[1][:2] for other in chosen):
            chosen.append(row)
    options = []
    for _, key, facts in chosen:
        check()
        item = _preview(pa, pb, sa[1], sb[1], (*key, facts), levels, boxes, clean)
        options.append(item)
        if key == original and not pb[5] and item["cost"] <= .55:
            break
    return options


def decide(options, answer):
    """AGY có quyền từ chối tất cả. Không coi lỗi phản hồi là từ chối."""
    if not options:
        return None, "none"
    if isinstance(answer, dict):
        if answer.get("reject") is True:
            return None, "rejected"
        k = answer.get("option")
        if type(k) is int and 0 <= k < len(options):
            return k, "agent"
    return 0, "cpu"


def plan(parts, settings, target, check, advisor=None, progress=lambda *_: None, product=False):
    """Giới hạn bộ nhớ ở hai clip gốc. Gửi ảnh thu nhỏ cho AGY theo nhóm."""
    import cv2
    cv2.setNumThreads(1)
    out = []
    for i, part in enumerate(parts):
        p = list(part) + [None]*(7-len(part))
        p[5], p[6] = render._join(part) if i else 0, render._head(part, i)
        out.append(p)
    if len(parts) < 2:
        return parts, []
    levels = render.detail_levels(parts, check) or [0.]*len(parts)
    if settings.get("mode") in ("pool", "continuation"):
        target = math.ceil(target/render.PACE_STRETCH_MAX)
    spare = max(0, render._frame_count(parts) - target)
    reports, pending = [], {}
    try:
        import mediapipe as mp
        pose = mp.solutions.pose.Pose(static_image_mode=True)
    except (ImportError, AttributeError, RuntimeError, OSError):
        pose = None

    def resolve():
        views = {i: [o["view"] for o in choices[:4]] for i, choices in pending.items() if len(choices) > 1}
        answers = (advisor(views) or {}) if advisor and views else {}
        # Khi AGY loại cả nhóm, chỉ hỏi lại với cách cắt chưa từng đưa ra.
        reserve = {i: [o["view"] for o in choices[4:]] for i, choices in pending.items()
                   if len(choices) >= 6 and decide(choices[:4], answers.get(i))[1] == "rejected"}
        if reserve:
            check()
            more = advisor(reserve) or {}
            for i in reserve:
                if decide(pending[i][4:], more.get(i))[1] == "agent":
                    reports[i-1]["first_rejection"] = answers[i].get("reason", "")
                    answers[i] = more[i]
                    pending[i] = pending[i][4:]
        check()
        for i, choices in pending.items():
            record = reports[i-1]
            answer = (answers or {}).get(i)
            k, by = decide(choices[:4], answer)
            record.update(by=by, options=min(4, len(choices)))
            if by == "cpu" and len(choices) > 1 and advisor:
                record["reason"] = "AGY không khả dụng hoặc không trả lời hợp lệ, dùng CPU"
            if by in ("agent", "rejected"):
                record["reason"] = str(answer.get("reason", ""))[:300]
            if k is None:
                record["warning"] = ("AGY loại tất cả phương án" if by == "rejected"
                                     else "Không có cặp đạt kiểm tra")
                # Giữ biên gốc để xem lại, không tự chọn một phương án bị AGY loại.
                continue
            item = choices[k]
            backup = next((o for o in choices if o is not item), None)
            if backup is not None:
                record["backup"] = {key: value for key, value in backup.items() if key != "view"}
            a, b = out[i-1], out[i]
            m, n, bridge = item["cut_tail"], item["cut_head"], item["bridge"]
            record.update(option=k+1, cut_tail=m, cut_head=n, added_frames=bridge-b[5],
                          changed=bool(m or n or bridge != b[5]), after=item["regions"]["ảnh"],
                          motion_after=item["motion"], regions=item["regions"], bridge=bridge)
            a[1] -= m
            b[6] += n
            b[5] = bridge
        pending.clear()

    try:
        prev = render._scan(out[0], 0, check, window=30)
        for i in range(1, len(out)):
            check()
            progress(i, len(out)-1)
            pa, pb = out[i-1], out[i]
            cur = render._scan(pb, i, check, window=30)
            if pa[1]-1 not in prev[1] or pb[6] not in cur[1]:
                raise render.assemble.AssembleError("Không đọc được đủ khung ở mối nối.")
            boxes = regions(prev[1][pa[1]-1], pose, product)
            # Không cắt chồng lên phần đầu đã dành cho mối nối trước.
            allowance = spare // (len(out)-i)
            if i-1 in pending:
                # B đã có thể mất vài khung đầu ở biên A→B dù AGY chưa chọn.
                pa = pa.copy()
                pa[6] += max((o["cut_head"] for o in pending[i-1]), default=0)
            options = _options(pa, pb, prev, cur, levels[i-1:i+1], boxes,
                               settings.get("clean_logo"), allowance, check)
            base = options[0] if options else None
            good = sorted([o for o in options if o["valid"]], key=lambda x: x["cost"])
            if good:
                spare -= max(0, max(o["cut_tail"]+o["cut_head"]+pb[5]-o["bridge"] for o in good))
            reports.append(dict(clip=Path(pb[0]).name, previous=Path(pa[0]).name, bridge=pb[5],
                                before=base["regions"]["ảnh"] if base else None,
                                motion_before=base["motion"] if base else None, boxes=boxes,
                                cpu=({k: v for k, v in good[0].items() if k != "view"} if good else None)))
            pending[i] = good
            if len(pending) >= 6 or i == len(out)-1:
                resolve()
            prev = cur
    finally:
        if pose:
            pose.close()
    return [tuple(p) for p in out], reports


def verify(path, info, check):
    """Đo lại trên file cuối sau khi ghép và làm đều nhịp."""
    import cv2
    rows = info["seams"]
    positions = info.get("pace", {}).get("seams_at", info.get("seams_at", []))
    cap = cv2.VideoCapture(str(path))
    try:
        for i, row in enumerate(rows):
            check()
            if i >= len(positions):
                row["warning"] = "Thiếu vị trí mối nối"
                continue
            pos = positions[i]
            row["seconds"] = round(pos/info["fps"], 3)
            # Đo cả hai mép và khung sát biên để không lọt lỗi làm tròn nửa khung.
            start = pos - math.ceil(row["bridge"]/2) - 1
            count = 2 * (math.ceil(row["bridge"]/2) + 1)
            if start < 5:
                row["warning"] = "Thiếu khung trước mối nối"
                continue
            cap.set(cv2.CAP_PROP_POS_FRAMES, start-5)
            frames = []
            for _ in range(count+10):
                ok, f = cap.read()
                if not ok:
                    break
                frames.append(f)
            if len(frames) != count+10:
                row["warning"] = "Thiếu khung sau mối nối"
                continue
            values = measure(frames[:5], frames[5:-5], frames[-5:], row["boxes"])
            row["final"] = values
            if max(values.values()) > 3:
                row.setdefault("warning", "Bước nhảy lớn ở vùng " + max(values, key=values.get))
    finally:
        cap.release()


def alternative(parts, reports):
    """Chỉ thử lại các mối nối hỏng sau mã hóa, không dùng lại nhóm AGY đã loại."""
    updated = [list(p) for p in parts]
    rows = [dict(r) for r in reports]
    changed = False
    for i, row in enumerate(rows, 1):
        alt = row.get("backup")
        if not alt or not row.get("warning") or row["by"] not in ("cpu", "agent"):
            continue
        a, b = updated[i-1], updated[i]
        a[1] += row["cut_tail"] - alt["cut_tail"]
        b[6] += alt["cut_head"] - row["cut_head"]
        b[5] = alt["bridge"]
        row.update(retry_of=row["by"], by="cpu", reason="Đổi cách nối sau khi kiểm tra video đã xuất",
                   added_frames=row["added_frames"]+b[5]-row["bridge"],
                   bridge=b[5], cut_tail=alt["cut_tail"], cut_head=alt["cut_head"],
                   after=alt["regions"]["ảnh"], regions=alt["regions"], motion_after=alt["motion"])
        row["changed"] = bool(row["cut_tail"] or row["cut_head"] or row["added_frames"])
        for key in ("option", "warning", "backup", "final"):
            row.pop(key, None)
        changed = True
    return ([tuple(p) for p in updated], rows) if changed else None


def retry_output(parts, info, path, settings, check, encoding, target):
    """Chỉ thay bản xuất khi sửa được lỗi mà không gây lỗi mới hoặc hụt thời lượng."""
    import os
    trial = alternative(parts, info["seams"])
    if not trial:
        return info
    other, rows = trial
    tmp = path.with_suffix(".retry.mp4")
    paced = "pace" in info
    try:
        check()
        result = render.render(other, tmp, settings, encoding, intermediate=paced)
        if paced:
            pace = render.even_pace(tmp, check, encoding, min_frames=target, seams=result["seams_at"],
                                    cut_stalls=not (settings.get("mode") == "continuation"
                                                    and settings.get("agent_cuts") and settings.get("seam_agent", True)))
            result.update(pace=pace, frames=pace["frames"], duration=pace["duration"])
        result["seams"] = rows
        verify(tmp, result, check)
        if result["duration"] < min(info["duration"], round(target/24, 3)):
            return info
        if any(r.get("warning") and (r.get("retry_of") or not old.get("warning"))
               for old, r in zip(info["seams"], rows)):
            return info
        from . import quality
        if not quality.check_source(tmp)["ok"]:
            return info
        check()
        os.replace(tmp, path)
        return {**info, **result, "retried": True}
    finally:
        tmp.unlink(missing_ok=True)
