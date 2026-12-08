import os
import re
import shutil
import subprocess
import tempfile
import threading

import yt_dlp
from yt_dlp.utils import download_range_func
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="A.G Saver")
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"], expose_headers=["Content-Disposition"], allow_credentials=False)
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")

YT_COMMON = {"js_runtimes": {"node": {}}, "remote_components": ["ejs:github"]}

DOWNLOAD_DIR = tempfile.mkdtemp(prefix="rayadl-")

QUALITY_PRESETS = [
    {"id": "1080p", "label": "1080p Full HD", "format": "bv*[height<=1080]+ba/b[height<=1080]/bv*[height<=1080]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "720p",  "label": "720p HD",       "format": "bv*[height<=720]+ba/b[height<=720]/bv*[height<=720]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "480p",  "label": "480p",          "format": "bv*[height<=480]+ba/b[height<=480]/bv*[height<=480]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "360p",  "label": "360p",          "format": "bv*[height<=360]+ba/b[height<=360]/bv*[height<=360]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "240p",  "label": "240p",          "format": "bv*[height<=240]+ba/b[height<=240]/bv*[height<=240]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "144p",  "label": "144p (smallest)", "format": "bv*[height<=144]+ba/b[height<=144]/bv*[height<=144]/bv*+ba/b/best", "ext": "mp4"},
    {"id": "audio", "label": "Audio only (MP3)", "format": "ba/b/bv*/best", "ext": "mp3"},
]
PRESET_BY_ID = {p["id"]: p for p in QUALITY_PRESETS}
PRESET_HEIGHT = {"1080p": 1080, "720p": 720, "480p": 480, "360p": 360, "240p": 240, "144p": 144}
# target video bitrate (bits/s) when we have to shrink a single-file source ourselves
SHRINK_VBR = {1080: 2500000, 720: 1400000, 480: 700000, 360: 450000, 240: 250000, 144: 120000}
SHRINK_ABR = 64000
ENABLE_SHRINK = False  # free Render CPU too slow

TIME_RE = re.compile(r"^\s*(\d{1,3}:)?\d{1,2}(:\d{1,2})?(\.\d+)?\s*$")


def parse_time_to_seconds(value: str):
    """Accept 'ss', 'mm:ss' or 'hh:mm:ss'; return float seconds or None."""
    if not value or not TIME_RE.match(value):
        return None
    parts = [float(p) for p in value.strip().split(":")]
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]+', " ", name).strip()
    return (name[:120] or "video")


CLIENT_SETS = [None, ["tv"], ["web_safari"], ["mweb"], ["tv_embedded"], ["web_embedded"]]


class MsgLogger:
    def __init__(self):
        self.msgs = []

    def debug(self, m):
        pass

    def info(self, m):
        pass

    def warning(self, m):
        self.msgs.append(str(m))

    def error(self, m):
        self.msgs.append(str(m))


def is_format_problem(e):
    t = str(e).lower()
    return "format is not available" in t or "no video formats" in t


def diagnose(base_opts):
    """One short line per client: how many real formats, and the first warning. No secrets."""
    out = []
    for clients in CLIENT_SETS:
        opts = {k: v for k, v in base_opts.items() if k != "_url"}
        lg = MsgLogger()
        opts["logger"] = lg
        opts["ignore_no_formats_error"] = True
        opts["skip_download"] = True
        opts.pop("format", None)
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        name = ",".join(clients) if clients else "default"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                meta = ydl.extract_info(base_opts["_url"], download=False)
            fm = (meta or {}).get("formats") or []
            real = [f for f in fm if f.get("ext") != "mhtml" and f.get("protocol") != "mhtml"]
            res = "%d formats, %d playable" % (len(fm), len(real))
        except Exception as e:
            res = "err " + re.sub(r"\s+", " ", str(e))[:60]
        ws = [m for m in lg.msgs if "Deprecated" not in m]
        warn = re.sub(r"\s+", " ", (ws[0] if ws else ""))[:110]
        out.append("%s=%s%s" % (name, res, (" /" + warn) if warn else ""))
    return " ; ".join(out)


def run_with_clients(base_opts, work, url="", cookie_note=""):
    last = None
    for clients in CLIENT_SETS:
        opts = {k: v for k, v in base_opts.items() if k != "_url"}
        opts["logger"] = MsgLogger()
        opts.pop("quiet", None)
        opts.pop("no_warnings", None)
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return work(ydl)
        except Exception as e:
            last = e
            if not is_format_problem(e):
                raise
    dbg = dict(base_opts)
    dbg["_url"] = url
    try:
        d = diagnose(dbg)
    except Exception as e2:
        d = "diag failed"
    raise RuntimeError("YouTube gave no downloadable formats. " + cookie_note + " Clients: " + d)


def cookie_summary(text):
    names = set()
    n = 0
    for ln in (text or "").splitlines():
        parts = ln.split("\t")
        if len(parts) == 7:
            n += 1
            names.add(parts[5])
    keys = [k for k in ("SID", "SAPISID", "__Secure-3PSID", "LOGIN_INFO", "VISITOR_INFO1_LIVE") if k in names]
    return "cookies: %d, has %s." % (n, ",".join(keys) or "no login keys")


YT_RE = re.compile(r"^https?://(?:[\w-]+\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/", re.I)


def refuse_youtube(url):
    if YT_RE.match((url or "").strip()):
        raise HTTPException(400, "YouTube links are opened through SSYouTube or Yt5s. Use the buttons on the page.")


def fmt_size(f, duration):
    n = f.get("filesize") or f.get("filesize_approx")
    if not n and f.get("tbr") and duration:
        n = f["tbr"] * 1000 / 8 * duration
    return n


def compute_options(ydl, meta):
    """Honest quality list: only choices the source really offers, with estimated sizes."""
    formats = meta.get("formats") or []
    duration = meta.get("duration")
    groups = []  # [signature, first_preset, height, size]
    seen = {}
    for pr in QUALITY_PRESETS:
        if pr["id"] == "audio":
            continue
        try:
            sel = ydl.build_format_selector(pr["format"])
            picked = list(sel({"formats": formats, "incomplete_formats": [f for f in formats if f.get("vcodec") == "none" or f.get("acodec") == "none"]}))
        except Exception:
            picked = []
        if not picked:
            continue
        parts = picked[0].get("requested_formats") or [picked[0]]
        sig = tuple(str(x.get("format_id")) for x in parts)
        if sig in seen:
            continue
        sizes = [fmt_size(x, duration) for x in parts]
        size = int(sum(sizes)) if sizes and all(sizes) else None
        h = max([x.get("height") or 0 for x in parts] or [0])
        seen[sig] = True
        groups.append([sig, pr, h, size])
    if not groups:
        n = meta.get("filesize") or meta.get("filesize_approx") or head_size(meta.get("url") or meta.get("webpage_url"))
        groups = [[("x",), QUALITY_PRESETS[1], 0, int(n) if n else None]]
    if len(groups) == 1 and groups[0][3] is None:
        n = meta.get("filesize") or meta.get("filesize_approx") or head_size(meta.get("url") or meta.get("webpage_url"))
        if n:
            groups[0][3] = int(n)
    groups.sort(key=lambda g: -(g[2] or 0))
    options = []
    if len(groups) == 1:
        sig, pr, h, size = groups[0]
        label = "Original quality" + (" (%dp)" % h if h else "")
        options.append({"id": pr["id"], "label": label, "size": size})
    else:
        for sig, pr, h, size in groups:
            label = ("%dp" % h) if h else pr["label"]
            options.append({"id": pr["id"], "label": label, "size": size})
    if ENABLE_SHRINK and len(groups) == 1 and groups[0][2] and duration:
        H, osize = groups[0][2], groups[0][3]
        for pid, ph in PRESET_HEIGHT.items():
            if ph < H * 0.95 and ph <= 720:
                est = int((SHRINK_VBR[ph] + SHRINK_ABR) * duration / 8)
                if osize:
                    est = min(est, int(osize * 0.95))
                options.append({"id": pid, "label": "%dp (smaller, converted)" % ph, "size": est})
    if duration:
        options.append({"id": "audio", "label": "Audio only (MP3)", "size": int(duration * 192000 / 8)})
    else:
        options.append({"id": "audio", "label": "Audio only (MP3)", "size": None})
    return options


def probe_height(path):
    import subprocess
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out.split(",")[0]) if out else 0
    except Exception:
        return 0


def shrink_video(path, height):
    """Re-encode to at most `height` px tall. Returns new path (or the old one if it fails)."""
    import subprocess
    vbr = SHRINK_VBR.get(height, 450000)
    out = os.path.splitext(path)[0] + ".s%d.mp4" % height
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-vf", "scale=-2:%d" % height,
           "-c:v", "libx264", "-preset", "veryfast", "-b:v", str(vbr), "-maxrate", str(int(vbr * 1.3)), "-bufsize", str(vbr * 2),
           "-c:a", "aac", "-b:a", str(SHRINK_ABR), "-movflags", "+faststart", out]
    try:
        subprocess.run(cmd, check=True, timeout=1500)
        os.remove(path)
        return out
    except Exception:
        try:
            os.remove(out)
        except OSError:
            pass
        return path


def head_size(url):
    try:
        import urllib.request
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            n = r.headers.get("Content-Length")
            return int(n) if n and n.isdigit() else None
    except Exception:
        return None


class InfoRequest(BaseModel):
    url: str
    cookies: str = ""


class DownloadRequest(BaseModel):
    url: str
    quality: str = "720p"
    start: str = ""
    end: str = ""
    cookies: str = ""


def write_cookie_file(text: str):
    """Write the caller's cookies to a private temp file for ONE request.
    Returns the path or None. The caller must delete it afterwards. Never logged, never kept."""
    text = (text or "").strip()
    if not text or len(text) > 200000:
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for ln in text.splitlines():
        if len(ln.split("\t")) == 7:
            lines.append(ln.strip("\r"))
    if len(lines) < 2:
        return None
    fd, path = tempfile.mkstemp(prefix="ck-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    return path


def drop_file(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


@app.get("/", response_class=HTMLResponse)
def index():
    html_path = os.path.join(os.path.dirname(__file__), "static", "index.html")
    with open(html_path, encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/api/health")
def health():
    return {"status": "ok", "ytdlp": yt_dlp.version.__version__}


@app.get("/api/qualities")
def qualities():
    return {"qualities": [{"id": p["id"], "label": p["label"]} for p in QUALITY_PRESETS]}


@app.post("/api/info")
def info(req: InfoRequest):
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(400, "Please paste a video link.")
    refuse_youtube(url)
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True, **YT_COMMON}
    ckpath = write_cookie_file(req.cookies)
    if ckpath:
        opts["cookiefile"] = ckpath
    holder = {}

    def work(ydl):
        m = ydl.extract_info(url, download=False)
        try:
            holder["options"] = compute_options(ydl, m) if m else []
        except Exception:
            holder["options"] = []
        return m

    try:
        meta = run_with_clients(opts, work, url, cookie_summary(req.cookies))
    except Exception as e:
        detail = re.sub(r"\s+", " ", str(e))[:900]
        raise HTTPException(400, "Could not read this link. " + detail)
    finally:
        drop_file(ckpath)
    if not meta:
        raise HTTPException(400, "No video found at this link.")
    duration = meta.get("duration")
    return {
        "title": meta.get("title") or "video",
        "thumbnail": meta.get("thumbnail"),
        "uploader": meta.get("uploader") or meta.get("channel"),
        "duration": duration,
        "duration_text": ("%d:%02d" % (duration // 60, duration % 60)) if duration else None,
        "webpage_url": meta.get("webpage_url") or url,
        "options": holder.get("options", []),
    }


@app.get("/api/download")
def download_get(url: str, quality: str = "720p", start: str = "", end: str = ""):
    return do_download(url, quality, start, end, "")


@app.post("/api/download")
def download_post(req: DownloadRequest):
    return do_download(req.url, req.quality, req.start, req.end, req.cookies)


def do_download(url, quality, start, end, cookies):
    url = (url or "").strip()
    preset = PRESET_BY_ID.get(quality, PRESET_BY_ID["720p"])
    if not url:
        raise HTTPException(400, "Missing video link.")
    refuse_youtube(url)
    start_s = parse_time_to_seconds(start)
    end_s = parse_time_to_seconds(end)
    if (start and start_s is None) or (end and end_s is None):
        raise HTTPException(400, "From/to must look like 90, 1:30 or 00:01:30.")
    if start_s is not None and end_s is not None and end_s <= start_s:
        raise HTTPException(400, "The 'to' time must be after the 'from' time.")

    workdir = tempfile.mkdtemp(dir=DOWNLOAD_DIR)
    outtmpl = os.path.join(workdir, "%(title).100s.%(ext)s")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        **YT_COMMON,
        "format": preset["format"],
        "outtmpl": outtmpl,
        "restrictfilenames": False,
    }
    if preset["ext"] == "mp3":
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        opts["merge_output_format"] = "mp4"
    ckpath = write_cookie_file(cookies)
    if ckpath:
        opts["cookiefile"] = ckpath
    try:
        run_with_clients(opts, lambda ydl: ydl.download([url]), url, cookie_summary(cookies))
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        detail = re.sub(r"\s+", " ", str(e))[:900]
        raise HTTPException(400, "Download failed. " + detail)
    finally:
        drop_file(ckpath)

    files = [f for f in os.listdir(workdir) if os.path.isfile(os.path.join(workdir, f))]
    if not files:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(500, "Nothing was produced. Please try another quality.")
    filename = files[0]
    path = os.path.join(workdir, filename)
    if start_s is not None or end_s is not None:
        base, ext = os.path.splitext(path)
        cut = base + ".cut" + ext
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if start_s:
            cmd += ["-ss", "%.3f" % start_s]
        cmd += ["-i", path]
        if end_s is not None:
            cmd += ["-t", "%.3f" % (end_s - (start_s or 0))]
        cmd += ["-c", "copy", "-movflags", "+faststart", "-avoid_negative_ts", "make_zero", cut]
        try:
            subprocess.run(cmd, check=True, timeout=240, capture_output=True)
            if os.path.getsize(cut) < 2048:
                raise RuntimeError("empty cut")
            os.remove(path)
            os.rename(cut, path)
        except Exception as e:
            shutil.rmtree(workdir, ignore_errors=True)
            raise HTTPException(400, "Could not cut that part. Try other times, or download the whole video.")
    target_h = PRESET_HEIGHT.get(preset["id"])
    if ENABLE_SHRINK and target_h and target_h <= 720 and preset["ext"] == "mp4":
        ph = probe_height(path)
        if ph and ph > target_h * 1.05:
            newp = shrink_video(path, target_h)
            if newp != path:
                path = newp
                filename = os.path.basename(newp)
    download_name = safe_filename(os.path.splitext(filename)[0]) + os.path.splitext(filename)[1]

    def cleanup():
        shutil.rmtree(workdir, ignore_errors=True)

    response = FileResponse(path, filename=download_name, media_type="application/octet-stream")
    threading.Thread(target=_cleanup_after_send, args=(workdir,), daemon=True).start()
    return response


def _cleanup_after_send(workdir, delay=600):
    import time
    time.sleep(delay)
    shutil.rmtree(workdir, ignore_errors=True)


@app.exception_handler(HTTPException)
def http_exc_handler(request, exc):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
