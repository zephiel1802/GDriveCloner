"""
Flask API Server — Drive Share Manager
"""
import threading
import datetime
import json
import os
import sys
import time
import shutil
import queue as q_module
import re as _re
import uuid as _uuid
from typing import Optional

# Fix UnicodeEncodeError on Windows terminals using cp1252
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')



def resource_path(relative_path: str) -> str:
    """
    Get the absolute path to a bundled resource.
    Works for:
      - Normal Python execution (returns path relative to this file's parent)
      - PyInstaller onefile bundle (uses sys._MEIPASS temp extraction dir)
    """
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        # Running inside PyInstaller bundle
        base = sys._MEIPASS  # type: ignore[attr-defined]
    else:
        # Running as normal Python script
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative_path)


sys.path.insert(0, os.path.dirname(__file__))

from flask import Flask, jsonify, request, send_from_directory, Response
from auth import google_auth
from services.drive_service import DriveService
from services import config as cfg
from services import dedup

app = Flask(__name__)

# ─── Global State ────────────────────────────────────────────────────────────
_drive_service: Optional[DriveService] = None
_drive_lock = threading.Lock()
_login_state: dict = {'status': 'idle', 'error': None}  # idle|running|done|error


def _get_ds() -> Optional[DriveService]:
    with _drive_lock:
        return _drive_service


def _set_ds(ds: Optional[DriveService]):
    global _drive_service
    with _drive_lock:
        _drive_service = ds


def _startup_init():
    """Load cached credentials on startup, then clean up expired share folders."""
    if not google_auth.is_authenticated():
        return
    try:
        creds = google_auth.get_credentials()
        if not creds:
            return
        ds = DriveService(creds)
        _set_ds(ds)
    except Exception:
        return

    # ── Startup cleanup: delete expired share folders ──────────────────────────
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        queue = ds.read_queue()
        remaining = []
        for entry in queue:
            try:
                exp = datetime.datetime.fromisoformat(entry['expires_at'])
                # Make offset-aware if needed
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=datetime.timezone.utc)
            except Exception:
                remaining.append(entry)
                continue

            if now >= exp:
                folder_id   = entry.get('folder_id', '')
                folder_name = entry.get('folder_name', folder_id)
                try:
                    if ds.folder_exists(folder_id):
                        ds.delete_folder(folder_id)
                        print(f'[startup cleanup] 🗑️  Đã xóa thư mục hết hạn: {folder_name}')
                    else:
                        print(f'[startup cleanup] ⚠️  Thư mục không còn tồn tại: {folder_name}')
                except Exception as exc:
                    print(f'[startup cleanup] ❌ Lỗi khi xóa {folder_name}: {exc}')
                    remaining.append(entry)   # keep in queue, retry next time
            else:
                remaining.append(entry)

        if len(remaining) != len(queue):
            ds.write_queue(remaining)
            print(f'[startup cleanup] ✅ Xóa {len(queue) - len(remaining)} thư mục hết hạn.')
        else:
            print('[startup cleanup] ✅ Không có thư mục hết hạn.')
    except Exception as exc:
        print(f'[startup cleanup] ❌ Lỗi khi đọc queue: {exc}')


threading.Thread(target=_startup_init, daemon=True).start()

# ─── Static Files ─────────────────────────────────────────────────────────────
WEB_DIR = resource_path('web')


@app.route('/')
def index():
    return send_from_directory(WEB_DIR, 'index.html')


@app.route('/<path:filename>')
def static_files(filename):
    return send_from_directory(WEB_DIR, filename)


# ─── Auth API ─────────────────────────────────────────────────────────────────
@app.route('/api/status')
def api_status():
    ds = _get_ds()
    authenticated = ds is not None
    if not authenticated:
        authenticated = google_auth.is_authenticated()
        if authenticated:
            # Lazy-init drive service if token is valid but service not built yet
            try:
                creds = google_auth.get_credentials()
                if creds:
                    _set_ds(DriveService(creds))
            except Exception:
                pass
    return jsonify({
        'authenticated': authenticated,
        'login_state': _login_state['status'],
        'login_error': _login_state.get('error'),
    })


@app.route('/api/userinfo')
def api_userinfo():
    ds = _get_ds()
    if not ds:
        return jsonify({'authenticated': False})
    try:
        creds = google_auth.get_credentials()
        if creds:
            info = google_auth.get_user_info(creds)
            return jsonify({'authenticated': True, **info})
    except Exception:
        pass
    return jsonify({'authenticated': True})


@app.route('/api/creds-status')
def api_creds_status():
    creds_path = os.path.abspath(os.path.join(os.path.dirname(__file__), 'credentials.json'))
    return jsonify({'exists': os.path.exists(creds_path), 'path': creds_path})


@app.route('/api/upload-credentials', methods=['POST'])
def api_upload_credentials():
    """Accept a credentials.json file upload and save it to the app directory."""
    if 'file' not in request.files:
        return jsonify({'ok': False, 'error': 'No file uploaded'}), 400

    f = request.files['file']
    if not f or f.filename == '':
        return jsonify({'ok': False, 'error': 'No file selected'}), 400

    # Basic validation: must be valid JSON with expected keys
    try:
        content = f.read()
        data = json.loads(content)
        # Must contain 'installed' or 'web' top-level key (OAuth2 client secret format)
        if 'installed' not in data and 'web' not in data:
            return jsonify({'ok': False, 'error': 'File không hợp lệ. Cần file OAuth 2.0 Client ID từ Google Cloud Console.'}), 400
    except (json.JSONDecodeError, UnicodeDecodeError):
        return jsonify({'ok': False, 'error': 'File không phải JSON hợp lệ.'}), 400

    dest_path = os.path.abspath(os.path.join(os.path.dirname(__file__), 'credentials.json'))
    try:
        with open(dest_path, 'wb') as out:
            out.write(content)
        return jsonify({'ok': True, 'path': dest_path})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/auth/login', methods=['POST'])
def api_login():
    global _login_state
    if _login_state['status'] == 'running':
        return jsonify({'ok': True, 'status': 'running'})

    creds_path = google_auth._find_creds()
    if not os.path.exists(creds_path):
        return jsonify({'ok': False, 'error': 'Chưa có credentials.json'}), 400

    try:
        auth_url = google_auth.start_oauth_flow(creds_path)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

    _login_state = {'status': 'running', 'error': None}

    def run():
        global _login_state
        try:
            creds = google_auth.wait_oauth_flow()
            if creds:
                # Save token
                import json as _json
                with open(google_auth.TOKEN_FILE, 'w') as f:
                    f.write(creds.to_json())
                _set_ds(DriveService(creds))
                _login_state = {'status': 'done', 'error': None}
            else:
                _login_state = {'status': 'error', 'error': 'Đăng nhập thất bại'}
        except Exception as e:
            _login_state = {'status': 'error', 'error': str(e)}

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'ok': True, 'status': 'running', 'auth_url': auth_url})


@app.route('/api/auth/logout', methods=['POST'])
def api_logout():
    global _login_state
    google_auth.revoke_credentials()
    _set_ds(None)
    _login_state = {'status': 'idle', 'error': None}
    return jsonify({'ok': True})


# ─── Config API ───────────────────────────────────────────────────────────────
@app.route('/api/config', methods=['GET'])
def api_get_config():
    return jsonify(cfg.load())


@app.route('/api/config', methods=['POST'])
def api_set_config():
    data = request.get_json() or {}
    for k, v in data.items():
        cfg.set_value(k, v)
    return jsonify({'ok': True})


@app.route('/api/app/quit', methods=['POST'])
def api_app_quit():
    # Attempt to gracefully stop the Flask server
    import os
    import threading
    import time
    
    def shutdown():
        time.sleep(0.5)
        os._exit(0)
        
    threading.Thread(target=shutdown, daemon=True).start()
    return jsonify({'ok': True, 'msg': 'Shutting down'})


# ─── Queue API ────────────────────────────────────────────────────────────────
@app.route('/api/queue')
def api_queue():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    try:
        queue_data = ds.read_queue()
        now = datetime.datetime.now(datetime.timezone.utc)
        active = [
            e for e in queue_data
            if datetime.datetime.fromisoformat(e['expires_at']) > now
        ]
        return jsonify(active)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ─── Share API ────────────────────────────────────────────────────────────────
@app.route('/api/share/create', methods=['POST'])
def api_create_share():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401

    data = request.get_json() or {}
    folder_name = (data.get('folder_name') or '').strip()
    hours = int(data.get('hours') or 24)
    source_id = data.get('source_folder_id') or cfg.get('source_folder_id') or 'root'

    if not folder_name:
        return jsonify({'error': 'Folder name is required'}), 400

    progress_q: q_module.Queue = q_module.Queue()

    def run():
        try:
            progress_q.put({'type': 'progress', 'msg': '📂 Đang tạo thư mục tạm...', 'pct': 0.1, 'step': 0})
            folder = ds.create_folder(folder_name)
            folder_id = folder['id']

            progress_q.put({'type': 'progress', 'msg': '🔓 Đang bật chế độ share...', 'pct': 0.25, 'step': 1})
            ds.set_folder_public_share(folder_id)
            link = ds.get_folder_link(folder_id)

            progress_q.put({'type': 'progress', 'msg': '📋 Đang quét và copy toàn bộ (bao gồm thư mục con)...', 'pct': 0.4, 'step': 2})

            def on_log(msg):
                text = msg if isinstance(msg, str) else msg.get('msg', '')
                progress_q.put({'type': 'progress', 'msg': text, 'pct': 0.5, 'step': 2})

            stats = ds.clone_folder_recursive(source_id, folder_id, on_log)

            expires_at = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=hours)
            )
            progress_q.put({'type': 'progress', 'msg': '🕐 Đang ghi lịch xóa...', 'pct': 0.9, 'step': 3})
            ds.add_to_queue(folder_id, folder_name, expires_at)
            cfg.set_value('last_link', link)

            progress_q.put({
                'type': 'done',
                'link': link,
                'folder_id': folder_id,
                'folder_name': folder_name,
                'expires_at': expires_at.isoformat(),
                'hours': hours,
                'stats': stats,
            })
        except Exception as e:
            progress_q.put({'type': 'error', 'msg': str(e)})

    threading.Thread(target=run, daemon=True).start()

    def generate():
        while True:
            try:
                item = progress_q.get(timeout=120)
                yield 'data: ' + json.dumps(item, ensure_ascii=False) + '\n\n'
                if item['type'] in ('done', 'error'):
                    break
            except q_module.Empty:
                yield 'data: {"type":"ping"}\n\n'

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        },
    )


@app.route('/api/share/<folder_id>', methods=['DELETE'])
def api_delete_share(folder_id):
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    try:
        if ds.folder_exists(folder_id):
            ds.delete_folder(folder_id)
        ds.remove_from_queue(folder_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ─── Folder Browser API ───────────────────────────────────────────────────────
@app.route('/api/folders')
def api_list_folders():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    parent_id = request.args.get('parent', 'root')
    try:
        folders = ds.list_folders(parent_id)
        return jsonify(folders)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/folders', methods=['POST'])
def api_create_folder():
    """Create a new folder and return its metadata."""
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json() or {}
    name      = (data.get('name') or '').strip()
    parent_id = (data.get('parent_id') or 'root').strip()
    if not name:
        return jsonify({'error': 'name is required'}), 400
    try:
        folder = ds.create_folder(name, parent_id)
        return jsonify({'ok': True, 'folder': folder})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ─── Clone API ────────────────────────────────────────────────────────────────
# job_id -> { 'queue': Queue, 'status': 'running'|'done'|'error', 'log': [events] }
# Jobs survive SSE disconnects — browser can reconnect and replay history.
_clone_jobs: dict = {}
_clone_jobs_lock = threading.Lock()

SSE_PING_INTERVAL = 15   # seconds between keepalive pings (keeps proxies alive)


def _parse_drive_id(raw: str) -> str:
    """
    Accept multiple input formats and return the bare Drive ID (folder or file):
      - https://drive.google.com/drive/folders/<id>
      - https://drive.google.com/drive/u/0/folders/<id>
      - https://drive.google.com/drive/u/0/folders/<id>?usp=sharing
      - https://drive.google.com/file/d/<id>
      - https://drive.google.com/file/d/<id>/view
      - https://drive.google.com/file/d/<id>/view?usp=sharing
      - https://drive.google.com/open?id=<id>
      - https://drive.google.com/uc?id=<id>
      - https://docs.google.com/.../d/<id>/...
      - bare ID (any alphanumeric string with - or _)
    """
    raw = raw.strip()
    # 1. /folders/<id>
    match = _re.search(r'/folders/([a-zA-Z0-9_-]{10,})', raw)
    if match:
        return match.group(1)
    # 2. /d/<id> (covers /file/d/<id>, /document/d/<id>, /spreadsheets/d/<id>, etc.)
    match = _re.search(r'/d/([a-zA-Z0-9_-]{10,})', raw)
    if match:
        return match.group(1)
    # 3. id=<id> (covers open?id=..., uc?id=...)
    match = _re.search(r'[?&]id=([a-zA-Z0-9_-]{10,})', raw)
    if match:
        return match.group(1)
    # 4. Bare ID
    if _re.fullmatch(r'[a-zA-Z0-9_-]{10,}', raw):
        return raw
    return raw  # let the API call fail with a meaningful error

_parse_drive_folder_id = _parse_drive_id


def _sse_stream(job_id: str):
    """
    Generator that yields SSE events for a clone job.
    - Replays the full buffered log first (supports reconnect).
    - Then streams live events from the queue.
    - Sends a keepalive ping every SSE_PING_INTERVAL seconds.
    """
    with _clone_jobs_lock:
        job = _clone_jobs.get(job_id)
    if not job:
        yield 'data: {"type":"error","msg":"Job not found"}\n\n'
        return

    # Replay history so a reconnecting client catches up
    with _clone_jobs_lock:
        history = list(job['log'])
    for evt in history:
        yield 'data: ' + json.dumps(evt, ensure_ascii=False) + '\n\n'

    # If job is already finished, stop here
    with _clone_jobs_lock:
        done = job['status'] in ('done', 'error', 'cancelled')
    if done:
        return

    # Stream live events
    log_q: q_module.Queue = job['queue']
    while True:
        try:
            item = log_q.get(timeout=SSE_PING_INTERVAL)
            yield 'data: ' + json.dumps(item, ensure_ascii=False) + '\n\n'
            if item.get('type') in ('done', 'error', 'cancelled'):
                break
        except q_module.Empty:
            yield 'data: {"type":"ping"}\n\n'


@app.route('/api/clone', methods=['POST'])
def api_clone():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401

    data = request.get_json() or {}
    raw_source = (data.get('source_id') or '').strip()
    dest_id    = (data.get('dest_folder_id') or 'root').strip()
    auto_folder = data.get('auto_folder', False)
    skip_same_content = bool(data.get('skip_same_content', False))

    if not raw_source:
        return jsonify({'error': 'source_id is required'}), 400

    source_id = _parse_drive_id(raw_source)
    job_id    = _uuid.uuid4().hex
    log_q: q_module.Queue = q_module.Queue()
    cancel_event = threading.Event()

    job = {'queue': log_q, 'status': 'running', 'log': [], 'cancel_event': cancel_event}
    with _clone_jobs_lock:
        _clone_jobs[job_id] = job

    def _record(evt: dict):
        """Persist event to history buffer and push to live queue."""
        with _clone_jobs_lock:
            job['log'].append(evt)
        log_q.put(evt)

    def run():
        def on_log(msg):
            if isinstance(msg, str):
                _record({'type': 'log', 'msg': msg})
            elif isinstance(msg, dict):
                # Structured events: quota_wait, quota_tick
                _record(msg)

        try:
            _record({'type': 'log', 'msg': f'🔍 Source ID: {source_id}'})
            _record({'type': 'log', 'msg': '🔍 Đang kiểm tra thông tin nguồn...'})

            if cancel_event.is_set():
                _record({'type': 'error', 'msg': '⛔ Tiến trình đã bị hủy.'})
                return

            item_info = ds.get_item_info(source_id)
            is_folder = item_info.get('is_folder', False)
            source_name = item_info.get('name', source_id)
            actual_id = item_info.get('id', source_id)

            if cancel_event.is_set():
                _record({'type': 'error', 'msg': '⛔ Tiến trình đã bị hủy.'})
                return

            if is_folder:
                target_dest_id = dest_id
                if auto_folder:
                    _record({'type': 'log', 'msg': f'📁 Thư mục nguồn: {source_name}'})
                    
                    # Check if it already exists to support resume
                    existing = ds.get_existing_items(dest_id)
                    key = (source_name, True)
                    if key in existing:
                        target_dest_id = existing[key]
                        _record({'type': 'log', 'msg': f'📁 Thư mục "{source_name}" đã tồn tại tại đích, tiếp tục clone vào đó...'})
                    else:
                        _record({'type': 'log', 'msg': f'📁 Đang tạo thư mục: {source_name} tại đích...'})
                        new_dest = ds.create_folder(source_name, dest_id)
                        target_dest_id = new_dest['id']

                _record({'type': 'log', 'msg': '🚀 Bắt đầu quét & clone thư mục...'})
                stats = ds.clone_folder_recursive(actual_id, target_dest_id, on_log, cancel_event=cancel_event,
                                                  skip_same_content=skip_same_content)
            else:
                _record({'type': 'log', 'msg': f'📄 File nguồn: {source_name}'})
                _record({'type': 'log', 'msg': '🚀 Bắt đầu clone file...'})
                stats = ds.clone_file(actual_id, dest_id, source_name, on_log, cancel_event=cancel_event,
                                      skip_same_content=skip_same_content)

            if cancel_event.is_set():
                with _clone_jobs_lock:
                    job['status'] = 'cancelled'
                _record({'type': 'error', 'msg': '⛔ Tiến trình đã bị hủy.'})
            else:
                with _clone_jobs_lock:
                    job['status'] = 'done'
                _record({'type': 'done', 'stats': stats})
        except Exception as exc:
            with _clone_jobs_lock:
                job['status'] = 'error'

            # Format friendly error message for HTTP errors
            err_msg = str(exc)
            status_code = getattr(getattr(exc, 'resp', None), 'status', None)
            if status_code == 404:
                err_msg = f'Không tìm thấy file/thư mục (404 Not Found). Kiểm tra lại link hoặc quyền chia sẻ. Chi tiết: {exc}'
            elif status_code == 403:
                err_msg = f'Không có quyền truy cập file/thư mục (403 Forbidden). Cần quyền xem/tải từ chủ sở hữu. Chi tiết: {exc}'
            _record({'type': 'error', 'msg': err_msg})

    threading.Thread(target=run, daemon=True).start()

    def generate():
        # Send job_id first so frontend can store it for reconnect
        yield 'data: ' + json.dumps({'type': 'job_id', 'job_id': job_id}) + '\n\n'
        yield from _sse_stream(job_id)

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'close',
        },
    )


@app.route('/api/clone/<job_id>/cancel', methods=['POST'])
def api_clone_cancel(job_id: str):
    """Cancel a running clone job."""
    with _clone_jobs_lock:
        job = _clone_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    cancel_ev = job.get('cancel_event')
    if cancel_ev:
        cancel_ev.set()
    with _clone_jobs_lock:
        job['status'] = 'cancelled'
    log_q = job.get('queue')
    if log_q:
        log_q.put({'type': 'error', 'msg': '⛔ Tiến trình clone đã bị hủy theo yêu cầu.'})
    return jsonify({'ok': True})


@app.route('/api/clone/<job_id>/stream')
def api_clone_stream(job_id: str):
    """Reconnect endpoint — replays buffered log then streams live events."""
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    return Response(
        _sse_stream(job_id),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'close',
        },
    )


@app.route('/api/clone/<job_id>/status')
def api_clone_status(job_id: str):
    """Lightweight poll endpoint — returns job status + stats if done."""
    with _clone_jobs_lock:
        job = _clone_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    resp: dict = {'status': job['status']}
    if job['status'] == 'done':
        with _clone_jobs_lock:
            for evt in reversed(job['log']):
                if evt.get('type') == 'done':
                    resp['stats'] = evt.get('stats')
                    break
    return jsonify(resp)

# ─── Duplicate Scan / Cleanup API ─────────────────────────────────────────────
_scan_job: dict = {'status': 'idle'}
_scan_lock = threading.Lock()
_scan_data: dict = {}  # full groups of the last scan, used for deletion
_delete_job: dict = {'status': 'idle'}
_delete_cancel = threading.Event()


@app.route('/api/dedup/scan', methods=['POST'])
def api_dedup_scan():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json() or {}
    folder_id = (data.get('folder_id') or 'root').strip()
    folder_name = (data.get('folder_name') or 'My Drive').strip()

    with _scan_lock:
        if _scan_job['status'] == 'running':
            return jsonify({'error': 'Đang có một lượt quét khác'}), 409
        if _delete_job['status'] == 'running':
            return jsonify({'error': 'Đang xóa, chờ xong rồi quét lại'}), 423
        _scan_data.clear()
        _scan_job.clear()
        _scan_job.update(status='running', loaded=0)

    def run():
        try:
            # separate client: googleapiclient connections are not thread-safe
            scanner = DriveService(google_auth.get_credentials())
            root_id = scanner.get_root_id() if folder_id == 'root' else folder_id
            items = scanner.list_all_items(lambda n: _scan_job.update(loaded=n))
            result, full = dedup.analyze(items, root_id, folder_name)
            with _scan_lock:
                _scan_data.update(full)
                _scan_job.update(status='done', result=result)
        except Exception as exc:
            with _scan_lock:
                _scan_job.update(status='error', error=str(exc))

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'ok': True})


@app.route('/api/dedup/status')
def api_dedup_status():
    with _scan_lock:
        return jsonify(dict(_scan_job))


def _plan_duplicate_delete(ds, groups, keep_ids, min_size) -> list[dict]:
    """Re-list Drive so a file is only trashed while its kept copy still exists."""
    _delete_job.update(phase='Đang kiểm tra lại với Drive...')
    now = {it['id']: (it.get('md5Checksum'), int(it.get('size') or 0))
           for it in ds.list_all_items() if it.get('ownedByMe')}
    targets = []
    for group in groups:
        keeper = next((f for f in group if f['id'] in keep_ids), group[0])
        content = (keeper['md5'], keeper['size'])
        if keeper['size'] < min_size or now.get(keeper['id']) != content:
            continue
        targets += [f for f in group if f['id'] != keeper['id'] and now.get(f['id']) == content]
    return targets


def _plan_folder_delete(ds, folders) -> list[dict]:
    targets = []
    for i, folder in enumerate(folders, 1):
        if _delete_cancel.is_set():
            break
        _delete_job.update(phase=f'Đang kiểm tra thư mục rỗng {i}/{len(folders)}...')
        if ds.is_folder_tree_empty(folder['id']):
            targets.append(folder)
    return targets


@app.route('/api/dedup/delete', methods=['POST'])
def api_dedup_delete():
    if not _get_ds():
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json() or {}
    kind = data.get('kind')
    if kind not in ('exact_files', 'empty_folders', 'selected'):
        return jsonify({'error': 'kind không hợp lệ'}), 400
    keep_ids = set(data.get('keep_ids') or [])
    min_size = float(data.get('min_size_mb') or 0) * 1024 * 1024

    with _scan_lock:
        if _delete_job['status'] == 'running':
            return jsonify({'error': 'Đang có một lượt xóa khác'}), 409
        if kind == 'selected':
            # hand-picked items: only ids shown in the current scan result are accepted
            listed = dedup.listed_items(_scan_job.get('result') or {})
            ids = list(dict.fromkeys(data.get('ids') or []))
            if not ids or any(i not in listed for i in ids):
                return jsonify({'error': 'Mục chọn không có trong kết quả quét, hãy quét lại'}), 400
            groups = [listed[i] for i in ids]
        elif kind not in _scan_data:
            return jsonify({'error': 'Hãy quét lại trước khi xóa'}), 400
        else:
            groups = _scan_data.pop(kind)  # one delete per scan
        _delete_job.clear()
        _delete_job.update(status='running', phase='Đang chuẩn bị...', done=0, failed=0, total=0)
        _delete_cancel.clear()

    def run():
        try:
            worker = DriveService(google_auth.get_credentials())
            if kind == 'exact_files':
                targets = _plan_duplicate_delete(worker, groups, keep_ids, min_size)
            elif kind == 'empty_folders':
                targets = _plan_folder_delete(worker, groups)
            else:
                targets = groups
            _delete_job.update(phase='Đang chuyển vào Thùng rác...', total=len(targets))
            done, failed = worker.trash_items(
                [t['id'] for t in targets],
                lambda d, f: _delete_job.update(done=d, failed=f),
                _delete_cancel)

            trashed = set(done)
            log_path = os.path.join(cfg.DATA_DIR, f"trashed_{datetime.datetime.now():%Y%m%d_%H%M%S}.log")
            with open(log_path, 'w', encoding='utf-8') as log:
                for t in targets:
                    if t['id'] in trashed:
                        log.write(f"{t['id']}\t{t['path']}/{t['name']}\n")
            with _scan_lock:
                _delete_job.update(status='done', done=len(done), failed=len(failed), ids=done, log_path=log_path,
                                   first_error=next(iter(failed.values()), None),
                                   cancelled=_delete_cancel.is_set())
        except Exception as exc:
            with _scan_lock:
                _delete_job.update(status='error', error=str(exc))

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'ok': True})


@app.route('/api/dedup/delete/item', methods=['POST'])
def api_dedup_delete_item():
    """Trash one item picked by the user from the scan result."""
    if not _get_ds():
        return jsonify({'error': 'Not authenticated'}), 401
    item_id = (request.get_json() or {}).get('id')
    with _scan_lock:
        if _delete_job['status'] == 'running':
            return jsonify({'error': 'Đang xóa hàng loạt, chờ xong đã'}), 409
        item = dedup.listed_items(_scan_job.get('result') or {}).get(item_id)
    if not item:
        return jsonify({'error': 'Mục không có trong kết quả quét, hãy quét lại'}), 400

    try:
        worker = DriveService(google_auth.get_credentials())
        done, failed = worker.trash_items([item_id])
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    if not done:
        return jsonify({'error': failed.get(item_id, 'Không xóa được')}), 502

    log_path = os.path.join(cfg.DATA_DIR, f"trashed_{datetime.datetime.now():%Y%m%d}_single.log")
    with open(log_path, 'a', encoding='utf-8') as log:
        log.write(f"{item_id}\t{item['path']}/{item['name']}\n")
    return jsonify({'ok': True})


@app.route('/api/dedup/delete/status')
def api_dedup_delete_status():
    with _scan_lock:
        return jsonify(dict(_delete_job))


@app.route('/api/dedup/delete/cancel', methods=['POST'])
def api_dedup_delete_cancel():
    _delete_cancel.set()
    return jsonify({'ok': True})


# ─── TeraBox Clone API ────────────────────────────────────────────────────────
_terabox_clone_jobs: dict = {}
_terabox_clone_jobs_lock = threading.Lock()

@app.route('/api/terabox/browse', methods=['GET'])
def api_terabox_browse():
    """Browse the TeraBox virtual drive mount."""
    path = request.args.get('path', '').strip()
    if not path:
        path = cfg.get("terabox_mount_path")
        
    if not path or not os.path.exists(path):
        return jsonify({'error': f'Đường dẫn {path} không tồn tại hoặc chưa mount TeraBox.'}), 404
        
    try:
        items = []
        for name in os.listdir(path):
            full_path = os.path.join(path, name)
            is_dir = os.path.isdir(full_path)
            items.append({
                'name': name,
                'path': full_path,
                'is_dir': is_dir
            })
        # Sort folders first, then alphabetically
        items.sort(key=lambda x: (not x['is_dir'], x['name'].lower()))
        return jsonify({'ok': True, 'path': path, 'items': items})
    except Exception as e:
        return jsonify({'error': f'Lỗi khi đọc thư mục: {str(e)}'}), 500

@app.route('/api/terabox/clone', methods=['POST'])
def api_terabox_clone():
    ds = _get_ds()
    if not ds:
        return jsonify({'error': 'Not authenticated'}), 401

    data = request.get_json() or {}
    local_path = (data.get('local_path') or '').strip()
    dest_id    = (data.get('dest_folder_id') or 'root').strip()

    if not local_path or not os.path.exists(local_path):
        return jsonify({'error': 'local_path is required and must exist'}), 400

    job_id    = _uuid.uuid4().hex
    cancel_event = threading.Event()

    job = {'status': 'running', 'log': [], 'cancel_event': cancel_event}
    with _terabox_clone_jobs_lock:
        _terabox_clone_jobs[job_id] = job

    def _record(evt: dict):
        with _terabox_clone_jobs_lock:
            job['log'].append(evt)

    def run():
        def on_log(msg):
            if isinstance(msg, str):
                _record({'type': 'log', 'msg': msg})
            elif isinstance(msg, dict):
                _record(msg)

        try:
            _record({'type': 'log', 'msg': f'🔍 Nguồn TeraBox: {local_path}'})
            _record({'type': 'log', 'msg': '🚀 Bắt đầu quét & upload...'})
            
            if os.path.isdir(local_path):
                target_id, created = dest_id, 0
                folder_name = os.path.basename(os.path.normpath(local_path))
                # a drive root ("T:\\") has no name: upload straight into the destination
                if folder_name and not folder_name.endswith(':'):
                    existing = ds.get_existing_items(dest_id)
                    target_id = existing.get((folder_name, True))
                    if not target_id:
                        target_id = ds.create_folder(folder_name, dest_id)['id']
                        created = 1
                        _record({'type': 'log', 'msg': f'📁 Đã TẠO thư mục: {folder_name}'})
                stats = ds.clone_from_mount_recursive(local_path, target_id, on_log, cancel_event)
                stats['folders_created'] += created
            else:
                stats = {"copied": 0, "skipped": 0, "folders_created": 0, "errors": 0}
                file_name = os.path.basename(local_path)
                try:
                    if (file_name, False) in ds.get_existing_items(dest_id):
                        stats["skipped"] += 1
                        on_log(f"  ⏩ Đã tồn tại, BỎ QUA: {file_name}")
                    elif ds.upload_file_from_path(local_path, dest_id, file_name, on_log, cancel_event):
                        stats["copied"] += 1
                except Exception as exc:
                    stats["errors"] += 1
                    on_log(f"❌ Lỗi khi upload {file_name}: {exc}")

            with _terabox_clone_jobs_lock:
                job['status'] = 'done' if not cancel_event.is_set() else 'error'
            
            if cancel_event.is_set():
                 _record({'type': 'error', 'msg': 'Tiến trình đã bị hủy bởi người dùng.'})
            else:
                 _record({'type': 'done', 'stats': stats})
                 
        except Exception as exc:
            with _terabox_clone_jobs_lock:
                job['status'] = 'error'
            _record({'type': 'error', 'msg': str(exc)})

    threading.Thread(target=run, daemon=True).start()

    return jsonify({'ok': True, 'job_id': job_id})


@app.route('/api/terabox/clone/<job_id>/stream')
def api_terabox_clone_stream(job_id: str):
    with _terabox_clone_jobs_lock:
        job = _terabox_clone_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    # EventSource sends this on reconnect, so already-shown lines are not repeated
    start = request.headers.get('Last-Event-ID', 0, type=int)

    def generate():
        sent, idle = start, 0.0
        while True:
            with _terabox_clone_jobs_lock:
                pending = job['log'][sent:]
            for evt in pending:
                sent += 1
                yield f'id: {sent}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n'
                if evt.get('type') in ('done', 'error'):
                    return
            time.sleep(0.5)
            idle = 0.0 if pending else idle + 0.5
            if idle >= SSE_PING_INTERVAL:
                idle = 0.0
                yield 'data: {"type":"ping"}\n\n'

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )

@app.route('/api/terabox/clone/<job_id>/cancel', methods=['POST'])
def api_terabox_clone_cancel(job_id: str):
    """Cancel a running TeraBox clone job."""
    with _terabox_clone_jobs_lock:
        job = _terabox_clone_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
        
    job['cancel_event'].set()
    return jsonify({'ok': True, 'msg': 'Đã gửi lệnh hủy.'})

@app.route('/api/settings/terabox-path', methods=['GET', 'POST'])
def api_terabox_path():
    """Get or set the TeraBox mount path."""
    if request.method == 'GET':
        return jsonify({'path': cfg.get("terabox_mount_path")})
    
    data = request.get_json() or {}
    path = data.get('path', '').strip()
    if path:
        cfg.set_value("terabox_mount_path", path)
    return jsonify({'ok': True, 'path': path})
