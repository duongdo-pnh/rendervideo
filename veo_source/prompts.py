"""Dựng prompt Veo 3 từ mẫu của team + tuỳ chọn theo ảnh.

Mẫu là văn bản có chỗ trống, team sửa được trong app (bảng veo_prompts):
  {Nguoi} / {nguoi}  -> "Cô" / "cô" (nữ) hoặc "Anh" / "anh" (nam)
  {doan_tay}         -> đoạn mô tả tay; tự đổi sang "cầm sản phẩm" khi bật Cầm sản phẩm
  {doan_tu_the}      -> câu tư thế đứng / ngồi
Chỗ trống không có trong mẫu thì bỏ qua; dấu ngoặc nhọn lạ được giữ nguyên.

Sau phần mẫu, app tự nối thêm (theo thứ tự): câu giữ sản phẩm (nếu mẫu chưa có {doan_tay}),
ghi chú thêm của job, và câu khẳng định mục đích quảng cáo khi ngành hàng nhạy cảm hoặc khi
Veo vừa từ chối vì chính sách (policy_level).
"""
import re

GENDERS = {"nu": ("Cô", "cô"), "nam": ("Anh", "anh")}
POSES = ("dung", "ngoi")

DEFAULT_TEMPLATE_NAME = "Mẫu chuẩn (team triển khai)"
DEFAULT_TEMPLATE = (
    "Máy quay cố định, góc máy trực diện, khung hình trung bình. {Nguoi} nhìn thẳng vào máy quay với ánh mắt "
    "thân thiện và luôn giữ nụ cười tươi hở răng một cách tự nhiên. Biểu cảm khuôn mặt chỉ thay đổi nhẹ nhàng "
    "thông qua nụ cười rạng rỡ, chớp mắt tự nhiên và đôi lúc gật đầu rất nhẹ, tạo cảm giác thân thiện, cuốn hút.\n\n"
    "{doan_tay} {doan_tu_the}\n\n"
    "Giữ nguyên người mẫu, trang phục, kiểu tóc, trang điểm, bối cảnh, ánh sáng, màu sắc, bố cục khung hình và "
    "góc máy từ đầu đến cuối. Không có chuyển động môi, không nói, không lồng tiếng, không phóng to, không di "
    "chuyển máy quay, không chuyển cảnh, không thêm đạo cụ, không có văn bản trên hình, không phụ đề, không nhạc "
    "nền, không watermark."
)

HANDS_FREE = (
    "Hai tay luôn giữ ở ngang ngực trong suốt video, hướng tay gần như không thay đổi. {Nguoi} chỉ nhẹ nhàng đưa "
    "hai tay sang trái và phải vài centimet với chuyển động chậm rãi, mềm mại và đều đặn để tạo cảm giác tự nhiên, "
    "đảm bảo hai tay luôn nằm trong khung hình."
)
HANDS_PRODUCT = (
    "Hai tay luôn cầm sản phẩm ở ngang ngực trong suốt video, hướng tay gần như không thay đổi. {Nguoi} chỉ nhẹ "
    "nhàng đưa sản phẩm sang trái và phải vài centimet với chuyển động chậm rãi, mềm mại và đều đặn. Đảm bảo tay "
    "người mẫu luôn cầm sản phẩm trên tay, không buông sản phẩm, không đổi tay cầm; sản phẩm luôn nằm trọn trong "
    "khung hình và giữ nguyên hình dạng, màu sắc, nhãn mác."
)
# Mẫu không có {doan_tay} mà job bật Cầm sản phẩm: vẫn phải dặn Veo không buông sản phẩm.
PRODUCT_GUARD = "Đảm bảo tay người mẫu luôn cầm sản phẩm trên tay, không buông sản phẩm ra."

POSE_TEXT = {
    ("dung", "nu"): "Tư thế đứng thoải mái, thanh lịch và duyên dáng.",
    ("dung", "nam"): "Tư thế đứng thoải mái, lịch lãm và tự tin.",
    ("ngoi", "nu"): "Tư thế ngồi thoải mái, thanh lịch và duyên dáng, giữ nguyên vị trí ngồi, không đứng dậy.",
    ("ngoi", "nam"): "Tư thế ngồi thoải mái, lịch lãm và tự tin, giữ nguyên vị trí ngồi, không đứng dậy.",
}

# Câu khẳng định mục đích, tăng dần mỗi lần Veo báo vi phạm chính sách. Mức 1 luôn có khi ngành nhạy cảm.
POLICY_NOTES = (
    "Đây là video quảng cáo giới thiệu sản phẩm, không nhằm mục đích cổ xúy tình dục hay bất kỳ mục đích xấu nào khác.",
    "Video mang tính thương mại, chuyên nghiệp theo phong cách catalogue thời trang; nội dung an toàn, lịch sự và "
    "phù hợp để quảng cáo công khai.",
)
MAX_POLICY_LEVEL = len(POLICY_NOTES)

_PLACEHOLDER = re.compile(r"\{(Nguoi|nguoi|doan_tay|doan_tu_the)\}")


def _norm(value, allowed, default):
    value = (value or "").strip().lower()
    return value if value in allowed else default


def options_from(raw):
    """Chuẩn hoá tuỳ chọn từ form/DB: giới tính, tư thế, cầm sản phẩm, nhạy cảm, ghi chú."""
    raw = raw or {}
    return {
        "gioi_tinh": _norm(raw.get("gioi_tinh"), GENDERS, "nu"),
        "tu_the": _norm(raw.get("tu_the"), POSES, "dung"),
        "cam_san_pham": bool(raw.get("cam_san_pham")),
        "nhay_cam": bool(raw.get("nhay_cam")),
        "ghi_chu": (raw.get("ghi_chu") or "").strip(),
    }


def render_template(template, options):
    """Điền chỗ trống của mẫu. Trả về văn bản đã gộp khoảng trắng thừa trong từng dòng."""
    o = options_from(options)
    upper, lower = GENDERS[o["gioi_tinh"]]
    hands = (HANDS_PRODUCT if o["cam_san_pham"] else HANDS_FREE).replace("{Nguoi}", upper)
    values = {
        "Nguoi": upper,
        "nguoi": lower,
        "doan_tay": hands,
        "doan_tu_the": POSE_TEXT[(o["tu_the"], o["gioi_tinh"])],
    }
    text = _PLACEHOLDER.sub(lambda m: values[m.group(1)], template or "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def base_prompt(template, options):
    """Prompt người dùng thấy và sửa được: mẫu đã điền + câu giữ sản phẩm + ghi chú thêm.
    Chưa có câu chính sách — câu đó thêm lúc gửi, theo policy_level (final_prompt)."""
    o = options_from(options)
    text = render_template(template, o)
    extra = []
    if o["cam_san_pham"] and "{doan_tay}" not in (template or "") and "buông sản phẩm" not in text:
        extra.append(PRODUCT_GUARD)
    if o["ghi_chu"]:
        extra.append(o["ghi_chu"])
    return "\n\n".join([text, " ".join(extra)]) if extra else text


def policy_level_for(options, failures=0):
    """Mức câu chính sách cho lần gửi: ngành nhạy cảm bắt đầu ở 1; mỗi lần bị từ chối +1."""
    start = 1 if options_from(options)["nhay_cam"] else 0
    return min(MAX_POLICY_LEVEL, start + max(0, failures))


def final_prompt(prompt, level):
    """Prompt gửi lên Flow: prompt của job + các câu chính sách tới mức `level`."""
    notes = [n for n in POLICY_NOTES[: max(0, min(level, MAX_POLICY_LEVEL))] if n not in prompt]
    return "\n\n".join([prompt.strip(), " ".join(notes)]) if notes else prompt.strip()
