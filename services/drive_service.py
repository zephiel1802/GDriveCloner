"""
Google Drive Service — wraps all Drive API calls.
"""
import datetime
from typing import Optional
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials


class DriveService:
    def __init__(self, creds: Credentials):
        self.service = build("drive", "v3", credentials=creds)

    # ──────────────────────────────────────────────
    # Folder browsing
    # ──────────────────────────────────────────────

    def list_folders(self, parent_id: str = "root") -> list[dict]:
        """
        List direct subfolder children of a given folder.
        Returns list of {id, name}.
        """
        query = (
            f"'{parent_id}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        results = []
        page_token = None
        while True:
            resp = self.service.files().list(
                q=query,
                spaces="drive",
                fields="nextPageToken, files(id, name)",
                orderBy="name",
                pageToken=page_token,
            ).execute()
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def list_files_in_folder(self, folder_id: str) -> list[dict]:
        """List all non-folder files in a folder."""
        query = (
            f"'{folder_id}' in parents "
            "and mimeType != 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        results = []
        page_token = None
        while True:
            resp = self.service.files().list(
                q=query,
                spaces="drive",
                fields="nextPageToken, files(id, name, mimeType, size)",
                orderBy="name",
                pageToken=page_token,
            ).execute()
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def get_folder_name(self, folder_id: str) -> str:
        """Get the name of a folder by ID."""
        if folder_id == "root":
            return "My Drive"
        try:
            f = self.service.files().get(
                fileId=folder_id, fields="name", supportsAllDrives=True
            ).execute()
            return f.get("name", folder_id)
        except Exception:
            return folder_id

    def get_item_info(self, item_id: str) -> dict:
        """
        Get metadata for a Drive item (file or folder).
        Returns dict with keys: id, name, mimeType, is_folder, shortcutDetails (if any).
        Resolves shortcuts automatically so clone operates on the real target.
        """
        if item_id == "root":
            return {
                "id": "root",
                "name": "My Drive",
                "mimeType": "application/vnd.google-apps.folder",
                "is_folder": True,
            }
        f = self.service.files().get(
            fileId=item_id,
            fields="id, name, mimeType, trashed, shortcutDetails",
            supportsAllDrives=True,
        ).execute()

        mime_type = f.get("mimeType", "")
        # Resolve Google Drive shortcut
        if mime_type == "application/vnd.google-apps.shortcut":
            details = f.get("shortcutDetails", {})
            target_id = details.get("targetId")
            if target_id:
                target_mime = details.get("targetMimeType")
                if not target_mime:
                    try:
                        target_info = self.get_item_info(target_id)
                        target_info["name"] = f.get("name", target_info.get("name", "Shortcut"))
                        return target_info
                    except Exception:
                        pass
                return {
                    "id": target_id,
                    "name": f.get("name", "Shortcut"),
                    "mimeType": target_mime or "",
                    "is_folder": (target_mime == "application/vnd.google-apps.folder"),
                    "original_id": item_id,
                }

        is_folder = (mime_type == "application/vnd.google-apps.folder")
        return {
            "id": f.get("id", item_id),
            "name": f.get("name", item_id),
            "mimeType": mime_type,
            "is_folder": is_folder,
        }

    def list_all_items(self, progress_callback=None) -> list[dict]:
        """
        Flat listing of every non-trashed item visible to the user (1000 per request),
        much cheaper than walking the tree folder by folder. Includes items owned by
        others, so a folder holding them is not mistaken for empty.
        """
        items, page_token = [], None
        while True:
            resp = self.service.files().list(
                q="trashed = false",
                spaces="drive",
                fields="nextPageToken, files(id, name, mimeType, parents, size, md5Checksum, ownedByMe)",
                pageSize=1000,
                pageToken=page_token,
            ).execute(num_retries=5)
            items.extend(resp.get("files", []))
            if progress_callback:
                progress_callback(len(items))
            page_token = resp.get("nextPageToken")
            if not page_token:
                return items

    def is_folder_tree_empty(self, folder_id: str) -> bool:
        """Live check: the subtree holds only folders owned by the user."""
        pending = [folder_id]
        while pending:
            parent, page_token = pending.pop(), None
            while True:
                resp = self.service.files().list(
                    q=f"'{parent}' in parents and trashed = false",
                    fields="nextPageToken, files(id, mimeType, ownedByMe)",
                    pageSize=1000,
                    pageToken=page_token,
                ).execute(num_retries=5)
                for it in resp.get("files", []):
                    if it["mimeType"] != "application/vnd.google-apps.folder" or not it.get("ownedByMe"):
                        return False
                    pending.append(it["id"])
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        return True

    def trash_items(self, ids: list[str], progress_callback=None, cancel_event=None) -> tuple[list, dict]:
        """
        Move items to Trash (recoverable for 30 days), 100 per batch request,
        retrying rate limits with backoff. Returns (trashed_ids, {id: error}).
        """
        import time

        done, failed = [], {}
        for start in range(0, len(ids), 100):
            pending = ids[start:start + 100]
            for attempt in range(6):
                if cancel_event and cancel_event.is_set():
                    return done, failed
                retry = {}

                def on_response(item_id, _response, error):
                    if error is None:
                        done.append(item_id)
                        failed.pop(item_id, None)
                        return
                    failed[item_id] = str(error)
                    status = getattr(error.resp, "status", 0)
                    if status == 429 or status >= 500 or (status == 403 and "ratelimit" in str(error).lower()):
                        retry[item_id] = True

                batch = self.service.new_batch_http_request(callback=on_response)
                for item_id in pending:
                    batch.add(self.service.files().update(
                        fileId=item_id, body={"trashed": True}, fields="id"), request_id=item_id)
                try:
                    batch.execute()
                except Exception as exc:  # network error: retry whatever got no answer
                    for item_id in set(pending) - set(done):
                        failed[item_id] = str(exc)
                        retry[item_id] = True

                pending = list(retry)
                if progress_callback:
                    progress_callback(len(done), len(failed))
                if not pending:
                    break
                time.sleep(2 ** attempt)
        return done, failed

    def get_root_id(self) -> str:
        return self.service.files().get(fileId="root", fields="id").execute()["id"]

    # ──────────────────────────────────────────────
    # Temp folder creation & sharing
    # ──────────────────────────────────────────────

    def create_folder(self, name: str, parent_id: str = "root") -> dict:
        """Create a new folder and return its metadata {id, name, webViewLink}."""
        metadata = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        folder = self.service.files().create(
            body=metadata,
            fields="id, name, webViewLink",
        ).execute()
        return folder

    def copy_files_from_folder(
        self, source_folder_id: str, dest_folder_id: str,
        progress_callback=None
    ) -> list[dict]:
        """
        Copy all files from source_folder_id into dest_folder_id.
        Calls progress_callback(copied, total) after each copy.
        Returns list of copied file metadata.
        """
        files = self.list_files_in_folder(source_folder_id)
        copied = []
        for i, file in enumerate(files):
            body = {
                "name": file["name"],
                "parents": [dest_folder_id],
            }
            result = self.service.files().copy(
                fileId=file["id"], body=body, fields="id, name"
            ).execute()
            copied.append(result)
            if progress_callback:
                progress_callback(i + 1, len(files))
        return copied

    def set_folder_public_share(self, folder_id: str):
        """Make a folder viewable by anyone with the link."""
        permission = {
            "type": "anyone",
            "role": "reader",
        }
        self.service.permissions().create(
            fileId=folder_id,
            body=permission,
        ).execute()

    def get_folder_link(self, folder_id: str) -> str:
        """Return the shareable web view link of a folder."""
        f = self.service.files().get(
            fileId=folder_id, fields="webViewLink"
        ).execute()
        return f.get("webViewLink", "")

    # ──────────────────────────────────────────────
    # Deletion
    # ──────────────────────────────────────────────

    def delete_folder(self, folder_id: str):
        """Permanently delete a folder."""
        self.service.files().delete(fileId=folder_id).execute()

    def folder_exists(self, folder_id: str) -> bool:
        """Check whether a folder still exists (not trashed, not deleted)."""
        try:
            f = self.service.files().get(
                fileId=folder_id, fields="id, trashed"
            ).execute()
            return not f.get("trashed", False)
        except Exception:
            return False

    # ──────────────────────────────────────────────
    # Queue file management
    # ──────────────────────────────────────────────

    QUEUE_FILENAME = "_share_manager_queue.json"

    def _find_queue_file(self) -> Optional[str]:
        """Find the queue JSON file in root, return its ID or None."""
        query = (
            f"name = '{self.QUEUE_FILENAME}' "
            "and 'root' in parents "
            "and trashed = false"
        )
        resp = self.service.files().list(
            q=query, fields="files(id)"
        ).execute()
        files = resp.get("files", [])
        return files[0]["id"] if files else None

    def read_queue(self) -> list[dict]:
        """Read the deletion queue from Drive. Returns [] if not found."""
        import io, json
        file_id = self._find_queue_file()
        if not file_id:
            return []
        content = self.service.files().get_media(fileId=file_id).execute()
        return json.loads(content.decode("utf-8"))

    def write_queue(self, queue: list[dict]):
        """Write/update the deletion queue JSON file on Drive."""
        import io, json
        from googleapiclient.http import MediaIoBaseUpload

        content = json.dumps(queue, ensure_ascii=False, indent=2).encode("utf-8")
        media = MediaIoBaseUpload(
            io.BytesIO(content), mimetype="application/json", resumable=False
        )
        file_id = self._find_queue_file()
        if file_id:
            self.service.files().update(
                fileId=file_id, media_body=media
            ).execute()
        else:
            metadata = {
                "name": self.QUEUE_FILENAME,
                "parents": ["root"],
                "mimeType": "application/json",
            }
            self.service.files().create(
                body=metadata, media_body=media, fields="id"
            ).execute()

    def add_to_queue(self, folder_id: str, folder_name: str, expires_at: datetime.datetime):
        """Add a folder to the deletion queue."""
        queue = self.read_queue()
        # Remove any existing entry with same folder_id
        queue = [e for e in queue if e.get("folder_id") != folder_id]
        queue.append({
            "folder_id": folder_id,
            "folder_name": folder_name,
            "expires_at": expires_at.isoformat(),
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        self.write_queue(queue)

    def remove_from_queue(self, folder_id: str):
        """Remove a folder entry from the deletion queue."""
        queue = self.read_queue()
        queue = [e for e in queue if e.get("folder_id") != folder_id]
        self.write_queue(queue)

    # ──────────────────────────────────────────────
    # Clone (copy shared → own Drive) with resume
    # ──────────────────────────────────────────────

    # Quota-error status codes from the Drive API
    _QUOTA_STATUS_CODES = {429, 403}
    # Max seconds to wait during exponential backoff
    _MAX_BACKOFF = 300

    def get_existing_items(self, folder_id: str, md5_index: "dict | None" = None) -> dict:
        """
        Return a dict keyed by (name, is_folder) → file_id for all
        non-trashed children of folder_id.  Used for resume/skip logic.
        If md5_index is given, it is filled with md5Checksum → file name.
        """
        items: dict = {}
        page_token = None
        while True:
            query = f"'{folder_id}' in parents and trashed=false"
            resp = self.service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, md5Checksum)",
                pageSize=1000,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            for f in resp.get("files", []):
                is_folder = (f["mimeType"] == "application/vnd.google-apps.folder")
                items[(f["name"], is_folder)] = f["id"]
                if md5_index is not None and f.get("md5Checksum"):
                    md5_index[f["md5Checksum"]] = f["name"]
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def _copy_with_backoff(
        self,
        file_id: str,
        body: dict,
        log_callback=None,
        max_retries: int = 6,
        cancel_event=None,
    ) -> dict:
        """
        Copy a file with exponential backoff on quota / rate-limit errors.
        Sends { type: 'quota_wait', seconds: N } events via log_callback
        so the frontend can show a live countdown.
        Raises the last exception if all retries are exhausted.
        """
        import time as _time

        try:
            from googleapiclient.errors import HttpError
        except ImportError:
            HttpError = Exception  # fallback

        delay = 5  # initial wait in seconds
        for attempt in range(max_retries + 1):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError('Tiến trình đã bị hủy bởi người dùng')
            try:
                return self.service.files().copy(
                    fileId=file_id, body=body, supportsAllDrives=True
                ).execute()
            except HttpError as exc:
                status = getattr(exc, 'resp', None)
                status_code = int(status.status) if status else 0
                is_quota = status_code in self._QUOTA_STATUS_CODES

                if not is_quota or attempt == max_retries:
                    raise

                wait = min(delay * (2 ** attempt), self._MAX_BACKOFF)
                if log_callback:
                    log_callback({
                        'type': 'quota_wait',
                        'seconds': wait,
                        'attempt': attempt + 1,
                        'msg': f'  ⏳ Quota exceeded — chờ {wait}s rồi retry (lần {attempt + 1}/{max_retries})...',
                    })
                # tick down every second so frontend can animate countdown
                for remaining in range(wait, 0, -1):
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError('Tiến trình đã bị hủy bởi người dùng')
                    _time.sleep(1)
                    if log_callback:
                        log_callback({'type': 'quota_tick', 'remaining': remaining - 1})
            except Exception:
                raise

        raise RuntimeError('Unreachable')

    def clone_folder_recursive(
        self,
        source_folder_id: str,
        dest_parent_id: str,
        log_callback=None,
        cancel_event=None,
        _stats: "dict | None" = None,
        skip_same_content: bool = False,
    ) -> dict:
        """
        Recursively clone source_folder_id into dest_parent_id.
        Skips files / folders that already exist (resume-safe).
        Uses exponential backoff on quota errors.

        log_callback receives either a plain str or a dict:
          str  → log line
          dict → structured event (quota_wait, quota_tick)
        Returns stats dict { copied, skipped, folders_created, errors }.
        """
        import time as _time

        if _stats is None:
            _stats = {"copied": 0, "skipped": 0, "folders_created": 0, "errors": 0}

        def _log(msg):
            if log_callback:
                log_callback(msg)

        if cancel_event and cancel_event.is_set():
            _log("⛔ Tiến trình đã bị hủy.")
            return _stats

        # --- snapshot of what already exists at destination ---
        md5_index: dict = {}
        existing = self.get_existing_items(dest_parent_id, md5_index)

        page_token = None
        while True:
            if cancel_event and cancel_event.is_set():
                _log("⛔ Tiến trình đã bị hủy.")
                return _stats

            query = f"'{source_folder_id}' in parents and trashed=false"
            resp = self.service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, md5Checksum)",
                pageSize=1000,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()

            for item in resp.get("files", []):
                if cancel_event and cancel_event.is_set():
                    _log("⛔ Tiến trình đã bị hủy.")
                    return _stats

                is_folder = (item["mimeType"] == "application/vnd.google-apps.folder")
                key = (item["name"], is_folder)

                if is_folder:
                    if key in existing:
                        dest_folder_id = existing[key]
                        _log(f"📁 Thư mục đã có: {item['name']} → Đang quét bên trong...")
                    else:
                        meta = {
                            "name": item["name"],
                            "mimeType": "application/vnd.google-apps.folder",
                            "parents": [dest_parent_id],
                        }
                        new_folder = self.service.files().create(
                            body=meta, fields="id", supportsAllDrives=True
                        ).execute()
                        dest_folder_id = new_folder["id"]
                        _stats["folders_created"] += 1
                        _log(f"📁 Đã TẠO MỚI thư mục: {item['name']}")

                    # recurse
                    self.clone_folder_recursive(
                        item["id"], dest_folder_id, log_callback, cancel_event, _stats,
                        skip_same_content,
                    )

                else:
                    if key in existing:
                        _stats["skipped"] += 1
                        _log(f"  ⏩ Đã tồn tại, BỎ QUA: {item['name']}")
                    elif skip_same_content and item.get("md5Checksum") in md5_index:
                        _stats["skipped"] += 1
                        _log(f"  ⏩ Trùng nội dung với '{md5_index[item['md5Checksum']]}', BỎ QUA: {item['name']}")
                    else:
                        file_meta = {
                            "name": item["name"],
                            "parents": [dest_parent_id],
                        }
                        try:
                            self._copy_with_backoff(
                                item["id"], file_meta, log_callback, cancel_event=cancel_event
                            )
                            _stats["copied"] += 1
                            if item.get("md5Checksum"):
                                md5_index[item["md5Checksum"]] = item["name"]
                            _log(f"  📄 Đã COPY MỚI: {item['name']}")
                        except Exception as exc:
                            _stats["errors"] += 1
                            _log(f"  ❌ Lỗi khi copy {item['name']}: {exc}")
                        _time.sleep(0.1)   # light throttle between copies

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return _stats

    def clone_file(
        self,
        source_file_id: str,
        dest_parent_id: str,
        file_name: Optional[str] = None,
        log_callback=None,
        cancel_event=None,
        skip_same_content: bool = False,
    ) -> dict:
        """
        Clone a single file directly into dest_parent_id.
        Skips if a file with the same name already exists at destination (resume-safe).
        Uses exponential backoff on quota errors.
        Returns stats dict { copied, skipped, folders_created, errors }.
        """
        import time as _time

        stats = {"copied": 0, "skipped": 0, "folders_created": 0, "errors": 0}

        def _log(msg):
            if log_callback:
                log_callback(msg)

        if cancel_event and cancel_event.is_set():
            _log("⛔ Tiến trình đã bị hủy.")
            return stats

        if not file_name:
            try:
                info = self.get_item_info(source_file_id)
                file_name = info.get("name", source_file_id)
            except Exception:
                file_name = source_file_id

        # Check if already exists at destination
        md5_index: dict = {}
        existing = self.get_existing_items(dest_parent_id, md5_index)
        key = (file_name, False)

        if key in existing:
            stats["skipped"] += 1
            _log(f"  ⏩ Đã tồn tại tại đích, BỎ QUA: {file_name}")
            return stats

        if skip_same_content:
            try:
                md5 = self.service.files().get(
                    fileId=source_file_id, fields="md5Checksum", supportsAllDrives=True
                ).execute().get("md5Checksum")
            except Exception:
                md5 = None
            if md5 in md5_index:
                stats["skipped"] += 1
                _log(f"  ⏩ Trùng nội dung với '{md5_index[md5]}', BỎ QUA: {file_name}")
                return stats

        file_meta = {
            "name": file_name,
            "parents": [dest_parent_id],
        }
        try:
            self._copy_with_backoff(source_file_id, file_meta, log_callback, cancel_event=cancel_event)
            stats["copied"] += 1
            _log(f"  📄 Đã COPY MỚI: {file_name}")
        except Exception as exc:
            stats["errors"] += 1
            _log(f"  ❌ Lỗi khi copy {file_name}: {exc}")

        return stats



    # ──────────────────────────────────────────────
    # TeraBox / Local to Drive (Upload)
    # ──────────────────────────────────────────────
    
    def upload_file_from_path(
        self,
        local_path: str,
        dest_folder_id: str,
        file_name: str,
        log_callback=None,
        cancel_event=None,
    ) -> dict:
        """
        Uploads a local file (e.g. from TeraBox mount) to Google Drive.
        Uses MediaFileUpload for chunked, resumable uploads.
        """
        import mimetypes
        import os
        from googleapiclient.http import MediaFileUpload
        
        def _log(msg):
            if log_callback:
                log_callback(msg)
                
        if cancel_event and cancel_event.is_set():
            _log(f"  ⛔ Đã hủy upload: {file_name}")
            return {}

        file_metadata = {
            "name": file_name,
            "parents": [dest_folder_id]
        }

        # Use 8MB chunk size (8 * 1024 * 1024)
        mime_type = mimetypes.guess_type(file_name)[0] or 'application/octet-stream'
        # an empty file cannot be sent as a resumable upload
        resumable = os.path.getsize(local_path) > 0
        media = MediaFileUpload(local_path, mimetype=mime_type, resumable=resumable, chunksize=8388608)
        
        request = self.service.files().create(body=file_metadata, media_body=media, fields="id, name", supportsAllDrives=True)
        
        if not resumable:
            response = request.execute(num_retries=5)
        else:
            response, reported = None, 0
            while response is None:
                if cancel_event and cancel_event.is_set():
                    _log(f"  ⛔ Đã hủy upload: {file_name}")
                    return {}
                status, response = request.next_chunk(num_retries=5)
                if status:
                    step = int(status.progress() * 4) * 25
                    if step > reported:
                        reported = step
                        _log(f"  ⬆️ {file_name}: {step}%")

        _log(f"  ✅ Đã UPLOAD MỚI: {file_name}")
        return response

    def clone_from_mount_recursive(
        self,
        local_dir: str,
        dest_parent_id: str,
        log_callback=None,
        cancel_event=None,
        _stats: "dict | None" = None,
    ) -> dict:
        """
        Recursively upload from a local directory (e.g. TeraBox mount) to Drive.
        Skips files/folders that already exist (resume-safe).
        """
        import os
        import time as _time

        if _stats is None:
            _stats = {"copied": 0, "skipped": 0, "folders_created": 0, "errors": 0}

        def _log(msg):
            if log_callback:
                log_callback(msg)

        if cancel_event and cancel_event.is_set():
            _log("⛔ Tiến trình đã bị hủy.")
            return _stats

        # --- snapshot of what already exists at destination ---
        existing = self.get_existing_items(dest_parent_id)

        try:
            items = os.listdir(local_dir)
        except Exception as e:
            _log(f"❌ Lỗi khi đọc thư mục {local_dir}: {e}")
            _stats["errors"] += 1
            return _stats

        for item_name in sorted(items):
            if item_name == '.DS_Store' or item_name.startswith('._'):
                continue
            if cancel_event and cancel_event.is_set():
                _log("⛔ Tiến trình đã bị hủy.")
                break

            item_path = os.path.join(local_dir, item_name)
            is_folder = os.path.isdir(item_path)
            key = (item_name, is_folder)

            if is_folder:
                if key in existing:
                    dest_folder_id = existing[key]
                    _log(f"📁 Thư mục đã có: {item_name} → Đang quét bên trong...")
                else:
                    meta = {
                        "name": item_name,
                        "mimeType": "application/vnd.google-apps.folder",
                        "parents": [dest_parent_id],
                    }
                    new_folder = self.service.files().create(
                        body=meta, fields="id", supportsAllDrives=True
                    ).execute()
                    dest_folder_id = new_folder["id"]
                    _stats["folders_created"] += 1
                    _log(f"📁 Đã TẠO MỚI thư mục: {item_name}")

                # recurse
                self.clone_from_mount_recursive(
                    item_path, dest_folder_id, log_callback, cancel_event, _stats
                )

            else:
                if key in existing:
                    _stats["skipped"] += 1
                    _log(f"  ⏩ Đã tồn tại, BỎ QUA: {item_name}")
                else:
                    try:
                        if self.upload_file_from_path(
                            item_path, dest_parent_id, item_name, log_callback, cancel_event
                        ):
                            _stats["copied"] += 1
                    except Exception as exc:
                        _stats["errors"] += 1
                        _log(f"  ❌ Lỗi khi upload {item_name}: {exc}")
                    _time.sleep(0.1)   # light throttle

        return _stats
