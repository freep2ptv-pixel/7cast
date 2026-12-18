import os, json, uuid, asyncio, signal, shutil, time, re, urllib.request, urllib.parse, socket, ipaddress
from pathlib import Path
from typing import Optional
from collections import defaultdict
import psutil
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv('DATA_DIR', '/data'))
LOGOS, HLS, LOGS = DATA/'logos', DATA/'hls', DATA/'logs'
for p in (LOGOS, HLS, LOGS): p.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA/'channels.json'
app = FastAPI(title='7CAST Professional Restreamer', docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory=str(BASE_DIR / 'app' / 'static')), name='static')
app.mount('/hls', StaticFiles(directory=str(HLS), check_dir=False), name='hls')
# Fixed administrator password requested by the operator.
ADMIN_TOKEN = '11q2rrt4'
processes = {}
# Active HLS client IPs, refreshed by playlist/segment requests.
viewers = defaultdict(dict)
VIEWER_TTL = int(os.getenv('VIEWER_TTL', '45'))
_net_prev = None
_net_prev_at = None

@app.middleware('http')
async def count_hls_clients(request: Request, call_next):
    path = request.url.path
    parts = path.strip('/').split('/')
    response = await call_next(request)
    if response.status_code < 400 and len(parts) >= 3 and parts[0] == 'hls':
        cid = parts[1]
        ip = request.client.host if request.client else 'unknown'
        viewers[cid][ip] = time.time()
    return response

def authorize(token: Optional[str]):
    if token != ADMIN_TOKEN:
        raise HTTPException(401, 'رمز الإدارة غير صحيح')

def load_channels():
    try:
        data = json.loads(DB_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, list) else []
    except Exception:
        return []

def save_channels(channels):
    tmp = DB_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(channels, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(DB_FILE)

def get_channel(cid):
    c = next((x for x in load_channels() if x['id'] == cid), None)
    if not c: raise HTTPException(404, 'القناة غير موجودة')
    return c

def safe_url(value, label='المصدر', allowed=None):
    value = (value or '').strip()
    schemes = allowed or ('http://','https://','rtmp://','rtmps://','rtsp://','rtsps://','srt://','udp://','tcp://','rtp://')
    if not value.lower().startswith(schemes) or any(x in value for x in ('\n','\r','\x00',' ', '|')):
        raise HTTPException(400, f'رابط {label} غير صالح أو بروتوكوله غير مدعوم')
    return value

def clean_header(name, value):
    name, value = name.strip(), value.strip()
    if not name or any(x in name for x in ('\r','\n',':')) or any(x in value for x in ('\r','\n','\x00')):
        raise HTTPException(400, 'HTTP Header غير صالح')
    return name, value

def build_headers(ua, referer, origin, custom):
    pairs=[]
    for k,v in (('User-Agent',ua),('Referer',referer),('Origin',origin)):
        if v.strip(): pairs.append(clean_header(k,v))
    for line in custom.splitlines():
        if line.strip():
            if ':' not in line: raise HTTPException(400, 'صيغة Header يجب أن تكون Name: Value')
            pairs.append(clean_header(*line.split(':',1)))
    if len(pairs)>40 or sum(len(k)+len(v) for k,v in pairs)>8192:
        raise HTTPException(400, 'Headers أكبر من الحد المسموح')
    return ''.join(f'{k}: {v}\r\n' for k,v in pairs)

def process_alive(cid):
    p=processes.get(cid)
    return p is not None and p.returncode is None

async def stop_process(cid):
    p=processes.get(cid)
    if p and p.returncode is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            await asyncio.wait_for(p.wait(), timeout=7)
        except Exception:
            try: os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
    processes.pop(cid, None)

QUALITY_PRESETS = {
    '144p': (256, 144, '180k', '48k'),
    '240p': (426, 240, '350k', '64k'),
    '360p': (640, 360, '800k', '96k'),
    '480p': (854, 480, '1400k', '128k'),
    '720p': (1280, 720, '2800k', '128k'),
    '1080p': (1920, 1080, '5000k', '192k'),
    '1440p': (2560, 1440, '9000k', '192k'),
}

def normalize_qualities(value):
    if isinstance(value, str):
        values = [x.strip().lower() for x in value.split(',') if x.strip()]
    elif isinstance(value, list):
        values = [str(x).strip().lower() for x in value if str(x).strip()]
    else:
        values = []
    selected = [q for q in QUALITY_PRESETS if q in values]
    if not selected:
        selected = ['720p']
    return selected


ENCODING_PRESETS = {'ultrafast', 'superfast', 'veryfast', 'faster'}
QUALITY_PROFILES = {'economy': 0.70, 'balanced': 1.0, 'quality': 1.25}
LOGO_POSITIONS = {'top-left', 'top-right', 'bottom-left', 'bottom-right', 'center', 'full'}

def clamp_int(value, low, high, default):
    try: return max(low, min(high, int(value)))
    except (TypeError, ValueError): return default

def clamp_float(value, low, high, default):
    try: return max(low, min(high, float(value)))
    except (TypeError, ValueError): return default


def valid_image_bytes(data):
    return (data.startswith(b'\x89PNG\r\n\x1a\n') or data.startswith(b'\xff\xd8\xff') or
            (len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP'))

def fetch_remote_logo(url, destination):
    """Download an administrator-supplied HTTP(S) image with strict size and host checks."""
    url = (url or '').strip()
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'رابط الشعار يجب أن يكون HTTP أو HTTPS صالحاً')
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                raise HTTPException(400, 'رابط الشعار لا يمكن أن يشير إلى عنوان داخلي أو محلي')
        req = urllib.request.Request(url, headers={'User-Agent': '7CAST/1.0'})
        with urllib.request.urlopen(req, timeout=12) as response:
            final = urllib.parse.urlparse(response.geturl())
            if final.scheme not in ('http', 'https'):
                raise HTTPException(400, 'وجهة رابط الشعار غير مدعومة')
            content_type = response.headers.get('Content-Type', '').split(';')[0].lower()
            if content_type and content_type not in ('image/png', 'image/jpeg', 'image/webp', 'application/octet-stream'):
                raise HTTPException(400, 'صيغة الشعار يجب أن تكون PNG أو JPG أو WEBP')
            data = response.read(5 * 1024 * 1024 + 1)
            if len(data) > 5 * 1024 * 1024:
                raise HTTPException(413, 'حجم الشعار يجب ألا يتجاوز 5MB')
            if not data:
                raise HTTPException(400, 'ملف الشعار فارغ')
            if not valid_image_bytes(data):
                raise HTTPException(400, 'الملف ليس صورة PNG أو JPG أو WEBP صالحة')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        return destination
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f'تعذر تحميل الشعار من الرابط: {exc}')

def channel_logo_path(c):
    # Per-channel remote logo takes priority; otherwise use the uploaded global logo.
    cid = c['id']
    remote = (c.get('logo_url') or '').strip()
    if remote:
        ext = Path(urllib.parse.urlparse(remote).path).suffix.lower()
        if ext not in ('.png', '.webp', '.jpg', '.jpeg'):
            ext = '.img'
        return LOGOS / f'{cid}{ext}'
    logos = sorted(LOGOS.glob('watermark.*'))
    return logos[0] if logos else None

def build_ffmpeg(c, logo_path=None):
    source=c['source']
    headers=build_headers(c.get('user_agent',''),c.get('referer',''),c.get('origin',''),c.get('custom_headers',''))
    if headers and not source.lower().startswith(('http://','https://')):
        raise HTTPException(400,'Headers تعمل مع مصادر HTTP(S) فقط')
    outdir=HLS/c['id']; outdir.mkdir(parents=True,exist_ok=True)
    qualities=normalize_qualities(c.get('qualities', ['720p']))
    for q in qualities: (outdir/q).mkdir(parents=True,exist_ok=True)
    hls_time=clamp_int(c.get('hls_time',4),2,10,4)
    hls_size=clamp_int(c.get('hls_list_size',8),3,30,8)
    preset = c.get('encoding_preset', 'ultrafast')
    if preset not in ENCODING_PRESETS: preset = 'ultrafast'
    threads = clamp_int(c.get('threads', 0), 0, 16, 0)
    profile_scale = QUALITY_PROFILES.get(c.get('quality_profile', 'balanced'), 1.0)
    fps = clamp_int(c.get('fps', 25), 15, 50, 25)
    logo_position = c.get('logo_position', 'bottom-right')
    if logo_position not in LOGO_POSITIONS: logo_position = 'bottom-right'
    logo_width = clamp_int(c.get('logo_width', 18), 5, 100, 18)
    logo_opacity = clamp_float(c.get('logo_opacity', 1), 0.1, 1, 1)
    graph_parts=[]
    if logo_path and Path(logo_path).exists():
        if logo_position == 'full':
            graph_parts.append('[1:v][0:v]scale2ref=w=main_w:h=main_h:flags=lanczos[wm0][base]')
        else:
            graph_parts.append(f'[1:v][0:v]scale2ref=w=main_w*{logo_width}/100:h=ow/mdar[wm0][base]')
        graph_parts.append(f'[wm0]format=rgba,colorchannelmixer=aa={logo_opacity:.3f}[wm]')
        if logo_position == 'top-left': x,y='24','24'
        elif logo_position == 'top-right': x,y='W-w-24','24'
        elif logo_position == 'bottom-left': x,y='24','H-h-24'
        elif logo_position == 'center': x,y='(W-w)/2','(H-h)/2'
        elif logo_position == 'full': x,y='0','0'
        else: x,y='W-w-24','H-h-24'
        graph_parts.append(f'[base][wm]overlay=x={x}:y={y}:shortest=1:format=auto[vbase]')
        base_label='vbase'
    else:
        graph_parts.append('[0:v]null[vbase]')
        base_label='vbase'
    graph_parts.append(f'[{base_label}]fps={fps},split={len(qualities)}' + ''.join(f'[v{i}in]' for i in range(len(qualities))))
    for i,q in enumerate(qualities):
        w,h,_,_=QUALITY_PRESETS[q]
        graph_parts.append(f'[v{i}in]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}]')
    graph=';'.join(graph_parts)

    cmd=['ffmpeg','-hide_banner','-loglevel','warning','-nostdin','-y']
    if headers: cmd += ['-headers',headers]
    if c.get('user_agent','').strip(): cmd += ['-user_agent',c['user_agent'].strip()]
    if c.get('referer','').strip(): cmd += ['-referer',c['referer'].strip()]
    if source.lower().startswith(('rtsp://','rtsps://')): cmd += ['-rtsp_transport','tcp']
    cmd += ['-i',source]
    if logo_path and Path(logo_path).exists():
        cmd += ['-loop','1','-framerate',str(fps),'-i',str(logo_path)]
    cmd += ['-filter_complex',graph]
    var_entries=[]
    for i,q in enumerate(qualities):
        cmd += ['-map',f'[v{i}]','-map','0:a:0?']
        var_entries.append(f'v:{i},a:{i},name:{q}')
    gop = fps * 2
    cmd += ['-c:v','libx264','-preset',preset,'-tune','zerolatency','-pix_fmt','yuv420p',
            '-r',str(fps),'-g',str(gop),'-keyint_min',str(gop),'-sc_threshold','0',
            '-threads',str(threads),'-c:a','aac','-ar','44100']
    for i,q in enumerate(qualities):
        _,_,vb,ab=QUALITY_PRESETS[q]
        base_k = int(vb[:-1]) * (1000 if vb.endswith('k') else 1000000)
        adjusted = max(250, int(base_k * profile_scale / 1000))
        adjusted_vb = f'{adjusted}k'
        cmd += [f'-b:v:{i}',adjusted_vb,f'-maxrate:v:{i}',adjusted_vb,f'-bufsize:v:{i}',str(adjusted*2)+'k',f'-b:a:{i}',ab]

    rtmp=c.get('rtmp_destination','').strip()
    hls_slave=(
        f"[f=hls:hls_time={hls_time}:hls_list_size={hls_size}:"
        f"hls_flags=delete_segments+append_list+independent_segments+omit_endlist:"
        f"master_pl_name=index.m3u8:var_stream_map={' '.join(var_entries).replace(':', chr(92)+':')}:"
        f"hls_segment_filename={outdir}/%v/seg_%06d.ts]"
        f"{outdir}/%v/index.m3u8"
    )
    if rtmp:
        rtmp=safe_url(rtmp,'وجهة RTMP',('rtmp://','rtmps://'))
        cmd += ['-f','tee',hls_slave+f"|[f=flv:onfail=ignore:select='v\\:0,a\\:0']{rtmp}"]
    else:
        cmd += ['-f','hls','-hls_time',str(hls_time),'-hls_list_size',str(hls_size),
                '-hls_flags','delete_segments+append_list+independent_segments+omit_endlist',
                '-master_pl_name','index.m3u8','-var_stream_map',' '.join(var_entries),
                '-hls_segment_filename',str(outdir/'%v'/'seg_%06d.ts'),str(outdir/'%v'/'index.m3u8')]
    return cmd

def write_master_playlist(c):
    """Write a deterministic ABR master playlist for HLS and tee outputs."""
    outdir = HLS / c['id']
    qualities = normalize_qualities(c.get('qualities', ['720p']))
    lines = ['#EXTM3U', '#EXT-X-VERSION:6']
    for q in qualities:
        w, h, video_rate, audio_rate = QUALITY_PRESETS[q]
        video_bps = int(video_rate[:-1]) * (1_000_000 if video_rate.endswith('m') else 1_000) * QUALITY_PROFILES.get(c.get('quality_profile','balanced'),1.0)
        audio_bps = int(audio_rate[:-1]) * (1_000_000 if audio_rate.endswith('m') else 1_000)
        bandwidth = int(video_bps + audio_bps)
        lines.extend([
            f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},AVERAGE-BANDWIDTH={bandwidth},RESOLUTION={w}x{h}',
            f'{q}/index.m3u8'
        ])
    (outdir / 'index.m3u8').write_text('\n'.join(lines) + '\n', encoding='utf-8')

async def start_process(c):
    if not shutil.which('ffmpeg'):
        raise HTTPException(500, 'FFmpeg غير مثبت داخل الخادم')
    cid=c['id']; await stop_process(cid)
    outdir=HLS/cid; outdir.mkdir(parents=True,exist_ok=True)
    for f in outdir.rglob('*'):
        if f.is_file(): f.unlink(missing_ok=True)
    logo_path = channel_logo_path(c)
    if (c.get('logo_url') or '').strip():
        ext = Path(urllib.parse.urlparse(c['logo_url']).path).suffix.lower()
        if ext not in ('.png', '.webp', '.jpg', '.jpeg'): ext = '.img'
        logo_path = LOGOS / f'{cid}{ext}'
        await asyncio.to_thread(fetch_remote_logo, c['logo_url'], logo_path)
    cmd=build_ffmpeg(c, logo_path)
    log=open(LOGS/f'{cid}.log','ab',buffering=0)
    try:
        proc=await asyncio.create_subprocess_exec(*cmd,stdout=asyncio.subprocess.DEVNULL,stderr=log,start_new_session=True)
    except Exception as e:
        log.close(); raise HTTPException(500,f'تعذر تشغيل FFmpeg: {e}')
    processes[cid]=proc
    write_master_playlist(c)
    return proc

def human_bytes(value):
    value=float(value); units=['B','KB','MB','GB','TB']
    for unit in units:
        if value<1024 or unit=='TB': return f'{value:.1f} {unit}'
        value/=1024

def network_stats():
    global _net_prev, _net_prev_at
    now=time.monotonic(); counters=psutil.net_io_counters()
    current=(counters.bytes_recv,counters.bytes_sent)
    if _net_prev is None:
        rx=tx=0.0
    else:
        elapsed=max(.001,now-_net_prev_at)
        rx=max(0,current[0]-_net_prev[0])/elapsed
        tx=max(0,current[1]-_net_prev[1])/elapsed
    _net_prev,_net_prev_at=current,now
    return {'download_bps':round(rx*8,2),'upload_bps':round(tx*8,2),
            'download_rate':human_bytes(rx)+'/s','upload_rate':human_bytes(tx)+'/s',
            'received_total':human_bytes(counters.bytes_recv),'sent_total':human_bytes(counters.bytes_sent)}

def process_stats(cid):
    p=processes.get(cid)
    if not p or p.returncode is not None: return {'cpu_percent':0,'memory_mb':0}
    try:
        proc=psutil.Process(p.pid)
        children=proc.children(recursive=True)
        items=[proc]+children
        cpu=sum(x.cpu_percent(interval=None) for x in items if x.is_running())
        mem=sum(x.memory_info().rss for x in items if x.is_running())
        return {'cpu_percent':round(cpu,1),'memory_mb':round(mem/1024/1024,1)}
    except (psutil.NoSuchProcess,psutil.AccessDenied): return {'cpu_percent':0,'memory_mb':0}

@app.get('/',response_class=HTMLResponse)
def home(): return Path('app/static/index.html').read_text(encoding='utf-8')

@app.get('/health')
def health(): return {'status':'ok','ffmpeg':shutil.which('ffmpeg') is not None}

@app.get('/api/channels')
def list_channels(x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); result=[]; now=time.time()
    for c in load_channels():
        active={ip:ts for ip,ts in viewers[c['id']].items() if now-ts<=VIEWER_TTL}
        viewers[c['id']]=active
        result.append({'id':c['id'],'name':c['name'],'source':c['source'],'rtmp_destination':c.get('rtmp_destination',''),
            'running':process_alive(c['id']),'hls_url':f"/hls/{c['id']}/index.m3u8",'playlist_ready':(HLS/c['id']/'index.m3u8').exists(),
            'qualities':normalize_qualities(c.get('qualities',['720p'])),'hls_time':c.get('hls_time',4),'hls_list_size':c.get('hls_list_size',8),
            'user_agent':c.get('user_agent',''),'referer':c.get('referer',''),'origin':c.get('origin',''),'custom_headers':c.get('custom_headers',''),
            'logo_url':c.get('logo_url',''),'logo_position':c.get('logo_position','bottom-right'),'logo_width':c.get('logo_width',18),'logo_opacity':c.get('logo_opacity',1),
            'encoding_preset':c.get('encoding_preset','ultrafast'),'quality_profile':c.get('quality_profile','balanced'),'threads':c.get('threads',0),'fps':c.get('fps',25),
            'active_clients':len(active),**process_stats(c['id'])})
    return result

@app.get('/api/stats')
def stats(x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); now=time.time(); channels=load_channels(); total=0
    for c in channels:
        active={ip:ts for ip,ts in viewers[c['id']].items() if now-ts<=VIEWER_TTL}
        viewers[c['id']]=active; total+=len(active)
    net=network_stats(); vm=psutil.virtual_memory(); cpu=psutil.cpu_percent(interval=None)
    disk=shutil.disk_usage(DATA)
    return {'cpu_percent':cpu,'memory_percent':vm.percent,'memory_used':human_bytes(vm.used),'memory_total':human_bytes(vm.total),
        'disk_used':human_bytes(disk.used),'disk_total':human_bytes(disk.total),'active_clients':total,
        'running_channels':sum(1 for c in channels if process_alive(c['id'])),'total_channels':len(channels),**net}

@app.post('/api/logo')
async def upload_logo(file: UploadFile=File(...),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); ext=Path(file.filename or '').suffix.lower()
    if ext not in ('.png','.webp','.jpg','.jpeg'): raise HTTPException(400,'ارفع PNG أو WEBP أو JPG')
    data=await file.read()
    if len(data)>5*1024*1024: raise HTTPException(413,'حجم الشعار يجب ألا يتجاوز 5MB')
    if not valid_image_bytes(data): raise HTTPException(400,'ملف الشعار غير صالح؛ استخدم PNG أو JPG أو WEBP')
    for old in LOGOS.glob('watermark.*'): old.unlink(missing_ok=True)
    (LOGOS/f'watermark{ext}').write_bytes(data)
    return {'ok':True,'message':'تم رفع الشعار'}

@app.post('/api/channels')
async def create_channel(name: str=Form(...),source: str=Form(...),rtmp_destination: str=Form(''),qualities: str=Form('720p'),hls_time: int=Form(4),hls_list_size: int=Form(8),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),logo_url: str=Form(''),logo_position: str=Form('bottom-right'),logo_width: int=Form(18),logo_opacity: float=Form(1.0),encoding_preset: str=Form('ultrafast'),threads: int=Form(0),fps: int=Form(25),quality_profile: str=Form('balanced'),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); name=name.strip()
    if not name or len(name)>80: raise HTTPException(400,'اسم القناة مطلوب وبحد أقصى 80 حرفاً')
    source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if logo_url.strip() and not logo_url.strip().lower().startswith(('http://','https://')): raise HTTPException(400,'رابط الشعار يجب أن يبدأ بـ http:// أو https://')
    if logo_position not in LOGO_POSITIONS: raise HTTPException(400,'موضع الشعار غير صالح')
    if encoding_preset not in ENCODING_PRESETS: raise HTTPException(400,'إعداد الترميز غير صالح')
    if quality_profile not in QUALITY_PROFILES: raise HTTPException(400,'ملف معدل البت غير صالح')
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels()
    if len(channels)>=int(os.getenv('MAX_CHANNELS','12')): raise HTTPException(400,'وصلت للحد الأقصى للقنوات')
    c={'id':uuid.uuid4().hex[:10],'name':name,'source':source,'rtmp_destination':rtmp_destination.strip(),
       'hls_time':max(2,min(10,hls_time)),'hls_list_size':max(3,min(30,hls_list_size)),'qualities':normalize_qualities(qualities),
       'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers,
       'logo_url':logo_url.strip(),'logo_position':logo_position,'logo_width':clamp_int(logo_width,5,100,18),'logo_opacity':clamp_float(logo_opacity,.1,1,1),
       'encoding_preset':encoding_preset,'quality_profile':quality_profile,'threads':clamp_int(threads,0,16,0),'fps':clamp_int(fps,15,50,25)}
    channels.append(c); save_channels(channels)
    return {'ok':True,'channel':{'id':c['id'],'name':c['name'],'hls_url':f"/hls/{c['id']}/index.m3u8"}}

@app.patch('/api/channels/{cid}')
async def update_channel(cid: str,name: str=Form(...),source: str=Form(...),rtmp_destination: str=Form(''),qualities: str=Form('720p'),hls_time: int=Form(4),hls_list_size: int=Form(8),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),logo_url: str=Form(''),logo_position: str=Form('bottom-right'),logo_width: int=Form(18),logo_opacity: float=Form(1.0),encoding_preset: str=Form('ultrafast'),threads: int=Form(0),fps: int=Form(25),quality_profile: str=Form('balanced'),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token)
    name=name.strip()
    if not name or len(name)>80: raise HTTPException(400,'اسم القناة مطلوب وبحد أقصى 80 حرفاً')
    source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if logo_url.strip() and not logo_url.strip().lower().startswith(('http://','https://')): raise HTTPException(400,'رابط الشعار يجب أن يبدأ بـ http:// أو https://')
    if logo_position not in LOGO_POSITIONS: raise HTTPException(400,'موضع الشعار غير صالح')
    if encoding_preset not in ENCODING_PRESETS: raise HTTPException(400,'إعداد الترميز غير صالح')
    if quality_profile not in QUALITY_PROFILES: raise HTTPException(400,'ملف معدل البت غير صالح')
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels(); c=next((x for x in channels if x['id']==cid),None)
    if not c: raise HTTPException(404,'القناة غير موجودة')
    was=process_alive(cid)
    c.update({'name':name,'source':source,'rtmp_destination':rtmp_destination.strip(),
        'qualities':normalize_qualities(qualities),'hls_time':max(2,min(10,hls_time)),
        'hls_list_size':max(3,min(30,hls_list_size)),'user_agent':user_agent,'referer':referer,
        'origin':origin,'custom_headers':custom_headers,'logo_url':logo_url.strip(),'logo_position':logo_position,
        'logo_width':clamp_int(logo_width,5,100,18),'logo_opacity':clamp_float(logo_opacity,.1,1,1),
        'encoding_preset':encoding_preset,'quality_profile':quality_profile,'threads':clamp_int(threads,0,16,0),'fps':clamp_int(fps,15,50,25)})
    save_channels(channels)
    if was: await start_process(c)
    return {'ok':True,'restarted':was,'message':'تم تحديث القناة وإعادة تشغيلها' if was else 'تم حفظ تعديلات القناة'}

@app.post('/api/channels/{cid}/start')
async def start_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); c=get_channel(cid); p=await start_process(c)
    return {'ok':True,'pid':p.pid,'hls_url':f"/hls/{cid}/index.m3u8"}

@app.post('/api/channels/{cid}/stop')
async def stop_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid); await stop_process(cid); return {'ok':True}

@app.patch('/api/channels/{cid}/source')
async def change_source(cid: str,source: str=Form(...),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),rtmp_destination: str=Form(''),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels(); c=next((x for x in channels if x['id']==cid),None)
    if not c: raise HTTPException(404,'القناة غير موجودة')
    was=process_alive(cid); c.update({'source':source,'rtmp_destination':rtmp_destination.strip() if rtmp_destination else c.get('rtmp_destination',''),'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers}); save_channels(channels)
    if was: await start_process(c)
    return {'ok':True,'restarted':was,'message':'تم تحديث المصدر والوجهة؛ قد يحدث انقطاع قصير أثناء إعادة الاتصال'}

@app.delete('/api/channels/{cid}')
async def delete_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); await stop_process(cid); viewers.pop(cid,None)
    for logo in LOGOS.glob(f'{cid}.*'): logo.unlink(missing_ok=True)
    save_channels([c for c in load_channels() if c['id']!=cid]); shutil.rmtree(HLS/cid,ignore_errors=True); return {'ok':True}

@app.get('/api/channels/{cid}/logs')
def channel_logs(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid); p=LOGS/f'{cid}.log'
    return {'log':p.read_text(errors='replace')[-10000:] if p.exists() else ''}

@app.on_event('startup')
async def resume_channels():
    for c in load_channels():
        try:
            if c.get('id') and c.get('source'):
                await start_process(c)
        except Exception:
            # Keep the web panel available even if one stream cannot be restored.
            continue

@app.on_event('shutdown')
async def shutdown_processes():
    for cid in list(processes): await stop_process(cid)
