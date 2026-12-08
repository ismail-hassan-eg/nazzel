"""نزّل — a tiny, ad-free video downloader for phone browsers."""
import os
import re
import time
import uuid
import threading
import traceback
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, request, jsonify, send_file, send_from_directory, abort

APP_DIR = Path(__file__).resolve().parent
WORK = Path(os.environ.get("VDL_WORKDIR", "/tmp/vdl"))
WORK.mkdir(parents=True, exist_ok=True)

MAX_DURATION = 20 * 60           # seconds
MAX_FILESIZE = 200 * 1024 * 1024  # bytes
JOB_TTL = 45 * 60                # seconds
MAX_JOBS_PER_IP = 14             # per 10 minutes
MAX_HEIGHT = 1080

ALLOWED_HOSTS = (
    "youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com",
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "twitter.com", "x.com", "mobile.twitter.com", "t.co",
    "facebook.com", "fb.watch", "m.facebook.com", "web.facebook.com",
    "instagram.com", "instagr.am", "ddinstagram.com",
)

app = Flask(__name__, static_folder=None)

JOBS = {}
JOBS_LOCK = threading.Lock()
IP_HITS = {}
IP_LOCK = threading.Lock()


# ---------------------------------------------------------------- helpers

def host_ok(url: str) -> bool:
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def rate_ok(ip: str) -> bool:
    now = time.time()
    with IP_LOCK:
        hits = [t for t in IP_HITS.get(ip, []) if now - t < 600]
        if len(hits) >= MAX_JOBS_PER_IP:
            IP_HITS[ip] = hits
            return False
        hits.append(now)
        IP_HITS[ip] = hits
    return True


def human_error(msg: str):
    """Map yt-dlp errors to a short Arabic title + hint."""
    m = msg.lower()
    # YouTube refusing the server itself (bot check / rate limit)
    if ("sign in to confirm" in m or "not a bot" in m or "http error 429" in m
            or "too many requests" in m):
        return ("يوتيوب رافض التحميل من السيرفر",
                "يوتيوب بيمنع التحميل من عناوين الخوادم المجانية. جرّب رابط من تيك توك أو إكس أو فيسبوك أو إنستجرام.")
    if "not available in your" in m:
        return ("الفيديو محجوب جغرافيًا",
                "الفيديو مش متاح من مصر أو من سيرفرات الخدمة.")
    # Private, members-only, or anything the platform hides behind a login
    if ("login required" in m or "requires authentication" in m
            or "logged-in" in m or "logged in" in m or "private" in m
            or "cookies" in m or "checkpoint" in m
            or "rate-limit" in m or "rate limit" in m
            or "empty media response" in m):
        return ("الفيديو خاص أو مش متاح",
                "مش بنقدر نحمّل الفيديو ده هنا. جرّب فيديو عام بدله.")
    if "unsupported url" in m or "no suitable extractor" in m:
        return ("الرابط مش مدعوم",
                "المدعوم حاليًا: يوتيوب، تيك توك، إكس (تويتر)، فيسبوك، إنستجرام.")
    if ("video unavailable" in m or "has been removed" in m or "does not exist" in m
            or "cannot parse data" in m or "deleted" in m or "404" in m
            or "no video" in m or "unavailable" in m):
        return ("الفيديو مش متاح",
                "مش بنقدر نحمّله هنا: يمكن اتحذف، أو اتحجب، أو الرابط مش مظبوط.")
    if "max-filesize" in m or "larger than max" in m or "file is larger" in m:
        return ("الفيديو كبير أوي", "الحد الأقصى 200 ميجا. جرّب جودة أقل أو فيديو أقصر.")
    if "duration" in m and "long" in m:
        return ("الفيديو طويل أوي", "الحد الأقصى 20 دقيقة. جرّب فيديو أقصر.")
    if ("timed out" in m or "timeout" in m or "connection" in m or "network" in m
            or "unable to download" in m):
        return ("الاتصال بالمنصة فشل", "المنصة مبتردّش دلوقتي. جرّب تاني بعد شوية.")
    return ("مقدرناش نحمّل الفيديو", "جرّب تاني، ولو المشكلة كملت جرّب رابط تاني.")


def clean_name(title: str, fallback: str = "video") -> str:
    name = (title or "").strip()
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    return name[:90]


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 3,
        "fragment_retries": 3,
        "cachedir": False,
        "nocheckcertificate": False,
    }
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass
    return opts


def pick_format(height):
    h = int(height) if height else MAX_HEIGHT
    return (f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/"
            f"b[height<={h}][ext=mp4]/"
            f"bv*[height<={h}]+ba/"
            f"b[height<={h}]/b")


# ---------------------------------------------------------------- worker

def run_job(job_id: str, url: str, height):
    import yt_dlp
    from yt_dlp.utils import DownloadError

    job = JOBS[job_id]
    outdir = WORK / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    job["stage"] = "extracting"
    job["progress"] = 3

    def hook(d):
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
            if total:
                job["progress"] = max(job["progress"], min(94, int(got * 100 / total)))
            job["stage"] = "downloading"
        elif st == "finished":
            job["progress"] = max(job["progress"], 95)
            job["stage"] = "processing"

    def match_filter(info, *, incomplete=False):
        dur = info.get("duration")
        if dur and dur > MAX_DURATION:
            return "duration: الفيديو أطول من 20 دقيقة"
        return None

    opts = base_opts()
    opts.update({
        "outtmpl": str(outdir / "%(id)s.%(ext)s"),
        "format": pick_format(height),
        "merge_output_format": "mp4",
        "max_filesize": MAX_FILESIZE,
        "progress_hooks": [hook],
        "match_filter": match_filter,
        "trim_file_name": 90,
    })

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info and "entries" in info:
                entries = [e for e in info["entries"] if e]
                info = entries[0] if entries else info
            title = info.get("title") or info.get("description") or "video"
            duration = info.get("duration") or 0
            thumb = info.get("thumbnail")

        files = [p for p in outdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        mp4 = [p for p in files if p.suffix.lower() in (".mp4", ".m4v")]
        chosen = mp4 or files
        if not chosen:
            raise RuntimeError("no output file")
        path = max(chosen, key=lambda p: p.stat().st_size)
        size = path.stat().st_size
        if size > MAX_FILESIZE:
            path.unlink(missing_ok=True)
            raise RuntimeError("max-filesize: file is larger than max")

        job.update(
            state="done", progress=100, stage="done",
            file=str(path), size=size, duration=int(duration or 0),
            title=clean_name(title), filename=f"{clean_name(title)}.mp4",
            thumb=thumb, height=int(info.get("height") or 0),
        )
    except DownloadError as e:
        title_ar, hint_ar = human_error(str(e))
        job.update(state="error", error=title_ar, hint=hint_ar,
                   detail=str(e)[:600], stage="error")
    except Exception as e:  # noqa: BLE001
        title_ar, hint_ar = human_error(str(e))
        job.update(state="error", error=title_ar, hint=hint_ar,
                   detail=(str(e) + "\n" + traceback.format_exc())[:900], stage="error")
    finally:
        job["finished_at"] = time.time()


def sweeper():
    while True:
        time.sleep(120)
        now = time.time()
        dead = []
        with JOBS_LOCK:
            for jid, j in list(JOBS.items()):
                if now - j.get("created_at", now) > JOB_TTL:
                    dead.append(jid)
            for jid in dead:
                JOBS.pop(jid, None)
        for jid in dead:
            d = WORK / jid
            if d.exists():
                for p in d.rglob("*"):
                    try:
                        p.unlink()
                    except Exception:
                        pass
                try:
                    d.rmdir()
                except Exception:
                    pass


threading.Thread(target=sweeper, daemon=True).start()


# ---------------------------------------------------------------- routes

@app.get("/")
def index():
    return send_file(APP_DIR / "index.html", mimetype="text/html")


@app.get("/healthz")
def healthz():
    return jsonify(ok=True, version="1.1")


@app.post("/api/probe")
def api_probe():
    import yt_dlp

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify(error="حط رابط الفيديو الأول", hint=""), 400
    if not host_ok(url):
        return jsonify(error="الرابط مش مدعوم",
                       hint="المدعوم: يوتيوب، تيك توك، إكس (تويتر)، فيسبوك، إنستجرام."), 400
    ip = (request.headers.get("x-forwarded-for") or request.remote_addr or "?").split(",")[0].strip()
    if not rate_ok(ip):
        return jsonify(error="كترت الطلبات شوية", hint="استنى دقيقتين وجرّب تاني."), 429

    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
            if info and "entries" in info:
                entries = [e for e in info["entries"] if e]
                info = entries[0] if entries else info
    except Exception as e:  # noqa: BLE001
        title_ar, hint_ar = human_error(str(e))
        return jsonify(error=title_ar, hint=hint_ar, detail=str(e)[:400]), 200

    duration = int(info.get("duration") or 0)
    if duration > MAX_DURATION:
        return jsonify(error="الفيديو طويل أوي",
                       hint="الحد الأقصى 20 دقيقة. جرّب فيديو أقصر."), 200

    heights = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        vcodec = (f.get("vcodec") or "none")
        if h and vcodec != "none" and h <= MAX_HEIGHT:
            heights.add(int(h))
    # keep the largest few distinct steps
    hs = sorted(heights, reverse=True)
    steps, seen = [], set()
    for h in hs:
        band = h // 120
        if band in seen:
            continue
        seen.add(band)
        steps.append(h)
    steps = steps[:4]

    return jsonify(
        ok=True, title=clean_name(info.get("title") or "video"),
        duration=duration, thumb=info.get("thumbnail"),
        heights=steps, best=steps[0] if steps else MAX_HEIGHT,
        extractor=(info.get("extractor_key") or ""),
    )


@app.post("/api/fetch")
def api_fetch():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    height = data.get("height")
    if not url:
        return jsonify(error="حط رابط الفيديو الأول", hint=""), 400
    if not host_ok(url):
        return jsonify(error="الرابط مش مدعوم",
                       hint="المدعوم: يوتيوب، تيك توك، إكس (تويتر)، فيسبوك، إنستجرام."), 400
    ip = (request.headers.get("x-forwarded-for") or request.remote_addr or "?").split(",")[0].strip()
    if not rate_ok(ip):
        return jsonify(error="كترت الطلبات شوية", hint="استنى دقيقتين وجرّب تاني."), 429
    try:
        height = int(height) if height else None
    except Exception:
        height = None
    if height and height > MAX_HEIGHT:
        height = MAX_HEIGHT

    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "url": url, "state": "working", "stage": "extracting",
                     "progress": 1, "created_at": time.time()}
    threading.Thread(target=run_job, args=(jid, url, height), daemon=True).start()
    return jsonify(job_id=jid)


@app.get("/api/job/<jid>")
def api_job(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify(error="الطلب انتهى", hint="جرّب تحمّل الرابط تاني."), 404
    out = {k: job.get(k) for k in
           ("state", "stage", "progress", "title", "size", "duration", "thumb",
            "error", "hint", "height")}
    out["id"] = jid
    return jsonify(out)


@app.get("/api/file/<jid>")
def api_file(jid):
    job = JOBS.get(jid)
    if not job or job.get("state") != "done" or not job.get("file"):
        abort(404)
    path = Path(job["file"])
    if not path.exists():
        abort(404)
    return send_file(path, mimetype="video/mp4", as_attachment=True,
                     download_name=job.get("filename") or "video.mp4",
                     conditional=True)


FONTS_DIR = APP_DIR / "fonts"


@app.get("/fonts.css")
def fonts_css():
    return send_file(APP_DIR / "fonts.css", mimetype="text/css", max_age=86400)


@app.get("/fonts/<path:name>")
def font_file(name):
    return send_from_directory(FONTS_DIR, name, mimetype="font/woff2",
                               max_age=31536000)


APK_FILE = APP_DIR / "nazzel.apk"


@app.get("/nazzel.apk")
def android_apk():
    if not APK_FILE.exists():
        abort(404)
    return send_file(APK_FILE,
                     mimetype="application/vnd.android.package-archive",
                     as_attachment=True, download_name="nazzel.apk",
                     conditional=True)


@app.errorhandler(404)
def nf(_e):
    return jsonify(error="مش موجود", hint=""), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), threaded=True)
