"""Điều khiển Google Flow (flow.google.com) trong một Chrome riêng của app, đăng nhập sẵn tài khoản Google.

Trình duyệt:
  - Chrome/Chromium chạy như một cửa sổ bình thường với hồ sơ riêng (ROOT/.veo-browser) và cổng
    điều khiển chỉ mở trên 127.0.0.1. Người dùng tự đăng nhập Google một lần trong cửa sổ đó
    (nút "Mở trình duyệt" trong app); app không bao giờ nhập mật khẩu.
  - Worker gắn vào Chrome đó qua Playwright (connect_over_cdp), mỗi job mở một tab riêng.

Giao diện Flow (đối chiếu trên trang thật 17/12/2026, tiếng Việt; chữ tiếng Anh đoán theo nghĩa):
  trang chủ -> tab "Dự án" -> "Dự án mới" -> /project/<id>
  ô soạn: nút cài đặt (chữ kiểu "Video · 720p · 8 giây crop_9_16 x2") -> Video, Khung hình, 9:16,
          "Chọn nhóm mô hình" (Veo 3.1 - Lite / Fast / Quality tuỳ gói), 720p, x1..x4
          ô "Bắt đầu" -> "Tải nội dung nghe nhìn lên" -> "Thêm vào câu lệnh" (ảnh giữ lại cho lượt sau)
          ô prompt: div role=textbox; nút gửi: button[type=submit]
  kết quả: mỗi video là một <flow-video-tile> mới (mới nhất ở đầu lưới); rê chuột vào ô thì ô tạo thẻ
          <video src="https://flow.google.com/asb/..."> = mp4 gốc 720p, tải bằng cookie của trình duyệt.
Chữ trên giao diện nằm trong UI_TEXT — Flow đổi chữ thì sửa ở đó. Bước nào hỏng thì chụp màn hình +
lưu HTML vào thư mục debug của job.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / ".veo-browser"
STATE_FILE = ROOT / ".veo-browser.json"
LOG_FILE = ROOT / "logs" / "veo-browser.log"

FLOW_URL = "https://flow.google.com/"

# Chữ trên giao diện Flow (regex, không phân biệt hoa thường), VI + EN.
UI_TEXT = {
    "projects_tab": r"dự án$|projects$",
    "new_project": r"dự án mới|new project",
    "logged_out": r"^\s*(sign in|đăng nhập)\s*$",
    "settings": r"điều kiện kích hoạt cài đặt|settings trigger|generation settings",
    "video": r"video$",
    "frames": r"khung hình$|frames$",
    "model_menu": r"nhóm mô hình|model",
    "res_720": r"^\s*720p\s*$",
    "start_slot": r"^\s*(bắt đầu|start)\s*$",
    "upload": r"tải nội dung|tải lên|upload",
    "add_to_prompt": r"thêm vào câu lệnh|add to prompt",
    "prompt_box": r"bạn muốn tạo|what do you want|create",
    "credits": r"(\d+)\s*(tín dụng|credits?)",
    "failed": r"không thành công|thất bại|failed|something went wrong|đã xảy ra lỗi|couldn.t generate|"
              r"không thể tạo|unable to generate",
    "policy": r"violat|vi phạm|polic|chính sách|guidelines|nguyên tắc|unsafe|không an toàn",
    "out_of_credits": r"hết tín dụng|không đủ tín dụng|out of credits|not enough credits|insufficient credits",
}

# Model theo lựa chọn của job, thử lần lượt (gói Google khác nhau có model khác nhau).
MODEL_PREFS = {
    "fast": (r"veo.*fast", r"veo.*lite", r"veo"),
    "quality": (r"veo.*quality", r"veo.*fast", r"veo.*lite", r"veo"),
}


class FlowError(RuntimeError):
    """Lỗi điều khiển Flow. `step` = bước hỏng (để biết sửa UI_TEXT nào), `debug` = ảnh chụp."""

    def __init__(self, message, step=None, debug=None, retryable=True):
        super().__init__(message)
        self.step = step
        self.debug = debug
        self.retryable = retryable


class NotLoggedIn(FlowError):
    def __init__(self, message="Trình duyệt Veo chưa đăng nhập Google — bấm “Mở trình duyệt đăng nhập”.", **kw):
        super().__init__(message, step="login", retryable=False, **kw)


class PolicyRejected(FlowError):
    def __init__(self, message="Veo 3 từ chối vì cho là vi phạm chính sách.", **kw):
        super().__init__(message, step="generate", **kw)


class OutOfCredits(FlowError):
    def __init__(self, message="Tài khoản Google Flow trên máy này đã hết tín dụng.", **kw):
        super().__init__(message, step="credits", retryable=False, **kw)


def _rx(key):
    return re.compile(UI_TEXT[key], re.I)


# ---------------------------------------------------------------- trình duyệt

def cdp_port():
    try:
        return int(os.environ.get("VEO_CDP_PORT", "9333"))
    except ValueError:
        return 9333


def cdp_url():
    return f"http://127.0.0.1:{cdp_port()}"


def find_chrome():
    """Chrome của máy (ưu tiên), rồi Chromium, rồi Chromium của Playwright nếu đã tải."""
    env = os.environ.get("VEO_CHROME", "").strip()
    if env and os.path.exists(env):
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    cache = Path.home() / ".cache" / "ms-playwright"
    found = sorted(cache.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
    return str(found[0]) if found else None


def display_env():
    """Biến môi trường màn hình. Worker chạy từ systemd nên thường thiếu DISPLAY: lấy từ phiên
    đồ hoạ qua `systemctl --user show-environment`. Rỗng = chưa có ai đăng nhập màn hình."""
    keys = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in keys if os.environ.get(k)}
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return env
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return env
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k in keys and v:
            env.setdefault(k, v)
    return env if (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")) else {}


def browser_info():
    """Thông tin Chrome đang mở cổng điều khiển, hoặc None."""
    try:
        with urllib.request.urlopen(cdp_url() + "/json/version", timeout=2) as r:
            return json.loads(r.read().decode() or "{}")
    except (OSError, ValueError):
        return None


def _read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def stop_browser():
    """Đóng Chrome của Veo (chỉ cái app tự mở, theo pid đã ghi)."""
    import signal

    pid = _read_state().get("pid")
    if pid and _pid_alive(pid):
        try:
            os.killpg(int(pid), signal.SIGTERM)
        except OSError:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
        for _ in range(50):
            if browser_info() is None:
                break
            time.sleep(0.2)
    STATE_FILE.unlink(missing_ok=True)


def ensure_browser(visible=False, url=FLOW_URL):
    """Mở Chrome của Veo nếu chưa mở. visible=True: bắt buộc có cửa sổ (để người dùng đăng nhập);
    nếu Chrome đang chạy ẩn thì mở lại có cửa sổ. Trả về "visible" | "headless"."""
    state = _read_state()
    running = browser_info() is not None
    if running and (not visible or state.get("mode") == "visible"):
        return state.get("mode") or "visible"
    if running:
        stop_browser()

    chrome = find_chrome()
    if not chrome:
        raise FlowError("Máy chưa có Google Chrome / Chromium. Cài Chrome rồi thử lại.", step="browser",
                        retryable=False)
    disp = display_env()
    if visible and not disp:
        raise FlowError("Không tìm thấy màn hình: cần đăng nhập vào màn hình Ubuntu của máy này để mở "
                        "cửa sổ trình duyệt.", step="browser", retryable=False)
    headless = not disp or os.environ.get("VEO_HEADLESS", "").strip() == "1" and not visible
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    args = [
        chrome,
        f"--remote-debugging-port={cdp_port()}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--window-size=1440,1000",
    ]
    if headless:
        args += ["--headless=new"]
    args.append(url)
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER", "PATH") if k in os.environ}
    env.update(disp)
    with open(LOG_FILE, "ab") as log:
        proc = subprocess.Popen(args, stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)
    mode = "headless" if headless else "visible"
    STATE_FILE.write_text(json.dumps({"pid": proc.pid, "mode": mode, "started": time.time()}))
    for _ in range(100):
        if browser_info() is not None:
            return mode
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    raise FlowError(f"Không mở được Chrome (xem {LOG_FILE.name}).", step="browser")


def browser_status():
    """Cho trang giao diện: có Chrome chưa, đang mở không, có màn hình không, đăng nhập chưa
    (theo lần kiểm tra gần nhất của worker)."""
    state = _read_state()
    return {
        "chrome": find_chrome() is not None,
        "running": browser_info() is not None,
        "mode": state.get("mode"),
        "display": bool(display_env()),
        "logged_in": state.get("logged_in"),
        "checked_at": state.get("checked_at"),
        "account": state.get("account"),
    }


def _login_state(page):
    """True = đã đăng nhập Flow, False = chưa, None = trang chưa tải xong."""
    if "accounts.google.com" in page.url:
        return False
    if "/project/" in page.url or page.get_by_role("tab", name=_rx("projects_tab")).count():
        return True
    if page.get_by_role("button", name=_rx("logged_out")).count() or \
            page.get_by_role("link", name=_rx("logged_out")).count():
        return False
    return None


def check_login(timeout=40):
    """Mở Flow trong một tab tạm để xem đã đăng nhập chưa. Ghi kết quả cho browser_status()."""
    from playwright.sync_api import sync_playwright

    ensure_browser(visible=False)
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url(), timeout=30_000)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                page.goto(FLOW_URL, wait_until="domcontentloaded", timeout=60_000)
                end = time.time() + timeout
                result = None
                while time.time() < end and result is None:
                    result = _login_state(page)
                    if result is None:
                        time.sleep(1)
                result = bool(result)
            finally:
                page.close()
        finally:
            browser.close()
    _remember_login(result)
    return result


def _remember_login(logged_in, account=None):
    state = _read_state()
    state.update(logged_in=logged_in, checked_at=time.time())
    if account:
        state["account"] = account
    try:
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass


# ---------------------------------------------------------------- phiên Flow

_COMPOSER_JS = """() => {
    const box = document.querySelector('[role=textbox]');
    if (!box) return null;
    let el = box;
    while (el.parentElement && !el.querySelector('button[type=submit]')) el = el.parentElement;
    return el;
}"""


class FlowSession:
    """Một tab Flow cho một job. Dùng: `with FlowSession(debug_dir) as s: s.open_project(); s.apply_settings(); ...`"""

    def __init__(self, debug_dir, log=print):
        self.debug_dir = Path(debug_dir)
        self.log = log
        self._pw = None
        self.browser = None
        self.page = None
        self.model_name = None
        self.credits = None

    # -- vòng đời
    def __enter__(self):
        from playwright.sync_api import sync_playwright

        ensure_browser(visible=False)
        self._pw = sync_playwright().start()
        try:
            self.browser = self._pw.chromium.connect_over_cdp(cdp_url(), timeout=30_000)
            ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
            self.page = ctx.new_page()
            self.page.set_default_timeout(20_000)
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.page is not None:
                self.page.close()
        except Exception:
            pass
        try:
            if self.browser is not None:
                self.browser.close()  # với connect_over_cdp: chỉ ngắt kết nối, Chrome vẫn chạy
        except Exception:
            pass
        if self._pw is not None:
            self._pw.stop()
        return False

    # -- tiện ích
    def snapshot(self, step):
        """Chụp màn hình + HTML khi một bước hỏng. Trả về tên file ảnh (trong debug_dir)."""
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%H%M%S")
            png = self.debug_dir / f"{step}-{stamp}.png"
            self.page.screenshot(path=str(png), full_page=False)
            (self.debug_dir / f"{step}-{stamp}.html").write_text(self.page.content(), encoding="utf-8")
            return png.name
        except Exception:
            return None

    def fail(self, step, message, cls=FlowError, **kw):
        raise cls(message, step=step, debug=self.snapshot(step), **kw)

    def _visible(self, loc, limit=8):
        for i in range(min(loc.count(), limit)):
            el = loc.nth(i)
            if el.is_visible():
                return el
        return None

    def _role(self, role, key, scope=None):
        return self._visible((scope or self.page).get_by_role(role, name=_rx(key)))

    def _wait_role(self, role, key, seconds, scope=None):
        end = time.time() + seconds
        while time.time() < end:
            el = self._role(role, key, scope)
            if el is not None:
                return el
            time.sleep(0.5)
        return None

    def _close_popups(self):
        for _ in range(2):
            self.page.keyboard.press("Escape")
            time.sleep(0.3)

    def body_text(self):
        try:
            return self.page.inner_text("body", timeout=5_000)
        except Exception:
            return ""

    # -- dự án
    def open_project(self):
        """Mở Flow, kiểm tra đăng nhập, tạo dự án mới."""
        self.page.goto(FLOW_URL, wait_until="domcontentloaded", timeout=60_000)
        end, state = time.time() + 40, None
        while time.time() < end and state is None:
            state = _login_state(self.page)
            if state is None:
                time.sleep(1)
        if state is False:
            _remember_login(False)
            raise NotLoggedIn(debug=self.snapshot("login"))
        if state is None:
            self.fail("open", "Không mở được trang Flow (mạng chậm hoặc giao diện đổi).")
        _remember_login(True)
        if "/project/" not in self.page.url:
            tab = self._role("tab", "projects_tab")
            if tab is not None:
                tab.click()
            new = self._wait_role("button", "new_project", 15)
            if new is None:
                self.fail("open", "Không thấy nút “Dự án mới” trên Flow.")
            new.click()
            end = time.time() + 30
            while "/project/" not in self.page.url and time.time() < end:
                time.sleep(0.5)
        if self._wait_role("textbox", "prompt_box", 30) is None:
            self.fail("open", "Mở dự án Flow nhưng không thấy ô nhập prompt.")
        time.sleep(1)

    def _settings_button(self):
        el = self._visible(self.page.locator("button").filter(has_text=re.compile(r"\bx[1-4]\s*$")))
        if el is None:
            el = self._visible(self.page.get_by_label(_rx("settings")))
        return el

    def settings_summary(self):
        el = self._settings_button()
        return (el.inner_text() if el is not None else "").replace("\n", " ")

    def apply_settings(self, aspect="9:16", outputs=2, model="fast"):
        """Video, Khung hình, tỉ lệ, model Veo, 720p, số video mỗi lượt. Trả về dict model + credit/lượt."""
        btn = self._settings_button()
        if btn is None:
            self.fail("settings", "Không thấy nút cài đặt tạo video trên Flow.")
        btn.click()
        time.sleep(1)
        for key, label in (("video", "Video"), ("frames", "Khung hình")):
            el = self._wait_role("radio", key, 5)
            if el is None:
                self.fail("settings", f"Không thấy lựa chọn “{label}” trong cài đặt Flow.")
            el.click()
            time.sleep(0.6)
        ratio = self._visible(self.page.get_by_role("radio", name=re.compile(re.escape(aspect))))
        if ratio is None:
            self.fail("settings", f"Không thấy tỉ lệ khung {aspect} trong cài đặt Flow.")
        ratio.click()
        time.sleep(0.4)
        self._choose_model(model)
        res = self._role("radio", "res_720")
        if res is not None:
            res.click()
            time.sleep(0.3)
        n = max(1, min(4, int(outputs)))
        count = self._visible(self.page.get_by_role("radio", name=re.compile(rf"^\s*x{n}\s*$")))
        if count is None:
            self.fail("settings", f"Không thấy lựa chọn x{n} (số video mỗi lượt) trong cài đặt Flow.")
        count.click()
        time.sleep(0.6)
        m = _rx("credits").search(self.body_text())
        self.credits = int(m.group(1)) if m else None
        self._close_popups()
        summary = self.settings_summary()
        if f"x{n}" not in summary or not re.search(r"video", summary, re.I):
            self.fail("settings", f"Cài đặt Flow không nhận ({summary or 'không đọc được'}).")
        self.log(f"[veo] Flow: {summary} · model {self.model_name} · {self.credits} tín dụng/lượt")
        return {"model": self.model_name, "credits": self.credits, "summary": summary}

    def _choose_model(self, model):
        menu = self._visible(self.page.get_by_label(_rx("model_menu")))
        if menu is None:
            self.fail("settings", "Không thấy ô chọn model trong cài đặt Flow.")
        current = menu.inner_text().replace("arrow_drop_down", "").strip()
        prefs = MODEL_PREFS.get(model, MODEL_PREFS["fast"])
        if re.search(prefs[0], current, re.I):
            self.model_name = current
            return
        menu.click()
        time.sleep(0.8)
        items = [i for i in self.page.get_by_role("menuitem").all() if i.is_visible()]
        names = [i.inner_text().strip() for i in items]
        for pattern in prefs:
            for item, name in zip(items, names):
                if re.search(pattern, name, re.I):
                    item.click()
                    time.sleep(0.6)
                    self.model_name = name
                    return
        self.page.keyboard.press("Escape")
        self.fail("settings", f"Tài khoản Flow không có model Veo (chỉ có: {', '.join(names) or 'không rõ'}).",
                  retryable=False)

    # -- ảnh khung đầu
    def frame_attached(self):
        """Ô "Bắt đầu" đã có ảnh chưa (ảnh nằm trong ô soạn prompt)."""
        return bool(self.page.evaluate(
            f"() => {{ const c = ({_COMPOSER_JS})(); if (!c) return false;"
            " return Array.from(c.querySelectorAll('img')).some(i => i.naturalWidth > 40); }"))

    def upload_first_frame(self, image_path):
        if self.frame_attached():
            return
        slot = self._wait_role("button", "start_slot", 10)
        if slot is None:
            self.fail("frame", "Không thấy ô “Bắt đầu” (khung hình đầu) trên Flow.")
        slot.click()
        upload = self._wait_role("button", "upload", 10)
        if upload is None:
            self.fail("frame", "Không thấy nút tải ảnh lên trong hộp chọn khung hình.")
        with self.page.expect_file_chooser(timeout=15_000) as fc:
            upload.click()
        fc.value.set_files(str(image_path))
        add = self._wait_role("button", "add_to_prompt", 90)
        if add is None:
            self.fail("frame", "Tải ảnh lên Flow nhưng không thấy nút “Thêm vào câu lệnh”.")
        add.click()
        end = time.time() + 30
        while time.time() < end and not self.frame_attached():
            time.sleep(0.5)
        if not self.frame_attached():
            self.fail("frame", "Đã chọn ảnh nhưng Flow không gắn vào ô khung hình đầu.")

    # -- tạo video
    def fill_prompt(self, prompt):
        box = self._wait_role("textbox", "prompt_box", 10)
        if box is None:
            self.fail("prompt", "Không thấy ô nhập prompt trên Flow.")
        box.click()
        box.fill(prompt)
        time.sleep(0.5)

    def submit(self):
        btn = self._visible(self.page.locator("button[type=submit]"))
        if btn is None or not btn.is_enabled():
            self.fail("submit", "Nút tạo video trên Flow đang tắt (thiếu ảnh/prompt hoặc hết tín dụng?).")
        btn.click()

    _THUMBS_JS = """() => Array.from(document.querySelectorAll('flow-video-tile img[src*="/asb/"]')).map(i => i.src)"""

    def _mark_tiles(self):
        """Ghi nhớ các ô video đã có trước lượt này (đánh dấu + ảnh thu nhỏ, phòng Angular vẽ lại ô cũ)."""
        self.page.evaluate("() => document.querySelectorAll('flow-video-tile').forEach(t => t.dataset.veoSeen = '1')")
        self._known_thumbs = set(self.page.evaluate(self._THUMBS_JS))

    def _new_tile_ids(self):
        """Id của các ô video mới (gắn data-veo-id lần đầu thấy). Ô có ảnh thu nhỏ đã biết thì bỏ qua."""
        return self.page.evaluate("""(known) => {
            window.__veoNext = window.__veoNext || 1;
            const ids = [];
            document.querySelectorAll('flow-video-tile:not([data-veo-seen])').forEach(t => {
                const img = t.querySelector('img[src*="/asb/"]');
                if (img && known.includes(img.src)) { t.dataset.veoSeen = '1'; return; }
                if (!t.dataset.veoId) t.dataset.veoId = String(window.__veoNext++);
                ids.push(t.dataset.veoId);
            });
            return ids;
        }""", sorted(getattr(self, "_known_thumbs", set())))

    def _tile(self, tile_id):
        return self.page.locator(f'flow-video-tile[data-veo-id="{tile_id}"]')

    def _tile_state(self, tile):
        """done | failed | policy | running, theo chữ và ảnh thu nhỏ trong ô."""
        try:
            text = tile.inner_text(timeout=3_000)
        except Exception:
            return "running"
        if _rx("policy").search(text):
            return "policy"
        if _rx("failed").search(text) and not re.search(r"\d+\s*%", text):
            return "failed"
        has_thumb = tile.locator("img[src*='/asb/']").count() > 0
        if has_thumb and not re.search(r"\d+\s*%", text):
            return "done"
        return "running"

    def _tile_video_src(self, tile):
        """Rê chuột vào ô để Flow tạo thẻ <video> với link mp4 gốc."""
        src = None
        for _ in range(3):
            try:
                tile.scroll_into_view_if_needed(timeout=5_000)
                tile.hover(timeout=5_000)
            except Exception:
                tile.dispatch_event("mouseenter")
                tile.dispatch_event("mouseover")
            for _ in range(10):
                src = tile.evaluate(
                    "t => { const v = t.querySelector('video'); return v ? (v.currentSrc || v.src || '') : ''; }")
                if src:
                    break
                time.sleep(0.5)
            self.page.mouse.move(5, 5)
            if src:
                return src
            time.sleep(1)
        return None

    def generate(self, prompt, image_path, expected, timeout=None, on_wait=None):
        """Một lượt tạo: gắn ảnh đầu, nhập prompt, bấm tạo, chờ các ô video mới. Trả về link mp4 của các
        video xong. Không video nào xong mà có ô báo vi phạm chính sách -> PolicyRejected."""
        timeout = timeout or float(os.environ.get("VEO_GENERATE_TIMEOUT", "900"))
        self._close_popups()
        self.upload_first_frame(image_path)
        self.fill_prompt(prompt)
        self._mark_tiles()
        if _rx("out_of_credits").search(self.body_text()):
            raise OutOfCredits(debug=self.snapshot("credits"))
        self.submit()
        start = time.time()
        srcs, states = {}, {}
        while time.time() - start < timeout:
            time.sleep(5)
            ids = self._new_tile_ids()
            for tid in ids:
                if tid in srcs:
                    continue
                tile = self._tile(tid)
                if tile.count() == 0:
                    continue
                state = self._tile_state(tile)
                states[tid] = state
                if state == "done":
                    src = self._tile_video_src(tile)
                    if src and src not in srcs.values():
                        srcs[tid] = src
            if on_wait:
                on_wait(int(time.time() - start), len(srcs))
            live = set(ids)
            finished = sum(1 for t in live if t in srcs or states.get(t) in ("failed", "policy"))
            if len(live) >= expected and finished >= len(live):
                break
            if not live and time.time() - start > 120:
                if _rx("out_of_credits").search(self.body_text()):
                    raise OutOfCredits(debug=self.snapshot("credits"))
                self.fail("generate", "Đã bấm tạo nhưng Flow không hiện video nào sau 2 phút.")
        if not srcs:
            if any(st == "policy" for st in states.values()):
                raise PolicyRejected(debug=self.snapshot("policy"))
            if any(st == "failed" for st in states.values()):
                self.fail("generate", "Flow báo tạo video không thành công.")
            self.fail("generate", f"Quá {int(timeout // 60)} phút mà Flow chưa trả video.")
        return list(srcs.values())

    def download(self, src, dst):
        """Tải video về file. Link https: dùng cookie của trình duyệt (theo chuyển hướng); blob: đọc trong trang."""
        dst = Path(dst)
        tmp = dst.with_suffix(".part")
        if src.startswith("blob:"):
            b64 = self.page.evaluate(
                """async (u) => { const r = await fetch(u); const b = new Uint8Array(await r.arrayBuffer());
                       let s = ''; for (let i = 0; i < b.length; i += 0x8000)
                         s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
                       return btoa(s); }""", src)
            data = base64.b64decode(b64)
        else:
            resp = self.page.context.request.get(src, timeout=180_000)
            if not resp.ok:
                raise FlowError(f"Tải video từ Flow lỗi HTTP {resp.status}.", step="download")
            data = resp.body()
        if len(data) < 1_000 or b"ftyp" not in data[:64]:
            raise FlowError("File tải từ Flow không phải video mp4.", step="download")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        return dst
