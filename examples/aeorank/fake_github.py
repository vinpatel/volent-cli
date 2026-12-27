#!/usr/bin/env python3
"""A fake GitHub REST API for the AEOrank e2e run, backed by local bare git repos.

It answers the five calls the aeorank-fix agent makes, the way GitHub does, and
does the real git work with plumbing commands, so a pull request it reports is
a real commit on a real branch in a throwaway repo on this machine:

  GET  /repos/{o}/{r}/branches/{branch}
  POST /repos/{o}/{r}/git/trees      {base_tree, tree: [{path, mode, type, content}]}
  POST /repos/{o}/{r}/git/commits    {message, tree, parents}
  POST /repos/{o}/{r}/git/refs       {ref, sha}
  POST /repos/{o}/{r}/pulls          {title, head, base, body}

Like GitHub it refuses a request with no User-Agent (403) and a wrong token
(401). Nothing here talks to github.com. Each request is logged as one JSON line
(no token, no body except the pull request's title and head).

  fake_github.py --port 4079 --repos DIR --token-file FILE --log FILE
"""
import argparse
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
PATH = re.compile(r"^(?!/)(?!.*(^|/)\.\.?(/|$))[A-Za-z0-9_./-]{1,200}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
UA_MSG = ("Request forbidden by administrative rules. Please make sure your request has a User-Agent "
          "header (https://docs.github.com/en/rest/using-the-rest-api/troubleshooting-the-rest-api#user-agent-required).")


def git(gitdir, *args, input=None, env=None):
    e = dict(os.environ, GIT_DIR=gitdir, GIT_AUTHOR_NAME="aeorank-volent-test", GIT_AUTHOR_EMAIL="test@example.invalid",
             GIT_COMMITTER_NAME="aeorank-volent-test", GIT_COMMITTER_EMAIL="test@example.invalid")
    e.update(env or {})
    p = subprocess.run(["git", *args], input=input, capture_output=True, env=e)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace").strip())
    return p.stdout.decode().strip()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, status, body, entry):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        entry["status"] = status
        with LOCK, open(self.server.args.log, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def read_body(self):
        # The TLS front (proofrig, a Go reverse proxy) forwards an HTTP/2 request
        # that has no content-length as HTTP/1.1 chunked.
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
                if len(out) > 1 << 20:
                    return out
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, 1 << 20)) if n else b""

    def do_GET(self):
        self.handle_req("GET")

    def do_POST(self):
        self.handle_req("POST")

    def handle_req(self, method):
        entry = {"at": time.time(), "method": method, "path": self.path,
                 "user_agent": self.headers.get("User-Agent") or "",
                 "idempotency_key": self.headers.get("Idempotency-Key") or ""}
        raw = self.read_body()
        entry["body_bytes"] = len(raw)
        if not entry["user_agent"]:
            return self.reply(403, {"message": UA_MSG}, entry)
        entry["auth_ok"] = self.headers.get("Authorization") == "Bearer " + self.server.token
        if not entry["auth_ok"]:
            return self.reply(401, {"message": "Bad credentials", "status": "401"}, entry)
        m = re.match(r"^/repos/([^/]+)/([^/]+)/(branches/(.+)|git/trees|git/commits|git/refs|pulls)$", self.path)
        if not m or not SAFE.match(m.group(1)) or not SAFE.match(m.group(2)):
            return self.reply(404, {"message": "Not Found"}, entry)
        owner, repo, what = m.group(1), m.group(2), m.group(3)
        gitdir = os.path.join(self.server.args.repos, owner, repo + ".git")
        if not os.path.isdir(gitdir):
            return self.reply(404, {"message": "Not Found"}, entry)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self.reply(400, {"message": "Problems parsing JSON"}, entry)
        try:
            with LOCK:
                status, out = self.route(method, gitdir, owner, repo, what, m.group(4), body, entry)
        except RuntimeError as e:
            status, out = 422, {"message": "Unprocessable Entity", "detail": str(e)[:200]}
        if status >= 400:
            entry["error"] = out.get("message")
            entry["body_shape"] = {k: type(v).__name__ for k, v in body.items()} if isinstance(body, dict) else type(body).__name__
        return self.reply(status, out, entry)

    def route(self, method, gitdir, owner, repo, what, branch, b, entry):
        base = "https://github.test/%s/%s" % (owner, repo)
        if method == "GET" and what.startswith("branches/"):
            try:
                sha = git(gitdir, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")
            except RuntimeError:
                return 404, {"message": "Branch not found"}
            tree = git(gitdir, "rev-parse", sha + "^{tree}")
            return 200, {"name": branch, "commit": {"sha": sha, "commit": {"tree": {"sha": tree},
                         "message": git(gitdir, "log", "-1", "--format=%s", sha)}}, "protected": False}
        if method != "POST":
            return 404, {"message": "Not Found"}
        if what == "git/trees":
            items = b.get("tree")
            if not isinstance(items, list) or not items or not SHA.match(str(b.get("base_tree", ""))):
                return 422, {"message": "Invalid tree"}
            with tempfile.TemporaryDirectory() as td:
                env = {"GIT_INDEX_FILE": os.path.join(td, "index")}
                git(gitdir, "read-tree", b["base_tree"], env=env)
                out = []
                for it in items:
                    if (not isinstance(it, dict) or it.get("mode") != "100644" or it.get("type") != "blob"
                            or not PATH.match(str(it.get("path", ""))) or not isinstance(it.get("content"), str)):
                        return 422, {"message": "Invalid tree item"}
                    blob = git(gitdir, "hash-object", "-w", "--stdin", input=it["content"].encode())
                    git(gitdir, "update-index", "--add", "--cacheinfo", "100644,%s,%s" % (blob, it["path"]), env=env)
                    out.append({"path": it["path"], "mode": "100644", "type": "blob", "sha": blob, "size": len(it["content"].encode())})
                tree = git(gitdir, "write-tree", env=env)
            entry["files"] = [o["path"] for o in out]
            return 201, {"sha": tree, "url": base + "/git/trees/" + tree, "tree": out, "truncated": False}
        if what == "git/commits":
            parents = b.get("parents")
            if (not SHA.match(str(b.get("tree", ""))) or not isinstance(parents, list)
                    or not all(SHA.match(str(p)) for p in parents) or not isinstance(b.get("message"), str)):
                return 422, {"message": "Invalid commit"}
            args = ["commit-tree", b["tree"]]
            for p in parents:
                args += ["-p", p]
            sha = git(gitdir, *args, "-m", b["message"])
            return 201, {"sha": sha, "tree": {"sha": b["tree"]}, "message": b["message"],
                         "parents": [{"sha": p} for p in parents], "html_url": base + "/commit/" + sha}
        if what == "git/refs":
            ref, sha = str(b.get("ref", "")), str(b.get("sha", ""))
            if not re.match(r"^refs/heads/[A-Za-z0-9._/-]{1,200}$", ref) or ".." in ref or not SHA.match(sha):
                return 422, {"message": "Reference name is invalid"}
            try:
                git(gitdir, "rev-parse", "--verify", ref)
                return 422, {"message": "Reference already exists"}
            except RuntimeError:
                pass
            if git(gitdir, "cat-file", "-t", sha) != "commit":
                return 422, {"message": "Object is not a commit"}
            git(gitdir, "update-ref", ref, sha, "0" * 40)
            entry["ref"] = ref
            return 201, {"ref": ref, "object": {"sha": sha, "type": "commit"}}
        if what == "pulls":
            head, basebr = str(b.get("head", "")), str(b.get("base", ""))
            for br in (head, basebr):
                try:
                    git(gitdir, "rev-parse", "--verify", "refs/heads/" + br)
                except RuntimeError:
                    return 422, {"message": "Validation Failed", "errors": [{"field": "head" if br == head else "base", "code": "invalid"}]}
            pf = os.path.join(gitdir, "pulls.json")
            pulls = json.load(open(pf)) if os.path.exists(pf) else []
            num = len(pulls) + 1
            pr = {"number": num, "state": "open", "title": str(b.get("title", ""))[:256], "body": str(b.get("body", "")),
                  "head": {"ref": head, "sha": git(gitdir, "rev-parse", "refs/heads/" + head)}, "base": {"ref": basebr},
                  "html_url": "%s/pull/%d" % (base, num), "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            pulls.append(pr)
            json.dump(pulls, open(pf, "w"), indent=1)
            entry["pull"] = {"number": num, "title": pr["title"], "head": head}
            return 201, pr
        return 404, {"message": "Not Found"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--repos", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.args = a
    srv.token = open(a.token_file).read().strip()
    print("fake GitHub on http://127.0.0.1:%d (repos %s)" % (a.port, a.repos), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
