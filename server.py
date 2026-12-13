#!/usr/bin/env python3
"""Local server for NTU Archive.

Serves this folder and lets the edit mode save data.json straight to disk.
Reading is open. Saving needs the edit key in ~/.config/bestntu/edit-key.

Run: python3 server.py [--port 8090]
"""
import argparse
import datetime
import hashlib
import time
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from urllib.parse import unquote, parse_qs, urljoin, urlparse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data.json"
PRIVATE = ROOT / "private.json"
BACKUPS = ROOT / "backups"
KEEP_BACKUPS = 50
KEY_FILE = Path.home() / ".config" / "bestntu" / "edit-key"
MAX_BODY = 5 * 1024 * 1024
# Only these files are served; server.py, backups and dotfiles stay private.
PUBLIC_SUFFIXES = {".html", ".json", ".png", ".ico", ".svg", ".css", ".js", ".webp", ".jpg"}


def edit_key() -> str:
    if not KEY_FILE.exists():
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        KEY_FILE.write_text(secrets.token_urlsafe(9) + "\n")
        os.chmod(KEY_FILE, 0o600)
    return KEY_FILE.read_text().strip()


def valid(doc) -> bool:
    if not isinstance(doc, dict) or not isinstance(doc.get("categories"), list):
        return False
    for c in doc["categories"]:
        if not isinstance(c, dict) or not isinstance(c.get("groups"), list):
            return False
        for g in c["groups"]:
            if not isinstance(g, dict) or not isinstance(g.get("items"), list):
                return False
            for it in g["items"]:
                if not isinstance(it, dict) or not isinstance(it.get("u"), str) or not isinstance(it.get("t"), str):
                    return False
    return True


def save(doc, target=DATA) -> None:
    BACKUPS.mkdir(exist_ok=True)
    if target.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        (BACKUPS / f"{target.stem}-{stamp}.json").write_bytes(target.read_bytes())
        for old in sorted(BACKUPS.glob(f"{target.stem}-*.json"))[:-KEEP_BACKUPS]:
            old.unlink()
    fd, tmp = tempfile.mkstemp(dir=ROOT, prefix=".data-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, target)
    if target == PRIVATE:
        os.chmod(target, 0o600)


UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
ICONS = ROOT / "icons"
FILES = ROOT / "files"


def curl(url, out, max_bytes="3M"):
    """Fetch url into out with curl. Returns (http_code, final_url, content_type)."""
    r = subprocess.run(
        ["curl", "-sL", "--proto", "=http,https", "--max-redirs", "5", "--max-time", "10",
         "--max-filesize", max_bytes, "-A", UA, "-o", str(out),
         "-w", "%{http_code}\t%{url_effective}\t%{content_type}", url],
        capture_output=True, text=True)
    parts = (r.stdout.split("\t") + ["", "", ""])[:3]
    return parts[0], parts[1] or url, parts[2]


def decode(raw: bytes, ctype: str) -> str:
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I) or re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4096], re.I)
    enc = m.group(1) if m else "utf-8"
    enc = enc.decode() if isinstance(enc, bytes) else enc
    for e in (enc, "utf-8", "big5", "cp1252"):
        try:
            return raw.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "ignore")


def page_title(doc: str) -> str:
    for pat in (r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)",
                r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+property=[\"']og:title",
                r"<title[^>]*>(.*?)</title>"):
        m = re.search(pat, doc, re.I | re.S)
        if m:
            t = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
            if t:
                return t[:90]
    return ""


def page_desc(doc: str) -> str:
    for pat in (r"<meta[^>]+(?:name|property)=[\"'](?:og:)?description[\"'][^>]*content=[\"']([^\"']{8,})",
                r"<meta[^>]+content=[\"']([^\"']{8,})[\"'][^>]*(?:name|property)=[\"'](?:og:)?description"):
        m = re.search(pat, doc, re.I)
        if m:
            return re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:120]
    return ""


def is_image(path) -> bool:
    out = subprocess.run(["file", "-b", str(path)], capture_output=True, text=True).stdout
    return any(k in out for k in ("PNG", "icon", "GIF", "JPEG", "Web/P"))


def to_png(src, dst) -> bool:
    if "PNG" in subprocess.run(["file", "-b", str(src)], capture_output=True, text=True).stdout:
        shutil.copy(src, dst)
    else:
        subprocess.run(["sips", "-s", "format", "png", str(src), "--out", str(dst)], capture_output=True)
    if not Path(dst).exists():
        return False
    subprocess.run(["sips", "-Z", "64", str(dst)], capture_output=True)
    return True


def fetch_icon(host: str, page_url: str, doc: str) -> bool:
    ICONS.mkdir(exist_ok=True)
    dst = ICONS / f"{host}.png"
    if dst.exists():
        return True
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d) / "i"
        code, _, _ = curl(f"https://www.google.com/s2/favicons?sz=64&domain_url=https://{host}", tmp, "200K")
        if code == "200" and is_image(tmp) and to_png(tmp, dst):
            return True
        cands = []
        for link in re.findall(r"<link[^>]+>", doc or "", re.I):
            rel = re.search(r"rel=[\"']?([^\"'>]+)", link, re.I)
            href = re.search(r"href=[\"']?([^\"'\s>]+)", link, re.I)
            if rel and href and "icon" in rel.group(1).lower() and not href.group(1).endswith(".svg"):
                cands.append(urljoin(page_url, html.unescape(href.group(1))))
        cands.append(urljoin(page_url, "/favicon.ico"))
        for c in sorted(cands, key=lambda c: "apple" not in c):
            code, _, _ = curl(c, tmp, "500K")
            if code == "200" and is_image(tmp) and to_png(tmp, dst):
                return True
    return False


def meta(url: str) -> dict:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return {"error": "網址格式不對"}
    host = u.hostname.lower().removeprefix("www.")
    with tempfile.TemporaryDirectory() as d:
        page = Path(d) / "p"
        code, final, ctype = curl(url, page)
        doc = decode(page.read_bytes(), ctype) if page.exists() and "html" in (ctype or "html") else ""
    title = page_title(doc) if code.startswith("2") else ""
    desc = page_desc(doc) if code.startswith("2") else ""
    return {"title": title, "desc": desc, "icon": fetch_icon(host, final, doc), "host": host}


COOKIE = "ntu_auth"
COOKIE_AGE = 400 * 24 * 3600  # browsers cap cookie lifetime at 400 days
FAILS: dict = {}  # client ip -> list of failed-login timestamps
MAX_FAILS, FAIL_WINDOW = 10, 15 * 60


def version(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()[:16] if path.exists() else "none"


def cookie_token() -> str:
    return hashlib.sha256(("bestntu:" + edit_key()).encode()).hexdigest()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        self.set_auth_cookie = False
        super().__init__(*a, directory=str(ROOT), **kw)

    def client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def is_local(self) -> bool:
        # Requests through ngrok carry X-Forwarded-For; direct visits on this Mac do not.
        return not self.headers.get("X-Forwarded-For") and self.client_address[0] in ("127.0.0.1", "::1")

    def cookie(self) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return ""

    def locked(self) -> bool:
        now = time.time()
        fails = [t for t in FAILS.get(self.client_ip(), []) if now - t < FAIL_WINDOW]
        FAILS[self.client_ip()] = fails
        return len(fails) >= MAX_FAILS

    def authorized(self) -> bool:
        """Local visits, a valid login cookie, or the edit key as a Bearer token.
        A correct Bearer key also sets the cookie, so each device types the key only once."""
        if self.is_local():
            return True
        if self.cookie() and secrets.compare_digest(self.cookie(), cookie_token()):
            return True
        auth = self.headers.get("Authorization", "")
        if not auth or self.locked():
            return False
        if secrets.compare_digest(auth, "Bearer " + edit_key()):
            self.set_auth_cookie = True
            return True
        FAILS.setdefault(self.client_ip(), []).append(time.time())
        return False

    def send_response(self, code, message=None):
        self.status_code = code
        super().send_response(code, message)

    def end_headers(self):
        # Never cache errors: a missing icon that gets fetched later must show up on the next load.
        no_store = self.path.startswith(("/data.json", "/api/")) or getattr(self, "status_code", 200) >= 400
        self.send_header("Cache-Control", "no-store" if no_store else "public, max-age=300")
        if self.set_auth_cookie:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_header("Set-Cookie", f"{COOKIE}={cookie_token()}; Max-Age={COOKIE_AGE}; Path=/; HttpOnly; SameSite=Lax{secure}")
        super().end_headers()

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/data.json":
            body = DATA.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Version", version(DATA))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        if path == "/api/info":
            return self.send_json(200, {"save": True, "authed": self.authorized()})
        if path == "/api/meta":
            if not self.authorized():
                return self.send_json(429 if self.locked() else 401, {"error": "嘗試太多次，請 15 分鐘後再試" if self.locked() else "編輯密碼錯誤"})
            url = (parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "").get("url") or [""])[0]
            return self.send_json(200, meta(url))
        if path == "/api/private":
            if not self.authorized():
                return self.send_json(429 if self.locked() else 401, {"error": "嘗試太多次，請 15 分鐘後再試" if self.locked() else "編輯密碼錯誤"})
            doc = json.loads(PRIVATE.read_text()) if PRIVATE.exists() else {"categories": []}
            return self.send_json(200, {**doc, "_version": version(PRIVATE)})
        if path.startswith("/files/"):
            # 私人檔案：只給已登入的人，不會推到 GitHub（files/ 在 .gitignore）
            if not self.authorized():
                return self.send_error(HTTPStatus.NOT_FOUND)
            f = (FILES / unquote(path[len("/files/"):])).resolve()
            if FILES.resolve() not in f.parents or not f.is_file():
                return self.send_error(HTTPStatus.NOT_FOUND)
            body = f.read_bytes()
            ctype = {".pdf": "application/pdf"}.get(f.suffix.lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        if path not in ("/", "/index.html"):
            p = Path(path)
            if any(part.startswith(".") for part in p.parts) or p.suffix.lower() not in PUBLIC_SUFFIXES or path.startswith("/backups") or p.name == PRIVATE.name:
                return self.send_error(HTTPStatus.NOT_FOUND)
        return super().do_GET()

    def do_HEAD(self):
        return self.do_GET()

    def do_PUT(self):
        target = {"/api/data": DATA, "/api/private": PRIVATE}.get(self.path.split("?", 1)[0])
        if target is None:
            return self.send_error(HTTPStatus.NOT_FOUND)
        if not self.authorized():
            return self.send_json(429 if self.locked() else 401, {"error": "嘗試太多次，請 15 分鐘後再試" if self.locked() else "編輯密碼錯誤"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send_json(413, {"error": "資料太大或是空的"})
        try:
            doc = json.loads(self.rfile.read(n))
        except ValueError:
            return self.send_json(400, {"error": "JSON 格式錯誤"})
        if not valid(doc):
            return self.send_json(400, {"error": "資料結構不對"})
        # Reject saves from a tab that loaded an older copy, so it cannot wipe newer edits.
        base = self.headers.get("X-Base-Version")
        if base is None:
            return self.send_json(409, {"error": "網頁版本太舊，請重新整理頁面"})
        if base != version(target):
            return self.send_json(409, {"error": "資料已在別的分頁或裝置更新"})
        doc.pop("_version", None)
        save(doc, target)
        return self.send_json(200, {"ok": True, "version": version(target)})

    def log_message(self, fmt, *args):
        if self.command == "PUT" or not str(args[1] if len(args) > 1 else "").startswith(("2", "3")):
            super().log_message(fmt, *args)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    edit_key()
    print(f"NTU Archive on http://{a.host}:{a.port}  (edit key: {KEY_FILE})", flush=True)
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
