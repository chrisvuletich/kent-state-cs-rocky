"""Optional loopback-only check of bridge HTTP cancellation. No model or keys."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(root), str(root / "granite-llm-server")]
from app import main, ollama_client


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mode = request["messages"][0]["content"]
        self.connection.settimeout(3)
        if mode != "headers":
            self.send_response(200)
            self.end_headers()
            if mode == "ok":
                self.wfile.write(b'{"message":{"content":"answer"},"done":true}\n')
                return
            if request["stream"]:
                self.wfile.write(b'{"message":{"content":"first"},"done":false}\n')
        self.server.waiting.set()
        if self.rfile.read(1) == b"":
            self.server.disconnected.set()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(self.assertNoLogs("asyncio", level="ERROR"))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        self.waiting = server.waiting = threading.Event()
        self.disconnected = server.disconnected = threading.Event()
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {"OLLAMA_MODEL": "fixture"}))
        self.enterContext(patch.multiple(main, ENABLE_STREAMING=True, QUEUE_HEARTBEAT_SECONDS=0.02,
                                         APP_ENV="production", GRANITE_AUTH_TOKEN="fixture"))
        self.enterContext(patch.multiple(ollama_client, OLLAMA_TIMEOUT_SECONDS=0.5,
                                         OLLAMA_BASE_URL=f"http://127.0.0.1:{server.server_port}"))

    def post(self, mode, stream=True):
        return main.app.test_client().post("/generate", buffered=not stream,
            headers={"X-Rocky-Granite-Token": "fixture", "X-Rocky-Queue-Owner": "a" * 64},
            json={"stream": stream, "input": [{"role": "user", "content": [
                {"type": "input_text", "text": mode}]}]})

    def assert_recovered(self):
        self.assertTrue(self.disconnected.wait(1))
        self.assertEqual(main.INFERENCE_QUEUE.snapshot().active_requests, 0)
        self.assertEqual(self.post("ok", False).json["output_text"], "answer")

    def test_complete_stream(self):
        frames = self.post("ok").get_data().splitlines()
        self.assertEqual(frames[0], b"")
        events = [json.loads(line) for line in frames if line]
        self.assertEqual([e["type"] for e in events], ["started", "delta", "completed"])
        self.assertEqual(events[1]["text"], "answer")
        self.assertEqual(main.INFERENCE_QUEUE.snapshot().active_requests, 0)

    def test_abort_during_headers_or_body(self):
        for mode in ("headers", "body"):
            with self.subTest(mode=mode):
                self.waiting.clear()
                self.disconnected.clear()
                response = self.post(mode)
                try:
                    self.assertEqual(next(response.response), b"\n")
                    for line in response.response:
                        if mode == "headers" and self.waiting.is_set() and not line.strip():
                            break
                        if mode == "body" and line.strip() and json.loads(line)["type"] == "delta":
                            break
                    else:
                        self.fail("Expected a live stream")
                finally:
                    response.close()
                self.assert_recovered()

    def test_stalled_headers(self):
        frames = self.post("headers").get_data().splitlines()
        self.assertGreater(frames.count(b""), 1)
        self.assertEqual(json.loads(frames[-1])["error"]["type"], "model_timeout")
        self.assert_recovered()

    def test_stalled_buffered_body(self):
        response = self.post("body", False)
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json["error"]["type"], "model_timeout")
        self.assert_recovered()


if __name__ == "__main__":
    unittest.main()
