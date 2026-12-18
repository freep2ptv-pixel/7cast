import os, json, uuid, asyncio, signal, shutil
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

DATA = Path(os.getenv('DATA_DIR', '/data'))
LOGOS, HLS, LOGS = DATA/'logos', DATA/'hls', DATA/'logs'
for p in (LOGOS, HLS, LOGS): p.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA/'channels.json'
app = FastAPI(title='7CAST HLS Restreamer', docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory='app/static'), name='static')
app.mount('/hls', StaticFiles(directory=str(HLS), check_dir=False), name='hls')
ADMIN_TOKEN = os.getenv('ADMIN_TOKEN', '')
processes = {}


def authorize(token: Optional[str]):
    if ADMIN_TOKEN and token != ADMIN_TOKEN: raise HTTPException(401, 'رمز الإدارة غير صحيح')

def load_channels():
    try:
        data = json.loads(DB_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, list) else []
    except Exception: return []

def save_channels(channels):
    tmp = DB_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(channels, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(DB_FILE)

def get_channel(cid):
    c = next((x for x in load_channels() if x['id'] == cid), None)
    if not c: raise HTTPException(404, 'القناة غير موجودة')
    return c

def safe_url(value):
    value = (value or '').strip()
    allowed = ('http://','https://','rtmp://','rtmps://','rtsp://','rtsps://','srt://','udp://','tcp://','rtp://')
    if not value.lower().startswith(allowed) or any(x in value for x in ('\n','\r','\x00',' ')):
        raise HTTPException(400, 'رابط المصدر غير صالح أو بروتوكوله غير مدعوم')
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
    if len(pairs)>40 or sum(len(k)+len(v) for k,v in pairs)>8192: raise HTTPException(400, 'Headers أكبر من الحد المسموح')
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
    processes.pop(cid,None)

def build_ffmpeg(c):
    source=c['source']; headers=build_headers(c.get('user_agent',''),c.get('referer',''),c.get('origin',''),c.get('custom_headers',''))
    is_http=source.lower().startswith(('http://','https://'))
    if headers and not is_http: raise HTTPException(400,'Headers تعمل مع مصادر HTTP(S) فقط')
    logos=list(LOGOS.glob('watermark.*'))
    if not logos: raise HTTPException(400,'ارفع صورة الشعار أولاً')
    logo=logos[0]
    # Stretch watermark to the exact video frame; alpha=1 means fully opaque.
    filt='[1:v][0:v]scale2ref=w=main_w:h=main_h[wm0][base];[wm0]format=rgba,colorchannelmixer=aa=1[wm];[base][wm]overlay=0:0:shortest=1:format=auto[v]'
    outdir=HLS/c['id']; outdir.mkdir(parents=True,exist_ok=True)
    playlist=outdir/'index.m3u8'
    segment=str(outdir/'seg_%06d.ts')
    cmd=['ffmpeg','-hide_banner','-loglevel','warning','-nostdin','-y']
    if headers: cmd += ['-headers',headers]
    if c.get('user_agent','').strip(): cmd += ['-user_agent',c['user_agent'].strip()]
    if c.get('referer','').strip(): cmd += ['-referer',c['referer'].strip()]
    if source.lower().startswith(('rtsp://','rtsps://')): cmd += ['-rtsp_transport','tcp']
    cmd += ['-i',source,'-loop','1','-i',str(logo),'-filter_complex',filt,'-map','[v]','-map','0:a?','-c:v','libx264','-preset','ultrafast','-tune','zerolatency','-pix_fmt','yuv420p','-g','50','-keyint_min','50','-sc_threshold','0','-c:a','aac','-b:a','128k','-ar','44100','-f','hls','-hls_time',str(max(2,int(c.get('hls_time',4)))),'-hls_list_size',str(max(3,int(c.get('hls_list_size',8)))),'-hls_flags','delete_segments+append_list+independent_segments+omit_endlist','-hls_segment_filename',segment,str(playlist)]
    return cmd

async def start_process(c):
    cid=c['id']; await stop_process(cid)
    outdir=HLS/cid; outdir.mkdir(parents=True,exist_ok=True)
    # Remove stale playlist/segments so clients never read segments from an earlier run.
    for f in outdir.glob('*'): f.unlink(missing_ok=True)
    cmd=build_ffmpeg(c)
    log=open(LOGS/f'{cid}.log','ab',buffering=0)
    try: proc=await asyncio.create_subprocess_exec(*cmd,stdout=asyncio.subprocess.DEVNULL,stderr=log,start_new_session=True)
    except Exception as e:
        log.close(); raise HTTPException(500,f'تعذر تشغيل FFmpeg: {e}')
    processes[cid]=proc
    return proc

@app.get('/',response_class=HTMLResponse)
def home(): return Path('app/static/index.html').read_text(encoding='utf-8')

@app.get('/health')
def health(): return {'status':'ok','ffmpeg':shutil.which('ffmpeg') is not None}

@app.get('/api/channels')
def list_channels(x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token)
    return [{'id':c['id'],'name':c['name'],'source':c['source'],'running':process_alive(c['id']),'hls_url':f"/hls/{c['id']}/index.m3u8",'playlist_ready':(HLS/c['id']/'index.m3u8').exists()} for c in load_channels()]

@app.post('/api/logo')
async def upload_logo(file: UploadFile=File(...),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); ext=Path(file.filename or '').suffix.lower()
    if ext not in ('.png','.webp','.jpg','.jpeg'): raise HTTPException(400,'ارفع PNG أو WEBP أو JPG')
    data=await file.read()
    if len(data)>5*1024*1024: raise HTTPException(413,'حجم الشعار يجب ألا يتجاوز 5MB')
    for old in LOGOS.glob('watermark.*'): old.unlink(missing_ok=True)
    (LOGOS/f'watermark{ext}').write_bytes(data)
    return {'ok':True,'message':'تم رفع الشعار'}

@app.post('/api/channels')
async def create_channel(name: str=Form(...),source: str=Form(...),hls_time: int=Form(4),hls_list_size: int=Form(8),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); name=name.strip()
    if not name or len(name)>80: raise HTTPException(400,'اسم القناة مطلوب وبحد أقصى 80 حرفاً')
    source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    channels=load_channels()
    if len(channels)>=int(os.getenv('MAX_CHANNELS','12')): raise HTTPException(400,'وصلت للحد الأقصى للقنوات')
    c={'id':uuid.uuid4().hex[:10],'name':name,'source':source,'hls_time':max(2,min(10,hls_time)),'hls_list_size':max(3,min(30,hls_list_size)),'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers}
    channels.append(c); save_channels(channels)
    return {'ok':True,'channel':{'id':c['id'],'name':c['name'],'hls_url':f"/hls/{c['id']}/index.m3u8"}}

@app.post('/api/channels/{cid}/start')
async def start_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); c=get_channel(cid); p=await start_process(c)
    return {'ok':True,'pid':p.pid,'hls_url':f"/hls/{cid}/index.m3u8"}

@app.post('/api/channels/{cid}/stop')
async def stop_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid); await stop_process(cid); return {'ok':True}

@app.patch('/api/channels/{cid}/source')
async def change_source(cid: str,source: str=Form(...),user_agent: str=Form(''),referer: str=Form(''),origin: str=Form(''),custom_headers: str=Form(''),x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); source=safe_url(source); build_headers(user_agent,referer,origin,custom_headers)
    channels=load_channels(); c=next((x for x in channels if x['id']==cid),None)
    if not c: raise HTTPException(404,'القناة غير موجودة')
    was=process_alive(cid); c.update({'source':source,'user_agent':user_agent,'referer':referer,'origin':origin,'custom_headers':custom_headers}); save_channels(channels)
    if was: await start_process(c)
    return {'ok':True,'restarted':was,'message':'تم تحديث المصدر؛ قد يحدث انقطاع قصير أثناء إعادة الاتصال'}

@app.delete('/api/channels/{cid}')
async def delete_channel(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); await stop_process(cid); save_channels([c for c in load_channels() if c['id']!=cid]); shutil.rmtree(HLS/cid,ignore_errors=True); return {'ok':True}

@app.get('/api/channels/{cid}/logs')
def channel_logs(cid: str,x_admin_token: Optional[str]=Header(default=None)):
    authorize(x_admin_token); get_channel(cid); p=LOGS/f'{cid}.log'
    return {'log':p.read_text(errors='replace')[-10000:] if p.exists() else ''}

@app.on_event('startup')
async def resume_channels():
    # Recreate processes after Railway restarts; only channels with saved definitions.
    for c in load_channels():
        try: await start_process(c)
        except Exception: pass

@app.on_event('shutdown')
async def shutdown_processes():
    for cid in list(processes): await stop_process(cid)
