"""Local Bilibili live monitor with Windows native TLS verification."""
from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import datetime as dt
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

TZ = dt.timezone(dt.timedelta(hours=8))
DEFAULT_CONFIG = {
    'version': 2, 'provider': 'serverchan_turbo', 'enabled': False, 'interval': 10, 'auto_open': False,
    'notify_existing': False, 'daily_limit': 5,
    'desktop_notify': True, 'desktop_sound': True,
    'sound_tone': 'classic', 'sound_filename': '', 'sound_volume': 80,
    'wechat_notify': False, 'qq_notify': False,
    'rooms': [],
}


def time_text(ts=None):
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time(), TZ).strftime('%m-%d %H:%M:%S')


def retry_file_access(operation):
    """Windows readers/security scanners can briefly deny replace or read access."""
    for delay in (.05, .1, .2, .4, .5, None):
        try:
            return operation()
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        retry_file_access(lambda: os.replace(tmp, path))
    finally:
        # Cleanup must not replace the original error, or fail a successful save.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def load_json(path: Path, default=None):
    try:
        return json.loads(retry_file_access(lambda: path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return default


def room_id(value):
    value = str(value).strip()
    if not value.isdigit():
        p = urllib.parse.urlparse(value)
        if p.scheme not in ('https', 'http') or p.hostname != 'live.bilibili.com' or p.port:
            raise ValueError('请填写 live.bilibili.com 的直播间链接或纯数字房间号。')
        value = p.path.strip('/')
    if not re.fullmatch(r'[0-9]{1,16}', value) or not 0 < int(value) < 2**53:
        raise ValueError('直播间号应为有效的正整数。')
    return str(int(value))


def validate_config(config):
    result = dict(DEFAULT_CONFIG, **config)
    if config.get('provider') != 'serverchan_turbo':
        result.update(version=2, provider='serverchan_turbo', daily_limit=5)
    result['interval'] = int(result['interval'])
    if not 5 <= result['interval'] <= 300:
        raise ValueError('检查间隔须在 5 至 300 秒之间，建议保持 10 秒。')
    result['daily_limit'] = max(1, min(1000, int(result['daily_limit'])))
    if result['sound_tone'] not in ('classic','bell','urgent','custom'):
        result['sound_tone'] = 'classic'
    if not isinstance(result['sound_filename'],str):
        result['sound_filename'] = ''
    try:
        result['sound_volume'] = max(1,min(100,int(result['sound_volume'])))
    except (ValueError,TypeError,OverflowError):
        result['sound_volume'] = DEFAULT_CONFIG['sound_volume']
    rooms = []
    for item in result['rooms']:
        rid = room_id(item['id'])
        if rid not in {r['id'] for r in rooms}:
            rooms.append({'id': rid, 'name': str(item.get('name') or rid).strip()[:80]})
    if len(rooms)>30:
        raise ValueError('最多可配置 30 个直播间。')
    if not rooms:
        result['enabled'] = False
    elif 'wechat_notify' not in config:
        result['wechat_notify'] = True  # Preserve older profiles with a configured room.
    result['rooms'] = rooms
    return result


def monitoring_enabled(home, config):
    # Exit ends this session. Pause is a persistent setting, including after login.
    return config['enabled'] and not (Path(home)/'exit.request').exists()


class Settings:
    def __init__(self, home):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / 'config.json'
        if not self.path.exists():
            self.save(DEFAULT_CONFIG)

    def load(self):
        return validate_config(load_json(self.path))

    def save(self, config):
        atomic_json(self.path, validate_config(config))


class Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]


def dpapi(raw: bytes, decrypt=False):
    if os.name != 'nt':
        raise RuntimeError('密钥保存仅支持 Windows DPAPI。')
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    output = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(source), 'BiliLiveMonitor', None, None, None, 1, ctypes.byref(output))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel.LocalFree(output.pbData)


class Vault:
    filename = 'serverchan.dpapi'

    def __init__(self, home):
        self.path = Path(home) / self.filename

    def get(self):
        if not self.path.exists():
            return ''
        return dpapi(self.path.read_bytes(), decrypt=True).decode('utf-8')

    def validate(self, token):
        if not valid_sendkey(token):
            raise ValueError('请粘贴 Server酱 Turbo 的完整 SendKey（大写 SCT 开头）。')

    def set(self, token):
        token = token.strip()
        self.validate(token)
        encrypted = dpapi(token.encode('utf-8'))
        temp = self.path.with_suffix('.tmp')
        temp.write_bytes(encrypted)
        os.replace(temp, self.path)


class ApiError(Exception):
    def __init__(self, message, kind='api'):
        super().__init__(message)
        self.kind = kind


def valid_sendkey(value):
    return bool(re.fullmatch(r'SCT[A-Za-z0-9_-]{13,253}', value))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ApiError('服务器返回了意外跳转；本次请求已停止。')


@lru_cache(maxsize=1)
def tls_context():
    if os.name == 'nt':
        import truststore
        # Use Windows chain building, including intermediate certificate updates.
        # Hostname and certificate verification remain required.
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return ssl.create_default_context()


def request_json(url, body=None, headers=None, timeout=12):
    # Fixed HTTPS endpoints. Turbo requires SendKey in its URL path; never log URLs.
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8'))
    req.add_header('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36')
    req.add_header('Accept', 'application/json')
    if body is not None:
        req.add_header('Content-Type', 'application/json; charset=utf-8')
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=tls_context())).open(req, timeout=timeout) as response:
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise ApiError('接口响应过大。')
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ApiError('接口返回格式已变化。')
            return result
    except urllib.error.HTTPError as exc:
        raise ApiError(f'HTTP {exc.code}') from None
    except ssl.SSLCertVerificationError:
        raise ApiError('HTTPS 证书验证失败，请检查系统时间及网络证书。', kind='certificate') from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise ApiError('HTTPS 证书验证失败，请检查系统时间及网络证书。', kind='certificate') from None
        raise ApiError('网络连接失败或超时') from None
    except (OSError, TimeoutError):
        raise ApiError('网络连接失败或超时') from None
    except (ValueError, UnicodeError):
        raise ApiError('接口没有返回有效 JSON') from None


class BiliClient:
    def call(self, path, **params):
        url = 'https://api.live.bilibili.com/' + path + '?' + urllib.parse.urlencode(params)
        response = request_json(url, headers={'Referer': 'https://live.bilibili.com/'})
        if response.get('code') != 0 or not isinstance(response.get('data'), dict):
            raise ApiError(f'B 站接口异常，返回码 {response.get("code", "缺失")}')
        return response['data']

    def poll(self, rid):
        begin = time.monotonic()
        d = self.call('room/v1/Room/room_init', id=room_id(rid))
        if d.get('live_status') not in (0, 1, 2) or not d.get('room_id'):
            raise ApiError('B 站状态字段已变化')
        stamp = d.get('live_time', 0)
        stamp = int(stamp) if isinstance(stamp, (float, int)) and stamp > 0 else 0
        return {'room_id': room_id(d['room_id']), 'uid': d.get('uid', 0),
                'live': int(d['live_status'] == 1), 'live_start': stamp,
                'observed_at': time.time(), 'latency_ms': round((time.monotonic() - begin) * 1000)}

    def details(self, rid):
        return self.call('room/v1/Room/get_info', room_id=room_id(rid))

    def resolve(self, rid):
        snap = self.poll(rid)
        name = snap['room_id']
        try:
            d = self.call('live_user/v1/Master/info', uid=snap['uid'])
            name = d.get('info', {}).get('uname') or name
        except ApiError:
            pass
        return {'id': snap['room_id'], 'name': name}


def transition(previous, snap, now, notify_existing=False):
    """Return state and an optional event identity. Failures never enter this function."""
    if previous is None or previous.get('live') is None:
        current = dict(snap, offline_count=0, generation=0)
        if snap['live']:
            key = f'{snap["room_id"]}:{snap["live_start"]}' if snap['live_start'] else f'{snap["room_id"]}:g0'
            current['active_key'] = key
            return current, key if notify_existing else None
        current['active_key'] = ''
        return current, None
    state = dict(previous)
    state.update(observed_at=now, latency_ms=snap['latency_ms'], room_id=snap['room_id'], uid=snap['uid'])
    if not snap['live']:
        state['offline_count'] = state.get('offline_count', 0) + 1
        if state['offline_count'] >= 2:
            state['live'] = 0
        return state, None
    state['offline_count'] = 0
    changed = bool(snap['live_start'] and previous.get('live_start') and snap['live_start'] != previous['live_start'])
    became_live = not previous['live'] or changed
    state['live'] = 1
    if snap['live_start']:
        state['live_start'] = snap['live_start']
    if not became_live:
        if snap['live_start'] and not previous.get('live_start'):
            state['active_key'] = f'{snap["room_id"]}:{snap["live_start"]}'
        return state, None
    state['generation'] = state.get('generation', 0) + 1
    key = f'{snap["room_id"]}:{snap["live_start"]}' if snap['live_start'] else f'{snap["room_id"]}:g{state["generation"]}'
    oldkey = state.get('active_key')
    state['active_key'] = key
    return state, key if key != oldkey else None


class Store:
    def __init__(self, home):
        self.path = Path(home) / 'state.sqlite3'
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS states (room TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
                    next_try REAL NOT NULL DEFAULT 0, receipt TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '', opened INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS attempts (ts REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            ''')
            if 'provider' not in {r[1] for r in db.execute('PRAGMA table_info(attempts)')}:
                db.execute("ALTER TABLE attempts ADD COLUMN provider TEXT NOT NULL DEFAULT 'pushplus'")
            if 'desktop_alerted' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN desktop_alerted INTEGER NOT NULL DEFAULT 0')
                # Existing events must not become new popups after this upgrade.
                db.execute('UPDATE events SET desktop_alerted=1')
            # Historical events stay inert on new channels. Empty means no record.
            columns = {r[1] for r in db.execute('PRAGMA table_info(events)')}
            for name in ('qq_status','qq_receipt','qq_error','desktop_result'):
                if name not in columns:
                    db.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            marker = db.execute("SELECT value FROM meta WHERE key='provider'").fetchone()
            if not marker or marker[0] != 'serverchan_turbo':
                db.execute("UPDATE events SET status='cancelled',error='更换推送渠道，旧队列已取消。' WHERE status IN ('pending','retry')")
                db.execute("DELETE FROM meta WHERE key='push_paused'")
                db.execute("INSERT OR REPLACE INTO meta VALUES ('provider','serverchan_turbo')")

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def meta(self, key, value=None):
        with self.db() as db:
            if value is not None:
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, str(value)))
                return value
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return row[0] if row else ''

    def ingest(self, room, snap, config, now=None):
        now = now or time.time()
        with self.db() as db:
            old = db.execute('SELECT value FROM states WHERE room=?', (room['id'],)).fetchone()
            state, key = transition(json.loads(old[0]) if old else None, snap, now, config['notify_existing'])
            state['error'] = ''
            state['name'] = room['name']
            db.execute('INSERT OR REPLACE INTO states VALUES (?,?)', (room['id'], json.dumps(state)))
            if key:
                payload = dict(snap, name=room['name'], test=False)
                wx = 'pending' if config.get('wechat_notify',True) else 'off'
                qq = 'pending' if config.get('qq_notify',False) else 'off'
                local = 'pending' if config.get('desktop_notify',True) else 'off'
                cur = db.execute('INSERT OR IGNORE INTO events (id,payload,status,created,updated,qq_status,desktop_result) VALUES (?,?,?,?,?,?,?)',
                                 (key,json.dumps(payload),wx,now,now,qq,local))
                return key if cur.rowcount else None

    def error(self, rid, message):
        with self.db() as db:
            old = db.execute('SELECT value FROM states WHERE room=?', (rid,)).fetchone()
            value = json.loads(old[0]) if old else {'live': None, 'observed_at': 0}
            value['error'] = message
            # An error-only row is visible in the panel but never a baseline snapshot.
            db.execute('INSERT OR REPLACE INTO states VALUES (?,?)', (rid, json.dumps(value)))
        self.meta('last_error', f'{time_text()} 房间 {rid}：{message}')

    def states(self):
        with self.db() as db:
            return {r['room']: json.loads(r['value']) for r in db.execute('SELECT * FROM states')}

    def add_test(self, now=None):
        now = now or time.time()
        key = 'test:' + uuid.uuid4().hex
        with self.db() as db:
            db.execute('INSERT INTO events (id,payload,status,created,updated) VALUES (?,?,?,?,?)',
                       (key, json.dumps({'test': True, 'observed_at': now}), 'pending', now, now))
        return key

    def events(self, count=100):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM events ORDER BY created DESC LIMIT ?', (count,))]

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE events SET status='unknown',error='发送期间程序退出；为避免重复推送，未自动重发。' WHERE status='sending'")
            db.execute("UPDATE events SET qq_status='unknown',qq_error='QQ 发送中断，未重发。' WHERE qq_status='sending'")
            db.execute("UPDATE events SET desktop_result='unknown' WHERE desktop_result='pending' AND desktop_alerted=1")

    def recover_tests(self):
        # Tests belong to the singleton controller, independent of monitor restarts.
        with self.db() as db:
            db.execute("UPDATE events SET status='unknown' WHERE status='testing'")
            db.execute("UPDATE events SET qq_status='unknown' WHERE qq_status='testing'")
            db.execute("UPDATE events SET desktop_result='unknown' WHERE desktop_result='testing'")

    def expire_test(self,key,column):
        if column not in ('status','qq_status','desktop_result'):
            raise ValueError('Invalid channel')
        with self.db() as db:
            db.execute(f"UPDATE events SET {column}='unknown' WHERE id=? AND {column}='testing'",(key,))
            return db.execute(f'SELECT {column} FROM events WHERE id=?',(key,)).fetchone()[0]

    def cancel_channel(self, channel):
        col = {'wechat':'status','qq':'qq_status','desktop':'desktop_result'}[channel]
        with self.db() as db:
            db.execute(f"UPDATE events SET {col}='off' WHERE {col} IN ('pending','retry')")

    @staticmethod
    def check_budget(db, provider, now, limit):
        midnight = dt.datetime.fromtimestamp(now,TZ).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        daily = db.execute('SELECT count(*) FROM attempts WHERE ts>=? AND provider=?',(midnight,provider)).fetchone()[0]
        if daily >= limit:
            return '已达到今日发送上限，明日可重试。'
        if provider == 'qmsg':
            if db.execute('SELECT 1 FROM attempts WHERE provider=? AND ts>? LIMIT 1',(provider,now-3.2)).fetchone():
                return 'QQ 发送间隔至少 3 秒，请稍后再试。'
        elif db.execute('SELECT count(*) FROM attempts WHERE provider=? AND ts>?',(provider,now-60)).fetchone()[0] >= 4:
            return '微信发送过于频繁，请稍后再试。'
        return ''

    def reserve_test(self, channel, config, now=None):
        """No worker queue: testing a disabled channel never enables it."""
        now = now or time.time()
        key = 'test:' + uuid.uuid4().hex
        provider, limit = {'qq':('qmsg',500),'wechat':('serverchan_turbo',config['daily_limit'])}[channel]
        payload = json.dumps({'test':True,'channel':channel,'observed_at':now})
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            error = self.check_budget(db,provider,now,limit)
            if error:
                raise ValueError(error)
            wx,qq = ('testing','') if channel=='wechat' else ('','testing')
            db.execute('INSERT INTO events (id,payload,status,qq_status,created,updated,desktop_alerted,opened) VALUES (?,?,?,?,?,?,1,1)',
                       (key,payload,wx,qq,now,now))
            db.execute('INSERT INTO attempts(ts,provider) VALUES (?,?)',(now,provider))
        return {'id':key,'payload':payload}

    def reserve_simulation(self, room, config, errors, now=None):
        """One history row, independent budgets. The controller owns all test jobs."""
        now = now or time.time()
        key = 'simulation:' + uuid.uuid4().hex
        payload = json.dumps(dict(simulation=True, test=False, room_id=room_id(room['id']),
                                  name=room['name'], observed_at=now, live_start=0))
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            def reserve(channel, provider, limit):
                if not config[channel+'_notify']:
                    return 'off',''
                error = errors.get(channel) or self.check_budget(db,provider,now,limit)
                if error:
                    return 'skipped',error
                db.execute('INSERT INTO attempts(ts,provider) VALUES (?,?)',(now,provider))
                return 'testing',''
            wx,wx_error = reserve('wechat','serverchan_turbo',config['daily_limit'])
            qq,qq_error = reserve('qq','qmsg',500)
            pc = 'testing' if config['desktop_notify'] else 'off'
            if wx == qq == pc == 'off':
                raise ValueError('请先开启至少一个提醒渠道，再进行模拟开播。')
            db.execute('''INSERT INTO events
                       (id,payload,status,error,qq_status,qq_error,desktop_result,created,updated,desktop_alerted,opened)
                       VALUES (?,?,?,?,?,?,?,?,?,1,1)''',(key,payload,wx,wx_error,qq,qq_error,pc,now,now))
            return dict(db.execute('SELECT * FROM events WHERE id=?',(key,)).fetchone())

    def claim(self, config, now=None):
        now = now or time.time()
        if not config.get('wechat_notify',True) or self.meta('push_paused'):
            return None
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE events SET status='expired',error='超过 10 分钟，已取消过期提醒。' WHERE status IN ('pending','retry') AND created<?", (now-600,))
            if self.check_budget(db,'serverchan_turbo',now,config['daily_limit']):
                return None
            allowed = {r['id'] for r in config['rooms']}
            rows = db.execute("SELECT * FROM events WHERE status IN ('pending','retry') AND next_try<=? ORDER BY created", (now,)).fetchall()
            for row in rows:
                payload = json.loads(row['payload'])
                if not payload.get('test') and payload['room_id'] not in allowed:
                    db.execute("UPDATE events SET status='cancelled',error='直播间已从监测列表移除。' WHERE id=?", (row['id'],))
                    continue
                db.execute("UPDATE events SET status='sending',tries=tries+1,updated=? WHERE id=?", (now,row['id']))
                db.execute("INSERT INTO attempts (ts,provider) VALUES (?,'serverchan_turbo')", (now,))
                return dict(row, tries=row['tries']+1)

    def finish(self, key, outcome, now=None):
        now = now or time.time()
        with self.db() as db:
            db.execute('UPDATE events SET status=?,updated=?,receipt=?,error=?,next_try=? WHERE id=?',
                       (outcome['status'], now, outcome.get('receipt',''), outcome.get('error',''), now+60, key))
        if outcome.get('pause'):
            self.meta('push_paused', outcome['error'])

    def claim_qq(self, config, now=None):
        if not config.get('qq_notify',False):
            return None
        now = now or time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE events SET qq_status='expired' WHERE qq_status='pending' AND created<?",(now-600,))
            pending = db.execute("SELECT id,payload FROM events WHERE qq_status='pending' ORDER BY created").fetchall()
            if not pending or self.check_budget(db,'qmsg',now,500):
                return None
            rooms = {r['id'] for r in config['rooms']}
            for row in pending:
                if json.loads(row['payload']).get('room_id') not in rooms:
                    db.execute("UPDATE events SET qq_status='cancelled' WHERE id=?",(row['id'],))
                    continue
                db.execute("UPDATE events SET qq_status='sending' WHERE id=?",(row['id'],))
                db.execute("INSERT INTO attempts(ts,provider) VALUES (?,'qmsg')",(now,))
                return dict(row)

    def finish_qq(self, key, outcome):
        with self.db() as db:
            db.execute('UPDATE events SET qq_status=?,qq_receipt=?,qq_error=? WHERE id=?',
                       (outcome['status'],outcome.get('receipt',''),outcome.get('error',''),key))

    def finish_desktop(self, key, result):
        with self.db() as db:
            db.execute('UPDATE events SET desktop_result=? WHERE id=?',(result,key))

    def daily_used(self, now=None, provider='serverchan_turbo'):
        now = now or time.time()
        midnight = dt.datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self.db() as db:
            return db.execute("SELECT count(*) FROM attempts WHERE ts>=? AND provider=?",(midnight,provider)).fetchone()[0]

    def claim_desktop(self, config, now=None):
        """Independent of push quota/results; claim each recent live event once."""
        now = now or time.time()
        allowed = {r['id'] for r in config['rooms']}
        selected = []
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute('SELECT id,payload,created,desktop_result FROM events WHERE desktop_alerted=0').fetchall():
                db.execute('UPDATE events SET desktop_alerted=1 WHERE id=?', (row['id'],))
                payload = json.loads(row['payload'])
                if (config.get('desktop_notify', True) and row['desktop_result']!='off' and not payload.get('test')
                        and 0 <= now-row['created'] < 120 and payload['room_id'] in allowed):
                    selected.append(row['id'])
                elif row['desktop_result']=='pending':
                    db.execute("UPDATE events SET desktop_result='cancelled' WHERE id=?",(row['id'],))
        return selected

    def event_payload(self, key):
        with self.db() as db:
            row = db.execute('SELECT payload FROM events WHERE id=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def pending_open(self, config, now=None):
        now = now or time.time()
        allowed = {r['id'] for r in config['rooms']}
        with self.db() as db:
            for row in db.execute('SELECT id,payload,created FROM events WHERE opened=0').fetchall():
                payload = json.loads(row['payload'])
                db.execute('UPDATE events SET opened=1 WHERE id=?', (row['id'],))
                if config['auto_open'] and not payload.get('test') and now-row['created']<60 and payload['room_id'] in allowed:
                    yield payload['room_id']


def send_push(token, event, client=None):
    if not valid_sendkey(token):
        return {'status':'failed', 'pause':True, 'error':'SendKey 格式不正确，请填写 SCT 开头的 Turbo 密钥。'}
    p = json.loads(event['payload'])
    if p.get('simulation'):
        name = re.sub(r'[\r\n\t]+',' ',p['name']).replace('`','ˋ')
        title = f'模拟开播测试 · {name[:20]}'
        content = (f'这是模拟开播提醒，主播的实际状态未改变。\n\n'
                   f'主播：`{name}`\n\n测试时间：{time_text(p["observed_at"])}（北京时间）')
    elif p.get('test'):
        title = 'B站开播提醒 · 测试消息'
        content = f'本机后台监测已连接 Server酱 Turbo。\n\n测试时间：{time_text(p["observed_at"])}（北京时间）\n\n收到这条微信即可确认手机通道可用。'
    else:
        name = re.sub(r'[\r\n\t]+', ' ', p['name'])
        title = f'{name[:27]} 开播了'
        stream_title = ''
        try:
            stream_title = (client or BiliClient()).details(p['room_id']).get('title','')
        except Exception:
            pass
        url = 'https://live.bilibili.com/' + room_id(p['room_id'])
        # External text is code-quoted so names/titles cannot insert Markdown links/images.
        safe_name = name.replace('`','ˋ')
        safe_title = re.sub(r'[\r\n]+',' ',str(stream_title)).replace('`','ˋ')
        content = f'主播：`{safe_name}`\n\n标题：`{safe_title}`\n\n检测时间：{time_text(p["observed_at"])}（北京时间）'
        if p['live_start']:
            content += f'\n\n接口开播时间：{time_text(p["live_start"])}（北京时间）'
        content += f'\n\n[打开直播间]({url})'
    try:
        result = request_json(f'https://sctapi.ftqq.com/{token}.send',
                              body={'title':title,'desp':content,'noip':1}, timeout=15)
    except ApiError as exc:
        if exc.kind == 'certificate':
            return {'status':'failed', 'pause':True, 'error':'HTTPS 证书验证失败，请检查系统时间及网络证书。本次消息未发送。'}
        return {'status':'unknown', 'error':'发送连接异常，投递结果未知；为避免重复提醒未自动重发。'}
    code = result.get('code')
    if code == 0:
        data = result.get('data')
        if not isinstance(data, dict) or data.get('errno', 0) in (0, '0', None):
            receipt = str(data.get('pushid','')) if isinstance(data,dict) else ''
            if not re.fullmatch(r'[0-9]{1,64}',receipt):
                receipt = ''
            return {'status':'submitted', 'receipt':receipt}
        code = data.get('errno')
    # Response messages may echo the secret URL. Persist only a scrubbed summary.
    detail = str(result.get('message') or result.get('info') or result.get('msg') or '')
    detail = detail.replace(token,'[密钥已隐藏]')
    detail = re.sub(r'https?://\S+', '[链接已隐藏]', detail)
    detail = re.sub(r'SCT[A-Za-z0-9_-]+', '[密钥已隐藏]', detail)[:160]
    safe_code = code if isinstance(code,int) else '未知'
    error = f'Server酱返回码 {safe_code}' + (f'：{detail}' if detail else '；请检查密钥、消息通道与账号额度。')
    return {'status':'failed', 'error':error, 'pause':True}


class FileLock:
    def __init__(self, path):
        self.path = path
        self.handle = None

    def acquire(self):
        import msvcrt
        self.handle = open(self.path, 'a+b')
        if self.handle.tell() == 0:
            self.handle.write(b'0'); self.handle.flush()
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            self.handle.close(); self.handle = None
            return False

    def close(self):
        if self.handle:
            self.handle.close(); self.handle = None


def open_room(rid):
    url = 'https://live.bilibili.com/' + room_id(rid)
    candidates = [Path(os.environ.get('ProgramFiles','C:/Program Files')) / 'Google/Chrome/Application/chrome.exe',
                  Path(os.environ.get('ProgramFiles(x86)','C:/Program Files (x86)')) / 'Google/Chrome/Application/chrome.exe']
    for executable in candidates:
        if executable.exists():
            subprocess.Popen([str(executable), url], creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            return
    webbrowser.open(url)

