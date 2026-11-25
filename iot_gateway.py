"""Local file IPC -> authenticated Firebase REST + Telegram. No motor protection here."""
from __future__ import annotations
import argparse, hashlib, json, math, os, sqlite3, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
import requests

FAULTS = {0:'None',1:'Overload',2:'AB feeder short circuit',3:'Undervoltage',4:'Overvoltage',5:'Phase loss',6:'Voltage imbalance',7:'Overheating'}
STATES = {0:'Ready / stopped',1:'Starting',2:'Running',3:'Tripped'}

CONFIG_KEYS = ('FIREBASE_DATABASE_URL','FIREBASE_API_KEY','FIREBASE_EMAIL','FIREBASE_PASSWORD',
    'TELEGRAM_BOT_TOKEN','TELEGRAM_ALERT_CHAT_ID','TELEGRAM_ALLOWED_USER_IDS','TELEGRAM_ALLOWED_CHAT_IDS')
DEFAULT_CONFIG = Path(__file__).resolve().parent/'local_settings'/'gateway.json'

def load_config(path=DEFAULT_CONFIG):
    """Saved local settings override inherited shell variables; old commands still work."""
    config = dict(os.environ)
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved,dict) or any(k not in CONFIG_KEYS or not isinstance(v,str) for k,v in saved.items()):
            raise ValueError('Invalid gateway settings; run CHANGE_SETTINGS.cmd.')
        config.update(saved)
    return config

def decode(line: str, acquired: float | None = None) -> dict:
    a=[float(x) for x in line.strip().split(',') if x]
    if len(a)!=37 or not all(math.isfinite(v) for v in a):
        raise ValueError('Expected 36 finite model measurements and acquisition epoch')
    acquired=a[36]
    return dict(motor='motor1', phase_v=a[0:3], current_a=a[3:6], line_v=a[6:9],
        vuf_pct=a[9], rpm=a[10], temperature_c=a[11], breaker_command=bool(a[12]),
        contactor_command=bool(a[13]), state=STATES.get(int(a[14]),'Unknown'),
        fault_code=int(a[15]), fault=FAULTS.get(int(a[15]),'Unknown'), exposure=a[16],
        detection_s=a[17], trip_s=a[18], isolation_s=a[19], reset_permitted=bool(a[20]),
        lost_phase=int(a[21]), initiation_s=a[22], shaft_degrees=a[26], simulation_s=a[27],
        trip_evidence=dict(phase_v=a[28:31],current_a=a[31:34],temperature_c=a[34],rpm=a[35]),
        acquired_utc=datetime.fromtimestamp(acquired or time.time(),timezone.utc).isoformat(),
        acquired_epoch=acquired or time.time())

class Firebase:
    def __init__(self, config):
        self.c=config; self.token=''; self.expires=0
    def request(self, method, path, value=None):
        if time.time()>self.expires:
            r=requests.post('https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword',
                params={'key':self.c['FIREBASE_API_KEY']},json={'email':self.c['FIREBASE_EMAIL'],
                'password':self.c['FIREBASE_PASSWORD'],'returnSecureToken':True},timeout=8)
            r.raise_for_status(); auth=r.json(); self.token=auth['idToken']; self.expires=time.time()+int(auth['expiresIn'])-60
        r=requests.request(method,self.c['FIREBASE_DATABASE_URL'].rstrip('/')+'/motors/motor1/'+path+'.json',
            params={'auth':self.token},json=value,timeout=8)
        if r.status_code==401: self.expires=0
        r.raise_for_status(); return r.json()

def authorized(message, users, chats, now):
    return (message.get('text','').strip()=='/stop'
        and str(message.get('from',{}).get('id','')) in users
        and str(message.get('chat',{}).get('id','')) in chats
        and message.get('chat',{}).get('type')=='private'
        and 0<=now-message.get('date',0)<=30)

def fresh(data, now, max_age):
    return data is not None and 0 <= now-data['acquired_epoch'] <= max_age

def telegram(token, method, payload):
    r=requests.post(f'https://api.telegram.org/bot{token}/{method}',json=payload,timeout=8)
    r.raise_for_status(); data=r.json()
    if not data.get('ok'): raise RuntimeError('Telegram rejected request')
    return data['result']

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--offline',action='store_true')
    parser.add_argument('--once',action='store_true'); parser.add_argument('--ipc-dir',type=Path,default=Path(__file__).parent/'runtime')
    parser.add_argument('--state-dir',type=Path,help='Optional durable gateway state folder')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG,help='Saved private gateway JSON settings')
    args=parser.parse_args(); root=args.ipc_dir; root.mkdir(exist_ok=True,parents=True)
    state_dir=args.state_dir or Path(__file__).parent/'runtime'; state_dir.mkdir(exist_ok=True,parents=True)
    db=sqlite3.connect(state_dir/'gateway.sqlite')
    db.execute('CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,payload TEXT,firebase INTEGER DEFAULT 0,telegram INTEGER DEFAULT 0)')
    db.execute('CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT)'); db.commit()
    def get(key,default='0'):
        row=db.execute('SELECT value FROM kv WHERE key=?',(key,)).fetchone(); return row[0] if row else default
    def put(key,value):
        db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)',(key,str(value))); db.commit()
    cfg=load_config(args.config); needed=['FIREBASE_DATABASE_URL','FIREBASE_API_KEY','FIREBASE_EMAIL','FIREBASE_PASSWORD']
    if not args.offline and any(not cfg.get(k) for k in needed):
        raise SystemExit('Run START_PROJECT.cmd to save settings, set Firebase environment variables, or use --offline.')
    firebase=None if args.offline else Firebase(cfg)
    token='' if args.offline else cfg.get('TELEGRAM_BOT_TOKEN','')
    users={x.strip() for x in cfg.get('TELEGRAM_ALLOWED_USER_IDS','').split(',') if x.strip()}
    chats={x.strip() for x in cfg.get('TELEGRAM_ALLOWED_CHAT_IDS','').split(',') if x.strip()}
    status={'firebase':'not configured' if args.offline else 'pending','telegram':'not configured' if not token else 'pending'}
    latest=None; last_mtime=0; last_upload=0; last_poll=0; pending_stop=None
    next_fb_event=0; next_tg_event=0
    stopfile=root/'motor_stop.request'; stopfile.unlink(missing_ok=True)
    print('Gateway ready. Local protection remains entirely in Simulink.',flush=True)
    while True:
        now=time.time()
        source=root/'motor_telemetry.csv'
        try:
            if source.exists() and source.stat().st_mtime_ns!=last_mtime:
                last_mtime=source.stat().st_mtime_ns; latest=decode(source.read_text(),source.stat().st_mtime)
                (state_dir/'latest.json').write_text(json.dumps(latest,indent=2))
            eventpath=root/'motor_events.csv'
            if eventpath.exists():
                pos=int(get('event_offset')); size=eventpath.stat().st_size
                if pos>size: pos=0
                with eventpath.open('rb') as f:
                    f.seek(pos)
                    while raw:=f.readline():
                        if not raw.endswith(b'\n'): break
                        key=hashlib.sha256(str(pos).encode()+raw).hexdigest()[:24]
                        event=decode(raw.decode(),eventpath.stat().st_mtime); event['event_id']=key
                        db.execute('INSERT OR IGNORE INTO events(id,payload) VALUES (?,?)',(key,json.dumps(event))); pos=f.tell()
                put('event_offset',pos)
        except (OSError,ValueError): status['ipc']='waiting for complete model frame'
        if firebase and latest is not None and now-last_upload>=3 and fresh(latest,now,15):
            try:
                firebase.request('PUT','latest',{**latest,'gateway_status':status,'uploadedAt':{'.sv':'timestamp'}})
                status['firebase']='API accepted'; last_upload=now
            except Exception as e:
                status['firebase']='failed: '+type(e).__name__; last_upload=now
        for key,payload,fb_sent,tg_sent in db.execute('SELECT id,payload,firebase,telegram FROM events WHERE firebase=0 OR telegram=0').fetchall():
            event=json.loads(payload)
            if firebase and not fb_sent and now>=next_fb_event:
                try:
                    firebase.request('PUT','events/'+key,event); db.execute('UPDATE events SET firebase=1 WHERE id=?',(key,)); db.commit()
                except Exception as e:
                    status['firebase']='event queued: '+type(e).__name__; next_fb_event=now+3
            if token and not tg_sent and now>=next_tg_event:
                try:
                    target=cfg['TELEGRAM_ALERT_CHAT_ID']; evidence=event['trip_evidence']
                    text=(f"MOTOR PROTECTION ALERT\nMotor: motor1\nFault: {event['fault']}\n"
                        f"State: {event['state']}\nSimulation trip: {event['trip_s']:.6f} s\n"
                        f"Recorded UTC: {event['acquired_utc']}\nTrip current A: {evidence['current_a']}\n"
                        f"Trip voltage V: {evidence['phase_v']}\nWinding: {evidence['temperature_c']:.1f} C\n"
                        f"Breaker command: {'CLOSED' if event['breaker_command'] else 'OPEN'}\n"
                        f"Isolation: {event['isolation_s']:.6f} s\nEvent: {key}")
                    answer=telegram(token,'sendMessage',{'chat_id':target,'text':text})
                    status['telegram']='API accepted; message '+str(answer['message_id'])
                    db.execute('UPDATE events SET telegram=1 WHERE id=?',(key,)); db.commit()
                except Exception as e:
                    status['telegram']='event queued: '+type(e).__name__; next_tg_event=now+3
        if token and now-last_poll>=1:
            try:
                updates=telegram(token,'getUpdates',{'offset':int(get('telegram_offset')),'timeout':0,'allowed_updates':['message']})
                for update in updates:
                    put('telegram_offset',int(update['update_id'])+1)
                    m=update.get('message',{}); accepted=authorized(m,users,chats,time.time())
                    with (state_dir/'commands.jsonl').open('a') as log:
                        log.write(json.dumps({'update':update['update_id'],'accepted':accepted,'utc':now})+'\n')
                    if accepted:
                        if fresh(latest,now,5):
                            staging=root/'motor_stop.tmp'; staging.write_text(str(time.time()+5)); staging.replace(stopfile); pending_stop=(m['chat']['id'],now)
                            telegram(token,'sendMessage',{'chat_id':m['chat']['id'],'text':'Remote Stop accepted; waiting for measured contactor/current confirmation.'})
                        else:
                            telegram(token,'sendMessage',{'chat_id':m['chat']['id'],'text':'Remote Stop rejected: no fresh running-model telemetry.'})
                last_poll=now
            except Exception as e: status['telegram']='poll failed: '+type(e).__name__; last_poll=now
        if pending_stop and latest:
            chat,requested=pending_stop
            if latest['acquired_epoch']>requested and not latest['contactor_command'] and max(latest['current_a'])<0.1:
                try:
                    telegram(token,'sendMessage',{'chat_id':chat,'text':f"Contactor commanded OPEN and feeder current below 0.1 A. Shaft speed {latest['rpm']:.1f} rpm."})
                    pending_stop=None
                except Exception: pass
            elif now-requested>5:
                stopfile.unlink(missing_ok=True); pending_stop=None
        (state_dir/'gateway_status.json').write_text(json.dumps({**status,'updated_epoch':now},indent=2))
        if args.once:
            print(json.dumps({'received_model_frame':latest is not None,**status})); db.close(); break
        time.sleep(0.2)

if __name__=='__main__': main()
