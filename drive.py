"""Copies results and the history list to a "STUDIO VIDEO APP" folder in Google Drive."""
import hashlib, json, mimetypes, os, threading, time, uuid
import httpx

API = "https://www.googleapis.com/drive/v3/files"
UP = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
KEYS = ("client_id", "client_secret", "refresh_token")
PENDING = ("submitting", "generating", "saving")
error, token, folder, restored, backed = "", ("", 0), "", False, None
subfolders = {}

def config():
    c = {k: os.environ.get("GOOGLE_" + k.upper(), "").strip() for k in KEYS}
    if not all(c.values()) and os.path.exists("drive.json"):
        with open("drive.json") as f:
            c = json.load(f)
    return c if all(c.get(k) for k in KEYS) else None

def on():
    return bool(config())

def req(method, url, headers={}, **kw):
    global token
    if time.time() > token[1]:
        r = httpx.post("https://oauth2.googleapis.com/token", data={**config(), "grant_type": "refresh_token"}, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"Sign-in failed: {r.text[:150]}")
        token = (r.json()["access_token"], time.time() + r.json()["expires_in"] - 60)
    r = httpx.request(method, url, headers={"Authorization": f"Bearer {token[0]}", **headers}, timeout=600, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code}: {r.text[:150]}")
    return r

def find(name, parent=""):
    q = f"name='{name}' and trashed=false and " + (f"'{parent}' in parents" if parent else f"mimeType='{FOLDER}'")
    files = req("GET", API, params={"q": q, "fields": "files(id)"}).json()["files"]
    return files[0]["id"] if files else ""

def make(name, parent=""):
    body = {"name": name, "mimeType": FOLDER, **({"parents": [parent]} if parent else {})}
    return find(name, parent) or req("POST", API, json=body).json()["id"]

def home():
    global folder
    folder = folder or make("STUDIO VIDEO APP")
    return folder

def place(name):  # history at the top, results in Images or Videos
    if name.endswith(".json"):
        return home()
    key = "Videos" if name.endswith(".mp4") else "Images"
    subfolders[key] = subfolders.get(key) or make(key, home())
    return subfolders[key]

def read(path):
    with open(path, "rb") as f:
        return f.read()

def put(name, data, file_id=""):
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    r = req("PATCH" if file_id else "POST", UP + (f"/{file_id}" if file_id else ""), params={"uploadType": "resumable"},
            json={} if file_id else {"name": name, "parents": [place(name)]}, headers={"X-Upload-Content-Type": kind})
    return req("PUT", r.headers["Location"], content=data, headers={"Content-Type": kind}).json()["id"]

def download(file_id):
    return req("GET", f"{API}/{file_id}", params={"alt": "media"}).content

def restore(app):  # after a restart, bring the list back before anything overwrites it
    global restored
    old = find("Studio")  # the folder earlier versions used
    file_id = find("history.json", home()) or (old and find("history.json", old))
    if file_id:
        remote = json.loads(download(file_id))
        with app["lock"]:
            local = app["load"]("history.json")
            have = {j["id"] for j in local}
            merged = local + [j for j in remote if j["id"] not in have]
            app["save"]("history.json", sorted(merged, key=lambda j: j.get("ts", 0), reverse=True))
    restored = True
    for job in app["load"]("history.json"):
        if job["status"] in PENDING:
            app["start"](job["id"])

def backup(app):
    global backed
    with app["lock"]:
        if not os.path.exists("history.json"):
            return
        data = read("history.json")
    digest = hashlib.sha1(data).digest()
    if digest != backed:
        put("history.json", data, find("history.json", home()))
        backed = digest

def sync(app):
    if not restored:
        restore(app)
    backup(app)
    failed = None
    for job in app["load"]("history.json"):
        if job["status"] != "completed" or job.get("saved") or job.get("lost") or not job.get("outputs"):
            continue
        try:
            if not all(os.path.exists(p) for p in job["outputs"]):
                app["download"](job, job.get("remote", []))
            ids = {p: find(os.path.basename(p), place(os.path.basename(p))) or put(os.path.basename(p), read(p)) for p in job["outputs"]}
            app["update"](job["id"], saved=True, drive=ids)
        except app["Rejected"]:
            app["update"](job["id"], lost=True)
        except Exception as e:
            failed = e
    backup(app)
    if failed:
        raise failed

def start(app):
    global error
    if not on():
        return
    try:
        restore(app)
    except Exception as e:
        error = str(e)[:200]
    def loop():
        global error
        while True:
            try:
                sync(app)
                error = ""
            except Exception as e:
                error = str(e)[:200]
            time.sleep(5)
    threading.Thread(target=loop, daemon=True).start()

def fetch(app, path):  # the local copy is gone (restart), so take it from Drive
    for job in app["load"]("history.json"):
        file_id = (job.get("drive") or {}).get(path)
        if file_id:
            part = f"{path}.{uuid.uuid4().hex}.part"
            with open(part, "wb") as f:
                f.write(download(file_id))
            os.replace(part, path)
            return

def delete(app, job_id):
    with app["lock"]:
        items = app["load"]("history.json")
        job = next((j for j in items if j["id"] == job_id), None)
        if not job:
            return
        if job["status"] in PENDING:
            raise ValueError("Wait until it finishes.")
        if job["status"] == "completed" and not (job.get("saved") or job.get("lost")):
            raise ValueError("Not in Drive yet.")
        app["save"]("history.json", [j for j in items if j["id"] != job_id])
    for path in job.get("outputs", []):
        if os.path.exists(path):
            os.remove(path)
