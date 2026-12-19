import os, json, uuid, asyncio, signal, shutil, time, re
from pathlib import Path
from typing import Optional
from collections import defaultdict
import psutil
from fastapi import FastAPI, Form, HTTPException, Header, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv('DATA_DIR', '/data'))
LOGOS, HLS, LOGS = DATA/'logos', DATA/'hls', DATA/'logs'
WATERMARK_TEXTS = DATA/'watermarks'
for p in (LOGOS, HLS, LOGS, WATERMARK_TEXTS): p.mkdir(parents=True, exist_ok=True)
FONT_DIR = BASE_DIR/'app'/'assets'/'fonts'
FONT_FILES = {400: FONT_DIR/'Zain-Regular.ttf', 700: FONT_DIR/'Zain-Bold.ttf'}
DB_FILE = DATA/'channels.json'
app = FastAPI(title='7CAST Professional Restreamer', docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory=str(BASE_DIR / 'app' / 'static')), name='static')
app.mount('/hls', StaticFiles(directory=str(HLS), check_dir=False), name='hls')
# Fixed administrator password requested by the operator.
ADMIN_TOKEN = '11q2rrt4'
processes = {}
desired_channels = set()
restart_locks = defaultdict(asyncio.Lock)
watchdog_task = None
restart_failures = defaultdict(int)
restart_after = defaultdict(float)
observed_exits = {}
process_started_at = {}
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
        if not isinstance(data, list):
            return []
        # Upgrade older low-buffer settings once so existing channels benefit too.
        changed=False
        for channel in data:
            if int(channel.get('hls_time',6)) < 6:
                channel['hls_time']=6; changed=True
            if int(channel.get('hls_list_size',12)) < 12:
                channel['hls_list_size']=12; changed=True
        if changed:
            save_channels(data)
        return data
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

async def stop_process(cid, forget=True, cleanup_hls=False):
    if forget:
        desired_channels.discard(cid)
        restart_after[cid] = float('inf')
    p=processes.get(cid)
    if p and p.returncode is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            await asyncio.wait_for(p.wait(), timeout=8)
        except asyncio.TimeoutError:
            try: os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            try: await asyncio.wait_for(p.wait(), timeout=3)
            except asyncio.TimeoutError: pass
        except ProcessLookupError:
            try: await p.wait()
            except Exception: pass
    processes.pop(cid, None)
    process_started_at.pop(cid, None)
    if cleanup_hls:
        # Delete the channel's complete HLS tree only after FFmpeg has exited.
        shutil.rmtree(HLS / cid, ignore_errors=True)
        (WATERMARK_TEXTS / f'{cid}.txt').unlink(missing_ok=True)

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
WATERMARK_POSITIONS = {'top-left','top-center','top-right','center','bottom-left','bottom-center','bottom-right'}
WATERMARK_WEIGHTS = {400,700}

def clamp_int(value, low, high, default):
    try: return max(low, min(high, int(value)))
    except (TypeError, ValueError): return default

def clamp_float(value, low, high, default):
    try: return max(low, min(high, float(value)))
    except (TypeError, ValueError): return default


def build_ffmpeg(c, encoder_threads=None):
    source=c['source']
    headers=build_headers(c.get('user_agent',''),c.get('referer',''),c.get('origin',''),c.get('custom_headers',''))
    if headers and not source.lower().startswith(('http://','https://')):
        raise HTTPException(400,'Headers تعمل مع مصادر HTTP(S) فقط')
    outdir=HLS/c['id']; outdir.mkdir(parents=True,exist_ok=True)
    qualities=normalize_qualities(c.get('qualities', ['720p']))
    for q in qualities: (outdir/q).mkdir(parents=True,exist_ok=True)
    hls_time=clamp_int(c.get('hls_time',6),6,10,6)
    hls_size=clamp_int(c.get('hls_list_size',12),12,30,12)
    preset = c.get('encoding_preset', 'ultrafast')
    if preset not in ENCODING_PRESETS: preset = 'ultrafast'
    requested_threads = clamp_int(c.get('threads', 0), 0, 4, 0)
    if encoder_threads is None:
        cpu_count = os.cpu_count() or 2
        encoder_threads = max(1, min(4, requested_threads or max(1, cpu_count // max(1, len(qualities)))))
    profile_scale = QUALITY_PROFILES.get(c.get('quality_profile', 'balanced'), 1.0)
    fps = clamp_int(c.get('fps', 25), 15, 50, 25)

    watermark_text = re.sub(r'[\r\n]+', ' ', str(c.get('watermark_text',''))).strip()[:120]
    graph_parts=[]
    if watermark_text:
        cid=c['id']
        text_path=WATERMARK_TEXTS/f'{cid}.txt'
        text_path.write_text(watermark_text,encoding='utf-8')
        weight=clamp_int(c.get('watermark_weight',700),400,700,700)
        if weight not in WATERMARK_WEIGHTS: weight=700
        font_path=FONT_FILES[weight]
        if not font_path.is_file():
            raise HTTPException(500, f'ملف خط Zain غير موجود: {font_path.name}. أعد تثبيت الحزمة.')
        position=c.get('watermark_position','bottom-right')
        if position not in WATERMARK_POSITIONS: position='bottom-right'
        size=clamp_float(c.get('watermark_size',6),2,15,6)
        opacity=clamp_float(c.get('watermark_opacity',.72),.1,1,.72)
        margin=clamp_float(c.get('watermark_margin',3),0,20,3)
        color=str(c.get('watermark_color','#FFFFFF')).strip().lstrip('#').upper()
        if not re.fullmatch(r'[0-9A-F]{6}',color): color='FFFFFF'
        outline=clamp_int(c.get('watermark_outline',2),0,10,2)
        outline_color=str(c.get('watermark_outline_color','#000000')).strip().lstrip('#').upper()
        if not re.fullmatch(r'[0-9A-F]{6}',outline_color): outline_color='000000'
        shadow=bool(c.get('watermark_shadow',True))
        coords={
            'top-left':('w*{m}/100','h*{m}/100'),
            'top-center':('(w-text_w)/2','h*{m}/100'),
            'top-right':('w-text_w-w*{m}/100','h*{m}/100'),
            'center':('(w-text_w)/2','(h-text_h)/2'),
            'bottom-left':('w*{m}/100','h-text_h-h*{m}/100'),
            'bottom-center':('(w-text_w)/2','h-text_h-h*{m}/100'),
            'bottom-right':('w-text_w-w*{m}/100','h-text_h-h*{m}/100'),
        }
        x,y=(v.format(m=f'{margin:.2f}') for v in coords[position])
        draw=(f"drawtext=fontfile='{font_path}':textfile='{text_path}':text_shaping=1:"
              f"fontsize=h*{size/100:.4f}:fontcolor=0x{color}@{opacity:.3f}:expansion=none:"
              f"borderw={outline}:bordercolor=0x{outline_color}@0.95:x={x}:y={y}")
        if shadow: draw += ':shadowcolor=black@0.55:shadowx=2:shadowy=2'
        graph_parts.append(f'[0:v]{draw}[vmark]')
        base_label='vmark'
    else:
        graph_parts.append('[0:v]null[vmark]')
        base_label='vmark'

    graph_parts.append(f'[{base_label}]fps={fps},split={len(qualities)}' + ''.join(f'[v{i}in]' for i in range(len(qualities))))
    for i,q in enumerate(qualities):
        w,h,_,_=QUALITY_PRESETS[q]
        graph_parts.append(f'[v{i}in]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}]')
    graph=';'.join(graph_parts)

    cmd=['ffmpeg','-hide_banner','-loglevel','warning','-nostdin','-y',
         '-fflags','+genpts+discardcorrupt','-thread_queue_size','1024']
    if source.lower().startswith(('http://','https://')):
        # Retry transient HTTP/HLS connection failures instead of exiting immediately.
        cmd += ['-reconnect','1','-reconnect_streamed','1','-reconnect_at_eof','1',
                '-reconnect_on_network_error','1','-reconnect_delay_max','10',
                '-rw_timeout','20000000']
    elif source.lower().startswith(('rtmp://','rtmps://')):
        cmd += ['-rw_timeout','20000000']
    if headers: cmd += ['-headers',headers]
    if c.get('user_agent','').strip(): cmd += ['-user_agent',c['user_agent'].strip()]
    if c.get('referer','').strip(): cmd += ['-referer',c['referer'].strip()]
    if source.lower().startswith(('rtsp://','rtsps://')): cmd += ['-rtsp_transport','tcp','-rw_timeout','20000000']
    cmd += ['-i',source,'-filter_complex_threads','1','-filter_complex',graph]
    var_entries=[]
    for i,q in enumerate(qualities):
        cmd += ['-map',f'[v{i}]','-map','0:a:0?']
        var_entries.append(f'v:{i},a:{i},name:{q}')
    gop = fps * 2
    cmd += ['-c:v','libx264','-preset',preset,'-tune','zerolatency','-pix_fmt','yuv420p',
            '-r',str(fps),'-g',str(gop),'-keyint_min',str(gop),'-sc_threshold','0',
            '-c:a','aac','-ar','44100']
    for i,q in enumerate(qualities):
        _,_,vb,ab=QUALITY_PRESETS[q]
        base_k = int(vb[:-1]) * (1000 if vb.endswith('k') else 1000000)
        adjusted = max(250, int(base_k * profile_scale / 1000))
        adjusted_vb = f'{adjusted}k'
        cmd += [f'-threads:v:{i}',str(encoder_threads),f'-b:v:{i}',adjusted_vb,f'-maxrate:v:{i}',adjusted_vb,f'-bufsize:v:{i}',str(adjusted*2)+'k',f'-b:a:{i}',ab]

    rtmp=c.get('rtmp_destination','').strip()
    hls_slave=(
        f"[f=hls:hls_time={hls_time}:hls_list_size={hls_size}:hls_delete_threshold=5:"
        f"hls_flags=delete_segments+append_list+independent_segments+omit_endlist+temp_file+program_date_time:"
        f"master_pl_name=index.m3u8:var_stream_map={' '.join(var_entries).replace(':', chr(92)*2+':')}:"
        f"hls_segment_filename={outdir}/%v/seg_%06d.ts]"
        f"{outdir}/%v/index.m3u8"
    )
    if rtmp:
        rtmp=safe_url(rtmp,'وجهة RTMP',('rtmp://','rtmps://'))
        # Publish the highest selected rendition to RTMP, not blindly the first (often 144p).
        best_index = max(range(len(qualities)), key=lambda i: QUALITY_PRESETS[qualities[i]][1])
        rtmp_slave = f"[f=flv:onfail=ignore:flvflags=no_duration_filesize:select='v\\:{best_index},a\\:{best_index}']{rtmp}"
        cmd += ['-flush_packets','1','-max_muxing_queue_size','2048','-f','tee',hls_slave+'|'+rtmp_slave]
    else:
        cmd += ['-f','hls','-hls_time',str(hls_time),'-hls_list_size',str(hls_size),'-hls_delete_threshold','5',
                '-hls_flags','delete_segments+append_list+independent_segments+omit_endlist+temp_file+program_date_time',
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

def container_cpu_limit():
    # Respect Railway/container CPU quota rather than host-visible CPU count.
    host = float(os.cpu_count() or 1)
    try:
        quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()[:2]
        if quota != 'max': host = min(host, max(0.1, int(quota) / int(period)))
    except Exception:
        try:
            quota = int(Path('/sys/fs/cgroup/cpu/cpu.cfs_quota_us').read_text())
            period = int(Path('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read_text())
            if quota > 0: host = min(host, max(0.1, quota / period))
        except Exception: pass
    for cpuset_file in ('/sys/fs/cgroup/cpuset.cpus.effective','/sys/fs/cgroup/cpuset/cpuset.cpus'):
        try:
            raw=Path(cpuset_file).read_text().strip()
            if raw:
                count=0
                for part in raw.split(','):
                    ends=part.split('-')
                    count += int(ends[-1])-int(ends[0])+1
                if count: host=min(host,float(count))
                break
        except Exception: pass
    return max(0.1, host)


def container_memory():
    # Prefer cgroup memory accounting; psutil's host totals are misleading in containers.
    vm=psutil.virtual_memory()
    current=vm.used; limit=vm.total
    for current_path, limit_path in (
        ('/sys/fs/cgroup/memory.current','/sys/fs/cgroup/memory.max'),
        ('/sys/fs/cgroup/memory/memory.usage_in_bytes','/sys/fs/cgroup/memory/memory.limit_in_bytes')):
        try:
            cur=int(Path(current_path).read_text().strip())
            lim_raw=Path(limit_path).read_text().strip()
            lim=vm.total if lim_raw == 'max' else int(lim_raw)
            if lim > 0 and lim < (1 << 60): current,limit=cur,lim
            break
        except Exception: continue
    return current,limit


def allocated_encoder_threads(channel_id, channel):
    qualities=len(normalize_qualities(channel.get('qualities',['720p'])))
    active=0
    all_channels=load_channels()
    for cid in desired_channels:
        if cid == channel_id or not process_alive(cid): continue
        other=next((x for x in all_channels if x.get('id')==cid),None)
        if other: active += len(normalize_qualities(other.get('qualities',['720p'])))
    total=max(1,active+qualities)
    per_encoder=max(1,min(4,int(container_cpu_limit() // total)))
    requested=clamp_int(channel.get('threads',0),0,4,0)
    return min(per_encoder,requested) if requested else per_encoder


async def start_process(c, clean=True, mark_desired=True):
    if not shutil.which('ffmpeg'):
        raise HTTPException(500, 'FFmpeg غير مثبت داخل الخادم')
    cid=c['id']
    if mark_desired:
        desired_channels.add(cid)
        restart_failures[cid]=0
        restart_after[cid]=0.0
    await stop_process(cid, forget=False)
    outdir=HLS/cid
    outdir.mkdir(parents=True,exist_ok=True)
    if clean:
        for f in outdir.rglob('*'):
            if f.is_file(): f.unlink(missing_ok=True)
    cmd=build_ffmpeg(c, encoder_threads=allocated_encoder_threads(cid,c))
    log_path=LOGS/f'{cid}.log'
    try:
        if log_path.exists() and log_path.stat().st_size > 20*1024*1024:
            rotated=LOGS/f'{cid}.log.1'
            rotated.unlink(missing_ok=True)
            log_path.replace(rotated)
        log=open(log_path,'ab',buffering=0)
        try:
            proc=await asyncio.create_subprocess_exec(*cmd,stdout=asyncio.subprocess.DEVNULL,
                stderr=log,start_new_session=True)
        finally:
            # The child owns its inherited descriptor; do not leak one FD per restart.
            log.close()
    except Exception as e:
        raise HTTPException(500,f'تعذر تشغيل FFmpeg: {e}')
    processes[cid]=proc
    process_started_at[cid]=time.monotonic()
    write_master_playlist(c)
    return proc


async def supervise_channels():
    """Restart channels that were intended to run but whose FFmpeg process exited."""
    while True:
        await asyncio.sleep(5)
        channels={c.get('id'):c for c in load_channels() if c.get('id')}
        for cid in list(desired_channels):
            c=channels.get(cid)
            if not c:
                desired_channels.discard(cid)
                continue
            p=processes.get(cid)
            if p is not None and p.returncode is None:
                if time.monotonic()-process_started_at.get(cid, time.monotonic()) >= 60:
                    restart_failures[cid]=0
                continue
            if p is not None and p.returncode is not None and observed_exits.get(cid) != p.pid:
                observed_exits[cid]=p.pid
                restart_failures[cid]+=1
                delay=min(60, 2 ** min(restart_failures[cid], 6))
                restart_after[cid]=time.monotonic()+delay
            if time.monotonic() < restart_after.get(cid, 0):
                continue
            async with restart_locks[cid]:
                p=processes.get(cid)
                if p is not None and p.returncode is None:
                    continue
                if cid not in desired_channels or time.monotonic() < restart_after.get(cid, 0):
                    continue
                try:
                    await start_process(c, clean=False, mark_desired=False)
                except Exception:
                    restart_failures[cid]+=1
                    delay=min(60, 2 ** min(restart_failures[cid], 6))
                    restart_after[cid]=time.monotonic()+delay
                    continue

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

@app.post('/api/auth')
async def authenticate(password: str=Form(...)):
    if password != ADMIN_TOKEN:
        raise HTTPException(401, 'كلمة المرور غير صحيحة')
    return {'ok':True}

@app.get('/',response_class=HTMLResponse)
def home(): return (BASE_DIR/'app'/'static'/'index.html').read_text(encoding='utf-8')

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
            'qualities':normalize_qualities(c.get('qualities',['720p'])),'hls_time':c.get('hls_time',6),'hls_list_size':c.get('hls_list_size',12),
            'user_agent':c.get('user_agent',''),'referer':c.get('referer',''),'origin':c.get('origin',''),'custom_headers':c.get('custom_headers',''),
            'watermark_text':c.get('watermark_text',''),'watermark_position':c.get('watermark_position','bottom-right'),'watermark_size':c.get('watermark_size',6),'watermark_opacity':c.get('watermark_opacity',.72),'watermark_color':c.get('watermark_color','#FFFFFF'),'watermark_weight':c.get('watermark_weight',700),'watermark_margin':c.get('watermark_margin',3),'watermark_outline':c.get('watermark_outline',2),'watermark_outline_color':c.get('watermark_outline_color','#000000'),'watermark_shadow':c.get('watermark_shadow',True),
            'encoding_preset':c.get('encoding_preset','ultrafast'),'quality_profile':c.get('quality_profile','balanced'),'threads':c.get('threads',0),'fps':c.get('fps',25),
            'active_clients':len(active),**process_stats(c['id'])})
    return result

@app.get('/api/stats')
def stats(x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); now=time.time(); channels=load_channels(); total=0
    for c in channels:
        active={ip:ts for ip,ts in viewers[c['id']].items() if now-ts<=VIEWER_TTL}
        viewers[c['id']]=active; total+=len(active)
    net=network_stats(); mem_used,mem_total=container_memory(); cpu=psutil.cpu_percent(interval=None)
    disk=shutil.disk_usage(DATA)
    return {'cpu_percent':cpu,'cpu_limit_cores':round(container_cpu_limit(),2),'memory_percent':round(mem_used/max(1,mem_total)*100,1),'memory_used':human_bytes(mem_used),'memory_total':human_bytes(mem_total),
        'disk_used':human_bytes(disk.used),'disk_total':human_bytes(disk.total),'active_clients':total,
        'running_channels':sum(1 for c in channels if process_alive(c['id'])),'total_channels':len(channels),**net}

@app.post('/api/channels')
async def create_channel(name: str=Form(...),source: str=Form(...),rtmp_destination: str=Form(''),qualities: str=Form('720p'),hls_time: int=Form(6),hls_list_size: int=Form(12),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),watermark_text: str=Form(''),watermark_position: str=Form('bottom-right'),watermark_size: float=Form(6),watermark_opacity: float=Form(.72),watermark_color: str=Form('#FFFFFF'),watermark_weight: int=Form(700),watermark_margin: float=Form(3),watermark_outline: int=Form(2),watermark_outline_color: str=Form('#000000'),watermark_shadow: bool=Form(True),encoding_preset: str=Form('ultrafast'),threads: int=Form(0),fps: int=Form(25),quality_profile: str=Form('balanced'),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); name=name.strip()
    if not name or len(name)>80: raise HTTPException(400,'اسم القناة مطلوب وبحد أقصى 80 حرفاً')
    source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if watermark_position not in WATERMARK_POSITIONS: raise HTTPException(400,'موضع العلامة المائية غير صالح')
    if encoding_preset not in ENCODING_PRESETS: raise HTTPException(400,'إعداد الترميز غير صالح')
    if quality_profile not in QUALITY_PROFILES: raise HTTPException(400,'ملف معدل البت غير صالح')
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels()
    if len(channels)>=int(os.getenv('MAX_CHANNELS','12')): raise HTTPException(400,'وصلت للحد الأقصى للقنوات')
    c={'id':uuid.uuid4().hex[:10],'name':name,'source':source,'rtmp_destination':rtmp_destination.strip(),
       'hls_time':max(6,min(10,hls_time)),'hls_list_size':max(12,min(30,hls_list_size)),'qualities':normalize_qualities(qualities),
       'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers,
       'watermark_text':re.sub(r'[\r\n]+',' ',watermark_text).strip()[:120],'watermark_position':watermark_position,'watermark_size':clamp_float(watermark_size,2,15,6),'watermark_opacity':clamp_float(watermark_opacity,.1,1,.72),'watermark_color':watermark_color,'watermark_weight':700 if watermark_weight>=700 else 400,'watermark_margin':clamp_float(watermark_margin,0,20,3),'watermark_outline':clamp_int(watermark_outline,0,10,2),'watermark_outline_color':watermark_outline_color,'watermark_shadow':watermark_shadow,
       'encoding_preset':encoding_preset,'quality_profile':quality_profile,'threads':clamp_int(threads,0,4,0),'fps':clamp_int(fps,15,50,25)}
    channels.append(c); save_channels(channels)
    return {'ok':True,'channel':{'id':c['id'],'name':c['name'],'hls_url':f"/hls/{c['id']}/index.m3u8"}}

@app.patch('/api/channels/{cid}')
async def update_channel(cid: str,name: str=Form(...),source: str=Form(...),rtmp_destination: str=Form(''),qualities: str=Form('720p'),hls_time: int=Form(6),hls_list_size: int=Form(12),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),watermark_text: str=Form(''),watermark_position: str=Form('bottom-right'),watermark_size: float=Form(6),watermark_opacity: float=Form(.72),watermark_color: str=Form('#FFFFFF'),watermark_weight: int=Form(700),watermark_margin: float=Form(3),watermark_outline: int=Form(2),watermark_outline_color: str=Form('#000000'),watermark_shadow: bool=Form(True),encoding_preset: str=Form('ultrafast'),threads: int=Form(0),fps: int=Form(25),quality_profile: str=Form('balanced'),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token)
    name=name.strip()
    if not name or len(name)>80: raise HTTPException(400,'اسم القناة مطلوب وبحد أقصى 80 حرفاً')
    source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if watermark_position not in WATERMARK_POSITIONS: raise HTTPException(400,'موضع العلامة المائية غير صالح')
    if encoding_preset not in ENCODING_PRESETS: raise HTTPException(400,'إعداد الترميز غير صالح')
    if quality_profile not in QUALITY_PROFILES: raise HTTPException(400,'ملف معدل البت غير صالح')
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels(); c=next((x for x in channels if x['id']==cid),None)
    if not c: raise HTTPException(404,'القناة غير موجودة')
    was=process_alive(cid)
    c.update({'name':name,'source':source,'rtmp_destination':rtmp_destination.strip(),
        'qualities':normalize_qualities(qualities),'hls_time':max(6,min(10,hls_time)),
        'hls_list_size':max(12,min(30,hls_list_size)),'user_agent':user_agent,'referer':referer,
        'origin':origin,'custom_headers':custom_headers,'watermark_text':re.sub(r'[\r\n]+',' ',watermark_text).strip()[:120],
        'watermark_position':watermark_position,'watermark_size':clamp_float(watermark_size,2,15,6),'watermark_opacity':clamp_float(watermark_opacity,.1,1,.72),
        'watermark_color':watermark_color,'watermark_weight':700 if watermark_weight>=700 else 400,'watermark_margin':clamp_float(watermark_margin,0,20,3),
        'watermark_outline':clamp_int(watermark_outline,0,10,2),'watermark_outline_color':watermark_outline_color,'watermark_shadow':watermark_shadow,
        'encoding_preset':encoding_preset,'quality_profile':quality_profile,'threads':clamp_int(threads,0,4,0),'fps':clamp_int(fps,15,50,25)})
    save_channels(channels)
    if was: await start_process(c,clean=True,mark_desired=True)
    return {'ok':True,'restarted':was,'message':'تم تحديث القناة وإعادة تشغيلها' if was else 'تم حفظ تعديلات القناة'}

@app.post('/api/channels/{cid}/start')
async def start_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); c=get_channel(cid)
    async with restart_locks[cid]: p=await start_process(c,clean=True,mark_desired=True)
    return {'ok':True,'pid':p.pid,'hls_url':f"/hls/{cid}/index.m3u8"}

@app.post('/api/channels/{cid}/stop')
async def stop_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid)
    async with restart_locks[cid]:
        await stop_process(cid,forget=True,cleanup_hls=True)
    viewers.pop(cid,None)
    return {'ok':True,'hls_files_deleted':True,'message':'تم إيقاف القناة وحذف ملفات HLS وTS'}

@app.patch('/api/channels/{cid}/source')
async def change_source(cid: str,source: str=Form(...),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),rtmp_destination: str=Form(''),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    if rtmp_destination.strip(): rtmp_destination=safe_url(rtmp_destination,'وجهة RTMP',('rtmp://','rtmps://'))
    channels=load_channels(); c=next((x for x in channels if x['id']==cid),None)
    if not c: raise HTTPException(404,'القناة غير موجودة')
    was=process_alive(cid); c.update({'source':source,'rtmp_destination':rtmp_destination.strip() if rtmp_destination else c.get('rtmp_destination',''),'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers}); save_channels(channels)
    if was: await start_process(c,clean=True,mark_desired=True)
    return {'ok':True,'restarted':was,'message':'تم تحديث المصدر والوجهة؛ قد يحدث انقطاع قصير أثناء إعادة الاتصال'}

@app.delete('/api/channels/{cid}')
async def delete_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token)
    async with restart_locks[cid]: await stop_process(cid,forget=True,cleanup_hls=True)
    viewers.pop(cid,None)
    for logo in LOGOS.glob(f'{cid}.*'): logo.unlink(missing_ok=True)
    (WATERMARK_TEXTS/f'{cid}.txt').unlink(missing_ok=True)
    save_channels([c for c in load_channels() if c['id']!=cid]); shutil.rmtree(HLS/cid,ignore_errors=True); return {'ok':True}

@app.get('/api/channels/{cid}/logs')
def channel_logs(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid); p=LOGS/f'{cid}.log'
    return {'log':p.read_text(errors='replace')[-10000:] if p.exists() else ''}

@app.on_event('startup')
async def resume_channels():
    global watchdog_task
    for c in load_channels():
        try:
            if c.get('id') and c.get('source'):
                await start_process(c,clean=True,mark_desired=True)
        except Exception:
            # The watchdog will retry failed channels while keeping the panel available.
            continue
    watchdog_task=asyncio.create_task(supervise_channels())

@app.on_event('shutdown')
async def shutdown_processes():
    global watchdog_task
    if watchdog_task:
        watchdog_task.cancel()
        try: await watchdog_task
        except asyncio.CancelledError: pass
    for cid in list(processes): await stop_process(cid,forget=True)
