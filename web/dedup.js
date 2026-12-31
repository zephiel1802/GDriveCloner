'use strict';

// Duplicate finder tab: scan, review, then optionally move to Drive Trash
Object.assign(App, {
    dedupFolder: { id: 'root', name: 'My Drive' },

    openDedupFolderBrowser() {
        if (!this.state.authenticated) { this.showToast('❌ Chưa đăng nhập', 'error'); this.switchTab('settings'); return; }
        this.openFolderBrowser();
        this.state.dedupFolderBrowserMode = true;
    },

    async startDedupScan() {
        if (!this.state.authenticated) { this.showToast('❌ Chưa đăng nhập', 'error'); this.switchTab('settings'); return; }
        const btn     = document.getElementById('dedup-btn');
        const status  = document.getElementById('dedup-status');
        const results = document.getElementById('dedup-results');
        btn.disabled = true;
        results.innerHTML = '';
        document.getElementById('dedup-delete-status').textContent = '';
        status.textContent = '⏳ Đang quét...';

        try {
            const res = await fetch('/api/dedup/scan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ folder_id: this.dedupFolder.id, folder_name: this.dedupFolder.name }),
            });
            // 409: a scan is already running, keep following it
            if (!res.ok && res.status !== 409) throw new Error((await res.json()).error);

            while (true) {
                await new Promise(r => setTimeout(r, 1000));
                const job = await (await fetch('/api/dedup/status')).json();
                if (job.status === 'error') throw new Error(job.error);
                if (job.status === 'done') { this._renderDedup(job.result); break; }
                if (job.status !== 'running') throw new Error('Lượt quét đã bị gián đoạn');
                status.textContent = `⏳ Đã đọc ${job.loaded} mục từ Drive...`;
            }
        } catch (e) {
            status.textContent = `❌ ${e.message}`;
        } finally {
            btn.disabled = false;
        }
    },

    _confirmDelete(text) {
        const modal = document.getElementById('dedup-confirm');
        document.getElementById('dedup-confirm-text').textContent = text;
        modal.style.display = 'flex';
        return new Promise(resolve => {
            const close = ok => { modal.style.display = 'none'; resolve(ok); };
            document.getElementById('dedup-confirm-yes').onclick = () => close(true);
            document.getElementById('dedup-confirm-no').onclick = () => close(false);
        });
    },

    cancelDedupDelete() {
        fetch('/api/dedup/delete/cancel', { method: 'POST', headers: { 'Content-Type': 'application/json' } });
    },

    async _runDedupDelete(body, message) {
        if (!await this._confirmDelete(message)) return;
        const status  = document.getElementById('dedup-delete-status');
        const cancel  = document.getElementById('dedup-delete-cancel');
        const scanBtn = document.getElementById('dedup-btn');
        const buttons = document.querySelectorAll('[data-delete], [data-trash], [data-check], [data-select-all], #dedup-delete-selected');
        scanBtn.disabled = true;
        // remember what was already disabled so only the rest is re-enabled
        const enabled = [...buttons].filter(b => !b.disabled);
        enabled.forEach(b => b.disabled = true);
        let started = false;
        status.scrollIntoView({ block: 'center' });

        try {
            const res = await fetch('/api/dedup/delete', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            if (!res.ok) throw new Error((await res.json()).error);
            started = true;
            cancel.classList.remove('hidden');

            while (true) {
                await new Promise(r => setTimeout(r, 1000));
                const job = await (await fetch('/api/dedup/delete/status')).json();
                if (job.status === 'error') throw new Error(job.error);
                if (job.status === 'done') {
                    this._markTrashed(job.ids || []);
                    status.textContent = `${job.cancelled ? '⛔ Đã dừng.' : '✅ Xong.'} Đã chuyển ${job.done} mục vào Thùng rác`
                        + (job.failed ? `, ${job.failed} mục lỗi (${job.first_error})` : '')
                        + `. Danh sách: ${job.log_path}. Quét lại để cập nhật kết quả.`;
                    break;
                }
                if (job.status !== 'running') throw new Error('Lượt xóa đã bị gián đoạn');
                status.textContent = `⏳ ${job.phase}` + (job.total ? ` ${job.done}/${job.total}` : '');
            }
        } catch (e) {
            status.textContent = `❌ ${e.message}`;
        } finally {
            // the server allows one bulk delete of each kind per scan
            const used = started && document.querySelector(`[data-delete="${body.kind}"]`);
            if (used) {
                used.dataset.used = '1';
                used.textContent = '✔ Đã chạy, quét lại để xóa tiếp';
            }
            enabled.forEach(b => b.disabled = b === used || !!b.closest('.is-trashed'));
            this._refreshDedupSelection();
            cancel.classList.add('hidden');
            scanBtn.disabled = false;
        }
    },

    async _trashDedupItem(button) {
        const { trash: id, name, folder } = button.dataset;
        const what = folder ? `thư mục "${name}" cùng TOÀN BỘ nội dung bên trong` : `file "${name}"`;
        if (!await this._confirmDelete(`Chuyển ${what} vào Thùng rác? Khôi phục được trong 30 ngày.`)) return;
        const same = document.querySelectorAll(`[data-trash="${id}"]`);
        same.forEach(b => b.disabled = true);
        try {
            const res = await fetch('/api/dedup/delete/item', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id }),
            });
            if (!res.ok) throw new Error((await res.json()).error);
            this._markTrashed([id]);
            this.showToast('✅ Đã chuyển vào Thùng rác', 'success');
        } catch (e) {
            same.forEach(b => b.disabled = false);
            this.showToast(`❌ ${e.message}`, 'error');
        }
    },

    _markTrashed(ids) {
        for (const id of ids) {
            document.querySelectorAll(`[data-row="${id}"]`).forEach(row => {
                row.classList.add('is-trashed');
                row.querySelectorAll('[data-check]').forEach(c => { c.checked = false; c.disabled = true; });
                row.querySelectorAll('[data-trash]').forEach(b => { b.textContent = '✔ Đã xóa'; b.disabled = true; });
            });
        }
        this._refreshDedupSelection();
    },

    _selectedDedup() {
        // the same item can be listed in several sections
        return new Map([...document.querySelectorAll('[data-check]:checked')].map(c => [c.dataset.check, c]));
    },

    _refreshDedupSelection() {
        const button = document.getElementById('dedup-delete-selected');
        if (!button) return;
        const count = this._selectedDedup().size;
        button.textContent = `🗑 Xóa ${count} mục đã chọn`;
        button.disabled = !count;
        document.getElementById('dedup-clear-selected').disabled = !count;
    },

    // the copy each group keeps: the one marked "Giữ", otherwise the first row
    _dedupKeepers() {
        const groups = document.querySelectorAll('[data-section]:not([data-section="empty_folders"]) .dedup-group');
        return new Set([...groups].map(group => {
            const kept = group.querySelector('.dedup-keep.is-kept')?.closest('.dedup-pick').querySelector('.dedup-row');
            return (kept || group.querySelector('.dedup-row:not(.is-trashed)'))?.dataset.row;
        }));
    },

    // identical-content groups of which no copy survives, counting ticked parent folders
    _dedupWiped() {
        const picked = this._selectedDedup();
        const gone = row => row.classList.contains('is-trashed') || picked.has(row.dataset.row)
            || row.dataset.in.split(' ').some(id => picked.has(id));
        return [...document.querySelectorAll('[data-exact]')]
            .filter(group => [...group.querySelectorAll('.dedup-row')].every(gone)).length;
    },

    // tick every extra copy in one section; a copy kept by any group is never ticked
    _selectAllDedup(section) {
        const keepers = section.dataset.section === 'empty_folders' ? new Set() : this._dedupKeepers();
        const wiped = this._dedupWiped();
        let skipped = 0;
        section.querySelectorAll('[data-check]:not(:disabled)').forEach(c => {
            if (c.checked || keepers.has(c.dataset.check)) return;
            const same = document.querySelectorAll(`[data-check="${c.dataset.check}"]`);
            same.forEach(box => box.checked = true);
            if (this._dedupWiped() > wiped) {
                same.forEach(box => box.checked = false);
                skipped++;
            }
        });
        this._refreshDedupSelection();
        if (skipped) this.showToast(`Bỏ qua ${skipped} mục, nếu chọn sẽ không còn bản nào được giữ`, 'error');
    },

    _deleteSelectedDedup() {
        const picked = this._selectedDedup();
        if (!picked.size) return;
        const folders = [...picked.values()].filter(c => c.dataset.folder).length;
        const wiped = this._dedupWiped();
        this._runDedupDelete(
            { kind: 'selected', ids: [...picked.keys()] },
            `Chuyển ${picked.size - folders} file và ${folders} thư mục đã chọn vào Thùng rác?`
            + (folders ? ' Thư mục bị xóa cùng TOÀN BỘ nội dung bên trong.' : '')
            + (wiped ? ` ⚠️ ${wiped} nhóm file trùng đang chọn TẤT CẢ các bản, sẽ không còn bản nào được giữ lại.` : '')
            + ' Khôi phục được trong 30 ngày.');
    },

    _renderDedup(r) {
        document.getElementById('dedup-status').textContent =
            `✅ Đã quét ${r.scanned.files} file, ${r.scanned.folders} thư mục`;

        const size = b => b ? (b >= 1048576 ? (b / 1048576).toFixed(1) + ' MB' : Math.ceil(b / 1024) + ' KB') : '';
        const link = (id, isFolder) => isFolder
            ? `https://drive.google.com/drive/folders/${id}`
            : `https://drive.google.com/file/d/${id}/view`;
        const row = (item, isFolder, extra = '', canTrash = true) => {
            const mine = item.parent_id && item.owned !== false;
            return `
            <div class="dedup-row" data-row="${item.id}" data-in="${(item.ancestors || []).join(' ')}">
                <input type="checkbox" class="dedup-check" ${mine
                    ? `data-check="${item.id}" data-folder="${isFolder ? '1' : ''}"` : 'disabled'}>
                <div class="dedup-info">
                    <span>${isFolder ? '📁' : '📄'} ${this._esc(item.name)}</span>
                    <span class="hint-text">${this._esc(item.path)} ${extra}</span>
                </div>
                <button class="btn btn-sm btn-outline" data-url="${link(item.id, isFolder)}">🔗 Mở</button>
                ${isFolder ? '' : `<button class="btn btn-sm btn-ghost" data-url="${link(item.parent_id, true)}">📁 Thư mục</button>`}
                ${canTrash && mine
                    ? `<button class="btn btn-sm btn-danger" data-trash="${item.id}" data-name="${this._esc(item.name)}" data-folder="${isFolder ? '1' : ''}">🗑 Xóa</button>` : ''}
            </div>`;
        };
        const keepIds = new Set(r.exact_files.map(g => g[0].id));
        const section = (title, key, groups, render, toolbar = '') => `
            <details class="dedup-section" data-section="${key}">
                <summary>${title} (${r.totals[key]}${r.totals[key] > groups.length ? `, hiện ${groups.length}` : ''})</summary>
                ${r.totals[key] ? `${toolbar}<button class="btn btn-sm btn-outline dedup-select-all" data-select-all>☑ Chọn tất cả${
                    key === 'empty_folders' ? '' : ' (trừ bản giữ lại)'}</button>` : ''}
                ${groups.map(g => `<div class="card dedup-group" ${key === 'exact_files' ? 'data-exact' : ''}>${render(g)}</div>`).join('') || '<p class="hint-text">Không có</p>'}
            </details>`;

        const box = document.getElementById('dedup-results');
        box.innerHTML =
            section('🟰 File giống hệt nội dung', 'exact_files', r.exact_files,
                g => g.map((f, i) => `<div class="dedup-pick">
                        <button class="btn btn-sm dedup-keep ${i ? '' : 'is-kept'}" data-keep="${f.id}">${i ? '🗑 Xóa' : '✅ Giữ'}</button>
                        ${row(f, false, `• ${size(f.size)}`, false)}
                    </div>`).join(''),
                `<div class="dedup-toolbar">
                    <p class="hint-text">Mỗi nhóm giữ lại 1 bản (ưu tiên tên không phải "Copy of", không nằm trong thư mục ẩn, đường dẫn ngắn). Bấm "🗑 Xóa" ở bản khác để giữ bản đó. Nút xóa áp dụng cho <b>tất cả</b> ${r.totals.exact_files} nhóm, kể cả nhóm không hiện.</p>
                    <label class="hint-text">Chỉ xóa file từ <input type="number" id="dedup-min-size" min="0" step="0.5" value="1"> MB trở lên (để tránh xóa ảnh bìa/credit nhỏ lặp lại giữa các tập)</label>
                    <button class="btn btn-danger" data-delete="exact_files" id="dedup-delete-files"></button>
                </div>`) +
            section('🕳 Thư mục rỗng', 'empty_folders', r.empty_folders,
                f => row(f, true, f.subfolders ? `• gồm ${f.subfolders} thư mục con rỗng` : ''),
                `<div class="dedup-toolbar">
                    <p class="hint-text">Không chứa file nào, kể cả trong thư mục con. Sau khi xóa file trùng, hãy quét lại để tìm thư mục mới bị rỗng.</p>
                    <button class="btn btn-danger" data-delete="empty_folders">🗑 Xóa toàn bộ ${r.totals.empty_folders} thư mục rỗng</button>
                </div>`) +
            section('🗂 Thư mục chung nhiều file giống nhau', 'overlap_folders', r.overlap_folders,
                g => `<p class="hint-text">${g.shared} file giống nhau</p>` +
                     g.folders.map(f => row(f, true, `• ${f.file_count} file`)).join('')) +
            section('📁 Thư mục tên gần giống', 'similar_folders', r.similar_folders,
                g => g.map(f => row(f, true)).join('')) +
            section('❓ File nghi trùng (cùng số tập / tên gần giống)', 'similar_files', r.similar_files,
                g => g.map(f => row(f, false, `• ${size(f.size)}`)).join('')) +
            `<div class="dedup-selection">
                <button class="btn btn-danger" id="dedup-delete-selected"></button>
                <button class="btn btn-ghost btn-sm" id="dedup-clear-selected">Bỏ chọn tất cả</button>
            </div>`;

        box.querySelectorAll('[data-check]').forEach(c => c.addEventListener('change', () => {
            box.querySelectorAll(`[data-check="${c.dataset.check}"]`).forEach(same => same.checked = c.checked);
            this._refreshDedupSelection();
        }));
        box.querySelectorAll('[data-select-all]').forEach(b =>
            b.addEventListener('click', () => this._selectAllDedup(b.closest('details')))
        );
        box.querySelector('#dedup-delete-selected').addEventListener('click', () => this._deleteSelectedDedup());
        box.querySelector('#dedup-clear-selected').addEventListener('click', () => {
            box.querySelectorAll('[data-check]').forEach(c => c.checked = false);
            this._refreshDedupSelection();
        });
        this._refreshDedupSelection();

        const minInput = box.querySelector('#dedup-min-size');
        const filesBtn = box.querySelector('#dedup-delete-files');
        const plan = () => {
            const min = (parseFloat(minInput.value) || 0) * 1048576;
            return r.exact_sizes.reduce((t, [bytes, extra]) =>
                bytes >= min ? { count: t.count + extra, bytes: t.bytes + bytes * extra } : t, { count: 0, bytes: 0 });
        };
        const gb = b => (b / 1073741824).toFixed(2) + ' GB';
        if (filesBtn) {
            const refresh = () => {
                if (filesBtn.dataset.used) return;
                const p = plan();
                filesBtn.textContent = `🗑 Xóa ${p.count} file trùng (${gb(p.bytes)})`;
                filesBtn.disabled = !p.count;
            };
            minInput.addEventListener('input', refresh);
            refresh();
            filesBtn.addEventListener('click', () => {
                const p = plan();
                this._runDedupDelete(
                    { kind: 'exact_files', keep_ids: [...keepIds], min_size_mb: parseFloat(minInput.value) || 0 },
                    `Chuyển ${p.count} file trùng (${gb(p.bytes)}) vào Thùng rác? Mỗi nhóm vẫn giữ lại 1 bản. `
                    + 'Người đang được share các bản bị xóa sẽ không mở được nữa. Khôi phục được trong 30 ngày.');
            });
        }
        box.querySelector('[data-delete="empty_folders"]')?.addEventListener('click', () =>
            this._runDedupDelete({ kind: 'empty_folders' },
                `Chuyển ${r.totals.empty_folders} thư mục rỗng vào Thùng rác? Khôi phục được trong 30 ngày.`));
        box.querySelectorAll('[data-keep]').forEach(b => b.addEventListener('click', () => {
            const tick = button => button.closest('.dedup-pick').querySelector('[data-check]');
            const previous = b.closest('.dedup-group').querySelector('[data-keep].is-kept');
            if (previous && previous !== b && tick(b)?.checked && tick(previous)) {
                tick(b).click();
                if (!tick(previous).checked) tick(previous).click();
            }
            b.closest('.dedup-group').querySelectorAll('[data-keep]').forEach(other => {
                const kept = other === b;
                kept ? keepIds.add(other.dataset.keep) : keepIds.delete(other.dataset.keep);
                other.classList.toggle('is-kept', kept);
                other.textContent = kept ? '✅ Giữ' : '🗑 Xóa';
            });
        }));

        box.querySelectorAll('[data-trash]').forEach(b =>
            b.addEventListener('click', () => this._trashDedupItem(b))
        );
        box.querySelectorAll('[data-url]').forEach(b =>
            b.addEventListener('click', () => this._openExternal(b.dataset.url))
        );
    },
});
