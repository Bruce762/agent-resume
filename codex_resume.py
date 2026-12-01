#!/usr/bin/env python3
"""Codex multi-session resume scheduler using systemd user timers (Python 3.8+)."""
import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
import fcntl

DEFAULT_PROMPT = '繼續完成尚未完成的任務；不要重複已完成的工作。'
LUNA_TIMER = 'codex-luna-hi.timer'
LUNA_SERVICE = 'codex-luna-hi.service'
DEFAULT_PERIODIC_MODEL = 'gpt-6-luna'
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]*')
RESUME_JOB_NAME = re.compile(r'codex-resume-\d{8}-\d{6}-[0-9a-f]{8}')


def timestamp(value):
    try:
        number = float(value)
        if number > 1e12:
            number /= 1000
        return number if math.isfinite(number) else 0
    except (ValueError, TypeError):
        try:
            return dt.datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
        except (ValueError, OverflowError, OSError):
            return 0


def load_index(home):
    result = {}
    try:
        with (home / 'session_index.jsonl').open(encoding='utf-8') as f:
            for line in f:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get('id'):
                        result[item['id']] = item
                except (ValueError, TypeError):
                    continue
    except OSError:
        pass
    return result


def load_sessions(home):
    index = load_index(home)
    sqlite_home = Path(os.environ.get('CODEX_SQLITE_HOME') or home).expanduser().resolve()
    def version(path):
        match = re.fullmatch(r'state_(\d+)\.sqlite', path.name)
        return int(match.group(1)) if match else -1

    for db in sorted(sqlite_home.glob('state_*.sqlite'), key=version, reverse=True):
        if version(db) < 0:
            continue
        try:
            with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3) as conn:
                conn.row_factory = sqlite3.Row
                columns = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
                if 'id' not in columns:
                    continue
                fields = ['id'] + [c for c in ('title', 'cwd', 'updated_at', 'updated_at_ms') if c in columns]
                query = 'SELECT ' + ', '.join(fields) + ' FROM threads'
                if 'archived' in columns:
                    query += ' WHERE COALESCE(archived, 0) = 0'
                rows = [dict(r) for r in conn.execute(query)]
            sessions = []
            for row in rows:
                meta = index.get(row['id'], {})
                sessions.append({
                    'id': row['id'],
                    'title': meta.get('thread_name') or row.get('title') or '(未命名)',
                    'cwd': row.get('cwd') or '',
                    'updated': max(timestamp(row.get('updated_at_ms')), timestamp(row.get('updated_at')), timestamp(meta.get('updated_at'))),
                })
            return sorted(sessions, key=lambda x: x['updated'], reverse=True), str(db)
        except (sqlite3.Error, OSError) as exc:
            print(f'無法讀取 {db.name}: {exc}', file=sys.stderr)

    # The JSONL index does not reliably identify archived sessions or cwd.
    sessions = [{
        'id': key, 'title': value.get('thread_name') or '(未命名)',
        'cwd': '', 'updated': timestamp(value.get('updated_at')),
    } for key, value in index.items()]
    if sessions:
        print('注意：使用 session_index.jsonl 備援，可能包含已封存的對話，且無法確認工作目錄。')
    return sorted(sessions, key=lambda x: x['updated'], reverse=True), str(home / 'session_index.jsonl')


def date_text(value):
    try:
        return dt.datetime.fromtimestamp(value).strftime('%m/%d %H:%M') if value else '--/-- --:--'
    except (ValueError, OverflowError, OSError):
        return '--/-- --:--'


def select_numbers(raw, count):
    raw = raw.strip().lower()
    if raw == 'all':
        return list(range(count))
    selected = []
    for part in re.split(r'[,，\s]+', raw):
        if not part:
            continue
        if re.fullmatch(r'\d+-\d+', part):
            start, end = map(int, part.split('-'))
            if not 1 <= start <= end <= count:
                raise ValueError('編號範圍錯誤')
            values = range(start, end + 1)
        elif part.isdigit():
            values = [int(part)]
        else:
            raise ValueError('請輸入編號，例如 1,3 或 2-4')
        for num in values:
            if not 1 <= num <= count:
                raise ValueError('編號超出範圍')
            if num - 1 not in selected:
                selected.append(num - 1)
    if not selected:
        raise ValueError('至少選擇一個對話')
    return selected


def parse_delay(raw):
    """Bare numbers mean hours; suffixes h/m/s may be combined."""
    raw = re.sub(r'\s+', '', raw.lower()) or '5'
    if re.fullmatch(r'(?:\d+(?:\.\d*)?|\.\d+)', raw):
        seconds = float(raw) * 3600
    else:
        parts = re.findall(r'(\d+(?:\.\d*)?|\.\d+)([hms])', raw)
        if not parts or ''.join(n + u for n, u in parts) != raw:
            raise ValueError('時間格式錯誤')
        if len({u for _, u in parts}) != len(parts):
            raise ValueError('時間單位不可重複')
        seconds = sum(float(n) * {'h': 3600, 'm': 60, 's': 1}[u] for n, u in parts)
    if not math.isfinite(seconds) or not 0 <= seconds <= 365 * 86400:
        raise ValueError('時間必須介於 0 秒與 365 天之間')
    return seconds


def app_server_request(codex, method, params=None, env=None):
    """Perform the app-server handshake and query using newline-delimited JSON."""
    with subprocess.Popen([codex, 'app-server'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as proc:
        deadline = time.monotonic() + 15
        pending = b''

        def send(message):
            proc.stdin.write(json.dumps(message).encode() + b'\n')
            proc.stdin.flush()

        def response(request_id):
            nonlocal pending
            while True:
                while b'\n' not in pending:
                    timeout = max(0, deadline - time.monotonic())
                    if not timeout or not select.select([proc.stdout], [], [], timeout)[0]:
                        raise RuntimeError('Codex 查詢逾時')
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError('Codex 已結束查詢連線')
                    pending += chunk
                line, pending = pending.split(b'\n', 1)
                message = json.loads(line)
                if message.get('id') == request_id:
                    if 'error' in message:
                        raise RuntimeError(f'Codex 查詢失敗（{method}）')
                    return message['result']

        try:
            send({'id': 1, 'method': 'initialize', 'params': {
                'clientInfo': {'name': 'codex_resume', 'version': '1'}}})
            response(1)
            send({'method': 'initialized'})
            request = {'id': 2, 'method': method}
            if params is not None:
                request['params'] = params
            send(request)
            return response(2)
        finally:
            proc.kill()


def read_rate_limits(codex, env=None):
    return app_server_request(codex, 'account/rateLimits/read', env=env)


def next_reset(result, now, only_if_exhausted=False):
    bucket = (result.get('rateLimitsByLimitId') or {}).get('codex') or result.get('rateLimits') or {}
    windows = [window for window in (bucket.get('primary'), bucket.get('secondary')) if window]
    if not windows:
        raise ValueError('沒有可用的額度資訊')
    upcoming = []
    exhausted = []
    for window in windows:
        reset = window.get('resetsAt')
        full = window['usedPercent'] >= 100
        if full and (reset is None or reset <= now):
            raise ValueError('已用完的額度缺少有效的未來重置時間')
        if reset is not None and reset > now:
            upcoming.append(reset)
            if full:
                exhausted.append(reset)
    if exhausted:
        return max(exhausted)
    if only_if_exhausted:
        return None
    if not upcoming:
        raise ValueError('沒有可用的下次重置時間')
    return min(upcoming)


def state_root():
    return (Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'codex-resume').expanduser().resolve()


def unit_root():
    return (Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'systemd/user').expanduser().resolve()


def ctl(*args, check=True, capture=False):
    return subprocess.run(['systemctl', '--user', *args], check=check,
                          text=True, capture_output=capture)


def check_systemd():
    if not sys.platform.startswith('linux') or not shutil.which('systemctl'):
        raise RuntimeError('此版本需要 Linux / WSL2 的 systemd，不支援 macOS。')
    result = ctl('show-environment', check=False, capture=True)
    if result.returncode:
        raise RuntimeError('無法連線至 systemd user manager：' + result.stderr.strip())


def unit_arg(value):
    # ExecStart uses systemd quoting, not shell quoting. The : prefix below
    # disables $ expansion; literal % still needs escaping.
    value = str(value)
    if any(c in value for c in ('\n', '\r', '\x00')):
        raise ValueError('systemd 路徑不可包含換行或 NUL')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def write_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_status(job, state, **extra):
    write_json(job / 'status.json', {'state': state, 'updated': time.time(), **extra})


def write_resume_timer(timer, target):
    name = timer.stem
    calendar = dt.datetime.fromtimestamp(target, dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    temporary = timer.with_suffix('.tmp')
    temporary.write_text(f'''[Unit]
Description=Schedule Codex resume ({name})

[Timer]
OnCalendar={calendar}
AccuracySec=1s
Persistent=true
Unit={name}.service

[Install]
WantedBy=timers.target
''', encoding='utf-8')
    temporary.replace(timer)


def schedule(selected, seconds, prompt, codex, home, retry_quota=False):
    root = state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    units = unit_root()
    units.mkdir(parents=True, exist_ok=True)
    name = 'codex-resume-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    job = root / name
    job.mkdir(mode=0o700)
    # Keep a private copy so moving/deleting the downloaded script is safe.
    worker = job / 'worker.py'
    shutil.copyfile(Path(__file__).resolve(), worker)
    os.chmod(worker, 0o600)
    immediate = seconds <= 0
    now = time.time()
    target = math.floor(now) if immediate else math.ceil(now + max(seconds, 5))
    manifest = job / 'job.json'
    write_json(manifest, {
        'name': name, 'target': target, 'sessions': selected, 'prompt': prompt,
        'codex': os.path.abspath(codex), 'codex_home': str(home),
        'path': os.environ.get('PATH', os.defpath),
        'sqlite_home': os.environ.get('CODEX_SQLITE_HOME'),
        'retry_quota': retry_quota, 'unit_dir': str(units),
    })
    set_status(job, 'pending')
    command = ' '.join(unit_arg(p) for p in (sys.executable, worker, '--worker', manifest))
    service = units / (name + '.service')
    timer = units / (name + '.timer')
    service.write_text(f'''[Unit]\nDescription=Resume selected Codex sessions ({name})\n\n[Service]\nType=oneshot\nExecStart=:{command}\nTimeoutStartSec=infinity\nStandardOutput=journal\nStandardError=journal\n''', encoding='utf-8')
    write_resume_timer(timer, target)
    try:
        ctl('daemon-reload')
        if immediate:
            # Keep the timer available for a future quota retry and start the service directly.
            ctl('enable', timer.name)
            ctl('start', '--no-block', service.name)
        else:
            ctl('enable', '--now', timer.name)
            # First activation could have missed a very short calendar deadline.
            if time.time() >= target:
                ctl('start', '--no-block', service.name)
    except (OSError, subprocess.CalledProcessError):
        ctl('disable', '--now', timer.name, check=False)
        ctl('stop', service.name, check=False)
        set_status(job, 'schedule-failed')
        service.unlink(missing_ok=True)
        timer.unlink(missing_ok=True)
        ctl('daemon-reload', check=False)
        raise
    print(f'\n已建立 systemd 排程：{name}')
    print('執行時間：' + dt.datetime.fromtimestamp(target).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z'))
    print(f'查看紀錄：journalctl --user -u {name}.service -f')
    print(f'取消：python3 {Path(__file__).name} --cancel {name}')
    print('Python 現在會結束，不需要保持此 Terminal 開啟。')


def run_resume(cmd, cwd, env):
    failure = None
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, text=True, errors='replace') as proc:
        for line in proc.stderr:
            print(line, end='', file=sys.stderr, flush=True)
            normalized = line.lower().replace('’', "'").strip()
            if 'already has an active writer' in normalized and (
                'thread-store conflict:' in normalized or normalized.startswith('error: thread/resume:')
            ):
                failure = 'thread_busy'
            elif failure is None and normalized.startswith("error: you've hit your usage limit"):
                failure = 'quota'
        return proc.wait(), failure


def notify_job(job, message):
    print(f'{job.name}：{message}', flush=True)
    try:
        subprocess.run(['notify-send', 'Codex 續跑', f'{message}\n{job.name}'], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass


def run_worker(manifest_path):
    job = manifest_path.parent
    data = json.loads(manifest_path.read_text(encoding='utf-8'))
    # Serialize jobs created by this script, even if separate timers overlap.
    with (job.parent / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((job / 'status.json').read_text(encoding='utf-8'))
        if state.get('state') != 'pending':
            print('此排程已執行或已取消，略過。', flush=True)
            return 0
        completed = state.get('completed', 0)
        set_status(job, 'running', completed=completed)
        env = os.environ.copy()
        env['PATH'] = data['path']
        env['CODEX_HOME'] = data['codex_home']
        if data.get('sqlite_home'):
            env['CODEX_SQLITE_HOME'] = data['sqlite_home']
        else:
            env.pop('CODEX_SQLITE_HOME', None)
        try:
            for session in data['sessions'][completed:]:
                print(f'[{completed+1}/{len(data["sessions"])}] Resume: {session["title"]}', flush=True)
                cwd = Path(session['cwd'])
                if not cwd.is_dir():
                    raise RuntimeError(f'專案目錄不存在：{cwd}')
                cmd = [data['codex'], 'exec', 'resume', session['id'], data['prompt']]
                returncode, failure = run_resume(cmd, cwd, env)
                if returncode and failure == 'quota' and data.get('retry_quota'):
                    try:
                        limits = read_rate_limits(data['codex'], env=env)
                        now = time.time()
                        target = math.ceil(max(now + 60, next_reset(limits, now) + 30))
                        timer = Path(data['unit_dir']) / (job.name + '.timer')
                        write_resume_timer(timer, target)
                        ctl('daemon-reload')
                        ctl('restart', timer.name)
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
                        raise RuntimeError(f'額度不足，自動重排失敗：{exc}') from exc
                    set_status(job, 'pending', completed=completed, retry_at=target)
                    notify_job(job, f'「{session["title"]}」額度不足，會在 {date_text(target)} 再觸發。')
                    return 0
                if returncode:
                    if failure == 'thread_busy':
                        raise RuntimeError(f'「{session["title"]}」該對話正被另一個 Codex 程序使用。'
                                           '請先退出開著該對話的 Codex 工作階段，再重新安排續跑。')
                    reason = '額度不足' if failure == 'quota' else f'Codex exit {returncode}'
                    raise RuntimeError(f'{reason}，停止後續任務。')
                completed += 1
                set_status(job, 'running', completed=completed)
            set_status(job, 'finished', completed=completed)
            notify_job(job, f'續跑已完成（{completed}/{len(data["sessions"])}），不會再觸發。')
            return 0
        except (OSError, RuntimeError) as exc:
            set_status(job, 'failed', completed=completed, error=str(exc))
            print(str(exc), file=sys.stderr, flush=True)
            notify_job(job, f'續跑失敗：{exc} 不會再觸發。')
            return 1


def unit_status(name, *properties):
    result = ctl('show', name, '--property=' + ','.join(properties),
                 check=False, capture=True)
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if 'LoadState' not in values or (result.returncode and values['LoadState'] != 'not-found'):
        raise RuntimeError(result.stderr.strip() or f'無法查詢 {name}')
    return values


def list_luna():
    timer = unit_status(LUNA_TIMER, 'LoadState', 'UnitFileState', 'ActiveState', 'SubState')
    service = unit_status(LUNA_SERVICE, 'LoadState', 'ActiveState', 'Result', 'ExecMainStartTimestamp', 'ExecStart')
    states = [timer['LoadState'], service['LoadState']]
    labels = {('not-found', 'not-found'): '未設定', ('loaded', 'loaded'): '已設定'}
    print(f'\n=== Codex 定期排程 ===\n{labels.get(tuple(states), "設定不完整")}')
    if states == ['not-found', 'not-found']:
        return
    print(f'  {LUNA_TIMER} | {states[0]} | {timer.get("UnitFileState") or "—"}'
          f' | {timer.get("ActiveState", "—")}/{timer.get("SubState", "—")}')
    print(f'  {LUNA_SERVICE} | {states[1]} | {service.get("ActiveState", "—")}')
    model = re.search(r'\s--model\s+(\S+)', service.get('ExecStart', ''))
    if model:
        print(f'  模型：{model[1]}')
    if service.get('ExecMainStartTimestamp'):
        print(f'  上次執行 {service["ExecMainStartTimestamp"]} | {service.get("Result", "—")}')


def choose_periodic_model(default_model=DEFAULT_PERIODIC_MODEL):
    models = list(dict.fromkeys((default_model, DEFAULT_PERIODIC_MODEL)))
    try:
        codex = shutil.which('codex')
        if not codex:
            raise RuntimeError('找不到 codex 指令')
        response = app_server_request(codex, 'model/list', {'limit': 100})
        for entry in response['data']:
            model = entry['model']
            if MODEL_ID.fullmatch(model) and model not in models:
                models.append(model)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f'無法讀取模型清單：{exc}')
    for i, model in enumerate(models, 1):
        print(f'[{i}] {model}')
    choices = {str(i): model for i, model in enumerate(models, 1)}
    while True:
        choice = input('選擇模型（輸入編號或模型 ID，Enter 用 1，0 返回）：').strip()
        if choice == '0':
            return None
        if choice in choices or not choice:
            return choices[choice or '1']
        if not choice.isdecimal() and MODEL_ID.fullmatch(choice):
            return choice
        print('請輸入清單中的編號或有效的模型 ID。')


def enable_luna(model=None):
    if model is not None and not MODEL_ID.fullmatch(model):
        raise ValueError('模型 ID 格式錯誤')
    units = unit_root()
    sources = [Path(__file__).resolve().with_name(name) for name in (LUNA_TIMER, LUNA_SERVICE)]
    for source in sources:
        installed = unit_status(source.name, 'LoadState', 'FragmentPath')
        destination = units / source.name
        existing = installed.get('FragmentPath')
        if existing and Path(existing).resolve() != destination.resolve():
            raise RuntimeError(f'{source.name} 已由其他路徑管理：{existing}')
        if destination.is_symlink() or destination.exists():
            if destination.read_bytes() != source.read_bytes():
                raise RuntimeError(f'現有設定與專案版本不同：{destination}')
        elif not source.is_file():
            raise RuntimeError(f'找不到排程範本：{source}')
    units.mkdir(parents=True, exist_ok=True)
    for source in sources:
        destination = units / source.name
        if not destination.exists():
            shutil.copyfile(source, destination)
    if model is not None:
        template = (units / LUNA_SERVICE).read_text(encoding='utf-8')
        command = next(line for line in template.splitlines() if line.startswith('ExecStart='))
        command = command.replace(f'--model {DEFAULT_PERIODIC_MODEL} ', f'--model {model} ', 1)
        drop_in = units / (LUNA_SERVICE + '.d') / '50-codex-resume-model.conf'
        drop_in.parent.mkdir(parents=True, exist_ok=True)
        temporary = drop_in.with_suffix('.tmp')
        temporary.write_text(f'''[Service]
ExecStart=
{command}
ExecStartPost=
ExecStartPost=-/usr/bin/notify-send "Codex {model}" hi
''', encoding='utf-8')
        temporary.replace(drop_in)
    ctl('daemon-reload')
    ctl('enable', '--now', LUNA_TIMER)


def set_luna_enabled(enabled, model=None):
    if enabled:
        enable_luna(model)
    elif unit_status(LUNA_TIMER, 'LoadState')['LoadState'] != 'not-found':
        ctl('disable', '--now', LUNA_TIMER)
    list_luna()
    print('\n=== 定期排程計時器 ===', flush=True)
    ctl('list-timers', '--all', '--no-pager', LUNA_TIMER)


def configure_periodic():
    print('定期排程只會請模型回覆「hi」，用途是啟動額度重置的倒數計時。')
    status = unit_status(LUNA_SERVICE, 'LoadState', 'ExecStart')
    current = re.search(r'\s--model\s+(\S+)', status.get('ExecStart', ''))
    default = current[1] if current and MODEL_ID.fullmatch(current[1]) else DEFAULT_PERIODIC_MODEL
    model = choose_periodic_model(default)
    if model is not None:
        set_luna_enabled(True, model)


def list_jobs():
    root = state_root()
    print('=== 對話續跑排程 ===')
    found = False
    for job in sorted(root.glob('codex-resume-*'), reverse=True):
        try:
            data = json.loads((job / 'job.json').read_text(encoding='utf-8'))
            status = json.loads((job / 'status.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        found = True
        timer = unit_status(job.name + '.timer', 'LoadState', 'UnitFileState', 'ActiveState')
        timer_state = timer.get('UnitFileState') or timer['LoadState']
        if timer['LoadState'] == 'not-found':
            timer_state = '已無計時器'
        target = status.get('retry_at', data['target'])
        state = status['state']
        print(f'{job.name} | {date_text(target)} | {state}'
              f' | {status.get("completed", 0)}/{len(data["sessions"])}'
              f' | timer {timer_state}/{timer.get("ActiveState", "—")}')
        if state == 'pending' and timer.get('ActiveState') == 'active':
            action = '重試觸發' if 'retry_at' in status else '首次觸發'
            print(f'  預計 {date_text(target)} {action}。')
        elif state == 'running':
            print('  正在續跑。')
        else:
            label = {'finished': '已完成', 'failed': '已失敗', 'cancelled': '已取消',
                     'schedule-failed': '建立排程失敗', 'pending': '計時器未啟用'}
            print(f'  {label.get(state, state)}，不會再觸發。')
        for session in data['sessions']:
            print('  - ' + session['title'])
        if status.get('error'):
            print('  錯誤：' + status['error'])
    if not found:
        print('無續跑排程紀錄。')
    list_luna()
    print('\n=== systemd 計時器（上次與下次執行）===', flush=True)
    ctl('list-timers', '--all', '--no-pager', 'codex-resume-*.timer', LUNA_TIMER)


def cancel_job(name):
    if not RESUME_JOB_NAME.fullmatch(name):
        raise ValueError('排程名稱格式錯誤，請先使用 --list。')
    job = state_root() / name
    if not (job / 'job.json').is_file():
        raise ValueError('找不到此排程。')
    if input(f'確定取消 {name}？（正在執行的 Codex 也會停止）[y/N]：').strip().lower() != 'y':
        return
    ctl('disable', '--now', name + '.timer')
    ctl('stop', name + '.service')
    # A worker may have rearmed the timer between disabling it and stopping it.
    ctl('stop', name + '.timer')
    previous = json.loads((job / 'status.json').read_text(encoding='utf-8'))
    if previous.get('state') not in ('finished', 'failed'):
        set_status(job, 'cancelled', completed=previous.get('completed', 0))
    print('排程已停用。')


def choose_job_to_cancel():
    scheduled = {}
    for job in sorted(state_root().glob('codex-resume-*'), reverse=True):
        try:
            status = json.loads((job / 'status.json').read_text(encoding='utf-8'))
            data = json.loads((job / 'job.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if status['state'] in ('pending', 'running'):
            number = str(len(scheduled) + 1)
            scheduled[number] = job.name
            titles = '、'.join(session['title'] for session in data['sessions'])
            target = status.get('retry_at', data['target'])
            print(f'[{number}] {date_text(target)} | {status["state"]} | {titles}')
    if not scheduled:
        print('目前沒有等待執行或執行中的續跑排程。')
        return
    while True:
        choice = input('選擇要取消的排程（0 返回）：').strip()
        if choice == '0':
            return
        if choice in scheduled:
            cancel_job(scheduled[choice])
            return
        print('請輸入清單中的編號。')


def clean_finished_jobs():
    units = unit_root()
    candidates = []
    for job in sorted(state_root().glob('codex-resume-*'), reverse=True):
        if not RESUME_JOB_NAME.fullmatch(job.name) or not (job / 'job.json').is_file():
            continue
        timer = units / (job.name + '.timer')
        service = units / (job.name + '.service')
        if not (timer.is_file() or service.is_file()):
            continue
        try:
            status = json.loads((job / 'status.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        state = status.get('state')
        if state in ('finished', 'failed', 'cancelled', 'schedule-failed'):
            candidates.append((timer, service))
            print(f'  {job.name} | {state}')
    if not candidates:
        print('沒有可清理的續跑排程。')
        return
    if input(f'移除以上 {len(candidates)} 筆 systemd 排程設定，保留歷史紀錄？[y/N]：').strip().lower() != 'y':
        print('已取消清理。')
        return

    removed = 0
    changed = False
    try:
        for timer, service in candidates:
            service_status = unit_status(service.name, 'LoadState', 'ActiveState')
            if service_status.get('ActiveState') not in ('inactive', 'failed'):
                print(f'略過 {service.name}，服務尚未停止。')
                continue
            if timer.is_file():
                ctl('disable', '--now', timer.name)
            for path in (timer, service):
                if path.is_file():
                    path.unlink()
                    changed = True
            removed += 1
    finally:
        if changed:
            ctl('daemon-reload')
    print(f'已清理 {removed} 筆續跑排程。')


def menu(args):
    options = {
        '1': ('安排對話續跑', lambda: schedule_resume(args)),
        '2': ('取消對話續跑排程', choose_job_to_cancel),
        '3': ('查看排程狀態', list_jobs),
        '4': ('清理已結束的續跑排程', clean_finished_jobs),
        '5': ('設定並啟用定期排程', configure_periodic),
        '6': ('停用定期排程', lambda: set_luna_enabled(False)),
    }
    while True:
        print('\n=== Codex 排程管理 ===')
        for number, (label, _) in options.items():
            print(f'[{number}] {label}')
        print('[0] 離開')
        choice = input('請選擇：').strip().lower()
        if choice in ('0', 'q'):
            return 0
        if choice not in options:
            print('請輸入選單中的編號。')
            continue
        try:
            options[choice][1]()
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            print(f'執行失敗：{exc}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description='互動式 Codex systemd 自動續跑排程')
    parser.add_argument('--limit', type=int, default=10, help='顯示最近幾個對話（預設 10）')
    parser.add_argument('--delay', type=parse_delay, help='手動指定等待時間，例如 30m（預設自動查詢重置時間）')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--list', action='store_true', help='查看續跑與 Luna 排程的設定及執行狀態')
    actions.add_argument('--enable-luna', action='store_true', help='安裝並啟用定期排程')
    actions.add_argument('--disable-luna', action='store_true', help='停用定期排程')
    actions.add_argument('--cancel', metavar='NAME', help='取消指定排程')
    actions.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return run_worker(args.worker.resolve())
    check_systemd()
    if args.enable_luna or args.disable_luna:
        set_luna_enabled(args.enable_luna)
        return 0
    if args.list:
        list_jobs()
        return 0
    if args.cancel:
        cancel_job(args.cancel)
        return 0
    if args.limit < 1:
        parser.error('--limit 必須大於 0')
    if args.delay is not None or args.limit != 10:
        return schedule_resume(args)
    return menu(args)


def schedule_resume(args):
    codex = shutil.which('codex')
    if not codex:
        raise RuntimeError('找不到 codex 指令，請先安裝 Codex CLI 並確認 PATH。')
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    sessions, source = load_sessions(home)
    sessions = sessions[:args.limit]
    if not sessions:
        raise RuntimeError(f'沒有找到 Codex 對話：{home}')
    print(f'\n=== Codex Auto Resume (systemd) ===\n來源：{source}\n')
    for i, session in enumerate(sessions, 1):
        title = ' '.join(str(session['title']).split())
        print(f'[{i:2}] {date_text(session["updated"])}  {title[:100]}')
        if session['cwd']:
            print(f'     {session["cwd"]}')
    while True:
        raw = input('\n選擇編號（1,3 / 2-4 / all / q 取消）：').strip()
        if raw.lower() == 'q':
            return 0
        try:
            selected = [sessions[i] for i in select_numbers(raw, len(sessions))]
            break
        except ValueError as exc:
            print(exc)
    for session in selected:
        while not session['cwd'] or not Path(session['cwd']).is_dir():
            raw = input(f'無法確認「{session["title"]}」的專案目錄，請輸入路徑（q 取消）：').strip()
            if raw.lower() == 'q':
                return 0
            if raw:
                session['cwd'] = str(Path(raw).expanduser().resolve())
    reset = None
    seconds = args.delay
    if seconds is None:
        try:
            reset = next_reset(read_rate_limits(codex), time.time(), only_if_exhausted=True)
            if reset is None:
                seconds = 0
                print('目前有可用額度，確認後會立即開始。')
            else:
                minutes = math.ceil(max(0, reset - time.time()) / 60)
                taipei = dt.timezone(dt.timedelta(hours=8))
                when = dt.datetime.fromtimestamp(reset, taipei)
                print(f'額度重置：台北時間 {when:%Y-%m-%d %H:%M:%S}（約 {minutes // 60} 小時 {minutes % 60} 分）')
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            print(f'無法自動取得重置時間：{exc}')
    while seconds is None and reset is None:
        try:
            seconds = parse_delay(input('等待時間 [5h]（例如 30m、4h30m、0）：'))
        except ValueError as exc:
            print(exc)
    prompt = input('繼續指令 [Enter 使用預設]：').strip() or DEFAULT_PROMPT
    retry_quota = input('遇到額度不足時，等重置後自動續跑同一對話？[y/N]：').strip().lower() == 'y'
    if reset is None and seconds == 0:
        print('\n預計開始：立即')
    else:
        target = reset if reset is not None else time.time() + max(seconds, 5)
        print('\n預計開始：' + dt.datetime.fromtimestamp(target).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z'))
    print('依序恢復：')
    for i, session in enumerate(selected, 1):
        print(f'  {i}. {session["title"]} ({session["cwd"]})')
    print('指令：' + prompt)
    print('額度不足時：' + ('重置後自動續跑' if retry_quota else '結束排程'))
    if input('確認建立排程 [y/N]：').strip().lower() != 'y':
        print('已取消。')
        return 0
    schedule(selected, reset - time.time() if reset is not None else seconds, prompt, codex, home,
             retry_quota=retry_quota)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print('\n已取消。')
        sys.exit(130)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'執行失敗：{exc}', file=sys.stderr)
        sys.exit(1)
