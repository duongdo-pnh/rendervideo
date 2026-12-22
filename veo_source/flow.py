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
Giao diện mới "Tác nhân Flow" (early access gói Google AI Ultra, đối chiếu 18/12/2026; Google: "type /image,
/video, or /animate at any time for direct prompt control"):
  dự án mở vào "Cuộc trò chuyện" (/project/<id>/chat/...); ô chat "Mô tả mục tiêu của bạn…"
  -> gõ "/animate" (Tạo ảnh động từ khung hình bắt đầu và kết thúc) -> ô "Bắt đầu" / "Kết thúc", ô "Mô tả video",
  cùng nút cài đặt (tỉ lệ, "Chọn nhóm mô hình": Omni 1.2 Flash / Veo 3.1 - Lite, 720p, x1..x4), tải ảnh như cũ.
  Bật/tắt bằng công tắc "Sử dụng Tác nhân Flow mới" trong Cài đặt -> Chung.
App giữ cả hai: dùng giao diện ưu tiên (preferred_ui, mặc định "classic" = tắt Tác nhân); giao diện nào lỗi
UI_FAIL_LIMIT lần liên tiếp thì đổi ưu tiên sang giao diện kia và bật/tắt công tắc cho khớp.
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
import uuid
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
    "end_slot": r"^\s*(kết\s*thúc|end)\s*$",
    "upload": r"tải nội dung|tải lên|upload",
    "add_to_prompt": r"thêm vào câu lệnh|add to prompt",
    # tạo ảnh (Nano Banana): chế độ Hình ảnh, ô tỉ lệ dạng menu, nút thêm ảnh thành phần vào câu lệnh
    "image": r"hình ảnh$|image$",
    "aspect_menu": r"tỷ lệ khung hình|tỉ lệ khung hình|aspect ratio",
    "add_ingredient": r"thêm thành phần vào ô nhập câu lệnh|add ingredient",
    "prompt_box": r"bạn muốn tạo|what do you want|create",
    # giao diện Tác nhân Flow: ô chat, ô prompt của lệnh /animate, lệnh, công tắc trong Cài đặt
    "agent_box": r"mô tả mục tiêu|describe your goal",
    "video_box": r"^\s*(mô tả video|describe (the |your )?video)\s*$",
    "animate_cmd": r"/animate",
    "agent_switch": r"tác nhân flow mới|new flow agent",
    "flow_settings": r"^\s*(cài đặt|settings)\s*$",
    "intro_close": r"^\s*(bắt đầu|get started|bỏ qua|skip|đã hiểu|got it)\s*$",
    "credits": r"(\d+)\s*(tín dụng|credits?)",
    "failed": r"không thành công|thất bại|failed|something went wrong|đã xảy ra lỗi|couldn.t generate|"
              r"không thể tạo|unable to generate",
    "policy": r"violat|vi phạm|polic|chính sách|guidelines|nguyên tắc|unsafe|không an toàn",
    # Không khớp banner cảnh báo "Bạn sắp dùng hết tín dụng…" / "almost out of credits" (vẫn còn tín dụng).
    "out_of_credits": r"(?<!sắp dùng )(?<!sắp )hết tín dụng|không đủ tín dụng|(?<!almost )(?<!nearly )out of credits|"
                      r"not enough credits|insufficient credits",
}

# Model theo lựa chọn của job, thử lần lượt (gói Google khác nhau có model khác nhau).
MODEL_PREFS = {
    "lite": (r"veo.*lite", r"veo.*fast", r"veo"),
    "omni": (r"omni",),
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


SESSION_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def session_env():
    """Biến môi trường của phiên đăng nhập Ubuntu (màn hình + D-Bus).

    Worker được backend chạy với môi trường rút gọn (không có XDG_RUNTIME_DIR, D-Bus), nên
    `systemctl --user` không gọi được nếu không tự điền /run/user/<uid>. Thiếu D-Bus thì Chrome không
    mở được keyring → không giải mã được cookie → mất đăng nhập Google (Flow hiện trang giới thiệu)."""
    env = {k: os.environ[k] for k in SESSION_KEYS if os.environ.get(k)}
    run = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if run.is_dir():
        env.setdefault("XDG_RUNTIME_DIR", str(run))
        if (run / "bus").exists():
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={run / 'bus'}")
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return env
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True,
                             timeout=5, env={**os.environ, **env}).stdout
    except (OSError, subprocess.SubprocessError):
        return env
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k in SESSION_KEYS and v:
            env.setdefault(k, v)
    return env


def display_env():
    """Như session_env() nhưng rỗng khi không có màn hình (chưa ai đăng nhập màn hình Ubuntu)."""
    env = session_env()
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


# Đăng nhập lưu bằng khoá "basic" của Chrome (trong hồ sơ riêng của app) thay vì keyring Ubuntu:
# keyring chỉ mở khi có người đăng nhập màn hình + D-Bus đúng, thiếu là Chrome mất phiên Google.
STORE_MARKER = "veo-password-store-basic"


def _user_agent(chrome):
    """UA của Chrome thường: Chrome ẩn mặc định ghi "HeadlessChrome", Google có thể chặn/đăng xuất."""
    try:
        out = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    m = re.search(r"(\d+)\.\d+\.\d+\.\d+", out)
    major = m.group(1) if m else "140"
    return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def _launch(chrome, headless, url):
    session = session_env()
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
    args.append("--password-store=basic")
    if headless:
        args += ["--headless=new", f"--user-agent={_user_agent(chrome)}"]
    args.append(url)
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER", "PATH") if k in os.environ}
    env.update({} if headless else session)
    with open(LOG_FILE, "ab") as log:
        proc = subprocess.Popen(args, stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)
    mode = "headless" if headless else "visible"
    state = {k: v for k, v in _read_state().items()
             if k in ("logged_in", "checked_at", "account", "ui_pref", "ui_fails", "credits_out")}
    STATE_FILE.write_text(json.dumps({**state, "pid": proc.pid, "mode": mode, "started": time.time()}))
    for _ in range(100):
        if browser_info() is not None:
            return mode
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    raise FlowError(f"Không mở được Chrome (xem {LOG_FILE.name}).", step="browser")


def _use_basic_store():
    """Hồ sơ cũ khoá cookie bằng keyring: chuyển sang khoá "basic" thì phải đăng nhập Google lại 1 lần
    (đã thử chép cookie sang: Google không nhận vì phiên gắn với khoá của Chrome)."""
    marker = PROFILE_DIR / STORE_MARKER
    if not marker.exists():
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        marker.write_text("1")
        state = _read_state()
        if state.get("logged_in"):
            state.update(logged_in=None, checked_at=None)
            STATE_FILE.write_text(json.dumps(state))


def ensure_browser(visible=False, url=FLOW_URL):
    """Mở Chrome của Veo nếu chưa mở. Mặc định chạy ẩn (nền); visible=True: có cửa sổ để người dùng
    đăng nhập — nếu Chrome đang chạy ẩn thì mở lại có cửa sổ. Trả về "visible" | "headless"."""
    state = _read_state()
    running = browser_info() is not None
    marker = (PROFILE_DIR / STORE_MARKER).exists()
    if running and marker and (not visible or state.get("mode") == "visible"):
        return state.get("mode") or "visible"

    chrome = find_chrome()
    if not chrome:
        raise FlowError("Máy chưa có Google Chrome / Chromium. Cài Chrome rồi thử lại.", step="browser",
                        retryable=False)
    disp = display_env()
    if visible and not disp:
        raise FlowError("Không tìm thấy màn hình: cần đăng nhập vào màn hình Ubuntu của máy này để mở "
                        "cửa sổ trình duyệt.", step="browser", retryable=False)
    _use_basic_store()
    if browser_info() is not None:
        stop_browser()
    # VEO_HEADLESS=0: worker cũng mở có cửa sổ (để xem nó làm gì), cần có màn hình.
    headless = not visible and not (disp and os.environ.get("VEO_HEADLESS", "").strip() == "0")
    return _launch(chrome, headless, url)


def go_background():
    """Sau khi đăng nhập xong trong cửa sổ: đóng cửa sổ, chạy Chrome ẩn với cùng hồ sơ."""
    if browser_info() is not None and _read_state().get("mode") == "visible":
        stop_browser()
        return ensure_browser(visible=False)
    return _read_state().get("mode")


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


def remember_credits(out):
    """Flow báo hết tín dụng (out=True) / vừa tạo được video (False). Máy hết tín dụng thì bridge akali ngừng
    khai báo engine `veo` cho tới khi tạo lại được (người vận hành nạp tín dụng rồi chạy thử một job tay)."""
    state = _read_state()
    if bool(state.get("credits_out")) == bool(out):
        return
    state["credits_out"] = time.time() if out else None
    try:
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass


def credits_out():
    return bool(_read_state().get("credits_out"))


def _remember_login(logged_in, account=None):
    state = _read_state()
    state.update(logged_in=logged_in, checked_at=time.time())
    if account:
        state["account"] = account
    try:
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass


# ---------------------------------------------------------------- giao diện cũ / mới

UIS = ("classic", "agent")
UI_FAIL_LIMIT = int(os.environ.get("VEO_UI_FAIL_LIMIT", "3"))


def preferred_ui():
    """Giao diện Flow app đang dùng: "classic" (tắt Tác nhân Flow mới) hoặc "agent" (lệnh /animate)."""
    ui = _read_state().get("ui_pref") or os.environ.get("VEO_FLOW_UI", "classic")
    return ui if ui in UIS else "classic"


def ui_result(ui, ok):
    """Ghi kết quả một lần dùng giao diện `ui`. Lỗi UI_FAIL_LIMIT lần liên tiếp ở giao diện đang ưu tiên thì
    đổi ưu tiên sang giao diện kia. Trả về giao diện mới nếu vừa đổi, None nếu không."""
    if ui not in UIS:
        return None
    state = _read_state()
    fails = dict(state.get("ui_fails") or {})
    fails[ui] = 0 if ok else int(fails.get(ui, 0)) + 1
    switched = None
    if not ok and fails[ui] >= UI_FAIL_LIMIT and ui == preferred_ui():
        switched = UIS[1 - UIS.index(ui)]
        state["ui_pref"] = switched
        fails[ui] = 0
    state["ui_fails"] = fails
    try:
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass
    return switched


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
        self._src_tiles = {}
        self.ui = None  # "classic" | "agent", biết sau open_project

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
        if state is None and self.page.locator('a[href*="accounts.google.com/ServiceLogin"]').count():
            state = False  # trang giới thiệu Flow có nút “Đăng nhập” (ẩn) = phiên Google đã mất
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
        self.ui = self._detect_ui(30)
        want = preferred_ui()
        if self.ui is not None and self.ui != want and self._set_agent_ui(want == "agent"):
            self.log(f"[veo] Flow: chuyển giao diện {self.ui} -> {want}")
            self.page.goto(self._project_url(), wait_until="domcontentloaded", timeout=60_000)
            self.ui = self._detect_ui(30)
        if self.ui is None:
            self.fail("open", "Mở dự án Flow nhưng không thấy ô nhập prompt (cả giao diện cũ lẫn Tác nhân Flow).")
        self._project = self._project_url()
        if self.ui == "agent":
            self._enter_animate()
        time.sleep(1)

    # -- giao diện cũ / Tác nhân Flow
    def _project_url(self):
        m = re.search(r"(https://[^/]+/project/[^/?#]+)", self.page.url)
        return m.group(1) if m else self.page.url

    def _dismiss_intro(self):
        """Hộp giới thiệu ("A more powerful Flow" -> Bắt đầu) và hướng dẫn từng bước (Bỏ qua) của giao diện mới.
        Chỉ tìm trong lớp phủ: ô khung hình "Bắt đầu" của /animate nằm ngoài lớp phủ."""
        overlay = self.page.locator(".cdk-overlay-container")
        if not overlay.count():
            return
        for _ in range(3):
            btn = self._role("button", "intro_close", scope=overlay)
            if btn is None:
                return
            try:
                btn.click(timeout=5_000)
            except Exception:
                return
            time.sleep(1.5)

    def _detect_ui(self, seconds):
        """Chờ ô nhập của giao diện cũ ("classic") hoặc Tác nhân Flow ("agent"); None nếu không thấy."""
        end = time.time() + seconds
        while time.time() < end:
            if "/chat" in self.page.url:  # Tác nhân mở vào cuộc trò chuyện: về "Tất cả nội dung nghe nhìn"
                self.page.goto(self._project_url(), wait_until="domcontentloaded", timeout=60_000)
                time.sleep(2)
            self._dismiss_intro()
            if self._role("textbox", "agent_box") is not None or self._role("textbox", "video_box") is not None:
                return "agent"
            if self._role("textbox", "prompt_box") is not None:
                return "classic"
            time.sleep(1)
        return None

    def _set_agent_ui(self, on):
        """Bật/tắt "Sử dụng Tác nhân Flow mới" trong Cài đặt. True nếu đã đổi."""
        btn = self._visible(self.page.get_by_role("button", name=_rx("flow_settings")))
        if btn is None:
            self.log("[veo] Flow: không thấy nút Cài đặt để đổi giao diện")
            return False
        btn.click()
        switch = self._wait_role("switch", "agent_switch", 10)
        changed = False
        if switch is None:
            self.log("[veo] Flow: Cài đặt không có công tắc Tác nhân Flow mới")
        elif (switch.get_attribute("aria-checked") == "true") != on:
            switch.click()
            time.sleep(2)
            changed = True
        self._close_popups()
        return changed

    def _back_to_media(self):
        """Tác nhân Flow: gửi lệnh xong trang chuyển sang cuộc trò chuyện, ở đó rê chuột không ra link mp4.
        Quay về "Tất cả nội dung nghe nhìn" của dự án: ô video ở đây giống giao diện cũ."""
        end = time.time() + 20
        while "/chat" not in self.page.url and time.time() < end:
            time.sleep(0.5)
        time.sleep(2)
        self.page.goto(getattr(self, "_project", None) or self._project_url(),
                       wait_until="domcontentloaded", timeout=60_000)
        time.sleep(3)
        self._dismiss_intro()

    def _enter_animate(self):
        """Giao diện Tác nhân: vào lệnh /animate (khung "Bắt đầu"/"Kết thúc" như chế độ Khung hình cũ)."""
        if self._role("button", "start_slot") is not None and self._role("textbox", "video_box") is not None:
            return
        box = self._wait_role("textbox", "agent_box", 15)
        if box is None:
            self.fail("open", "Giao diện Tác nhân Flow: không thấy ô nhập để gõ /animate.")
        box.click()
        self.page.keyboard.type("/animate", delay=60)
        option = None
        end = time.time() + 10
        while option is None and time.time() < end:
            option = self._visible(self.page.get_by_role("option").filter(has_text=_rx("animate_cmd")))
            if option is None:
                time.sleep(0.5)
        if option is None:
            self.fail("open", "Giao diện Tác nhân Flow: không có lệnh /animate.")
        option.click()
        if self._wait_role("button", "start_slot", 10) is None:
            self.fail("open", "Giao diện Tác nhân Flow: vào /animate nhưng không thấy ô “Bắt đầu”.")
        time.sleep(0.5)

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
        for key, label in (() if self.ui == "agent" else (("video", "Video"), ("frames", "Khung hình"))):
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
        if f"x{n}" not in summary or (self.ui != "agent" and not re.search(r"video", summary, re.I)):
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

    # -- ảnh khung đầu / khung cuối
    def frames_attached(self):
        """Số ảnh đã gắn vào ô soạn prompt (khung "Bắt đầu" và "Kết thúc")."""
        return int(self.page.evaluate(
            f"() => {{ const c = ({_COMPOSER_JS})(); if (!c) return 0;"
            " return Array.from(c.querySelectorAll('img')).filter(i => i.naturalWidth > 40).length; }"))

    def frame_attached(self):
        """Ô "Bắt đầu" đã có ảnh chưa (ảnh nằm trong ô soạn prompt)."""
        return self.frames_attached() > 0

    def attached_sources(self):
        """Link các ảnh đang gắn trong ô soạn prompt, theo thứ tự (Bắt đầu, Kết thúc)."""
        return list(self.page.evaluate(
            f"() => {{ const c = ({_COMPOSER_JS})(); if (!c) return [];"
            " return Array.from(c.querySelectorAll('img')).filter(i => i.naturalWidth > 40).map(i => i.src); }"))

    def _attach_uploaded(self, dialog, name, label, want):
        """Sau khi tải ảnh `name` lên: gắn đúng ảnh đó vào ô `label`, chờ đủ `want` ảnh trong ô soạn.

        Hộp "Chọn một hình ảnh khung" cư xử khác nhau (Flow 19/12/2026):
        - chưa chọn ảnh nào (ô Bắt đầu của dự án mới): Flow tự gắn ảnh vừa tải và đóng hộp;
        - đang chọn ảnh khác (ô Kết thúc, ngay sau khi gắn ô Bắt đầu): hộp giữ nguyên ảnh đang chọn, ảnh mới chỉ
          hiện trong danh sách. Bấm "Thêm vào câu lệnh" ngay thì ô Kết thúc nhận lại ảnh Bắt đầu (job 17: cả 3
          clip Omni quay về ảnh nối thay vì ảnh gốc) -> phải bấm chọn dòng của ảnh này trước.
        Nên đi theo trạng thái thật, mọi lần đọc trang đều có hạn ngắn (hộp có thể tự đóng giữa chừng)."""
        scope = dialog or self.page
        # Hộp chọn khung: tên dòng = tên file; hộp thêm thành phần (tạo ảnh): "tên file + loại" ("… Hình ảnh").
        row = scope.get_by_role("option", name=re.compile(r"^\s*" + re.escape(name) + r"(\s|$)"))
        preview = scope.locator(f'img[alt$="{name}"]')
        seen = False
        end = time.time() + 90
        while time.time() < end:
            if self.frames_attached() >= want:
                return
            try:
                if row.count():
                    seen = True
                    if row.first.get_attribute("aria-selected", timeout=2_000) != "true":
                        row.first.click(timeout=2_000)
                    else:
                        src = preview.first.get_attribute("src", timeout=2_000) if preview.count() else None
                        add = self._role("button", "add_to_prompt", scope)
                        if src and "/asb/" in src and add is not None:
                            add.click(timeout=2_000)
            except Exception:  # hộp vừa đóng / Angular vẽ lại dòng: đọc lại ở vòng sau
                pass
            time.sleep(0.5)
        if not seen:
            self.fail("frame", f"Tải ảnh lên Flow nhưng không thấy ảnh {name} trong hộp chọn khung “{label}”.")
        self.fail("frame", f"Đã tải ảnh lên nhưng Flow không gắn vào ô “{label}”.")

    def _upload_frame(self, slot_key, label, image_path, want):
        """Bấm ô khung hình `slot_key`, tải ảnh lên, gắn vào câu lệnh; chờ đủ `want` ảnh trong ô soạn."""
        slot = self._wait_role("button", slot_key, 10)
        if slot is None:
            self.fail("frame", f"Không thấy ô “{label}” trên Flow.")
        slot.click()
        # Chỉ tìm trong hộp "Chọn một hình ảnh khung": sau lần tải đầu, thanh công cụ trên cùng của Flow cũng
        # có nút "tải lên" nằm dưới lớp phủ của hộp này (bấm vào đó thì lớp phủ chặn).
        dialog = self.page.locator(".cdk-overlay-container")
        dialog = dialog if dialog.count() else None  # không có lớp hộp thoại: tìm trên cả trang
        upload = self._wait_role("button", "upload", 10, scope=dialog)
        if upload is None:
            self.fail("frame", "Không thấy nút tải ảnh lên trong hộp chọn khung hình.")
        # Tên riêng cho mỗi lần tải: tìm đúng dòng của ảnh này trong hộp (dự án có thể đã có ảnh trùng tên).
        image_path = Path(image_path)
        unique = self.debug_dir / "frames" / f"{slot_key.split('_')[0]}-{uuid.uuid4().hex[:8]}{image_path.suffix}"
        unique.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image_path, unique)
        try:
            with self.page.expect_file_chooser(timeout=15_000) as fc:
                upload.click()
            fc.value.set_files(str(unique))
            self._attach_uploaded(dialog, unique.name, label, want)
        finally:
            unique.unlink(missing_ok=True)
        if want > 1 and len(set(self.attached_sources())) < want:
            self.fail("frame", f"Ô “{label}” nhận trùng ảnh ô Bắt đầu.")

    def upload_first_frame(self, image_path):
        if self.frame_attached():
            return
        self._upload_frame("start_slot", "Bắt đầu", image_path, 1)

    def upload_last_frame(self, image_path):
        """Khung "Kết thúc": Veo tạo video đi từ khung đầu tới đúng ảnh này (dùng để source loop khớp khung đầu)."""
        if self.frames_attached() >= 2:
            return
        self._upload_frame("end_slot", "Kết thúc", image_path, 2)

    # -- tạo ảnh (Nano Banana, 0 tín dụng 12/2026): sửa ảnh nối theo ảnh gốc
    _ASSET_SRCS_JS = """() => Array.from(document.querySelectorAll('img')).map(i => i.src)
        .filter(s => s.includes('/asb/'))"""

    def _image_settings(self, aspect):
        """Cài đặt tạo ảnh: Hình ảnh, tỉ lệ `aspect`, x1. Trả về tên model ảnh (vd. "Nano Banana 3")."""
        btn = self._settings_button()
        if btn is None:
            self.fail("image", "Không thấy nút cài đặt tạo trên Flow.")
        btn.click()
        time.sleep(1)
        kind = self._wait_role("radio", "image", 5)
        if kind is None:
            self.fail("image", "Không thấy lựa chọn “Hình ảnh” trong cài đặt Flow.")
        kind.click()
        time.sleep(0.8)
        menu = self._role("button", "aspect_menu")
        if menu is not None and aspect not in menu.inner_text():
            menu.click()
            time.sleep(0.6)
            item = self._visible(self.page.get_by_role("menuitemradio", name=re.compile(rf"^\s*{re.escape(aspect)}\b")))
            if item is None:
                self.fail("image", f"Không thấy tỉ lệ {aspect} khi tạo ảnh trên Flow.")
            item.click()
            time.sleep(0.6)
        one = self._visible(self.page.get_by_role("radio", name=re.compile(r"^\s*x1\s*$")))
        if one is not None:
            one.click()
            time.sleep(0.4)
        model = self._visible(self.page.get_by_label(_rx("model_menu")))
        name = model.inner_text().replace("arrow_drop_down", "").strip() if model is not None else None
        self._close_popups()
        return name

    def _add_ingredient(self, image_path, want):
        """Thêm một ảnh thành phần vào câu lệnh tạo ảnh (tên file riêng để chọn đúng dòng trong hộp)."""
        plus = self._wait_role("button", "add_ingredient", 10)
        if plus is None:
            self.fail("image", "Không thấy nút thêm thành phần vào câu lệnh trên Flow.")
        plus.click()
        time.sleep(1)
        dialog = self.page.locator(".cdk-overlay-container")
        dialog = dialog if dialog.count() else None
        upload = self._wait_role("button", "upload", 10, scope=dialog)
        if upload is None:
            self.fail("image", "Không thấy nút tải ảnh lên trong hộp thêm thành phần.")
        image_path = Path(image_path)
        unique = self.debug_dir / "frames" / f"ref{want}-{uuid.uuid4().hex[:8]}{image_path.suffix}"
        unique.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image_path, unique)
        try:
            with self.page.expect_file_chooser(timeout=15_000) as fc:
                upload.click()
            fc.value.set_files(str(unique))
            self._attach_uploaded(dialog, unique.name, "thành phần", want)
        finally:
            unique.unlink(missing_ok=True)

    def generate_image(self, images, prompt, out_path, aspect="9:16", timeout=240):
        """Tạo 1 ảnh từ các ảnh thành phần `images` (theo thứ tự "image 1", "image 2"…) và prompt; lưu vào
        `out_path`. Trả về tên model ảnh. Dùng trong dự án riêng (ảnh thành phần ở lại ô soạn)."""
        self._close_popups()
        model = self._image_settings(aspect)
        for k, path in enumerate(images):
            self._add_ingredient(path, k + 1)
        before = set(self.page.evaluate(self._ASSET_SRCS_JS))
        failed = len(_rx("failed").findall(self.body_text()))
        self.fill_prompt(prompt)
        self.submit()
        end = time.time() + timeout
        new = []
        while time.time() < end and not new:
            time.sleep(3)
            new = [x for x in self.page.evaluate(self._ASSET_SRCS_JS) if x not in before]
            text = self.body_text()
            if not new and len(_rx("failed").findall(text)) > failed:
                if _rx("policy").search(text):
                    raise PolicyRejected("Flow từ chối tạo ảnh (chính sách).", debug=self.snapshot("image"))
                self.fail("image", "Flow báo tạo ảnh không thành công.")
        if not new:
            self.fail("image", f"Flow không tạo xong ảnh sau {timeout} giây.")
        time.sleep(2)  # ảnh đầy đủ có thể thay ảnh xem trước
        src = [x for x in self.page.evaluate(self._ASSET_SRCS_JS) if x not in before][0]
        resp = self.page.context.request.get(re.sub(r"=[^/=]*$", "", src) + "=s0", timeout=120_000)
        data = resp.body() if resp.ok else b""
        if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"):
            self.fail("image", f"Tải ảnh từ Flow lỗi (HTTP {resp.status}).")
        out_path = Path(out_path)
        tmp = out_path.with_name(out_path.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, out_path)
        self.log(f"[veo] Flow: tạo ảnh {model or '?'} {aspect} -> {out_path.name}")
        return model

    # -- tạo video
    def fill_prompt(self, prompt):
        box = self._wait_role("textbox", "video_box" if self.ui == "agent" else "prompt_box", 10)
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

    def generate(self, prompt, image_path, expected, timeout=None, on_wait=None, end_image_path=None):
        """Một lượt tạo: gắn ảnh đầu (và ảnh cuối nếu có), nhập prompt, bấm tạo, chờ các ô video mới. Trả về
        link mp4 của các video xong. Không video nào xong mà có ô báo vi phạm chính sách -> PolicyRejected."""
        timeout = timeout or float(os.environ.get("VEO_GENERATE_TIMEOUT", "900"))
        self._close_popups()
        if self.ui == "agent":
            self._enter_animate()  # "Xoá câu lệnh sau khi gửi" có thể bỏ lệnh sau mỗi lượt
        self.upload_first_frame(image_path)
        if end_image_path:
            self.upload_last_frame(end_image_path)
        self.fill_prompt(prompt)
        self._mark_tiles()
        if _rx("out_of_credits").search(self.body_text()):
            raise OutOfCredits(debug=self.snapshot("credits"))
        self.submit()
        if self.ui == "agent":
            self._back_to_media()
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
                        self._src_tiles[src] = tid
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

    def refetch_src(self, src, wait=10):
        """Link mp4 mới cho ô đã trả `src` (vd. lần trước chỉ lấy được bản xem trước độ phân giải thấp).
        Không tạo video mới, không tốn credit."""
        tid = self._src_tiles.get(src)
        tile = self._tile(tid) if tid else None
        if tile is None or tile.count() == 0:
            return None
        time.sleep(wait)
        new = self._tile_video_src(tile)
        if new:
            self._src_tiles[new] = tid
        return new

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
