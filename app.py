"""موقع تحميل فيديوهات صغير: Flask + yt-dlp، جاهز لـ Render المجاني."""
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

import yt_dlp
from flask import Flask, Response, jsonify, request, send_file

app = Flask(__name__)

JOBS_DIR = Path(tempfile.gettempdir()) / "vd_jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

JOB_TTL = 45 * 60           # نمسح الملفات بعد 45 دقيقة
MAX_FILE_MB = 300           # أقصى حجم للفيديو
MAX_JOBS_RUNNING = 2        # عدد التحميلات في نفس الوقت
MAX_DURATION = 60 * 60      # ساعة كحد أقصى

# أعلى جودة لحد 1080، وبعدها نفضّل h264 لأنه بيلعب على أي جهاز
FORMAT = "bv*+ba/b"
FORMAT_SORT = ["vcodec:h264", "res:1080", "ext:mp4:m4a"]

JOBS = {}
LOCK = threading.Lock()


def find_ffmpeg():
    override = os.environ.get("FFMPEG_PATH", "").strip()
    if override and Path(override).exists():
        return override
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()

# اختياري: كوكيز من متغير بيئة لو عايز تحمّل من مواقع بتطلب دخول
COOKIES_TXT = os.environ.get("YTDLP_COOKIES", "").strip()
COOKIE_FILE = None
if COOKIES_TXT:
    COOKIE_FILE = JOBS_DIR / "cookies.txt"
    COOKIE_FILE.write_text(COOKIES_TXT + "\n", encoding="utf-8")


def arabic_error(raw):
    m = (raw or "").lower()
    if "max-filesize" in m or "larger than" in m or "file is larger" in m:
        return "الفيديو كبير أوي (أكتر من %d ميجا). جرّب فيديو أقصر." % MAX_FILE_MB
    if ("sign in" in m or "log in" in m or "login" in m or "cookies" in m
            or "authentication" in m or "not a bot" in m or "logged-in" in m):
        return ("الموقع ده طالب تسجيل دخول عشان يفتح الفيديو. الموقع بيحمّل "
                "من غير حساب، فالفيديو ده مش هينفع من هنا.")
    if "private" in m or "unavailable" in m or "removed" in m or "not found" in m or "404" in m:
        return "الفيديو مش موجود أو اتحذف أو خاص."
    if "unsupported url" in m or "no video" in m or "is not a valid url" in m:
        return "اللينك ده مش لينك فيديو، أو الموقع مش مدعوم."
    if "geo" in m or "not available in your country" in m:
        return "الفيديو مش متاح من مكان السيرفر."
    if "timed out" in m or "timeout" in m or "connection" in m or "unable to download" in m:
        return "الموقع خد وقت طويل ومردش. جرّب تاني بعد شويه."
    if "longer than" in m:
        return "الفيديو أطول من ساعة. جرّب فيديو أقصر."
    return "حصلت مشكلة وأنا بنزّل الفيديو. جرّب لينك تاني."


def safe_name(title, fallback="video"):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title or "").strip()
    name = re.sub(r"\s+", " ", name)[:80].strip(" .")
    return name or fallback


def cleanup():
    now = time.time()
    with LOCK:
        for jid, job in list(JOBS.items()):
            if job["status"] in ("done", "error") and now - job.get("finished", now) > JOB_TTL:
                JOBS.pop(jid, None)
                shutil.rmtree(JOBS_DIR / jid, ignore_errors=True)
        for folder in JOBS_DIR.iterdir():
            if folder.is_dir() and folder.name not in JOBS:
                if now - folder.stat().st_mtime > JOB_TTL:
                    shutil.rmtree(folder, ignore_errors=True)


def run_job(job_id, url):
    job = JOBS[job_id]
    outdir = JOBS_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
            if total:
                job["percent"] = max(2, min(94, int(got * 100 / total)))
            if not job.get("title") and d.get("filename"):
                job["title"] = safe_name(Path(d["filename"]).stem)
        elif d.get("status") == "finished":
            job["percent"] = 95

    opts = {
        "outtmpl": str(outdir / "%(id)s.%(ext)s"),
        "format": FORMAT,
        "merge_output_format": "mp4",
        "format_sort": FORMAT_SORT,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "socket_timeout": 30,
        "retries": 3,
        "max_filesize": MAX_FILE_MB * 1024 * 1024,
        "concurrent_fragment_downloads": 4,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if COOKIE_FILE:
        opts["cookiefile"] = str(COOKIE_FILE)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    raise yt_dlp.utils.DownloadError("empty playlist")
                info = entries[0]
            job["title"] = safe_name(info.get("title"))
            duration = info.get("duration") or 0
            if duration and duration > MAX_DURATION:
                raise yt_dlp.utils.DownloadError("Video is longer than 1 hour")
            job["percent"] = 3
            ydl.download([url])

        files = [p for p in outdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            raise yt_dlp.utils.DownloadError("no output file")
        video = max(files, key=lambda p: p.stat().st_size)
        job["file"] = str(video)
        job["filename"] = safe_name(job.get("title")) + ".mp4"
        job["percent"] = 100
        job["status"] = "done"
        job["finished"] = time.time()
    except Exception as exc:  # noqa: BLE001 - نعرض رسالة عربية للزائر
        job["status"] = "error"
        job["error"] = arabic_error(str(exc))
        job["debug"] = str(exc)[:500]
        job["finished"] = time.time()
        shutil.rmtree(outdir, ignore_errors=True)


PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1020">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>حمّل فيديو</title>
<style>
  :root{
    --bg:#0b1020; --card:#151c33; --line:#26304d;
    --text:#f2f5ff; --muted:#9aa6c7; --accent:#22c55e; --accent2:#16a34a;
    --err:#ff6b6b;
  }
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;padding:0}
  body{
    background:radial-gradient(120% 80% at 50% 0%, #1a2444 0%, var(--bg) 60%);
    color:var(--text); min-height:100vh;
    font-family:-apple-system,BlinkMacSystemFont,"SF Arabic","Segoe UI",Tahoma,Arial,sans-serif;
    padding:calc(env(safe-area-inset-top) + 22px) 18px calc(env(safe-area-inset-bottom) + 22px);
  }
  .wrap{max-width:520px;margin:0 auto}
  h1{font-size:26px;margin:0 0 8px;letter-spacing:-.3px}
  .sub{color:var(--muted);font-size:15px;line-height:1.7;margin:0 0 22px}
  form{display:flex;flex-direction:column;gap:12px}
  input[type=url]{
    width:100%;padding:16px 14px;border-radius:14px;border:1px solid var(--line);
    background:var(--card);color:var(--text);font-size:16px;outline:none;
  }
  input[type=url]:focus{border-color:#3b82f6}
  input::placeholder{color:#5b6890}
  button{
    width:100%;padding:17px;border:0;border-radius:14px;font-size:17px;font-weight:700;
    color:#04140a;background:linear-gradient(180deg,var(--accent),var(--accent2));
    font-family:inherit;
  }
  button:disabled{opacity:.55}
  button:active{transform:scale(.99)}
  .status{margin-top:20px}
  .bar{height:10px;border-radius:99px;background:#1e2740;overflow:hidden}
  .bar i{display:block;height:100%;width:2%;background:linear-gradient(90deg,var(--accent),#4ade80);transition:width .4s ease}
  .status p{margin:10px 0 0;font-size:14px;color:var(--muted);line-height:1.6;word-break:break-word}
  .result{margin-top:20px;display:flex;flex-direction:column;gap:12px}
  video{width:100%;border-radius:14px;background:#000;max-height:52vh}
  .dl{
    display:block;text-align:center;text-decoration:none;padding:17px;border-radius:14px;
    background:#2563eb;color:#fff;font-weight:700;font-size:17px;
  }
  .dl:active{background:#1d4ed8}
  .hint{font-size:13px;color:var(--muted);line-height:1.7;margin:0}
  .err{
    margin-top:18px;padding:14px 16px;border-radius:14px;font-size:15px;line-height:1.7;
    background:rgba(255,107,107,.1);border:1px solid rgba(255,107,107,.35);color:#ffd7d7;
  }
  .foot{margin-top:28px;font-size:12.5px;color:#6b7899;line-height:1.8;text-align:center}
  [hidden]{display:none !important}
</style>
</head>
<body>
<main class="wrap">
  <h1>حمّل الفيديو</h1>
  <p class="sub">الصق لينك الفيديو من تيك توك أو فيسبوك أو يوتيوب، ودوس «حمّل». من غير تسجيل دخول ومن غير برامج.</p>

  <form id="form">
    <input id="url" type="url" inputmode="url" dir="ltr" placeholder="https://..." autocomplete="off" autocapitalize="off" spellcheck="false" required>
    <button id="go" type="submit">حمّل</button>
  </form>

  <div id="status" class="status" hidden>
    <div class="bar"><i id="fill"></i></div>
    <p id="statusText">بستلم اللينك...</p>
  </div>

  <div id="result" class="result" hidden>
    <video id="video" controls playsinline preload="metadata"></video>
    <a id="dl" class="dl" download href="#">نزّل الملف على الآيفون</a>
    <p class="hint">لو الفيديو فتح بدل ما ينزل: دوس على زر المشاركة فوق في سفاري واختار «حفظ في الملفات».</p>
  </div>

  <div id="err" class="err" hidden></div>

  <p class="foot">مجاني وبدون حساب. الفيديوهات اللي محتاجة تسجيل دخول (فيسبوك خاص، انستجرام، حساب خاص) مش هتشتغل.</p>
</main>

<script>
(function () {
  var form = document.getElementById('form');
  var urlInput = document.getElementById('url');
  var go = document.getElementById('go');
  var statusBox = document.getElementById('status');
  var statusText = document.getElementById('statusText');
  var fill = document.getElementById('fill');
  var result = document.getElementById('result');
  var video = document.getElementById('video');
  var dl = document.getElementById('dl');
  var err = document.getElementById('err');
  var timer = null;

  function showError(msg) {
    clearTimeout(timer);
    statusBox.hidden = true;
    err.textContent = msg;
    err.hidden = false;
    go.disabled = false;
  }

  function poll(id) {
    fetch('/api/job/' + id).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, body: j }; });
    }).then(function (res) {
      var j = res.body;
      if (!res.ok) { showError(j.error || 'حصلت مشكلة.'); return; }
      if (j.status === 'running') {
        fill.style.width = (j.percent || 2) + '%';
        statusText.textContent = j.title ? ('بنزّل: ' + j.title) : 'بنجهز الفيديو...';
        timer = setTimeout(function () { poll(id); }, 1500);
        return;
      }
      if (j.status === 'done') {
        fill.style.width = '100%';
        statusBox.hidden = true;
        video.src = '/view/' + id;
        dl.href = '/download/' + id;
        dl.setAttribute('download', j.filename || 'video.mp4');
        result.hidden = false;
        go.disabled = false;
        result.scrollIntoView({ behavior: 'smooth', block: 'center' });
        return;
      }
      showError(j.error || 'حصلت مشكلة.');
    }).catch(function () {
      showError('النت فصل. جرّب تاني.');
    });
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var value = urlInput.value.trim();
    if (!value) return;
    clearTimeout(timer);
    err.hidden = true;
    result.hidden = true;
    video.removeAttribute('src');
    statusBox.hidden = false;
    fill.style.width = '2%';
    statusText.textContent = 'بستلم اللينك...';
    go.disabled = true;

    fetch('/api/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: value })
    }).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, body: j }; });
    }).then(function (res) {
      if (!res.ok) { showError(res.body.error || 'حصلت مشكلة.'); return; }
      poll(res.body.job_id);
    }).catch(function () {
      showError('مش قادر أوصل للسيرفر. جرّب تاني.');
    });
  });
})();
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html; charset=utf-8")


@app.post("/api/download")
def api_download():
    cleanup()
    data = request.get_json(silent=True) or request.form or {}
    raw = (data.get("url") or "").strip()
    match = re.search(r"https?://\S+", raw)
    if not match:
        return jsonify(error="الصق لينك الفيديو الأول."), 400
    url = match.group(0).rstrip(".,)\"'")
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", url):
        return jsonify(error="اللينك مش صحيح. اتأكد إنه بيبدأ بـ http."), 400

    with LOCK:
        running = sum(1 for j in JOBS.values() if j["status"] == "running")
        if running >= MAX_JOBS_RUNNING:
            return jsonify(error="في تحميلين شغالين دلوقتي. استنى دقيقة وجرّب تاني."), 429
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {
            "status": "running",
            "percent": 2,
            "title": "",
            "created": time.time(),
            "url": url,
        }
    threading.Thread(target=run_job, args=(job_id, url), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/job/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="التحميل ده خلص أو مش موجود. جرّب من الأول."), 404
    return jsonify(
        status=job["status"],
        percent=job.get("percent", 0),
        title=job.get("title", ""),
        filename=job.get("filename", ""),
        error=job.get("error", ""),
    )


@app.get("/view/<job_id>")
def view(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done":
        return "الملف مش موجود", 404
    return send_file(job["file"], mimetype="video/mp4", conditional=True)


@app.get("/download/<job_id>")
def download(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done":
        return "الملف مش موجود", 404
    return send_file(
        job["file"],
        mimetype="video/mp4",
        as_attachment=True,
        download_name=job.get("filename") or "video.mp4",
        conditional=True,
    )


@app.get("/healthz")
def healthz():
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
