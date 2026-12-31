import base64, hashlib, hmac, json, mimetypes, os, re, threading, time, uuid, webbrowser
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
HOSTED = bool(os.environ.get("RENDER"))  # Render sets this itself
PASSWORD = os.environ.get("APP_PASSWORD", "") if HOSTED else ""
DATA_DIR = os.environ.get("DATA_DIR", "") if HOSTED else APP_DIR
if HOSTED and len(PASSWORD) < 10:
    raise SystemExit("Set APP_PASSWORD to at least 10 characters.")
if HOSTED and not os.path.isdir(DATA_DIR):
    raise SystemExit("Add a disk mounted at /var/data and set DATA_DIR=/var/data.")
os.chdir(DATA_DIR)
if HOSTED and hasattr(time, "tzset"):
    os.environ.setdefault("TZ", "Asia/Beirut")
    time.tzset()
TOKEN = hmac.new(PASSWORD.encode(), b"studio", hashlib.sha256).hexdigest()
login_lock = threading.Lock()
LOGIN = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Studio sign in</title>
<style>:root{color-scheme:light dark}body{font:16px system-ui;max-width:320px;margin:20vh auto;padding:0 16px}input,button{font:inherit;width:100%;box-sizing:border-box;min-height:48px;margin-top:12px;border-radius:8px}</style>
<h1>Studio</h1><form method="post" action="/login"><input type="password" name="password" placeholder="Password" autocomplete="current-password" required><button>Sign in</button></form><p>{note}</p>"""
import httpx
import drive

def clean_key(raw):
    # drops a pasted label such as "Higgsfield API Key:", then refuses spaces and line breaks
    key = re.sub(r"^.*?api[ _]*key\s*:\s*", "", str(raw).strip(), flags=re.I | re.S).strip()
    return key if key.isascii() and not any(c.isspace() for c in key) else ""

def read_key():
    if os.path.exists("key.txt"):
        with open("key.txt", encoding="utf-8-sig") as f:
            return clean_key(f.read())
    return clean_key(os.environ.get("HF_API_KEY") or os.environ.get("HF_KEY") or "")

KEY = read_key()
recent = {}
MUSE = "meta/muse-video-2.0/"
RATIOS = ["16:9", "9:16", "4:3", "3:4", "1:1", "21:9"]
R = ["1:1", "16:9", "9:16", "4:3", "3:4"]
# model: (kind, resolutions, ratios, {file field: max})
REFS = {"image_urls": 20, "video_urls": 5, "audio_urls": 5}
MODELS = {
    MUSE + "text-to-video": ("video", ["720p"], RATIOS, {}),
    MUSE + "reference-to-video": ("video", ["720p"], RATIOS, REFS),
    MUSE + "edit": ("video", ["720p"], RATIOS, {"video_url": 1, "image_urls": 20}),
    MUSE + "extend": ("video", ["720p"], [], {"video_url": 1, **REFS}),
    "higgsfield-ai/soul/v2/standard": ("image", ["720p", "1080p"], R, {}),
    "meta/muse-image-2.0/text-to-image": ("image", ["1k", "2k"], R, {}),
    "meta/muse-image-2.0/edit": ("image", ["1k", "2k"], R, {"image_urls": 10}),
    "bytedance/seedream/v5.0/pro/text-to-image": ("image", ["1k", "1.5k", "2k"], R, {}),
}
API = "https://api.higgsfield.ai"
PORT = int(os.environ.get("PORT", 10000)) if HOSTED else 8765  # not 8000, so an old window can't answer for this one
VERSION = "28"
TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "audio/wav", "video/mp4"}
for folder in ("videos", "images"):
    os.makedirs(folder, exist_ok=True)
lock = threading.Lock()
running = set()

class Rejected(Exception):
    """A final refusal. Anything else is worth retrying."""

def load(name):
    try:
        with open(name, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []

def save(name, data):  # write then swap, so a crash can't leave half a file
    with open(name + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(name + ".tmp", name)

def update(job_id, **changes):
    with lock:
        items = load("history.json")
        for item in items:
            if item["id"] == job_id:
                item.update(changes)
        save("history.json", items)

def get(job_id):
    with lock:
        return next(j for j in load("history.json") if j["id"] == job_id)

def call(method, url, headers={}, **kw):
    r = httpx.request(method, url, timeout=90, headers={"Authorization": f"Key {KEY}", **headers}, **kw)
    if 400 <= r.status_code < 500 and r.status_code not in (408, 409, 425, 429):
        hint = "Not enough credits on this account. " if "not_enough_credits" in r.text else {401: "Higgsfield rejected the API key. ", 404: "Higgsfield did not find this model or request. "}.get(r.status_code, "")
        raise Rejected(f"{hint}{r.status_code}: {r.text[:300]}")
    r.raise_for_status()
    return r.json() if r.content else {}

def upload(data, content_type):
    if not KEY:
        raise ValueError("Connect your API key first.")
    if content_type not in TYPES:
        raise ValueError("Unsupported file type. Use JPG, PNG, WEBP, GIF, MP4 or WAV.")
    slot = call("POST", f"{API}/files/generate-upload-url", json={"content_type": content_type})
    # no API key on this request: the link is already signed
    r = httpx.put(slot["upload_url"], headers=slot["upload_headers"], content=data, timeout=600)
    if r.status_code >= 300:
        raise ValueError(f"File upload failed ({r.status_code}).")
    return slot["public_url"]

def download(job, urls):
    folder = "images" if job.get("kind") == "image" else "videos"
    paths = []
    for i, url in enumerate(urls):
        ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
        if ext not in ("mp4", "png", "jpg", "jpeg", "webp"):
            ext = "png" if folder == "images" else "mp4"
        path = f"{folder}/{job['id']}_{i}.{ext}"
        if not os.path.exists(path):
            with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
                if r.status_code in (404, 410):
                    raise Rejected("The file is no longer on Higgsfield's server.")
                r.raise_for_status()
                with open(path + ".part", "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
            os.replace(path + ".part", path)
        paths.append(path)
    return paths

def work(job_id):
    delay = 3
    while True:
        try:
            job = get(job_id)
            if not job.get("request_id"):
                # the same key on every attempt means one charge at most
                if time.time() - job["ts"] > 3600:
                    return update(job_id, status="error", error="Submission unconfirmed. Check the Higgsfield console before generating again.")
                data = call("POST", f"{API}/{job['model']}", json=job["args"], headers={"Idempotency-Key": job["key"]})
                update(job_id, request_id=data["request_id"], status="generating", error="")
            else:
                res = call("GET", f"{API}/requests/{job['request_id']}/status")
                state = res.get("status")
                if state in ("failed", "nsfw", "canceled"):
                    return update(job_id, status=state, error=str(res.get("error") or ""))
                if state == "completed":
                    urls = [res["video"]["url"]] if res.get("video") else [i["url"] for i in res.get("images") or []]
                    if not urls:
                        raise Rejected("Completed, but no file was returned.")
                    update(job_id, status="saving", remote=urls)
                    return update(job_id, status="completed", outputs=download(job, urls), error="")
                update(job_id, state=state, error="")
            delay = min(delay * 1.3, 15)
        except (httpx.LocalProtocolError, UnicodeError):  # retrying can't fix this
            return update(job_id, status="error", error="The saved API key is malformed. Replace it.")
        except Rejected as e:
            return update(job_id, status="error", error=str(e))
        except Exception as e:
            update(job_id, error=f"Retrying after: {str(e)[:200]}")
            delay = min(delay * 2, 60)
        time.sleep(delay)

def start(job_id):
    with lock:
        if job_id in running:
            return
        running.add(job_id)
    def run():
        try:
            work(job_id)
        finally:
            running.discard(job_id)
    threading.Thread(target=run, daemon=True).start()

def generate(body):
    if not KEY:
        raise ValueError("Connect your API key first.")
    shown = str(body.get("prompt", ""))
    if "image" in str(body.get("model", "")):  # image models read "image 1", not "@Image1"
        body["prompt"] = re.sub(r"@Image(\d+)", r"image \1", shown)
    if body.get("model") not in MODELS:
        raise ValueError("Unknown model.")
    kind, resolutions, ratios, fields = MODELS[body["model"]]
    args = {"prompt": str(body.get("prompt", "")).strip()}
    if not args["prompt"]:
        raise ValueError("Write a prompt first.")
    if body.get("resolution") not in resolutions:
        raise ValueError("Unsupported quality for this model.")
    args["resolution"] = body["resolution"]
    if ratios:
        if body.get("aspect_ratio") not in ratios:
            raise ValueError("Unsupported ratio for this model.")
        args["aspect_ratio"] = body["aspect_ratio"]
    if kind == "video":
        args["duration"] = int(body["duration"])
        if not 4 <= args["duration"] <= 30:
            raise ValueError("Duration must be 4 to 30 seconds.")
    urls = {}
    for f in body.get("files", []):
        if f.get("field") not in fields or not str(f.get("url", "")).startswith("https://"):
            raise ValueError("This model does not accept that file.")
        urls.setdefault(f["field"], []).append(f["url"])
    for field, value in urls.items():
        if len(value) > fields[field]:
            raise ValueError("Too many files.")
        args[field] = value[0] if field == "video_url" else value
    for field in ("video_url",) if "video_url" in fields else ():
        if field not in args:
            raise ValueError("Add a source video.")
    try:  # free price quote for exactly this request
        usd = call("POST", f"{API}/estimate/{body['model']}", json=args).get("usd")
    except Exception:
        usd = None
    with lock:
        sig = body.get("sig")
        if sig and time.time() - recent.get(sig, 0) < 10:
            raise ValueError("Already submitted. Check the history below.")
        recent[sig] = time.time()
    # saved before anything is sent, so a crash or dropped line can't lose it
    job = {"id": uuid.uuid4().hex, "key": str(uuid.uuid4()), "kind": kind, "model": body["model"], "args": args,
           "prompt": shown, "duration": args.get("duration"), "status": "submitting", "usd": usd,
           "ts": time.time(), "created": time.strftime("%Y-%m-%d %H:%M")}
    with lock:
        save("history.json", [job] + load("history.json"))
    start(job["id"])
    return job

HEAD = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Studio</title><style>:root{color-scheme:light dark}body{font:16px/1.6 system-ui;max-width:640px;margin:40px auto;padding:0 16px}</style>'
PUBLIC = {  # Google asks for these two pages before the Drive connection can be published
    "/about": HEAD + """<h1>Studio</h1><p>A private, single-user tool that generates images and videos and saves them to its owner's Google Drive.</p>
<p><a href="/privacy">Privacy policy</a></p><p><a href="/">Owner sign in</a></p>""",
    "/terms": HEAD + """<h1>Studio terms of service</h1><p>Studio is a private tool for its owner's use only. No accounts or services are offered to the public.</p>
<p>The owner is responsible for the content generated and for following the terms of Higgsfield, Google and Render. The tool is provided as is, without warranty.</p>
<p><a href="/privacy">Privacy policy</a> | <a href="/about">Home</a></p>""",
    "/privacy": HEAD + """<h1>Studio privacy policy</h1><p>Studio is a private tool used only by its owner.</p>
<p><b>Google Drive.</b> The app creates a folder named Studio in the owner's Drive, saves generated images, videos and the history list there, and reads those files back to show them. It asks only for access to files it creates or that are opened with it.</p>
<p><b>Sharing.</b> Prompts and reference files are sent to Higgsfield to make the results. The app is hosted on Render. Google Drive data is not sold, used for advertising or used to train AI models.</p>
<p><b>Removing access.</b> Revoke it at <a href="https://myaccount.google.com/permissions">myaccount.google.com/permissions</a>. Delete the Studio folder to remove the saved files.</p>
<p>Contact: najib.kaidbey@gmail.com</p><p><a href="/about">Home</a></p>""",
}

class Handler(BaseHTTPRequestHandler):
    timeout = 120

    def signed_in(self):
        if not PASSWORD:
            return True
        cookies = [c.strip() for c in self.headers.get("Cookie", "").split(";")]
        return "studio=" + TOKEN in cookies

    def page(self, html, code=200):
        raw = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def login(self):
        raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 2000))
        given = parse_qs(raw.decode(errors="ignore")).get("password", [""])[0]
        if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
            with login_lock:  # one wrong guess per second, at most
                time.sleep(1)
            return self.page(LOGIN.replace("{note}", "Wrong password."), 401)
        self.send_response(303)
        self.send_header("Set-Cookie", f"studio={TOKEN}; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Lax")
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def media(self, path):  # phones need byte ranges to play video
        if not os.path.isfile(path) and drive.on():
            try:
                drive.fetch(globals(), path)
            except Exception:
                pass
        if not os.path.isfile(path):
            return self.reply({"error": "not found"}, 404)
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and any(m.groups()):
            if m[1]:
                start, end = int(m[1]), min(int(m[2] or end), end)
            else:
                start = max(size - int(m[2]), 0)
            code = 206
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def reply(self, data, code=200):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def allowed(self):
        return HOSTED or self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.allowed():
            return self.reply({"error": "blocked"}, 403)
        if self.path in PUBLIC:
            return self.page(PUBLIC[self.path])
        if not self.signed_in():
            if self.path == "/":
                return self.page(LOGIN.replace("{note}", ""))
            return self.reply({"error": "Sign in again."}, 401)
        if self.path == "/api/data":
            with lock:
                return self.reply({"history": load("history.json"), "has_key": bool(KEY), "version": VERSION, "drive": drive.on(), "drive_error": drive.error})
        if self.path in ("/", "/index.html"):
            with open(os.path.join(APP_DIR, "index.html"), encoding="utf-8") as f:
                return self.page(f.read())
        if not re.fullmatch(r"/(videos|images)/[0-9a-f_]+\.(mp4|png|jpe?g|webp)", self.path):
            return self.reply({"error": "not found"}, 404)
        self.media(self.path[1:])

    def do_POST(self):
        if PASSWORD and self.path == "/login":
            return self.login()
        if not self.signed_in():
            return self.reply({"error": "Sign in again."}, 401)
        # the custom header stops other websites from spending your credits
        if not self.allowed() or self.headers.get("X-Studio") != "1":
            return self.reply({"error": "blocked"}, 403)
        try:
            global KEY
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/upload":
                return self.reply({"url": upload(raw, self.headers.get("Content-Type"))})
            body = json.loads(raw)
            if self.path == "/api/key":
                raw_key = str(body.get("key", "")).strip()
                key = clean_key(raw_key)
                if raw_key:
                    if not key:
                        raise ValueError("That doesn't look like a copied key. Paste it as-is.")
                    try:  # only asks for an upload link: nothing is generated
                        call("POST", f"{API}/files/generate-upload-url", headers={"Authorization": f"Key {key}"}, json={"content_type": "image/png"})
                    except Rejected as e:
                        if re.search(r"\b40[13]:", str(e)) and "not_enough_credits" not in str(e):
                            raise ValueError("Higgsfield rejected that key. Copy the whole key again.")
                    with open("key.txt", "w", encoding="utf-8") as f:
                        f.write(key)
                elif os.path.exists("key.txt"):
                    os.remove("key.txt")
                KEY = key
                return self.reply({"has_key": bool(KEY)})
            if self.path == "/api/cancel":
                call("POST", f"{API}/requests/{get(body['id'])['request_id']}/cancel")
                return self.reply({"ok": True})
            if self.path == "/api/estimate":
                if body.get("model") not in MODELS:
                    raise ValueError("Unknown model.")
                return self.reply(call("POST", f"{API}/estimate/{body['model']}", json=body["args"]))
            if self.path == "/api/delete":
                drive.delete(globals(), body["id"])
                return self.reply({"ok": True})
            if self.path == "/api/generate":
                return self.reply(generate(body))
            if self.path == "/api/recheck":
                update(body["id"], status="generating", error="")
                start(body["id"])
                return self.reply({"ok": True})
            self.reply({"error": "not found"}, 404)
        except Exception as e:
            self.reply({"error": str(e) or type(e).__name__}, 400)

if __name__ == "__main__":
    drive.start(globals())
    for job in load("history.json"):
        unsaved = job["status"] == "completed" and str(job.get("video", "")).startswith("http")
        if job["status"] in ("submitting", "generating", "saving") or unsaved:
            start(job["id"])
    ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
    try:
        server = ThreadingHTTPServer(("0.0.0.0" if HOSTED else "127.0.0.1", PORT), Handler)
    except OSError:
        raise SystemExit("The app is already running in another window. Close that window first.")
    print(f"Open http://127.0.0.1:{PORT} (Ctrl+C to stop)")
    if not HOSTED:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    server.serve_forever()
