#!/usr/bin/env python3
"""A fake Resend API for the sales engine test. Standard library only.

Answers POST /emails like Resend (201-style {"id": ...}, here 200), checks the
bearer key against --key-file, honours Idempotency-Key (the same key returns
the same id and is not counted as a second email), and logs every request as
one JSON line to --log. Nothing is sent anywhere: it is a file on this machine.
"""
import argparse, json, time, uuid, hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--key-files", required=True, help="comma-separated files, each holding one accepted key")
ap.add_argument("--log", required=True)
A = ap.parse_args()
KEYS = [open(f).read().strip() for f in A.key_files.split(",")]
SEEN = {}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, doc):
        b = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self.reply(200, {"fake": "resend"})

    def do_POST(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():   # HTTP/2 front -> chunked
            raw = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    break
                raw += self.rfile.read(size)
                self.rfile.readline()
        else:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        auth = self.headers.get("Authorization", "")
        ok = any(hmac.compare_digest(auth, "Bearer " + k) for k in KEYS)
        idem = self.headers.get("Idempotency-Key")
        entry = {"at": time.time(), "path": self.path, "auth_ok": ok, "idempotency_key": idem,
                 "key_index": next((i for i, k in enumerate(KEYS) if hmac.compare_digest(auth, "Bearer " + k)), None)}
        try:
            entry["email"] = json.loads(raw)
        except ValueError:
            entry["email"] = None
        if not ok:
            entry["status"] = 401
            code, doc = 401, {"name": "validation_error", "message": "API key is invalid"}
        elif self.path != "/emails" or not entry["email"] or not entry["email"].get("to"):
            entry["status"] = 422
            code, doc = 422, {"name": "validation_error", "message": "bad request"}
        elif idem and idem in SEEN:
            entry.update(status=200, replay=True, id=SEEN[idem])
            code, doc = 200, {"id": SEEN[idem]}
        else:
            rid = str(uuid.uuid4())
            if idem:
                SEEN[idem] = rid
            entry.update(status=200, id=rid)
            code, doc = 200, {"id": rid}
        with open(A.log, "a") as f:
            f.write(json.dumps(entry) + "\n")
        self.reply(code, doc)


ThreadingHTTPServer(("127.0.0.1", A.port), H).serve_forever()
