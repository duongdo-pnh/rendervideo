"""ComfyUI as a child process of the render server, and a small client for its HTTP API.

The server (Wan2 venv) owns one ComfyUI (pinned checkout 1332fab) on 127.0.0.1 and sends it one prompt per
segment (wan2/graph.py). Each job gets its own input/output subfolders, so the ComfyUI directories live in the
cache, not in the checkout. The weights stay loaded between jobs; free() drops them when the GPU is needed elsewhere.

Stdlib only, so the tests run in the app venv: the websocket that carries step progress is a minimal RFC 6455 reader.
It is best effort: wait() works on /history alone when the socket fails.

Errors are mapped for the server: ComfyGraphError (a rejected prompt or a bad input) is not worth retrying;
ComfyError always says "CUDA" when the GPU or a crash is the cause, which makes the server restart itself.
"""

import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

HOST = "127.0.0.1"
HTTP_TIMEOUT = 30          # s per request; ComfyUI answers from its event loop while a prompt runs on another thread
DOWN_TRIES = 3             # consecutive failed /history polls before ComfyUI is taken for dead
SETTLE_TIMEOUT = 60        # s to wait after an interrupt for the prompt to leave the queue
LOG_TAIL = 2000            # bytes of the ComfyUI log quoted when it fails to start
MODEL_DIRS = ("diffusion_models", "text_encoders", "clip_vision", "vae")
DROP_ENV = ("PYTORCH_CUDA_ALLOC_CONF",)  # cuda_malloc.py appends cudaMallocAsync to whatever the server set
CUDA_MARKERS = ("cuda", "out of memory", "outofmemory", "cublas", "cudnn", "acceleratorerror", "device-side")
GRAPH_EXCEPTIONS = ("ValueError", "FileNotFoundError")  # deterministic: the same inputs fail again
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ComfyError(RuntimeError):
    """ComfyUI failed or died; the message contains "CUDA" when the GPU (or a crash) is the likely cause."""


class ComfyGraphError(ValueError):
    """ComfyUI rejected the prompt or one of its inputs: retrying the same job cannot help."""


class ComfyInterrupted(Exception):
    """The prompt was cancelled (by us or by ComfyUI)."""


def _is_down(e):
    """A connection-level failure (refused, reset, timed out), as opposed to an HTTP error status."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    return isinstance(e, (urllib.error.URLError, ConnectionError, http.client.HTTPException, TimeoutError,
                          socket.timeout))


def _cuda(text):
    return any(m in text.lower() for m in CUDA_MARKERS)


class ComfyClient:
    """HTTP client of one ComfyUI on 127.0.0.1:`port`."""

    def __init__(self, port):
        self.port = int(port)
        self.base = f"http://{HOST}:{self.port}"
        self.client_id = uuid.uuid4().hex
        self._clients = {}  # prompt_id -> client_id it was submitted with (the ws must use the same id)

    def _request(self, method, path, body=None, timeout=HTTP_TIMEOUT):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def system_stats(self, timeout=HTTP_TIMEOUT):
        return self._request("GET", "/system_stats", timeout=timeout)

    def submit(self, prompt, client_id=None):
        """Queue `prompt` (API form); returns its prompt_id. A 400 (node_errors, a missing model) raises
        ComfyGraphError; ComfyUI not answering raises ComfyError."""
        client_id = client_id or self.client_id
        try:
            out = self._request("POST", "/prompt", {"prompt": prompt, "client_id": client_id})
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 400:
                raise ComfyGraphError(_rejection(body)) from None
            raise ComfyError(f"ComfyUI /prompt answered {e.code}: {body[:500]}") from None
        except Exception as e:
            if _is_down(e):
                raise ComfyError(f"ComfyUI is not answering (CUDA? crashed?): {e}") from None
            raise
        prompt_id = out["prompt_id"]
        self._clients[prompt_id] = client_id
        return prompt_id

    def history(self, prompt_id):
        """The prompt's history entry, or None while it is queued or running."""
        return (self._request("GET", f"/history/{prompt_id}") or {}).get(prompt_id)

    def wait(self, prompt_id, cancelled, on_step=None, poll=1.0, client_id=None, node=None):
        """Block until the prompt ends; returns its history entry.
        cancelled(): checked every `poll` s; when true the prompt is interrupted and ComfyInterrupted raised.
        on_step(value, max): sampling progress from the websocket, called from this thread, only on change; only
        `node`'s progress when given (wan2_graph.SAMPLER_NODE: the video decode reports progress too).
        A failed prompt raises ComfyGraphError / ComfyError, an interrupted one ComfyInterrupted; ComfyUI gone
        mid-prompt raises ComfyError("ComfyUI exited (CUDA?)")."""
        ws = None
        if on_step is not None:
            ws = _Progress(self.port, client_id or self._clients.get(prompt_id, self.client_id), prompt_id, node)
            ws.start()
        try:
            down, last = 0, None
            while True:
                if cancelled():
                    self.interrupt(prompt_id)
                    raise ComfyInterrupted(prompt_id)
                try:
                    entry = self.history(prompt_id)
                    down = 0
                except urllib.error.HTTPError as e:
                    raise ComfyError(f"ComfyUI /history answered {e.code}") from None
                except Exception as e:
                    if not _is_down(e):
                        raise
                    down += 1
                    if down >= DOWN_TRIES:
                        raise ComfyError(f"ComfyUI exited (CUDA?): {e}") from None
                    entry = None
                if ws is not None and ws.latest is not None and ws.latest != last:
                    last = ws.latest
                    on_step(*last)
                if entry is not None:
                    return _finished(prompt_id, entry)
                time.sleep(poll)
        finally:
            if ws is not None:
                ws.stop()

    def interrupt(self, prompt_id, settle=SETTLE_TIMEOUT):
        """Stop the prompt whether running (/interrupt) or still queued (/queue delete), then wait up to `settle` s
        for it to leave the queue so the GPU is idle when we return. Best effort: ComfyUI being down is ignored."""
        try:
            self._request("POST", "/interrupt", {"prompt_id": prompt_id})
            self._request("POST", "/queue", {"delete": [prompt_id]})
            deadline = time.time() + settle
            while time.time() < deadline:
                q = self._request("GET", "/queue") or {}
                items = q.get("queue_running", []) + q.get("queue_pending", [])
                if not any(len(i) > 1 and i[1] == prompt_id for i in items):
                    return
                self._request("POST", "/interrupt", {"prompt_id": prompt_id})  # it may have started meanwhile
                time.sleep(0.5)
        except Exception as e:
            if not _is_down(e) and not isinstance(e, urllib.error.HTTPError):
                raise

    def free(self, unload=True):
        """Ask ComfyUI to drop its cached models (unload) and free memory; applied by its queue thread when idle."""
        self._request("POST", "/free", {"unload_models": bool(unload), "free_memory": True})

    def output_images(self, prompt_id):
        """Saved images of a finished prompt, as paths relative to ComfyUI's output directory, in save order."""
        entry = self.history(prompt_id) or {}
        paths = []
        for out in (entry.get("outputs") or {}).values():
            for img in out.get("images") or []:
                if img.get("type", "output") == "output":
                    paths.append(os.path.join(img.get("subfolder") or "", img["filename"]))
        return paths


def _rejection(body):
    """Readable message of a /prompt 400: the error and each node's errors."""
    try:
        data = json.loads(body)
    except ValueError:
        return f"ComfyUI rejected the prompt: {body[:500]}"
    err = data.get("error") or {}
    parts = [f"ComfyUI rejected the prompt: {err.get('message', '')} {err.get('details', '')}".strip()]
    for node_id, ne in (data.get("node_errors") or {}).items():
        for e in ne.get("errors") or []:
            parts.append(f"node {node_id} ({ne.get('class_type', '?')}): {e.get('message', '')} "
                         f"{e.get('details', '')}".strip())
    return "; ".join(parts)


def _finished(prompt_id, entry):
    """Raise for a failed or interrupted history entry; return it on success."""
    status = entry.get("status") or {}
    if not status or status.get("status_str") == "success":
        return entry
    messages = status.get("messages") or []
    for kind, data in messages:
        if kind == "execution_interrupted":
            raise ComfyInterrupted(prompt_id)
    for kind, data in messages:
        if kind == "execution_error":
            etype = str(data.get("exception_type", ""))
            msg = (f"{data.get('node_type', '?')} ({data.get('node_id', '?')}): {etype}: "
                   f"{data.get('exception_message', '')}".strip())
            if _cuda(etype + " " + msg):
                raise ComfyError(msg if "CUDA" in msg else f"CUDA: {msg}")
            if etype.rsplit(".", 1)[-1] in GRAPH_EXCEPTIONS:
                raise ComfyGraphError(msg)
            raise ComfyError(msg)
    raise ComfyError(f"ComfyUI prompt failed: {json.dumps(messages)[:500]}")


class _Progress(threading.Thread):
    """Reads ComfyUI's websocket (/ws?clientId=...) and keeps the latest (value, max) 'progress' of one prompt.
    ComfyUI only sends progress to the client id the running prompt was submitted with. Any failure just ends the
    thread: wait() keeps polling /history."""

    def __init__(self, port, client_id, prompt_id, node=None):
        super().__init__(daemon=True, name="comfy-ws")
        self.port, self.client_id, self.prompt_id, self.node = port, client_id, prompt_id, node
        self.latest = None
        self.error = None
        self._halt = threading.Event()
        self._sock = None
        self._buf = bytearray()

    def stop(self):
        self._halt.set()
        self.join(timeout=3)

    def run(self):
        try:
            self._connect()
            parts, kind = [], None
            while not self._halt.is_set():
                frame = self._frame()
                if frame is None:
                    continue
                fin, op, payload = frame
                if op == 8:  # close
                    return
                if op == 9:  # ping
                    self._send(10, payload)
                    continue
                if op in (1, 2):
                    parts, kind = [payload], op
                elif op == 0:
                    parts.append(payload)
                else:
                    continue
                if fin and kind == 1:
                    self._message(b"".join(parts))
        except Exception as e:  # noqa: BLE001 - progress is optional
            self.error = e
        finally:
            if self._sock is not None:
                try:
                    self._send(8, b"")
                except OSError:
                    pass
                self._sock.close()

    def _message(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if msg.get("type") != "progress":
            return
        d = msg.get("data") or {}
        if d.get("prompt_id") not in (None, self.prompt_id):
            return
        if self.node is not None and str(d.get("node")) != str(self.node):
            return
        self.latest = (int(d.get("value", 0)), int(d.get("max", 0)))

    def _connect(self):
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock = socket.create_connection((HOST, self.port), timeout=5)
        self._sock.sendall((f"GET /ws?clientId={self.client_id} HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n"
                            f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                            f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake: connection closed")
            self._buf += chunk
        head, _, rest = bytes(self._buf).partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise ConnectionError(f"websocket handshake: {lines[0]}")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if headers.get("sec-websocket-accept") != accept:
            raise ConnectionError("websocket handshake: bad Sec-WebSocket-Accept")
        self._sock.settimeout(0.5)  # wake up to notice stop()

    def _frame(self):
        """One complete frame (fin, opcode, payload) from the buffer, reading more as needed; None on a read timeout
        (the partial frame stays buffered)."""
        while True:
            parsed = self._parse()
            if parsed is not None:
                return parsed
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                return None
            if not chunk:
                raise ConnectionError("websocket closed")
            self._buf += chunk

    def _parse(self):
        b = self._buf
        if len(b) < 2:
            return None
        fin, op, masked, n, pos = b[0] & 0x80, b[0] & 0x0F, b[1] & 0x80, b[1] & 0x7F, 2
        if n == 126:
            if len(b) < 4:
                return None
            n, pos = struct.unpack(">H", b[2:4])[0], 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, pos = struct.unpack(">Q", b[2:10])[0], 10
        mask = None
        if masked:
            if len(b) < pos + 4:
                return None
            mask, pos = bytes(b[pos:pos + 4]), pos + 4
        if len(b) < pos + n:
            return None
        payload = bytes(b[pos:pos + n])
        if mask:
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        del b[:pos + n]
        return bool(fin), op, payload

    def _send(self, op, payload):
        """A masked control frame (a client must mask; control payloads are < 126 bytes)."""
        mask = os.urandom(4)
        body = bytes(c ^ mask[i % 4] for i, c in enumerate(payload[:125]))
        self._sock.sendall(bytes([0x80 | op, 0x80 | len(body)]) + mask + body)


class ComfyProcess:
    """ComfyUI (`comfy_dir`/main.py run by `python`) on 127.0.0.1:`port`, with the Wan-Animate-2 model folders of
    `ckpt_dir` and its input/output folders under `work_dir`. It stays in the server's process group (no new
    session), so killing the server's group stops it too. No PR_SET_PDEATHSIG: it may be started from a handler
    thread, and the signal fires when that thread exits."""

    def __init__(self, python, comfy_dir, port, ckpt_dir, work_dir, log_path, extra_args=()):
        self.python, self.comfy_dir, self.port = str(python), Path(comfy_dir), int(port)
        self.ckpt_dir, self.work_dir, self.log_path = Path(ckpt_dir), Path(work_dir), Path(log_path)
        self.extra_args = list(extra_args)
        self.input_dir, self.output_dir = self.work_dir / "input", self.work_dir / "output"
        self.client = ComfyClient(self.port)
        self.proc = None

    @property
    def pid(self):
        return self.proc.pid if self.proc is not None else None

    def write_model_paths(self):
        """work_dir/extra_model_paths.yaml pointing ComfyUI's model folders at `ckpt_dir` (JSON strings are valid
        YAML scalars, so odd characters in the path are safe)."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        path = self.work_dir / "extra_model_paths.yaml"
        lines = ["wan_animate_2:", f"  base_path: {json.dumps(str(self.ckpt_dir))}"]
        lines += [f"  {d}: {d}/" for d in MODEL_DIRS]
        path.write_text("\n".join(lines) + "\n")
        return path

    def command(self):
        return [self.python, "-u", str(self.comfy_dir / "main.py"), "--listen", HOST, "--port", str(self.port),
                "--disable-auto-launch", "--use-sage-attention",
                "--extra-model-paths-config", str(self.work_dir / "extra_model_paths.yaml"),
                "--input-directory", str(self.input_dir), "--output-directory", str(self.output_dir),
                *self.extra_args]

    def env(self):
        return {k: v for k, v in os.environ.items() if k not in DROP_ENV}

    def start(self, timeout=180):
        """Start ComfyUI and wait until /system_stats answers (weights load later, on the first prompt).
        Raises ComfyError if the port is taken, the child exits, or it does not answer within `timeout` s."""
        if self.alive():
            return
        self.stop()
        if _port_open(self.port):
            raise ComfyError(f"port {self.port} is already used by another program (set WAN2_COMFY_PORT)")
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.write_model_paths()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "ab") as log:
            log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} starting ComfyUI on {HOST}:{self.port}\n".encode())
            log.flush()
            self.proc = subprocess.Popen(self.command(), cwd=str(self.comfy_dir), stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT, env=self.env())
        deadline = time.time() + timeout
        while time.time() < deadline:
            code = self.proc.poll()
            if code is not None:
                self.proc = None
                raise ComfyError(f"ComfyUI exited with code {code} while starting (log {self.log_path}):\n"
                                 f"{self._log_tail()}")
            try:
                self.client.system_stats(timeout=5)
                return
            except Exception:  # noqa: BLE001 - not listening yet
                time.sleep(0.5)
        self.stop()
        raise ComfyError(f"ComfyUI did not answer within {timeout}s (log {self.log_path})")

    def alive(self):
        """The child is running and answers /system_stats."""
        if self.proc is None or self.proc.poll() is not None:
            return False
        try:
            self.client.system_stats(timeout=5)
            return True
        except Exception:  # noqa: BLE001
            return False

    def stop(self, timeout=15):
        """SIGTERM, then SIGKILL after `timeout` s."""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _log_tail(self):
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - LOG_TAIL))
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""


def _port_open(port):
    """Something already listens on 127.0.0.1:`port`."""
    try:
        with socket.create_connection((HOST, port), timeout=1):
            return True
    except OSError:
        return False
