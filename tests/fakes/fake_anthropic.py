"""A stand-in for the Anthropic API, run inside the sandbox: asks for one Read of argv[2], then says ok. Every request goes to argv[1]."""
import http.server, json, os, sys
CAP, NESTED = sys.argv[1], sys.argv[2]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        with open(CAP, "ab") as f: f.write(self.path.encode() + b" " + body + b"\n")
        d = json.loads(body or b"{}")
        if "messages" not in d or "count_tokens" in self.path:
            self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b'{"input_tokens":1}'); return
        used = "tool_result" in json.dumps(d["messages"])
        names = [t.get("name") for t in d.get("tools", [])]
        if "Read" in names and not used:
            block, delta, stop = ({"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}},
                {"type": "input_json_delta", "partial_json": json.dumps({"file_path": NESTED})}, "tool_use")
        else:
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}, "end_turn"
        ev = [("message_start", {"message": {"id": "m", "type": "message", "role": "assistant", "model": d.get("model", "x"), "content": [], "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}),
              ("content_block_start", {"index": 0, "content_block": block}), ("content_block_delta", {"index": 0, "delta": delta}),
              ("content_block_stop", {"index": 0}), ("message_delta", {"delta": {"stop_reason": stop}, "usage": {"output_tokens": 1}}), ("message_stop", {})]
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for t, x in ev: self.wfile.write(f"event: {t}\ndata: {json.dumps({'type': t, **x})}\n\n".encode())
http.server.ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
