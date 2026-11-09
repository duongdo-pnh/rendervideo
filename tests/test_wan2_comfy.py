"""ComfyUI child process and client (wan2/comfy.py) against a fake ComfyUI on an ephemeral port: error mapping for the
server's retry decision, cancel, websocket progress (and polling without it), saved images, and the child's
command line and environment."""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from wan2 import comfy
from wan2.comfy import ComfyClient, ComfyError, ComfyGraphError, ComfyInterrupted, ComfyProcess

PID = "11111111-2222-3333-4444-555555555555"


def ws_frame(op, payload, fin=True):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | op])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


class FakeComfy:
    """A ComfyUI stand-in: /prompt, /history/<id>, /queue, /interrupt, /free, /system_stats and /ws."""

    def __init__(self):
        self.posts = []               # (path, json body)
        self.prompt_response = (200, {"prompt_id": PID, "number": 1, "node_errors": {}})
        self.history = {}             # what /history/<id> answers once `ready` is set
        self.ready = threading.Event()
        self.ws_messages = None       # frames sent on /ws; None answers 404
        self.ws_sent = threading.Event()
        self.ws_client = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.startswith("/ws"):
                    return self.websocket()
                if self.path == "/system_stats":
                    return self.reply(200, {"system": {}, "devices": []})
                if self.path == "/queue":
                    return self.reply(200, {"queue_running": [], "queue_pending": []})
                if self.path.startswith("/history/"):
                    pid = self.path.rsplit("/", 1)[1]
                    return self.reply(200, {pid: fake.history} if fake.ready.is_set() and fake.history else {})
                self.reply(404, None)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"null")
                fake.posts.append((self.path, body))
                if self.path == "/prompt":
                    return self.reply(*fake.prompt_response)
                self.reply(200, None)

            def websocket(self):
                if fake.ws_messages is None:
                    return self.reply(404, None)
                fake.ws_client = self.path.split("clientId=", 1)[1]
                key = self.headers["Sec-WebSocket-Key"]
                accept = base64.b64encode(hashlib.sha1((key + comfy.WS_GUID).encode()).digest()).decode()
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                for frame in fake.ws_messages:
                    self.wfile.write(frame)
                self.wfile.flush()
                fake.ws_sent.set()
                self.connection.settimeout(5)
                try:
                    while self.connection.recv(1024):
                        pass
                except OSError:
                    pass
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [p for p, _ in self.posts]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeComfy()
        self.addCleanup(self.fake.close)
        self.client = ComfyClient(self.fake.port)

    def finish(self, status_str="success", messages=(), outputs=None):
        self.fake.history = {"prompt": [], "outputs": outputs or {},
                             "status": {"status_str": status_str, "completed": status_str == "success",
                                        "messages": [list(m) for m in messages]}}
        self.fake.ready.set()

    def test_submit_returns_the_prompt_id_and_sends_the_client_id(self):
        self.assertEqual(self.client.submit({"a": {}}, client_id="abc"), PID)
        self.assertEqual(self.fake.posts[0], ("/prompt", {"prompt": {"a": {}}, "client_id": "abc"}))
        self.client.submit({"a": {}})
        self.assertEqual(self.fake.posts[1][1]["client_id"], self.client.client_id)

    def test_node_errors_are_a_graph_error(self):
        self.fake.prompt_response = (400, {
            "error": {"type": "prompt_outputs_failed_validation", "message": "Prompt outputs failed validation",
                      "details": ""},
            "node_errors": {"606": {"errors": [{"message": "Value not in list",
                                                "details": "unet_name: 'x.safetensors' not in []"}],
                                    "class_type": "UNETLoader"}}})
        with self.assertRaises(ComfyGraphError) as ctx:
            self.client.submit({"a": {}})
        self.assertIn("606 (UNETLoader)", str(ctx.exception))
        self.assertIn("x.safetensors", str(ctx.exception))
        self.assertIsInstance(ctx.exception, ValueError)

    def test_out_of_memory_is_a_cuda_error(self):
        self.finish("error", [("execution_start", {"prompt_id": PID}),
                              ("execution_error", {"prompt_id": PID, "node_id": "624", "node_type": "SamplerCustom",
                                                   "exception_type": "torch.OutOfMemoryError",
                                                   "exception_message": "Allocation on device"})])
        with self.assertRaises(ComfyError) as ctx:
            self.client.wait(PID, lambda: False, poll=0.01)
        self.assertIn("CUDA", str(ctx.exception))
        self.assertIn("SamplerCustom", str(ctx.exception))

    def test_a_bad_input_at_run_time_is_a_graph_error(self):
        self.finish("error", [("execution_error", {"node_id": "614", "node_type": "WanAnimate2ToVideo",
                                                   "exception_type": "ValueError",
                                                   "exception_message": "pose_video has 3 frames"})])
        with self.assertRaises(ComfyGraphError):
            self.client.wait(PID, lambda: False, poll=0.01)

    def test_other_failures_are_plain_comfy_errors(self):
        self.finish("error", [("execution_error", {"node_id": "628", "node_type": "VAEDecode",
                                                   "exception_type": "RuntimeError", "exception_message": "boom"})])
        with self.assertRaises(ComfyError) as ctx:
            self.client.wait(PID, lambda: False, poll=0.01)
        self.assertNotIn("CUDA", str(ctx.exception))

    def test_interrupted_in_history(self):
        self.finish("error", [("execution_interrupted", {"prompt_id": PID, "node_id": "624"})])
        with self.assertRaises(ComfyInterrupted):
            self.client.wait(PID, lambda: False, poll=0.01)

    def test_cancel_interrupts_and_deletes_the_prompt(self):
        with self.assertRaises(ComfyInterrupted):
            self.client.wait(PID, lambda: True, poll=0.01)
        self.assertIn(("/interrupt", {"prompt_id": PID}), self.fake.posts)
        self.assertIn(("/queue", {"delete": [PID]}), self.fake.posts)

    def test_cancel_while_running(self):
        calls = []
        with self.assertRaises(ComfyInterrupted):
            self.client.wait(PID, lambda: calls.append(1) or len(calls) > 3, poll=0.01)
        self.assertEqual(self.fake.paths()[:2], ["/interrupt", "/queue"])

    def test_comfy_gone_mid_prompt(self):
        client = ComfyClient(free_port())
        with self.assertRaises(ComfyError) as ctx:
            client.wait(PID, lambda: False, poll=0.01)
        self.assertIn("ComfyUI exited (CUDA?)", str(ctx.exception))
        with self.assertRaises(ComfyError) as ctx:
            client.submit({"a": {}})
        self.assertIn("CUDA", str(ctx.exception))

    def test_interrupt_ignores_a_dead_comfy(self):
        ComfyClient(free_port()).interrupt(PID)

    def test_success_returns_the_history_entry(self):
        self.finish(outputs={"save": {"images": []}})
        self.assertEqual(self.client.wait(PID, lambda: False, poll=0.01)["outputs"], {"save": {"images": []}})

    def test_websocket_progress_of_the_sampler(self):
        status = json.dumps({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 1}},
                                                        "sid": "x" * 200}}).encode()  # > 125 bytes
        prog = [json.dumps({"type": "progress", "data": {"value": v, "max": 6, "prompt_id": PID, "node": "624"}})
                .encode() for v in range(1, 7)]
        other_node = json.dumps({"type": "progress", "data": {"value": 9, "max": 9, "prompt_id": PID,
                                                              "node": "622"}}).encode()
        other_prompt = json.dumps({"type": "progress", "data": {"value": 1, "max": 99, "prompt_id": "zzz",
                                                                "node": "624"}}).encode()
        split = prog[5]
        self.fake.ws_messages = ([ws_frame(1, status), ws_frame(9, b"hi"), ws_frame(2, b"\x00\x01")]
                                 + [ws_frame(1, m) for m in prog[:5]]
                                 + [ws_frame(1, other_node), ws_frame(1, other_prompt)]
                                 + [ws_frame(1, split[:10], fin=False), ws_frame(0, split[10:])])
        steps = []

        def cancelled():
            if self.fake.ws_sent.is_set() and not self.fake.ready.is_set():
                time.sleep(0.2)  # let the reader drain the socket
                self.finish()
            return False

        self.client.submit({"a": {}}, client_id="cid-1")
        self.client.wait(PID, cancelled, on_step=lambda v, m: steps.append((v, m)), poll=0.02, node="624")
        self.assertEqual(self.fake.ws_client, "cid-1")
        self.assertEqual(steps[-1], (6, 6))
        self.assertTrue(all(m == 6 for _, m in steps))

    def test_polling_alone_when_the_websocket_fails(self):
        self.fake.ws_messages = None  # /ws answers 404
        timer = threading.Timer(0.2, self.finish)
        timer.start()
        self.addCleanup(timer.cancel)
        steps = []
        self.client.wait(PID, lambda: False, on_step=lambda v, m: steps.append((v, m)), poll=0.02)
        self.assertEqual(steps, [])

    def test_output_images_in_order_relative_to_the_output_dir(self):
        self.finish(outputs={"save": {"images": [
            {"filename": "s003_00001_.png", "subfolder": "job_7", "type": "output"},
            {"filename": "s003_00002_.png", "subfolder": "job_7", "type": "output"},
            {"filename": "preview.png", "subfolder": "", "type": "temp"}]}})
        self.assertEqual(self.client.output_images(PID), ["job_7/s003_00001_.png", "job_7/s003_00002_.png"])

    def test_free(self):
        self.client.free()
        self.client.free(unload=False)
        self.assertEqual(self.fake.posts, [("/free", {"unload_models": True, "free_memory": True}),
                                           ("/free", {"unload_models": False, "free_memory": True})])

    def test_system_stats(self):
        self.assertEqual(self.client.system_stats()["devices"], [])


FAKE_MAIN = textwrap.dedent("""
    import json, os, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    args = sys.argv[1:]
    with open(os.environ["FAKE_RECORD"], "w") as f:
        json.dump({"argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd()}, f)
    if os.environ.get("FAKE_FAIL"):
        print("CUDA driver version is insufficient", flush=True)
        sys.exit(3)
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"devices": []}')
    HTTPServer((args[args.index("--listen") + 1], int(args[args.index("--port") + 1])), H).serve_forever()
""")


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "ComfyUI").mkdir()
        (self.tmp / "ComfyUI" / "main.py").write_text(FAKE_MAIN)
        self.record = self.tmp / "record.json"
        self.proc = ComfyProcess(sys.executable, self.tmp / "ComfyUI", free_port(), self.tmp / "ckpt",
                                 self.tmp / "work", self.tmp / "logs" / "comfy.log")
        self.addCleanup(self.proc.stop)

    def env(self, **extra):
        return patch.dict(os.environ, {"PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
                                       "FAKE_RECORD": str(self.record), **extra})

    def test_start_alive_stop(self):
        with self.env():
            self.proc.start(timeout=20)
        self.assertTrue(self.proc.alive())
        rec = json.loads(self.record.read_text())
        self.assertNotIn("PYTORCH_CUDA_ALLOC_CONF", rec["env"])
        self.assertEqual(Path(rec["cwd"]).resolve(), (self.tmp / "ComfyUI").resolve())
        argv = rec["argv"][1:]
        opt = {argv[i]: argv[i + 1] for i, a in enumerate(argv[:-1]) if a.startswith("--")}
        self.assertEqual(opt["--listen"], "127.0.0.1")
        self.assertEqual(opt["--port"], str(self.proc.port))
        self.assertEqual(opt["--input-directory"], str(self.tmp / "work" / "input"))
        self.assertEqual(opt["--output-directory"], str(self.tmp / "work" / "output"))
        self.assertEqual(opt["--extra-model-paths-config"], str(self.tmp / "work" / "extra_model_paths.yaml"))
        self.assertIn("--use-sage-attention", argv)
        self.assertIn("--disable-auto-launch", argv)
        self.assertTrue((self.tmp / "work" / "input").is_dir() and (self.tmp / "work" / "output").is_dir())
        self.assertEqual(os.getpgid(self.proc.pid), os.getpgid(0))  # same group: killing the server's stops it
        self.proc.start()  # already running: no second child
        pid = self.proc.pid
        self.proc.stop()
        self.assertFalse(self.proc.alive())
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_child_exiting_at_start_is_an_error_with_the_log(self):
        with self.env(FAKE_FAIL="1"), self.assertRaises(ComfyError) as ctx:
            self.proc.start(timeout=20)
        self.assertIn("code 3", str(ctx.exception))
        self.assertIn("CUDA driver version is insufficient", str(ctx.exception))
        self.assertFalse(self.proc.alive())

    def test_port_taken_by_another_program(self):
        other = FakeComfy()
        self.addCleanup(other.close)
        proc = ComfyProcess(sys.executable, self.tmp / "ComfyUI", other.port, self.tmp / "ckpt", self.tmp / "work",
                            self.tmp / "comfy.log")
        with self.env(), self.assertRaises(ComfyError) as ctx:
            proc.start(timeout=5)
        self.assertIn(f"port {other.port}", str(ctx.exception))
        self.assertFalse(self.record.exists())

    def test_model_paths_yaml(self):
        path = self.proc.write_model_paths()
        self.assertEqual(path, self.tmp / "work" / "extra_model_paths.yaml")
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        conf = yaml.safe_load(path.read_text())
        self.assertEqual(conf, {"wan_animate_2": {"base_path": str(self.tmp / "ckpt"),
                                                  "diffusion_models": "diffusion_models/",
                                                  "text_encoders": "text_encoders/",
                                                  "clip_vision": "clip_vision/", "vae": "vae/"}})

    def test_env_drops_the_allocator_setting_only(self):
        with self.env(KEEP_ME="1"):
            env = self.proc.env()
        self.assertNotIn("PYTORCH_CUDA_ALLOC_CONF", env)
        self.assertEqual(env["KEEP_ME"], "1")


if __name__ == "__main__":
    unittest.main()
