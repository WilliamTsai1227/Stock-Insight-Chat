/**
 * 筆記模組
 * ========
 * 1. 在對話中勾選訊息 → 交給後端 LLM 整理成一則筆記
 * 2. 筆記視圖：左側筆記頁清單，右側該頁的筆記
 *
 * 視圖切換與 index.js 的 showChatView / showExploreView、deep-research 的
 * showDeepResearchView 互斥，規則與既有模組一致。
 *
 * 白板是下一階段；本階段先把「整理品質」與資料模型跑順，
 * 後端 notes.canvas_* 欄位已預留，長成白板時不需要再 migration。
 */

/** 與後端 notes.py 的 _NOTE_CONTENT_MAX 一致 */
const NOTE_CONTENT_MAX = 20000;

const notesState = {
    pages: [],
    currentPageId: null,
    notes: [],
    selecting: false,
    /** @type {Set<string>} 已勾選的 message id */
    selected: new Set(),
    /**
     * 選取模式的用途：'note' 整理成筆記；'artifact' 產生報告／簡報（最多 5 則）。
     * 兩者共用同一套勾選 UI，只差上限與確認後做什麼。
     * @type {'note' | 'artifact'}
     */
    purpose: 'note',
    loaded: false,
    /** @type {object|null} 編輯中的筆記；null = 新增模式 */
    editing: null,
};

const noteEl = (id) => document.getElementById(id);

// ============================================================
// 視圖切換
// ============================================================

function showNotesView() {
    if (typeof maybeParkViewportForLeavingChat === 'function') {
        maybeParkViewportForLeavingChat(
            typeof state !== 'undefined' ? state.currentChatId : null
        );
    }
    if (typeof hideExploreView === 'function') hideExploreView();
    if (typeof hideDeepResearchView === 'function') hideDeepResearchView();
    if (typeof hideFeedViews === 'function') hideFeedViews();
    if (typeof hidePortfolioView === 'function') hidePortfolioView();
    if (typeof hideCalendarView === 'function') hideCalendarView();
    if (typeof hideHedgeFundView === 'function') hideHedgeFundView();
    exitNoteSelectMode();
    closeNoteEditor();

    noteEl('chat-messages').style.display = 'none';
    noteEl('project-view').style.display = 'none';
    const main = document.querySelector('.main-content');
    if (main) main.classList.remove('project-view-mode');
    document.querySelector('.chat-input-area').style.display = 'none';
    noteEl('notes-view').style.display = 'flex';
    // 手機一打開就收起筆記頁清單；桌機沿用使用者上次的選擇
    setNotePagesCollapsed(isNarrowNotesLayout() || readNotePagesCollapsed(), { remember: false });

    const btn = noteEl('notes-btn');
    if (btn) btn.classList.add('active');
    if (typeof setMainChatTitle === 'function') setMainChatTitle('筆記');

    if (!notesState.loaded) {
        notesState.loaded = true;
        loadNotePages();
    }
}

// ── 筆記頁清單的收合 ─────────────────────────────────────────────
const NOTE_PAGES_COLLAPSED_KEY = 'insight_note_pages_collapsed';

function isNarrowNotesLayout() {
    return window.matchMedia('(max-width: 768px)').matches;
}

function readNotePagesCollapsed() {
    try { return localStorage.getItem(NOTE_PAGES_COLLAPSED_KEY) === '1'; } catch (_) { return false; }
}

/**
 * @param {boolean} collapsed
 * @param {{remember?: boolean}} [opts] remember=true 時記住偏好（只記桌機上的手動操作）
 */
function setNotePagesCollapsed(collapsed, opts = {}) {
    const view = noteEl('notes-view');
    if (!view) return;
    view.classList.toggle('pages-collapsed', collapsed);
    const expand = noteEl('note-pages-expand');
    if (expand) expand.setAttribute('aria-expanded', String(!collapsed));
    if (opts.remember && !isNarrowNotesLayout()) {
        try { localStorage.setItem(NOTE_PAGES_COLLAPSED_KEY, collapsed ? '1' : '0'); } catch (_) {}
    }
}

function hideNotesView() {
    const view = noteEl('notes-view');
    if (view) view.style.display = 'none';
    const btn = noteEl('notes-btn');
    if (btn) btn.classList.remove('active');
}

// ============================================================
// 筆記頁
// ============================================================

async function loadNotePages(preferPageId) {
    try {
        const res = await authFetch(`${state.apiBase}/notes/pages`);
        if (!res || !res.ok) return;
        const json = await res.json();
        notesState.pages = (json.data && json.data.pages) || [];

        const wanted = preferPageId || notesState.currentPageId;
        const exists = notesState.pages.some((p) => p.id === wanted);
        notesState.currentPageId = exists
            ? wanted
            : (notesState.pages[0] ? notesState.pages[0].id : null);

        renderNotePages();
        if (notesState.currentPageId) {
            await loadNotesOfPage(notesState.currentPageId);
        } else {
            notesState.notes = [];
            renderNotes();
        }
    } catch (err) {
        console.error('[NOTES] 載入筆記頁失敗：', err);
        showToast('載入筆記頁失敗', 'error');
    }
}

function renderNotePages() {
    const list = noteEl('note-page-list');
    if (!list) return;
    list.textContent = '';

    notesState.pages.forEach((page) => {
        const li = document.createElement('li');
        li.className = 'notes-page-item' + (page.id === notesState.currentPageId ? ' active' : '');
        li.tabIndex = 0;

        const name = document.createElement('span');
        name.className = 'notes-page-name';
        name.textContent = page.title;

        const count = document.createElement('span');
        count.className = 'notes-page-count';
        count.textContent = page.note_count;

        li.append(name, count);
        li.addEventListener('click', () => {
            // 小螢幕上清單蓋在內容上方，選完頁就收起來讓出空間
            if (isNarrowNotesLayout()) setNotePagesCollapsed(true, { remember: false });
            if (page.id === notesState.currentPageId) return;
            // 換頁時關掉編輯器，否則未儲存的內容會被寫進新的一頁
            closeNoteEditor();
            notesState.currentPageId = page.id;
            renderNotePages();
            loadNotesOfPage(page.id);
        });
        list.appendChild(li);
    });

    const page = notesState.pages.find((p) => p.id === notesState.currentPageId);
    const title = noteEl('note-page-title');
    if (title) title.textContent = page ? page.title : '筆記';
    // 沒有任何頁時，重新命名／刪除沒有對象
    const hasPage = !!page;
    ['note-page-rename', 'note-page-delete'].forEach((id) => {
        const btn = noteEl(id);
        if (btn) btn.disabled = !hasPage;
    });
}

async function createNotePage() {
    const title = (prompt('新筆記頁名稱？', '新筆記頁') || '').trim();
    if (!title) return;
    try {
        const res = await authFetch(`${state.apiBase}/notes/pages`, {
            method: 'POST',
            body: JSON.stringify({ title }),
        });
        if (!res) return;
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || '建立筆記頁失敗', 'error');
            return;
        }
        const json = await res.json();
        await loadNotePages(json.data.id);
        showToast('已建立筆記頁', 'success');
    } catch (err) {
        showToast('建立筆記頁失敗', 'error');
    }
}

async function renameNotePage() {
    const page = notesState.pages.find((p) => p.id === notesState.currentPageId);
    if (!page) return;
    const title = (prompt('新的頁面名稱？', page.title) || '').trim();
    if (!title || title === page.title) return;
    try {
        const res = await authFetch(`${state.apiBase}/notes/pages/${page.id}`, {
            method: 'PATCH',
            body: JSON.stringify({ title }),
        });
        if (!res) return;
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || '重新命名失敗', 'error');
            return;
        }
        await loadNotePages(page.id);
    } catch (err) {
        showToast('重新命名失敗', 'error');
    }
}

async function deleteNotePage() {
    const page = notesState.pages.find((p) => p.id === notesState.currentPageId);
    if (!page) return;
    if (!confirm(`刪除「${page.title}」？這一頁的 ${page.note_count} 則筆記會一起刪除，無法復原。`)) return;
    try {
        const res = await authFetch(`${state.apiBase}/notes/pages/${page.id}`, { method: 'DELETE' });
        if (!res || !res.ok) {
            showToast('刪除失敗', 'error');
            return;
        }
        notesState.currentPageId = null;
        await loadNotePages();
        showToast('已刪除筆記頁', 'success');
    } catch (err) {
        showToast('刪除失敗', 'error');
    }
}

// ============================================================
// 筆記內文排版：標題變成可收合區塊
// ============================================================

/**
 * 把已渲染（且已消毒）的 Markdown 依標題分組，每個標題連同它底下的內容
 * 包成 <details>：點標題即可收合／展開，h3 會巢狀在所屬的 h2 裡。
 *
 * 只搬動既有節點、不重新解析 HTML，所以不會繞過 DOMPurify。
 */
function notionizeNoteBody(body) {
    // 表格包一層，窄螢幕可以橫向捲動而不撐破卡片
    body.querySelectorAll('table').forEach((table) => {
        const wrap = document.createElement('div');
        wrap.className = 'nb-table-wrap';
        table.parentNode.insertBefore(wrap, table);
        wrap.appendChild(table);
    });

    const level = (el) => (/^H[1-4]$/.test(el.tagName) ? Number(el.tagName[1]) : 0);

    function group(container, nodes) {
        let i = 0;
        while (i < nodes.length) {
            const node = nodes[i];
            const lv = node.nodeType === 1 ? level(node) : 0;
            if (!lv) {
                container.appendChild(node);
                i += 1;
                continue;
            }
            // 收集到下一個「同級或更高級」標題之前的所有節點
            let j = i + 1;
            while (j < nodes.length) {
                const n = nodes[j];
                const l = n.nodeType === 1 ? level(n) : 0;
                if (l && l <= lv) break;
                j += 1;
            }
            const details = document.createElement('details');
            details.className = `nb-toggle nb-h${lv}`;
            details.open = true;
            const summary = document.createElement('summary');
            summary.appendChild(node);
            const inner = document.createElement('div');
            inner.className = 'nb-toggle-body';
            group(inner, nodes.slice(i + 1, j));
            details.append(summary, inner);
            container.appendChild(details);
            i = j;
        }
    }

    const nodes = Array.from(body.childNodes).filter(
        (n) => n.nodeType === 1 || (n.nodeType === 3 && n.textContent.trim())
    );
    if (!nodes.some((n) => n.nodeType === 1 && level(n))) return;   // 沒有標題就不動
    body.textContent = '';
    group(body, nodes);

}

// ============================================================
// 筆記
// ============================================================

async function loadNotesOfPage(pageId) {
    try {
        const res = await authFetch(`${state.apiBase}/notes?page_id=${encodeURIComponent(pageId)}`);
        if (!res || !res.ok) return;
        const json = await res.json();
        notesState.notes = (json.data && json.data.notes) || [];
        renderNotes();
    } catch (err) {
        console.error('[NOTES] 載入筆記失敗：', err);
    }
}

function renderNotes() {
    const list = noteEl('note-list');
    const empty = noteEl('notes-empty');
    if (!list) return;
    list.textContent = '';

    if (!notesState.notes.length) {
        if (empty) empty.classList.remove('hidden');
        if (typeof lucide !== 'undefined') lucide.createIcons();
        return;
    }
    if (empty) empty.classList.add('hidden');

    notesState.notes.forEach((note) => {
        const card = document.createElement('article');
        card.className = 'note-card';

        const head = document.createElement('header');
        head.className = 'note-card-head';

        const title = document.createElement('h4');
        title.textContent = note.title;

        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'notes-icon-btn';
        edit.title = '編輯筆記';
        edit.setAttribute('aria-label', '編輯筆記');
        edit.innerHTML = '<i data-lucide="pencil"></i>';
        edit.addEventListener('click', (e) => {
            e.stopPropagation();
            openNoteEditor(note);
        });

        const del = document.createElement('button');
        del.type = 'button';
        del.className = 'notes-icon-btn danger';
        del.title = '刪除筆記';
        del.setAttribute('aria-label', '刪除筆記');
        del.innerHTML = '<i data-lucide="trash-2"></i>';
        del.addEventListener('click', (e) => {
            e.stopPropagation();
            deleteNote(note);
        });

        const actions = document.createElement('div');
        actions.className = 'note-card-actions';
        actions.append(edit, del);
        head.append(title, actions);

        const body = document.createElement('div');
        body.className = 'note-card-body';
        // 內容是 LLM 產生的 Markdown，沿用聊天氣泡那條已消毒的渲染路徑，
        // 再把標題轉成可收合的區塊（類似 Notion 的 toggle heading）
        if (typeof applyMarkdown === 'function') {
            applyMarkdown(body, note.content || '');
            notionizeNoteBody(body);
        } else {
            body.textContent = note.content || '';
        }

        const foot = document.createElement('footer');
        foot.className = 'note-card-foot';
        const when = note.created_at ? new Date(note.created_at).toLocaleString('zh-TW') : '';
        // 手動建立的筆記沒有來源訊息，不顯示「整理自 0 則」這種無意義的字樣
        const srcCount = (note.source_message_ids || []).length;
        foot.textContent = srcCount
            ? `${when}　·　整理自 ${srcCount} 則訊息`
            : when;

        card.append(head, body, foot);
        list.appendChild(card);
    });

    if (typeof lucide !== 'undefined') lucide.createIcons();
}

// ============================================================
// 手動新增／編輯筆記（不經過 LLM，不計費）
// ============================================================

/** note 省略 = 新增模式；帶入既有筆記 = 編輯模式 */
function openNoteEditor(note) {
    if (!notesState.currentPageId) {
        showToast('請先建立或選擇一個筆記頁', 'info');
        return;
    }
    notesState.editing = note || null;

    const box = noteEl('note-editor');
    const titleEl = noteEl('note-editor-title');
    const contentEl = noteEl('note-editor-content');
    titleEl.value = note ? note.title : '';
    contentEl.value = note ? note.content : '';

    box.classList.remove('hidden');
    noteEl('note-editor-save').textContent = note ? '更新' : '儲存';
    updateNoteEditorCount();
    contentEl.focus();
}

function closeNoteEditor() {
    notesState.editing = null;
    const box = noteEl('note-editor');
    if (box) box.classList.add('hidden');
    noteEl('note-editor-title').value = '';
    noteEl('note-editor-content').value = '';
}

function updateNoteEditorCount() {
    const len = noteEl('note-editor-content').value.length;
    const label = noteEl('note-editor-count');
    label.textContent = `${len} / ${NOTE_CONTENT_MAX}`;
    label.classList.toggle('over', len > NOTE_CONTENT_MAX);
    noteEl('note-editor-save').disabled = len === 0 || len > NOTE_CONTENT_MAX;
}

async function saveNoteEditor() {
    const title = noteEl('note-editor-title').value.trim();
    const content = noteEl('note-editor-content').value;
    if (!content.trim()) return;

    const editing = notesState.editing;
    const btn = noteEl('note-editor-save');
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = '儲存中…';

    try {
        const res = editing
            ? await authFetch(`${state.apiBase}/notes/${editing.id}`, {
                method: 'PATCH',
                // 標題留空時不覆寫原標題，所以帶 undefined 而非空字串
                body: JSON.stringify({ title: title || undefined, content }),
            })
            : await authFetch(`${state.apiBase}/notes`, {
                method: 'POST',
                body: JSON.stringify({
                    page_id: notesState.currentPageId,
                    title: title || undefined,
                    content,
                }),
            });
        if (!res) return;
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || `儲存失敗（HTTP ${res.status}）`, 'error');
            return;
        }
        closeNoteEditor();
        await loadNotePages(notesState.currentPageId);
        showToast(editing ? '已更新' : '已新增筆記', 'success');
    } catch (err) {
        console.error('[NOTES] 儲存失敗：', err);
        showToast('儲存失敗，請稍後再試', 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

async function deleteNote(note) {
    if (!confirm(`刪除筆記「${note.title}」？無法復原。`)) return;
    try {
        const res = await authFetch(`${state.apiBase}/notes/${note.id}`, { method: 'DELETE' });
        if (!res || !res.ok) {
            showToast('刪除失敗', 'error');
            return;
        }
        await loadNotePages(notesState.currentPageId);
        showToast('已刪除', 'success');
    } catch (err) {
        showToast('刪除失敗', 'error');
    }
}


// ============================================================
// 選取模式：在對話中勾選訊息
// ============================================================

/**
 * 補齊 DOM 上缺少的 message id。
 *
 * 串流中的 'done' 事件在 assistant 訊息寫進 DB 之前就送出，所以剛對話完的
 * 氣泡沒有 id。這裡向後端取權威清單，依序補上（DOM 與 API 的訊息順序一致）。
 * 數量對不起來就不猜，回 false 讓呼叫端提示使用者重載。
 */
async function syncMessageIds() {
    const chatId = typeof state !== 'undefined' ? state.currentChatId : null;
    if (!chatId) return false;

    const els = Array.from(document.querySelectorAll('#chat-messages .message'));
    if (!els.length) return false;
    if (els.every((el) => el.dataset.messageId)) return true;

    try {
        const res = await authFetch(
            `${state.apiBase}/chat?chat_id=${encodeURIComponent(chatId)}`
        );
        if (!res || !res.ok) return false;
        const json = await res.json();
        const msgs = ((json.data && json.data.messages) || [])
            .filter((m) => m.role === 'user' || m.role === 'assistant');
        if (msgs.length !== els.length) return false;
        els.forEach((el, i) => { el.dataset.messageId = msgs[i].id; });
        return true;
    } catch (err) {
        console.error('[NOTES] 對齊訊息 id 失敗：', err);
        return false;
    }
}

/** 產生報告／簡報最多選幾則（與後端 chat_artifacts.MAX_MESSAGES 一致） */
const ARTIFACT_MAX_MESSAGES = 5;

const SELECT_PURPOSE_META = {
    note: { btnId: 'note-select-btn', confirm: '整理成筆記', busyHint: '等這則回覆產生完再整理成筆記' },
    artifact: { btnId: 'chat-artifact-btn', confirm: '下一步：產生報告／簡報', busyHint: '等這則回覆產生完再產生報告／簡報' },
};

async function enterNoteSelectMode(purpose = 'note') {
    if (notesState.selecting) {
        if (notesState.purpose === purpose) return;
        exitNoteSelectMode();      // 從另一種用途切過來：清空重選
    }

    const container = noteEl('chat-messages');
    if (!container || container.style.display === 'none') {
        showToast('請先開啟一則對話', 'info');
        return;
    }
    if (!document.querySelector('#chat-messages .message')) {
        showToast('這則對話還沒有訊息', 'info');
        return;
    }
    if (typeof streamingChatIds !== 'undefined' &&
        streamingChatIds.has(state.currentChatId)) {
        showToast(SELECT_PURPOSE_META[purpose].busyHint, 'info');
        return;
    }

    const ok = await syncMessageIds();
    if (!ok) {
        showToast('訊息尚未同步，請重新整理頁面後再試', 'error');
        return;
    }

    notesState.selecting = true;
    notesState.purpose = purpose;
    notesState.selected.clear();
    container.classList.add('note-selecting');

    document.querySelectorAll('#chat-messages .message').forEach((el) => {
        if (el.querySelector('.note-pick')) return;
        const pick = document.createElement('button');
        pick.type = 'button';
        pick.className = 'note-pick';
        pick.setAttribute('aria-label', '選取此訊息');
        pick.innerHTML = '<i data-lucide="check"></i>';
        pick.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleMessageSelection(el);
        });
        el.appendChild(pick);
    });

    noteEl('note-select-bar').classList.remove('hidden');
    const purposeBtn = noteEl(SELECT_PURPOSE_META[purpose].btnId);
    if (purposeBtn) purposeBtn.classList.add('active');
    const confirmBtn = noteEl('note-select-confirm');
    if (confirmBtn) confirmBtn.textContent = SELECT_PURPOSE_META[purpose].confirm;
    updateNoteSelectCount();
    if (typeof lucide !== 'undefined') lucide.createIcons();
}

function exitNoteSelectMode() {
    if (!notesState.selecting) {
        // 即使沒在選取模式也要確保 UI 是乾淨的（切視圖時會呼叫）
        const bar = noteEl('note-select-bar');
        if (bar) bar.classList.add('hidden');
        return;
    }
    notesState.selecting = false;
    notesState.selected.clear();

    const container = noteEl('chat-messages');
    if (container) container.classList.remove('note-selecting');
    document.querySelectorAll('#chat-messages .message').forEach((el) => {
        el.classList.remove('note-picked');
        const pick = el.querySelector('.note-pick');
        if (pick) pick.remove();
    });
    noteEl('note-select-bar').classList.add('hidden');
    Object.values(SELECT_PURPOSE_META).forEach((m) => {
        const b = noteEl(m.btnId);
        if (b) b.classList.remove('active');
    });
}

function toggleMessageSelection(el) {
    const id = el.dataset.messageId;
    if (!id) return;
    if (notesState.selected.has(id)) {
        notesState.selected.delete(id);
        el.classList.remove('note-picked');
    } else {
        if (notesState.purpose === 'artifact' && notesState.selected.size >= ARTIFACT_MAX_MESSAGES) {
            showToast(`產生報告／簡報最多選 ${ARTIFACT_MAX_MESSAGES} 則訊息`, 'info');
            return;
        }
        notesState.selected.add(id);
        el.classList.add('note-picked');
    }
    updateNoteSelectCount();
}

function updateNoteSelectCount() {
    const label = noteEl('note-select-count');
    if (label) {
        label.textContent = notesState.purpose === 'artifact'
            ? `已選 ${notesState.selected.size}／${ARTIFACT_MAX_MESSAGES} 則`
            : `已選 ${notesState.selected.size} 則`;
    }
    const confirm = noteEl('note-select-confirm');
    if (confirm) confirm.disabled = notesState.selected.size === 0;
}

/** 選取列的「確認」：依用途分流 */
function confirmNoteSelection() {
    if (notesState.purpose === 'artifact') {
        const ordered = Array.from(document.querySelectorAll('#chat-messages .message'))
            .map((el) => el.dataset.messageId)
            .filter((id) => id && notesState.selected.has(id));
        if (!ordered.length) return;
        const chatId = state.currentChatId;
        exitNoteSelectMode();
        if (typeof openChatArtifactDialog === 'function') openChatArtifactDialog(chatId, ordered);
        return;
    }
    confirmGenerateNote();
}

async function confirmGenerateNote() {
    if (!notesState.selected.size) return;

    const btn = noteEl('note-select-confirm');
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = '整理中…';

    // 依畫面順序送出，後端也會照 created_at 排序，但先排好比較不會誤解
    const ordered = Array.from(document.querySelectorAll('#chat-messages .message'))
        .map((el) => el.dataset.messageId)
        .filter((id) => id && notesState.selected.has(id));

    try {
        const res = await authFetch(`${state.apiBase}/notes/generate`, {
            method: 'POST',
            // 不帶 page_id：後端會對應到這則對話專屬的筆記頁（沒有就新建一頁）
            body: JSON.stringify({
                chat_id: state.currentChatId,
                message_ids: ordered,
            }),
        });
        if (!res) return;
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || `整理失敗（HTTP ${res.status}）`, 'error');
            return;
        }
        const json = await res.json();
        exitNoteSelectMode();
        notesState.loaded = true;
        await loadNotePages(json.data.page_id);
        showToast(`已整理成筆記：${json.data.title}`, 'success');
    } catch (err) {
        console.error('[NOTES] 整理失敗：', err);
        showToast('整理失敗，請稍後再試', 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = original;
        updateNoteSelectCount();
    }
}

// ============================================================
// 初始化
// ============================================================

document.addEventListener('DOMContentLoaded', () => {
    const notesBtn = noteEl('notes-btn');
    if (notesBtn) {
        notesBtn.addEventListener('click', () => {
            showNotesView();
            // 與其他側欄項目一致：手機抽屜點完要收起來，否則會蓋住剛開的頁面
            if (typeof closeSidebarDrawer === 'function') closeSidebarDrawer();
        });
    }

    // 兩顆按鈕共用選取模式：再按一次同一顆＝離開，按另一顆＝切換用途
    Object.entries(SELECT_PURPOSE_META).forEach(([purpose, meta]) => {
        const btn = noteEl(meta.btnId);
        if (!btn) return;
        btn.addEventListener('click', () => {
            if (notesState.selecting && notesState.purpose === purpose) exitNoteSelectMode();
            else enterNoteSelectMode(purpose);
        });
    });

    const bind = (id, fn) => {
        const el = noteEl(id);
        if (el) el.addEventListener('click', fn);
    };
    bind('note-page-add', createNotePage);
    bind('note-pages-collapse', () => setNotePagesCollapsed(true, { remember: true }));
    bind('note-pages-expand', () => setNotePagesCollapsed(false, { remember: true }));
    bind('note-add', () => openNoteEditor(null));
    bind('note-editor-cancel', closeNoteEditor);
    bind('note-editor-save', saveNoteEditor);
    const editorContent = noteEl('note-editor-content');
    if (editorContent) editorContent.addEventListener('input', updateNoteEditorCount);
    bind('note-page-rename', renameNotePage);
    bind('note-page-delete', deleteNotePage);
    bind('note-select-cancel', exitNoteSelectMode);
    bind('note-select-confirm', confirmNoteSelection);

    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        if (notesState.selecting) exitNoteSelectMode();
        else if (!noteEl('note-editor').classList.contains('hidden')) closeNoteEditor();
    });
});
