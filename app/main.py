import os, json, uuid, asyncio, signal, shutil
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

DATA = Path(os.getenv("DATA_DIR", "/data"))
LOGOS, OUTPUT, LOGS = DATA / "logos", DATA / "output", DATA / "logs"
for p in (LOGOS, OUTPUT, LOGS):
    p.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA / "channels.json"

app = FastAPI(title="7SEEN Restreamer", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
processes = {}  # channel_id -> asyncio Process

def authorize(token: Optional[str]):
    if ADMIN_TOKEN and token != ADMIN_TOKEN:
        raise HTTPException(401, "رمز الإدارة غير صحيح")

def load_channels():
    if not DB_FILE.exists():
        return []
    try:
        data = json.loads(DB_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []

def save_channels(channels):
    tmp = DB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(channels, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DB_FILE)

def get_channel(cid):
    channel = next((c for c in load_channels() if c["id"] == cid), None)
    if not channel:
        raise HTTPException(404, "القناة غير موجودة")
    return channel

def safe_url(value: str, label: str):
    value = (value or "").strip()
    allowed = ("http://", "https://", "rtmp://", "rtmps://", "rtsp://",
               "rtsps://", "srt://", "udp://", "tcp://", "rtp://")
    if not value.lower().startswith(allowed):
        raise HTTPException(400, f"بروتوكول {label} غير مدعوم")
    if any(c in value for c in ("\n", "\r", "\x00", " ")):
        raise HTTPException(400, f"رابط {label} غير صالح")
    return value

def clean_header(name, value):
    name, value = name.strip(), value.strip()
    if not name or any(c in name for c in ("\r", "\n", ":")):
        raise HTTPException(400, "اسم HTTP Header غير صالح")
    if any(c in value for c in ("\r", "\n", "\x00")):
        raise HTTPException(400, "قيمة HTTP Header غير صالحة")
    return name, value

def build_headers(ua, referer, origin, custom):
    pairs = []
    for k, v in (("User-Agent", ua), ("Referer", referer), ("Origin", origin)):
        if v.strip():
            pairs.append(clean_header(k, v))
    for line in custom.splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            raise HTTPException(400, "صيغة الهيدر يجب أن تكون Name: Value")
        pairs.append(clean_header(*line.split(":", 1)))
    if len(pairs) > 40 or sum(len(k) + len(v) for k, v in pairs) > 8192:
        raise HTTPException(400, "حجم أو عدد Headers أكبر من المسموح")
    return "".join(f"{k}: {v}\r\n" for k, v in pairs)

def process_alive(cid):
    p = processes.get(cid)
    return p is not None and p.returncode is None

async def stop_process(cid):
    p = processes.get(cid)
    if p and p.returncode is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            await asyncio.wait_for(p.wait(), timeout=7)
        except Exception:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    processes.pop(cid, None)

def build_ffmpeg(channel):
    source = channel["source"]
    destination = channel["destination"]
    headers = build_headers(channel.get("user_agent",""), channel.get("referer",""),
                            channel.get("origin",""), channel.get("custom_headers",""))
    is_http = source.lower().startswith(("http://", "https://"))
    if headers and not is_http:
        raise HTTPException(400, "HTTP Headers تعمل مع مصادر HTTP(S) مثل HLS وDASH فقط")
    logo_files = list(LOGOS.glob("watermark.*"))
    if not logo_files:
        raise HTTPException(400, "ارفع شعار العلامة المائية أولاً")
    logo = logo_files[0]
    pct = max(2, min(float(channel.get("logo_percent", 15)), 60)) / 100
    opacity = max(.05, min(float(channel.get("opacity", .85)), 1))
    margin = max(0, min(int(channel.get("margin", 24)), 500))
    pos = channel.get("position", "br")
    if pos == "tl": x,y = str(margin),str(margin)
    elif pos == "tr": x,y = f"W-w-{margin}",str(margin)
    elif pos == "bl": x,y = str(margin),f"H-h-{margin}"
    elif pos == "center": x,y = "(W-w)/2","(H-h)/2"
    else: x,y = f"W-w-{margin}",f"H-h-{margin}"

    # scale2ref scales the logo proportionally to the actual source frame width.
    filt = (
        f"[1:v][0:v]scale2ref=w=main_w*{pct}:h=-1[wm0][base];"
        f"[wm0]format=rgba,colorchannelmixer=aa={opacity}[wm];"
        f"[base][wm]overlay={x}:{y}:format=auto[v]"
    )
    cmd = ["ffmpeg","-hide_banner","-loglevel","warning","-nostdin"]
    if headers:
        cmd += ["-headers", headers]
    if channel.get("user_agent","").strip():
        cmd += ["-user_agent", channel["user_agent"].strip()]
    if channel.get("referer","").strip():
        cmd += ["-referer", channel["referer"].strip()]
    if source.lower().startswith(("rtsp://","rtsps://")):
        cmd += ["-rtsp_transport","tcp"]
    cmd += ["-i",source,"-loop","1","-i",str(logo),
            "-filter_complex",filt,"-map","[v]","-map","0:a?",
            "-c:v","libx264","-preset","ultrafast","-tune","zerolatency",
            "-pix_fmt","yuv420p","-g","50","-sc_threshold","0",
            "-c:a","aac","-b:a","128k","-ar","44100"]
    if destination.lower().startswith(("rtmp://","rtmps://")):
        cmd += ["-f","flv"]
    elif destination.lower().startswith(("srt://","udp://","tcp://","rtp://")):
        cmd += ["-f","mpegts"]
    else:
        raise HTTPException(400, "حالياً وجهة الإخراج المدعومة RTMP(S) أو SRT/UDP/TCP/RTP")
    cmd += [destination]
    return cmd

async def start_process(channel):
    cid = channel["id"]
    await stop_process(cid)
    cmd = build_ffmpeg(channel)
    log = open(LOGS / f"{cid}.log", "ab", buffering=0)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=log, start_new_session=True
        )
    except Exception as e:
        log.close()
        raise HTTPException(500, f"تعذر تشغيل FFmpeg: {e}")
    processes[cid] = proc
    return proc

@app.get("/", response_class=HTMLResponse)
def home():
    return Path("app/static/index.html").read_text(encoding="utf-8")

@app.get("/health")
def health():
    return {"status":"ok","ffmpeg":shutil.which("ffmpeg") is not None}

@app.get("/api/channels")
def list_channels(x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    return [{"id":c["id"],"name":c["name"],"source":c["source"],
             "destination":c["destination"],"running":process_alive(c["id"]),
             "logo_percent":c.get("logo_percent",15)} for c in load_channels()]

@app.post("/api/logo")
async def upload_logo(file: UploadFile = File(...), x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png",".webp",".jpg",".jpeg"):
        raise HTTPException(400,"ارفع PNG أو WEBP أو JPG")
    data = await file.read()
    if len(data) > 5*1024*1024:
        raise HTTPException(413,"حجم الشعار يجب ألا يتجاوز 5MB")
    for old in LOGOS.glob("watermark.*"):
        old.unlink(missing_ok=True)
    (LOGOS / f"watermark{ext}").write_bytes(data)
    return {"ok":True}

@app.post("/api/channels")
async def create_channel(
    name: str = Form(...), source: str = Form(...), destination: str = Form(...),
    position: str = Form("br"), logo_percent: float = Form(15), opacity: float = Form(.85),
    margin: int = Form(24), user_agent: str = Form(""), referer: str = Form(""),
    origin: str = Form(""), custom_headers: str = Form(""),
    x_admin_token: Optional[str] = Header(default=None)
):
    authorize(x_admin_token)
    name = name.strip()
    if not name or len(name) > 80:
        raise HTTPException(400,"اسم القناة مطلوب وبحد أقصى 80 حرفاً")
    source = safe_url(source,"المصدر")
    destination = safe_url(destination,"الوجهة")
    if position not in {"tl","tr","bl","br","center"}:
        raise HTTPException(400,"موضع الشعار غير صالح")
    build_headers(user_agent,referer,origin,custom_headers)
    channels = load_channels()
    if len(channels) >= int(os.getenv("MAX_CHANNELS","12")):
        raise HTTPException(400,"وصلت للحد الأقصى للقنوات المحدد في MAX_CHANNELS")
    c = {"id":uuid.uuid4().hex[:10],"name":name,"source":source,"destination":destination,
         "position":position,"logo_percent":max(2,min(60,logo_percent)),
         "opacity":max(.05,min(1,opacity)),"margin":max(0,min(500,margin)),
         "user_agent":user_agent,"referer":referer,"origin":origin,"custom_headers":custom_headers}
    channels.append(c); save_channels(channels)
    return {"ok":True,"channel":{"id":c["id"],"name":c["name"]}}

@app.post("/api/channels/{cid}/start")
async def start_channel(cid: str, x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    c = get_channel(cid)
    proc = await start_process(c)
    return {"ok":True,"pid":proc.pid,"message":"بدأ بث القناة"}

@app.post("/api/channels/{cid}/stop")
async def stop_channel(cid: str, x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    get_channel(cid)
    await stop_process(cid)
    return {"ok":True}

@app.patch("/api/channels/{cid}/source")
async def change_source(
    cid: str, source: str = Form(...),
    user_agent: str = Form(""), referer: str = Form(""), origin: str = Form(""),
    custom_headers: str = Form(""),
    x_admin_token: Optional[str] = Header(default=None)
):
    authorize(x_admin_token)
    source = safe_url(source,"المصدر")
    build_headers(user_agent,referer,origin,custom_headers)
    channels = load_channels()
    c = next((c for c in channels if c["id"] == cid),None)
    if not c: raise HTTPException(404,"القناة غير موجودة")
    was_running = process_alive(cid)
    c.update({"source":source,"user_agent":user_agent,"referer":referer,
              "origin":origin,"custom_headers":custom_headers})
    save_channels(channels)
    if was_running:
        # Reconnects only this channel. There can be a short interruption while FFmpeg reopens.
        await start_process(c)
    return {"ok":True,"restarted":was_running,"message":
            "تم تحديث المصدر وإعادة اتصال القناة؛ قد يحدث انقطاع قصير أثناء إعادة الاتصال"
            if was_running else "تم حفظ المصدر"}

@app.delete("/api/channels/{cid}")
async def delete_channel(cid: str, x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    await stop_process(cid)
    channels = [c for c in load_channels() if c["id"] != cid]
    save_channels(channels)
    return {"ok":True}

@app.get("/api/channels/{cid}/logs")
def channel_logs(cid: str, x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    get_channel(cid)
    p = LOGS / f"{cid}.log"
    return {"log":p.read_text(errors="replace")[-10000:] if p.exists() else ""}
