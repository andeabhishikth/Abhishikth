#!/usr/bin/env python3
"""Stream Clip A: turn long videos into social clips. Python standard library + ffmpeg."""
import hashlib, hmac, http.client, ipaddress, json, os, queue, re, secrets, shutil, socket, sqlite3
import ssl, subprocess, sys, threading, time, urllib.parse, urllib.request, zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("STREAMCLIPA_DATA", ROOT / "data"))
FILES = DATA / "files"
MAX_BYTES = int(os.environ.get("STREAMCLIPA_MAX_MB", "2048")) * 1024 * 1024
MAX_SECONDS = int(os.environ.get("STREAMCLIPA_MAX_MINUTES", "180")) * 60
ALLOW_PRIVATE = os.environ.get("STREAMCLIPA_ALLOW_PRIVATE_LINKS") == "1"  # tests only
SECURE_COOKIE = os.environ.get("STREAMCLIPA_HTTPS") == "1"
GUEST_CLIPS, PRO_CLIPS, KEEP_HOURS = 3, 40, 24
SITES = ("youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "twitch.tv")
DEMUXERS = "mov,matroska,webm,avi,mpegts,flv"  # no playlists: they can read other files
SIZES = {"vertical": (1080, 1920), "portrait": (1080, 1350), "square": (1080, 1080), "wide": (1920, 1080)}

JOBS_Q = queue.Queue()
ATTEMPTS = {}

class Fail(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def db():
    c = sqlite3.connect(DATA / "app.db", timeout=20)
    c.row_factory = sqlite3.Row
    return c

def sql(query, *args):
    c = db()
    try:
        with c:
            return c.execute(query, args).fetchall()
    finally:
        c.close()

def init():
    FILES.mkdir(parents=True, exist_ok=True)
    sql("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, salt BLOB, hash BLOB)")
    sql("CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user INTEGER, owner TEXT, created REAL)")
    sql("CREATE TABLE IF NOT EXISTS videos(id TEXT PRIMARY KEY, owner TEXT, name TEXT, path TEXT, duration REAL, created REAL)")
    sql("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, owner TEXT, video TEXT, status TEXT, done INTEGER, total INTEGER, clips TEXT, error TEXT, created REAL)")
    sql("UPDATE jobs SET status='error', error='Server restarted. Please run it again.' WHERE status IN ('queued','running')")

def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)

def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
                        "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        info = json.loads(r.stdout)
        duration = float(info["format"]["duration"])
        kinds = {s["codec_type"] for s in info["streams"]}
    except (ValueError, KeyError):
        raise Fail("That file is not a video I can read. Try MP4, MOV, MKV or WebM.")
    if "video" not in kinds:
        raise Fail("That file has no video track.")
    if duration > MAX_SECONDS:
        raise Fail(f"Video is longer than the {MAX_SECONDS // 60} minute limit.")
    return duration

# ---------- link import ----------
def public_ip(host, port):
    try:
        addresses = [a[4][0] for a in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)]
    except OSError:
        raise Fail("I couldn't find that website.")
    if not ALLOW_PRIVATE and any(not ipaddress.ip_address(a).is_global for a in addresses):
        raise Fail("Links to private or local addresses are not allowed.")
    return addresses[0]

def download_direct(url, dest):
    """Download a video file link. Connects to the checked IP, and rechecks every redirect."""
    for _ in range(5):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Fail("Paste a link that starts with http:// or https://")
        port = u.port or (443 if u.scheme == "https" else 80)
        ip = public_ip(u.hostname, port)
        conn = http.client.HTTPConnection(u.hostname, port, timeout=30)
        sock = socket.create_connection((ip, port), 30)
        if u.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        conn.sock = sock
        try:
            conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers={"User-Agent": "StreamClipA"})
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308):
                url = urllib.parse.urljoin(url, r.headers.get("Location", ""))
                continue
            if r.status != 200:
                raise Fail(f"The link returned error {r.status}.")
            if "text/html" in r.headers.get("Content-Type", ""):
                raise Fail("That is a web page, not a video file. Supported sites: " + ", ".join(SITES))
            size = 0
            with open(dest, "wb") as f:
                while chunk := r.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise Fail("The video is too large.")
                    f.write(chunk)
            return
        finally:
            conn.close()
    raise Fail("Too many redirects.")

def import_link(url, folder):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not any(host == s or host.endswith("." + s) for s in SITES):
        dest = folder / "source.video"
        download_direct(url, dest)
        return dest, Path(urllib.parse.urlsplit(url).path).name or "Linked video"
    if not url.lower().startswith("https://"):
        raise Fail("Use the https:// version of that link.")
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        raise Fail("Site links need yt-dlp on the server: pip install yt-dlp")
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
                        "--max-filesize", str(MAX_BYTES), "--match-filter", f"duration<={MAX_SECONDS} & !is_live",
                        "-f", "bv*[height<=1080]+ba/b[height<=1080]", "--merge-output-format", "mp4",
                        "-o", str(folder / "source.%(ext)s"), "--", url],
                       capture_output=True, text=True, timeout=1800)
    found = [p for p in folder.glob("source.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov")]
    if r.returncode or not found:
        lines = r.stderr.strip().splitlines()
        raise Fail("Couldn't import that link. " + (lines[-1][:200] if lines else "It may be too long, live or private."))
    return max(found, key=lambda p: p.stat().st_size), "Video from " + host

# ---------- planning clips ----------
def seconds(text):
    text = str(text).strip()
    if not re.fullmatch(r"(\d{1,4}:){0,2}\d{1,6}(\.\d{1,3})?", text):
        raise Fail(f"'{text[:20]}' is not a time. Use 90, 1:30 or 1:02:30.")
    total = 0.0
    for part in text.split(":"):
        total = total * 60 + float(part)
    return total

def silences(path):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
                        "-i", str(path), "-vn", "-af", "silencedetect=noise=-30dB:d=0.35", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=1800)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    return [(a + b) / 2 for a, b in zip(starts, ends)]

def plan(opts, duration, path, pro):
    limit = PRO_CLIPS if pro else GUEST_CLIPS
    clips = []
    if opts.get("mode") == "times":
        for line in str(opts.get("ranges", "")).splitlines():
            if not line.strip():
                continue
            parts = re.split(r"\s*(?:-|–|to)\s*", line.strip())
            if len(parts) != 2:
                raise Fail("Write one clip per line, like 0:30 - 1:15")
            a, b = seconds(parts[0]), min(seconds(parts[1]), duration)
            if b - a < 1:
                raise Fail(f"'{line.strip()[:30]}' must end at least 1 second after it starts, within the video.")
            clips.append((a, b))
        if len(clips) > limit:
            raise Fail(f"{'Your plan allows' if pro else 'Guests get'} {limit} clips per run." + ("" if pro else " Sign in for more."))
    else:
        length = seconds(opts.get("length", 30))
        if not 3 <= length <= 600:
            raise Fail("Clip length must be between 3 seconds and 10 minutes.")
        pauses = silences(path) if pro and opts.get("smart") else []
        a = 0.0
        while duration - a >= 1 and len(clips) < limit:
            b = min(a + length, duration)
            if b < duration:  # end on a pause in the last 25% of the clip, never exceeding the length
                near = [p for p in pauses if a + length * 0.75 <= p <= b]
                b = near[-1] if near else b
            clips.append((a, b))
            a = b
    if not clips:
        raise Fail("No clips to make. Check your times.")
    return clips

# ---------- captions and rendering ----------
def parse_srt(text):
    cues = []
    stamp = r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})"
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        m = re.search(stamp + r"\s*-->\s*" + stamp, block)
        if m:
            g = m.groups()
            t = lambda i: int(g[i]) * 3600 + int(g[i+1]) * 60 + int(g[i+2]) + int(g[i+3].ljust(3, "0")) / 1000
            words = " ".join(block[m.end():].split("\n")[1:])
            cues.append((t(0), t(4), re.sub(r"<[^>]*>", "", words)))
    return cues

def clean(text, size=200):
    return re.sub(r"[{}\\\r\n]", " ", str(text))[:size].strip()

def stamp(t):
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"

def overlay_file(path, w, h, start, end, title, handle, cues):
    k = min(w, h) / 1080
    def style(name, size, align, mv, box=1):
        return (f"Style: {name},DejaVu Sans,{int(size*k)},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,-1,0,0,0,"
                f"100,100,0,0,{box},{int(4*k)},0,{align},{int(60*k)},{int(60*k)},{int(mv*h)},1")
    out = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 0", "", "[V4+ Styles]",
           "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,"
           "ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
           style("title", 68, 8, .08), style("cap", 58, 2, .18), style("handle", 36, 2, .06), "", "[Events]",
           "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    def event(a, b, name, text):
        out.append(f"Dialogue: 0,{stamp(a)},{stamp(b)},{name},,0,0,0,,{clean(text)}")
    length = end - start
    if title:
        event(0, length, "title", title)
    if handle:
        event(0, length, "handle", handle)
    for a, b, text in cues:
        if b > start and a < end:
            event(max(a - start, 0), min(b - start, length), "cap", text)
    path.write_text("\n".join(out), encoding="utf-8")

def video_filter(framing, w, h, position):
    fill = f"scale={w}:{h}:force_original_aspect_ratio=increase"
    fit = f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    if framing == "crop":
        return f"{fill},crop={w}:{h}:(iw-{w})*{position}:(ih-{h})/2,setsar=1"
    if framing == "fit":
        return f"{fit},pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    return (f"split[a][b];[a]{fill},crop={w}:{h},boxblur=20:3[bg];[b]{fit}[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")

def render(job_id, source, clips, opts, pro, cues):
    folder = FILES / job_id
    folder.mkdir(exist_ok=True)
    w, h = SIZES.get(opts.get("format") if pro else "vertical", SIZES["vertical"])
    if not pro:
        w, h = 720, 1280
    framing = opts.get("framing", "blur") if pro else "blur"
    position = {"left": 0, "center": 0.5, "right": 1}.get(opts.get("position"), 0.5)
    made = []
    for i, (a, b) in enumerate(clips, 1):
        chain = video_filter(framing, w, h, position)
        title = clean(opts.get("title", ""), 80) if pro else ""
        handle = clean(opts.get("handle", ""), 40) if pro else ""
        if pro and (title or handle or cues):
            overlay_file(folder / "overlay.ass", w, h, a, b, title, handle, cues)
            chain += ",ass=overlay.ass"
        name = f"clip_{i:02}.mp4"
        cmd = ["ffmpeg", "-y", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
               "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(source), "-filter_complex", "[0:v:0]" + chain + "[v]",
               "-map", "[v]", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20" if pro else "25",
               "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
        if pro and opts.get("loudness"):
            cmd += ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000"]
        r = subprocess.run(cmd + [name], cwd=folder, capture_output=True, text=True, timeout=3600)
        if r.returncode:
            print(r.stderr, file=sys.stderr)
            raise Fail(f"Rendering clip {i} failed. See the server log.")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(min(1, (b - a) / 2)), "-i", name, "-frames:v", "1",
                        "-vf", "scale=360:-2", f"clip_{i:02}.jpg"], cwd=folder, timeout=120)
        made.append({"file": name, "thumb": f"clip_{i:02}.jpg", "start": round(a, 2), "end": round(b, 2)})
        sql("UPDATE jobs SET done=?, clips=? WHERE id=?", i, json.dumps(made), job_id)
    if pro:
        with zipfile.ZipFile(folder / "all_clips.zip", "w") as z:
            for c in made:
                z.write(folder / c["file"], c["file"])

def cleanup():
    """Delete guest files after KEEP_HOURS. Signed-in users keep theirs."""
    old = time.time() - KEEP_HOURS * 3600
    for table in ("jobs", "videos"):
        for row in sql(f"SELECT id FROM {table} WHERE owner LIKE 'g:%' AND created<?", old):
            shutil.rmtree(FILES / row["id"], ignore_errors=True)
            sql(f"DELETE FROM {table} WHERE id=?", row["id"])

def worker():
    while True:
        job_id, source, opts, pro, cues = JOBS_Q.get()
        try:
            sql("UPDATE jobs SET status='running' WHERE id=?", job_id)
            clips = plan(opts, probe(source), source, pro)
            sql("UPDATE jobs SET total=? WHERE id=?", len(clips), job_id)
            render(job_id, source, clips, opts, pro, cues)
            sql("UPDATE jobs SET status='done' WHERE id=?", job_id)
            cleanup()
        except Exception as e:
            print("job failed:", repr(e), file=sys.stderr)
            sql("UPDATE jobs SET status='error', error=? WHERE id=?",
                str(e) if isinstance(e, Fail) else "Something went wrong while processing.", job_id)

# ---------- web server ----------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 120

    def session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        token = cookie["sid"].value if "sid" in cookie else ""
        rows = sql("SELECT * FROM sessions WHERE token=? AND created>?", token, time.time() - 30 * 86400)
        if rows:
            return rows[0]
        return self.new_session(None, "g:" + secrets.token_hex(8))

    def new_session(self, user, owner):
        token = secrets.token_urlsafe(32)
        sql("INSERT INTO sessions VALUES(?,?,?,?)", token, user, owner, time.time())
        self.cookie = f"sid={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000" + ("; Secure" if SECURE_COOKIE else "")
        return {"token": token, "user": user, "owner": owner}

    def send(self, status, body, kind="application/json", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        headers = {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store", **(extra or {})}
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        if getattr(self, "cookie", None):
            self.send_header("Set-Cookie", self.cookie)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def body_json(self):
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= 3_000_000 or "application/json" not in self.headers.get("Content-Type", ""):
            raise Fail("Bad request.")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise Fail("Bad request.")
        return data

    def handle_request(self, method):
        self.cookie = None
        try:
            path = urllib.parse.urlsplit(self.path).path
            if method == "GET" and path == "/":
                return self.send(200, (ROOT / "static/index.html").read_bytes(), "text/html; charset=utf-8")
            if method == "POST" and self.headers.get("X-StreamClipA") != "1":
                raise Fail("Bad request.", 403)  # blocks cross-site form posts
            getattr(self, "route_" + method.lower())(path, self.session())
        except Fail as e:
            self.send(e.status, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(repr(e), file=sys.stderr)
            self.send(500, {"error": "Something went wrong on the server."})

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def route_get(self, path, s):
        if path == "/api/me":
            email = sql("SELECT email FROM users WHERE id=?", s["user"])[0]["email"] if s["user"] else None
            history = []
            if email:
                for j in sql("SELECT j.id, v.name, j.total, j.created FROM jobs j JOIN videos v ON v.id=j.video "
                             "WHERE j.owner=? AND j.status='done' ORDER BY j.created DESC LIMIT 20", s["owner"]):
                    history.append(dict(j))
            return self.send(200, {"email": email, "history": history, "limit": PRO_CLIPS if email else GUEST_CLIPS})
        if m := re.fullmatch(r"/api/jobs/(\w+)", path):
            rows = sql("SELECT * FROM jobs WHERE id=? AND owner=?", m[1], s["owner"])
            if not rows:
                raise Fail("Not found.", 404)
            job = dict(rows[0])
            job["clips"] = json.loads(job["clips"] or "[]")
            return self.send(200, job)
        if m := re.fullmatch(r"/files/(\w+)/(clip_\d\d\.(?:mp4|jpg)|all_clips\.zip)", path):
            file = FILES / m[1] / m[2]
            if not sql("SELECT 1 FROM jobs WHERE id=? AND owner=?", m[1], s["owner"]) or not file.is_file():
                raise Fail("Not found.", 404)
            return self.send_file(file)
        raise Fail("Not found.", 404)

    def send_file(self, file):
        size = file.stat().st_size
        start, end, status = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start, end = int(m[1]), min(int(m[2] or end), end)
            else:
                start = max(size - int(m[2]), 0)
            if start > end:
                raise Fail("Bad range.", 416)
            status = 206
        self.send_response(status)
        kind = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".zip": "application/zip"}[file.suffix]
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(file, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left and (chunk := f.read(min(left, 1 << 20))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def save_video(self, video_id, owner, name, path):
        duration = probe(path)
        sql("INSERT INTO videos VALUES(?,?,?,?,?,?)", video_id, owner, name[:120], str(path), duration, time.time())
        self.send(200, {"id": video_id, "name": name[:120], "duration": duration})

    def route_post(self, path, s):
        if path in ("/api/register", "/api/login"):
            return self.auth(path, self.body_json())
        if path == "/api/logout":
            sql("DELETE FROM sessions WHERE token=?", s["token"])
            self.new_session(None, "g:" + secrets.token_hex(8))
            return self.send(200, {})
        if path in ("/api/upload", "/api/link"):
            video_id = secrets.token_hex(8)
            folder = FILES / video_id
            folder.mkdir()
            try:
                if path == "/api/link":
                    source, name = import_link(str(self.body_json().get("url", "")).strip(), folder)
                else:
                    size = int(self.headers.get("Content-Length") or 0)
                    if not 0 < size <= MAX_BYTES:
                        raise Fail(f"File must be under {MAX_BYTES >> 20} MB.", 413)
                    source = folder / "source.video"
                    name = urllib.parse.unquote(self.headers.get("X-Filename", "Upload"))
                    with open(source, "wb") as f:
                        while size:
                            chunk = self.rfile.read(min(size, 1 << 20))
                            if not chunk:
                                raise Fail("Upload was interrupted.")
                            f.write(chunk)
                            size -= len(chunk)
                return self.save_video(video_id, s["owner"], name, source)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
        if path == "/api/jobs":
            opts = self.body_json()
            rows = sql("SELECT * FROM videos WHERE id=? AND owner=?", str(opts.get("video")), s["owner"])
            if not rows:
                raise Fail("Add a video first.", 404)
            if sql("SELECT 1 FROM jobs WHERE owner=? AND status IN ('queued','running')", s["owner"]):
                raise Fail("Wait for your current clips to finish.", 429)
            pro = bool(s["user"])
            cues = parse_srt(str(opts.get("srt", ""))) if pro else []
            if pro and str(opts.get("srt", "")).strip() and not cues:
                raise Fail("I couldn't read that caption file. Use .srt format.")
            if opts.get("mode") == "times":
                plan(opts, rows[0]["duration"], rows[0]["path"], pro)  # report typos immediately
            job_id = secrets.token_hex(8)
            sql("INSERT INTO jobs VALUES(?,?,?,'queued',0,0,'[]',NULL,?)", job_id, s["owner"], rows[0]["id"], time.time())
            JOBS_Q.put((job_id, Path(rows[0]["path"]), opts, pro, cues))
            return self.send(200, {"id": job_id})
        raise Fail("Not found.", 404)

    def auth(self, path, data):
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        ip = self.client_address[0]
        recent = [t for t in ATTEMPTS.get(ip, []) if t > time.time() - 300]
        if len(recent) >= 15:
            raise Fail("Too many attempts. Wait 5 minutes.", 429)
        ATTEMPTS[ip] = recent + [time.time()]
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 200:
            raise Fail("Enter a valid email address.")
        if not 8 <= len(password) <= 200:
            raise Fail("Password needs at least 8 characters.")
        if path == "/api/register":
            salt = secrets.token_bytes(16)
            try:
                sql("INSERT INTO users(email,salt,hash) VALUES(?,?,?)", email, salt, password_hash(password, salt))
            except sqlite3.IntegrityError:
                raise Fail("That email already has an account. Sign in instead.")
        rows = sql("SELECT * FROM users WHERE email=?", email)
        if not rows or not hmac.compare_digest(rows[0]["hash"], password_hash(password, rows[0]["salt"])):
            raise Fail("Wrong email or password.", 401)
        old = self.session_owner()
        owner = f"u:{rows[0]['id']}"
        if old.startswith("g:"):  # keep the video and clips made before signing in
            for table in ("videos", "jobs"):
                sql(f"UPDATE {table} SET owner=? WHERE owner=?", owner, old)
        self.new_session(rows[0]["id"], owner)
        self.send(200, {"email": email})

    def session_owner(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        rows = sql("SELECT owner FROM sessions WHERE token=?", cookie["sid"].value if "sid" in cookie else "")
        return rows[0]["owner"] if rows else ""

def main():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is required. See README.md")
    init()
    threading.Thread(target=worker, daemon=True).start()
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    print(f"Stream Clip A running at http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()

if __name__ == "__main__":
    main()
