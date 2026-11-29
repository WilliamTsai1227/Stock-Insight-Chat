/**
 * AI 對沖基金（Hedge Fund）
 * ==========================
 * 移植自 virattt/ai-hedge-fund：多位投資大師 agent 平行分析美股 → 風控 → 投組經理給出模擬決策，
 * 以及逐日回測。後端 /api/hedge-fund/*（SSE），規格見 specifications/hedge_fund_spec.md。
 *
 * 視圖切換規則與其他模組一致：顯示自己時把別人藏起來，別人顯示時呼叫 hideHedgeFundView()。
 * 所有來自 API 的字串一律以 textContent 寫入，不經過 innerHTML。
 */

const hfState = {
    config: null,
    tab: 'run',                     // 'run' | 'backtest'
    selected: { run: null, backtest: null },   // Set<string>，第一次載入設定後初始化
    controller: null,               // 執行中的 AbortController
    running: false,
    run: null,                      // 分析結果
    bt: null,                       // 回測結果
};

const HF_PREF_KEY = 'hedgeFund.prefs';
const HF_ACTION = {
    buy: { text: '買進', cls: 'buy' },
    sell: { text: '賣出', cls: 'sell' },
    short: { text: '放空', cls: 'short' },
    cover: { text: '回補', cls: 'cover' },
    hold: { text: '觀望', cls: 'hold' },
};
const HF_SIGNAL = {
    bullish: { text: '看多', cls: 'bull' },
    bearish: { text: '看空', cls: 'bear' },
    neutral: { text: '中立', cls: 'neutral' },
};
const HF_REASON_LABEL = {
    trend_following: '趨勢跟隨', mean_reversion: '均值回歸', momentum: '動能', volatility: '波動度',
    statistical_arbitrage: '統計套利', profitability_signal: '獲利能力', growth_signal: '成長',
    financial_health_signal: '財務體質', price_ratios_signal: '估值比率', dcf_analysis: 'DCF',
    owner_earnings_analysis: '業主盈餘', ev_ebitda_analysis: 'EV/EBITDA', residual_income_analysis: '剩餘收益',
    insider_trading: '內部人交易', news_sentiment: '新聞情緒',
};

const hfEl = (id) => document.getElementById(id);

function hfNode(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
}

function hfIcon(name) {
    const i = document.createElement('i');
    i.setAttribute('data-lucide', name);
    return i;
}

function hfRefreshIcons() {
    if (typeof lucide !== 'undefined') lucide.createIcons();
}

function hfMoney(v) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    return '$' + Number(v).toLocaleString('en-US', { maximumFractionDigits: 2 });
}

function hfPct(v, digits = 2) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    const n = Number(v);
    return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
}

function hfNum(v, digits = 2) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    return Number(v).toFixed(digits);
}

function hfIsoDaysAgo(days) {
    const d = new Date();
    d.setDate(d.getDate() - days);
    return new Intl.DateTimeFormat('en-CA').format(d);
}

function hfAnalyst(key) {
    return (hfState.config?.analysts || []).find((a) => a.key === key);
}

/** agent_id（warren_buffett_agent）→ 顯示名稱 */
function hfAgentLabel(agentId) {
    if (agentId === 'risk_management_agent') return '風控經理';
    if (agentId === 'portfolio_manager') return '投組經理';
    if (agentId === 'backtest') return '回測';
    const a = hfAnalyst(String(agentId || '').replace(/_agent$/, ''));
    return a ? a.name_zh : agentId;
}

// ── 視圖切換 ────────────────────────────────────────────────────────

function showHedgeFundView() {
    if (typeof maybeParkViewportForLeavingChat === 'function') {
        maybeParkViewportForLeavingChat(typeof state !== 'undefined' ? state.currentChatId : null);
    }
    if (typeof hideExploreView === 'function') hideExploreView();
    if (typeof hideDeepResearchView === 'function') hideDeepResearchView();
    if (typeof hideNotesView === 'function') hideNotesView();
    if (typeof hideFeedViews === 'function') hideFeedViews();
    if (typeof hidePortfolioView === 'function') hidePortfolioView();
    if (typeof hideCalendarView === 'function') hideCalendarView();
    if (typeof exitNoteSelectMode === 'function') exitNoteSelectMode();

    hfEl('chat-messages').style.display = 'none';
    hfEl('project-view').style.display = 'none';
    const main = document.querySelector('.main-content');
    if (main) main.classList.remove('project-view-mode');
    document.querySelector('.chat-input-area').style.display = 'none';

    hfEl('hedge-fund-view').style.display = 'flex';
    hfEl('hedge-fund-btn')?.classList.add('active');
    if (typeof setMainChatTitle === 'function') setMainChatTitle('AI 對沖基金');

    if (!hfState.config) hfLoadConfig();
}

function hideHedgeFundView() {
    const view = hfEl('hedge-fund-view');
    if (view) view.style.display = 'none';
    hfEl('hedge-fund-btn')?.classList.remove('active');
    // 不中斷執行中的分析：切回來還看得到進度（要停請按「停止」）
}

function hfSwitchTab(tab) {
    hfState.tab = tab;
    document.querySelectorAll('.hf-tab').forEach((btn) => {
        const on = btn.dataset.tab === tab;
        btn.classList.toggle('active', on);
        btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    hfEl('hf-panel-run').classList.toggle('hidden', tab !== 'run');
    hfEl('hf-panel-backtest').classList.toggle('hidden', tab !== 'backtest');
    hfRenderAnalystPicker();
    hfSyncLimitsHint();
}

// ── 設定與偏好 ──────────────────────────────────────────────────────

async function hfLoadConfig() {
    hfShowNotice('載入設定中…', 'info');
    try {
        const res = await authFetch(`${state.apiBase}/hedge-fund/config`);
        if (!res) throw new Error('尚未登入');
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `讀取失敗（HTTP ${res.status}）`);
        hfState.config = body.data;
        hfApplyConfig();
        hfShowNotice('', 'info');
    } catch (err) {
        hfShowNotice(err.message || '設定讀取失敗', 'error');
    }
}

function hfLoadPrefs() {
    try { return JSON.parse(localStorage.getItem(HF_PREF_KEY) || '{}') || {}; } catch (_) { return {}; }
}

function hfSavePrefs() {
    try {
        localStorage.setItem(HF_PREF_KEY, JSON.stringify({
            tickers: hfEl('hf-tickers').value,
            model: hfEl('hf-model').value,
            cash: hfEl('hf-cash').value,
            run: [...(hfState.selected.run || [])],
            backtest: [...(hfState.selected.backtest || [])],
        }));
    } catch (_) { /* 忽略 */ }
}

function hfApplyConfig() {
    const cfg = hfState.config;
    const prefs = hfLoadPrefs();
    const valid = new Set(cfg.analysts.map((a) => a.key));
    const pick = (saved, fallback) => {
        const list = (Array.isArray(saved) ? saved : []).filter((k) => valid.has(k));
        return new Set(list.length ? list : fallback);
    };
    hfState.selected.run = pick(prefs.run, cfg.default_analysts);
    const btDefault = cfg.default_analysts.slice(0, Math.min(3, cfg.limits.backtest_max_analysts));
    hfState.selected.backtest = pick(prefs.backtest, btDefault);
    if (hfState.selected.backtest.size > cfg.limits.backtest_max_analysts) hfState.selected.backtest = new Set(btDefault);

    const modelSel = hfEl('hf-model');
    modelSel.replaceChildren();
    cfg.models.forEach((m) => {
        const opt = hfNode('option', null, m.label || m.id);
        opt.value = m.id;
        opt.title = m.description || '';
        modelSel.appendChild(opt);
    });
    modelSel.value = cfg.models.some((m) => m.id === prefs.model) ? prefs.model : cfg.default_model;

    const free = cfg.data_source.free_tickers;
    hfEl('hf-tickers').value = prefs.tickers || free.slice(0, 2).join(', ');
    if (prefs.cash) hfEl('hf-cash').value = prefs.cash;
    hfEl('hf-end').value = hfIsoDaysAgo(0);
    hfEl('hf-start').value = hfIsoDaysAgo(90);
    hfEl('hf-bt-end').value = hfIsoDaysAgo(1);
    hfEl('hf-bt-start').value = hfIsoDaysAgo(8);

    // 資料來源提示
    const src = hfEl('hf-source');
    src.replaceChildren();
    if (cfg.data_source.api_key_configured) {
        src.appendChild(hfNode('span', null, `資料來源：${cfg.data_source.name}（美股）`));
    } else {
        src.appendChild(hfNode('span', null, '尚未設定 Financial Datasets API key，目前只能分析：'));
        free.forEach((t) => {
            const chip = hfNode('button', 'hf-chip-btn', t);
            chip.type = 'button';
            chip.addEventListener('click', () => hfAddTicker(t));
            src.appendChild(chip);
        });
    }
    hfRenderAnalystPicker();
    hfSyncLimitsHint();
}

function hfAddTicker(t) {
    const input = hfEl('hf-tickers');
    const list = hfParseTickers(input.value);
    if (!list.includes(t)) list.push(t);
    input.value = list.join(', ');
    hfSavePrefs();
}

function hfParseTickers(raw) {
    return String(raw || '').split(/[\s,，、]+/).map((s) => s.trim().toUpperCase()).filter(Boolean)
        .filter((v, i, arr) => arr.indexOf(v) === i);
}

function hfSyncLimitsHint() {
    const cfg = hfState.config;
    if (!cfg) return;
    const sel = hfState.selected[hfState.tab];
    const hint = hfEl('hf-analyst-count');
    if (hfState.tab === 'backtest') {
        hint.textContent = `已選 ${sel.size} / 最多 ${cfg.limits.backtest_max_analysts} 位（每個交易日都會全部跑一次）`;
    } else {
        hint.textContent = `已選 ${sel.size} / ${cfg.analysts.length} 位`;
    }
    hfEl('hf-bt-hint').textContent = `最多 ${cfg.limits.backtest_max_days} 個交易日、${cfg.limits.max_tickers} 檔。每天約 ${sel.size + 1} × 檔數 次 LLM 呼叫。`;
}

// ── 分析師選擇 ──────────────────────────────────────────────────────

function hfRenderAnalystPicker() {
    const cfg = hfState.config;
    const wrap = hfEl('hf-analysts');
    if (!cfg || !wrap) return;
    const sel = hfState.selected[hfState.tab];
    const limit = hfState.tab === 'backtest' ? cfg.limits.backtest_max_analysts : Infinity;
    wrap.replaceChildren();

    [['persona', '投資大師'], ['quant', '量化分析']].forEach(([kind, title]) => {
        const group = hfNode('div', 'hf-analyst-group');
        group.appendChild(hfNode('h4', 'hf-group-title', title));
        const grid = hfNode('div', 'hf-analyst-grid');
        cfg.analysts.filter((a) => a.kind === kind).forEach((a) => {
            const on = sel.has(a.key);
            const btn = hfNode('button', `hf-analyst${on ? ' on' : ''}`);
            btn.type = 'button';
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            btn.title = a.investing_style;
            btn.disabled = hfState.running || (!on && sel.size >= limit);
            btn.appendChild(hfNode('span', 'hf-analyst-name', a.name_zh));
            btn.appendChild(hfNode('span', 'hf-analyst-en', a.display_name));
            btn.appendChild(hfNode('span', 'hf-analyst-tag', a.tagline));
            btn.addEventListener('click', () => {
                if (sel.has(a.key)) sel.delete(a.key); else sel.add(a.key);
                hfSavePrefs();
                hfRenderAnalystPicker();
                hfSyncLimitsHint();
            });
            grid.appendChild(btn);
        });
        group.appendChild(grid);
        wrap.appendChild(group);
    });
}

function hfSelectPreset(preset) {
    const cfg = hfState.config;
    if (!cfg || hfState.running) return;
    const limit = hfState.tab === 'backtest' ? cfg.limits.backtest_max_analysts : Infinity;
    let keys = [];
    if (preset === 'all') keys = cfg.analysts.map((a) => a.key);
    else if (preset === 'default') keys = cfg.default_analysts;
    else if (preset === 'persona') keys = cfg.analysts.filter((a) => a.kind === 'persona').map((a) => a.key);
    else if (preset === 'quant') keys = cfg.analysts.filter((a) => a.kind === 'quant').map((a) => a.key);
    hfState.selected[hfState.tab] = new Set(keys.slice(0, limit));
    hfSavePrefs();
    hfRenderAnalystPicker();
    hfSyncLimitsHint();
}

// ── 通知與執行狀態 ──────────────────────────────────────────────────

function hfShowNotice(text, kind) {
    const n = hfEl('hf-notice');
    if (!n) return;
    n.textContent = text || '';
    n.className = `hf-notice ${kind || 'info'}${text ? '' : ' hidden'}`;
}

function hfSetRunning(on) {
    hfState.running = on;
    ['hf-run', 'hf-bt-run'].forEach((id) => { const b = hfEl(id); if (b) b.disabled = on; });
    ['hf-stop', 'hf-bt-stop'].forEach((id) => hfEl(id)?.classList.toggle('hidden', !on));
    document.querySelectorAll('.hf-form input, .hf-form select, .hf-preset').forEach((el) => { el.disabled = on; });
    hfEl('hedge-fund-view').classList.toggle('hf-busy', on);
    hfRenderAnalystPicker();
}

function hfStop() {
    if (hfState.controller) hfState.controller.abort();
}

// ── SSE ────────────────────────────────────────────────────────────

async function hfStream(path, payload, onEvent) {
    const controller = new AbortController();
    hfState.controller = controller;
    const res = await authFetch(`${state.apiBase}${path}`, {
        method: 'POST',
        body: JSON.stringify(payload),
        signal: controller.signal,
    });
    if (!res) throw new Error('尚未登入');
    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        const detail = body.detail;
        const msg = typeof detail === 'string' ? detail
            : (detail && typeof detail.message === 'string') ? detail.message
            : Array.isArray(detail) ? (detail[0]?.msg || '輸入格式不正確')
            : `執行失敗（HTTP ${res.status}）`;
        throw new Error(msg);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
            const block = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            let event = 'message';
            const data = [];
            block.split('\n').forEach((line) => {
                if (line.startsWith('event: ')) event = line.slice(7);
                else if (line.startsWith('data: ')) data.push(line.slice(6));
            });
            if (!data.length) continue;
            let parsed;
            try { parsed = JSON.parse(data.join('\n')); } catch (_) { continue; }
            onEvent(event, parsed);
        }
    }
}

// ── 進度面板（兩個分頁共用樣式）────────────────────────────────────

function hfProgressReset(boxId, agentIds) {
    const box = hfEl(boxId);
    box.replaceChildren();
    box.classList.remove('hidden');
    box._rows = new Map();
    agentIds.forEach((id) => hfProgressRow(box, id));
}

function hfProgressRow(box, agentId) {
    if (box._rows.has(agentId)) return box._rows.get(agentId);
    const row = hfNode('div', 'hf-prog-row');
    row.dataset.state = 'wait';
    const dot = hfNode('span', 'hf-prog-dot');
    const name = hfNode('span', 'hf-prog-name', hfAgentLabel(agentId));
    const status = hfNode('span', 'hf-prog-status', '等待中');
    row.append(dot, name, status);
    box.appendChild(row);
    const entry = { row, status };
    box._rows.set(agentId, entry);
    return entry;
}

function hfProgressUpdate(boxId, data) {
    const box = hfEl(boxId);
    if (!box._rows) box._rows = new Map();
    const { row, status } = hfProgressRow(box, data.agent);
    const text = String(data.status || '');
    const isDone = text.toLowerCase() === 'done';
    const isErr = text.toLowerCase().startsWith('error') || text.toLowerCase().startsWith('failed');
    row.dataset.state = isDone ? 'done' : isErr ? 'error' : 'run';
    status.textContent = isDone ? '完成' : `${data.ticker ? `[${data.ticker}] ` : ''}${text}`;
}

// ── 1. 分析 ─────────────────────────────────────────────────────────

async function hfRun() {
    if (hfState.running || !hfState.config) return;
    const tickers = hfParseTickers(hfEl('hf-tickers').value);
    const analysts = [...hfState.selected.run];
    if (!tickers.length) return hfShowNotice('請輸入至少一檔美股代號（例如 AAPL）', 'error');
    if (!analysts.length) return hfShowNotice('請至少選一位分析師', 'error');
    hfSavePrefs();

    const payload = {
        tickers, analysts,
        start_date: hfEl('hf-start').value || null,
        end_date: hfEl('hf-end').value || null,
        initial_cash: Number(hfEl('hf-cash').value) || 100000,
        model: hfEl('hf-model').value || null,
    };
    hfState.run = { tickers, analysts, signals: {}, risk: null, decisions: null, usage: null };
    hfEl('hf-results').replaceChildren();
    hfProgressReset('hf-progress', [...analysts.map((k) => `${k}_agent`), 'risk_management_agent', 'portfolio_manager']);
    hfShowNotice(`分析中：${tickers.join('、')} × ${analysts.length} 位分析師…`, 'info');
    hfSetRunning(true);

    let finished = false;
    try {
        await hfStream('/hedge-fund/runs', payload, (event, data) => {
            if (event === 'progress') hfProgressUpdate('hf-progress', data);
            else if (event === 'analyst_done') {
                hfState.run.signals[data.agent] = data.signals;
                hfRenderRunResults();
            } else if (event === 'risk') {
                hfState.run.risk = data.data;
            } else if (event === 'decisions') {
                hfState.run.decisions = data;
            } else if (event === 'done') {
                finished = true;
                hfState.run.decisions = data.decisions;
                hfState.run.signals = Object.fromEntries(Object.entries(data.analyst_signals || {})
                    .filter(([k]) => k !== 'risk_management_agent'));
                hfState.run.risk = data.analyst_signals?.risk_management_agent || hfState.run.risk;
                hfState.run.usage = data.usage;
                hfRenderRunResults();
                hfShowNotice(`完成。本次用量 ${Number(data.usage?.total_tokens || 0).toLocaleString()} tokens。`, 'ok');
            } else if (event === 'error') {
                hfShowNotice(data.message || '分析失敗', 'error');
            }
        });
        if (!finished && !hfEl('hf-notice').classList.contains('error')) hfShowNotice('連線中斷，結果不完整。', 'error');
    } catch (err) {
        if (err.name === 'AbortError') hfShowNotice('已停止。已執行的部分仍會計入用量。', 'info');
        else hfShowNotice(err.message || '分析失敗', 'error');
    } finally {
        hfState.controller = null;
        hfSetRunning(false);
    }
}

function hfSignalTally(ticker) {
    const tally = { bullish: 0, neutral: 0, bearish: 0 };
    Object.values(hfState.run.signals).forEach((sig) => {
        const s = sig?.[ticker]?.signal;
        if (s in tally) tally[s] += 1;
    });
    return tally;
}

function hfRenderRunResults() {
    const r = hfState.run;
    const out = hfEl('hf-results');
    out.replaceChildren();
    if (!r) return;

    // 決策卡
    const cards = hfNode('div', 'hf-decisions');
    r.tickers.forEach((t) => {
        const card = hfNode('article', 'hf-card hf-decision');
        const head = hfNode('header', 'hf-card-head');
        head.appendChild(hfNode('h3', 'hf-ticker', t));
        const d = r.decisions?.[t];
        if (d) {
            const a = HF_ACTION[d.action] || HF_ACTION.hold;
            head.appendChild(hfNode('span', `hf-action ${a.cls}`, a.text));
        } else {
            head.appendChild(hfNode('span', 'hf-action pending', '等待決策'));
        }
        card.appendChild(head);

        const risk = r.risk?.[t];
        const meta = hfNode('dl', 'hf-meta');
        const addMeta = (k, v) => { meta.append(hfNode('dt', null, k), hfNode('dd', null, v)); };
        if (risk) {
            addMeta('現價', hfMoney(risk.current_price));
            addMeta('可用部位上限', hfMoney(risk.remaining_position_limit));
            const vol = risk.volatility_metrics?.annualized_volatility;
            if (vol !== undefined) addMeta('年化波動', `${(Number(vol) * 100).toFixed(1)}%`);
        }
        if (d) {
            addMeta('數量', `${Number(d.quantity || 0).toLocaleString()} 股`);
            addMeta('信心', `${hfNum(d.confidence, 0)}%`);
        }
        if (meta.childNodes.length) card.appendChild(meta);
        if (d?.reasoning) card.appendChild(hfNode('p', 'hf-reason', d.reasoning));

        // 多空共識條
        const tally = hfSignalTally(t);
        const total = tally.bullish + tally.neutral + tally.bearish;
        if (total) {
            const bar = hfNode('div', 'hf-tally');
            bar.setAttribute('aria-label', `看多 ${tally.bullish}、中立 ${tally.neutral}、看空 ${tally.bearish}`);
            [['bullish', 'bull'], ['neutral', 'neutral'], ['bearish', 'bear']].forEach(([k, cls]) => {
                if (!tally[k]) return;
                const seg = hfNode('span', `hf-tally-seg ${cls}`);
                seg.style.flex = String(tally[k]);
                bar.appendChild(seg);
            });
            card.appendChild(bar);
            card.appendChild(hfNode('p', 'hf-tally-text', `看多 ${tally.bullish}・中立 ${tally.neutral}・看空 ${tally.bearish}`));
        }
        cards.appendChild(card);
    });
    out.appendChild(cards);

    // 分析師訊號矩陣
    const agentIds = r.analysts.map((k) => `${k}_agent`).filter((id) => r.signals[id]);
    if (!agentIds.length) return;
    const section = hfNode('section', 'hf-card hf-matrix-card');
    section.appendChild(hfNode('h3', 'hf-section-title', '分析師觀點'));
    section.appendChild(hfNode('p', 'hf-section-sub', '點一列展開每位分析師的理由。'));
    const table = hfNode('table', 'hf-matrix');
    const thead = hfNode('thead');
    const hr = hfNode('tr');
    hr.appendChild(hfNode('th', null, '分析師'));
    r.tickers.forEach((t) => hr.appendChild(hfNode('th', null, t)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = hfNode('tbody');
    agentIds.forEach((id) => {
        const tr = hfNode('tr', 'hf-matrix-row');
        tr.tabIndex = 0;
        const nameCell = hfNode('th', null);
        nameCell.scope = 'row';
        const a = hfAnalyst(id.replace(/_agent$/, ''));
        nameCell.appendChild(hfNode('span', 'hf-m-name', a ? a.name_zh : id));
        if (a) nameCell.appendChild(hfNode('span', 'hf-m-en', a.display_name));
        tr.appendChild(nameCell);
        r.tickers.forEach((t) => {
            const sig = r.signals[id]?.[t];
            const td = hfNode('td');
            if (sig) {
                const s = HF_SIGNAL[sig.signal] || HF_SIGNAL.neutral;
                td.appendChild(hfNode('span', `hf-sig ${s.cls}`, s.text));
                td.appendChild(hfNode('span', 'hf-conf', `${hfNum(sig.confidence, 0)}%`));
            } else {
                td.textContent = '—';
            }
            tr.appendChild(td);
        });
        const detail = hfNode('tr', 'hf-matrix-detail hidden');
        const dtd = hfNode('td');
        dtd.colSpan = r.tickers.length + 1;
        r.tickers.forEach((t) => {
            const sig = r.signals[id]?.[t];
            if (!sig) return;
            const block = hfNode('div', 'hf-detail-block');
            block.appendChild(hfNode('h5', null, t));
            block.appendChild(hfRenderReasoning(sig.reasoning));
            dtd.appendChild(block);
        });
        detail.appendChild(dtd);
        const toggle = () => detail.classList.toggle('hidden');
        tr.addEventListener('click', toggle);
        tr.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggle(); } });
        tbody.append(tr, detail);
    });
    table.appendChild(tbody);
    const scroller = hfNode('div', 'hf-table-scroll');
    scroller.appendChild(table);
    section.appendChild(scroller);
    out.appendChild(section);
}

/** reasoning 可能是字串（LLM 型 agent）或巢狀物件（量化型 agent） */
function hfRenderReasoning(reasoning) {
    if (reasoning === null || reasoning === undefined || reasoning === '') return hfNode('p', 'hf-reason', '（無說明）');
    if (typeof reasoning !== 'object') return hfNode('p', 'hf-reason', reasoning);
    const list = hfNode('ul', 'hf-reason-list');
    Object.entries(reasoning).forEach(([k, v]) => {
        const li = hfNode('li');
        li.appendChild(hfNode('strong', null, `${HF_REASON_LABEL[k] || k}：`));
        if (v && typeof v === 'object' && 'signal' in v) {
            const s = HF_SIGNAL[v.signal];
            li.appendChild(hfNode('span', `hf-sig sm ${s ? s.cls : ''}`, s ? s.text : v.signal));
            if (v.confidence !== undefined) li.appendChild(hfNode('span', 'hf-conf', `${hfNum(v.confidence, 0)}%`));
            if (v.details) li.appendChild(hfNode('span', 'hf-reason-detail', String(v.details)));
        } else if (v && typeof v === 'object') {
            li.appendChild(hfNode('span', 'hf-reason-detail', JSON.stringify(v)));
        } else {
            li.appendChild(hfNode('span', 'hf-reason-detail', String(v)));
        }
        list.appendChild(li);
    });
    return list;
}

// ── 2. 回測 ─────────────────────────────────────────────────────────

async function hfBacktest() {
    if (hfState.running || !hfState.config) return;
    const tickers = hfParseTickers(hfEl('hf-tickers').value);
    const analysts = [...hfState.selected.backtest];
    if (!tickers.length) return hfShowNotice('請輸入至少一檔美股代號', 'error');
    if (!analysts.length) return hfShowNotice('請至少選一位分析師', 'error');
    hfSavePrefs();

    const payload = {
        tickers, analysts,
        start_date: hfEl('hf-bt-start').value || null,
        end_date: hfEl('hf-bt-end').value || null,
        initial_cash: Number(hfEl('hf-cash').value) || 100000,
        model: hfEl('hf-model').value || null,
    };
    hfState.bt = { tickers, days: [], result: null, initial: payload.initial_cash };
    hfEl('hf-bt-results').replaceChildren();
    hfProgressReset('hf-bt-progress', ['backtest']);
    hfShowNotice('回測中：每個交易日都會跑一次完整分析，請耐心等候…', 'info');
    hfSetRunning(true);

    let finished = false;
    try {
        await hfStream('/hedge-fund/backtests', payload, (event, data) => {
            if (event === 'progress') {
                if (data.agent === 'backtest') hfProgressUpdate('hf-bt-progress', data);
            } else if (event === 'day') {
                hfState.bt.days.push(data);
                hfRenderBacktest();
            } else if (event === 'usage') {
                hfEl('hf-bt-progress')._rows?.get('backtest')?.status.append(
                    hfNode('span', 'hf-prog-usage', ` · ${Number(data.total_tokens || 0).toLocaleString()} tokens`));
            } else if (event === 'done') {
                finished = true;
                hfState.bt.result = data;
                hfProgressUpdate('hf-bt-progress', { agent: 'backtest', status: 'Done' });
                hfRenderBacktest();
                const tail = data.stopped_reason === 'quota' ? '（已達本月額度，提前結束）' : '';
                hfShowNotice(`回測完成${tail}。用量 ${Number(data.usage?.total_tokens || 0).toLocaleString()} tokens。`, data.stopped_reason ? 'error' : 'ok');
            } else if (event === 'error') {
                hfShowNotice(data.message || '回測失敗', 'error');
            }
        });
        if (!finished && !hfEl('hf-notice').classList.contains('error')) hfShowNotice('連線中斷，結果不完整。', 'error');
    } catch (err) {
        if (err.name === 'AbortError') hfShowNotice('已停止回測。已執行的交易日仍會計入用量。', 'info');
        else hfShowNotice(err.message || '回測失敗', 'error');
    } finally {
        hfState.controller = null;
        hfSetRunning(false);
    }
}

function hfRenderBacktest() {
    const bt = hfState.bt;
    const out = hfEl('hf-bt-results');
    out.replaceChildren();
    if (!bt || (!bt.days.length && !bt.result)) return;

    const last = bt.days[bt.days.length - 1]?.summary;
    const res = bt.result;
    const metrics = res?.metrics || {};

    // 指標
    const stats = hfNode('div', 'hf-stats');
    const stat = (label, value, cls) => {
        const box = hfNode('div', `hf-stat ${cls || ''}`);
        box.append(hfNode('span', 'hf-stat-label', label), hfNode('span', 'hf-stat-value', value));
        stats.appendChild(box);
    };
    const retPct = res ? res.return_pct : last?.return_pct;
    stat('總報酬', hfPct(retPct), Number(retPct) > 0 ? 'up' : Number(retPct) < 0 ? 'down' : '');
    stat('期末淨值', hfMoney(res ? res.final_value : last?.total_value));
    const bench = res ? res.benchmark_return_pct : last?.benchmark_return_pct;
    stat('SPY 買進持有', hfPct(bench));
    stat('Sharpe', hfNum(metrics.sharpe_ratio ?? last?.sharpe_ratio));
    stat('Sortino', hfNum(metrics.sortino_ratio ?? last?.sortino_ratio));
    stat('最大回撤', hfPct(metrics.max_drawdown ?? last?.max_drawdown));
    out.appendChild(stats);

    // 淨值走勢
    const points = res?.values || [{ value: bt.initial }, ...bt.days.map((d) => ({ date: d.date, value: d.summary.total_value }))];
    if (points.length >= 2) out.appendChild(hfLineChart(points, bt.initial));

    // 每日交易表
    const card = hfNode('section', 'hf-card');
    card.appendChild(hfNode('h3', 'hf-section-title', '每日決策'));
    const table = hfNode('table', 'hf-bt-table');
    const head = hfNode('tr');
    ['日期', '代號', '動作', '成交股數', '價格', '多單', '空單', '部位價值'].forEach((h) => head.appendChild(hfNode('th', null, h)));
    const thead = hfNode('thead');
    thead.appendChild(head);
    table.appendChild(thead);
    const tbody = hfNode('tbody');
    [...bt.days].reverse().forEach((day) => {
        day.rows.forEach((r, i) => {
            const tr = hfNode('tr');
            tr.appendChild(hfNode('td', 'hf-date', i === 0 ? day.date : ''));
            tr.appendChild(hfNode('td', 'hf-ticker-cell', r.ticker));
            const a = HF_ACTION[r.action] || HF_ACTION.hold;
            const at = hfNode('td');
            at.appendChild(hfNode('span', `hf-action sm ${a.cls}`, a.text));
            tr.appendChild(at);
            tr.appendChild(hfNode('td', 'num', Number(r.quantity || 0).toLocaleString()));
            tr.appendChild(hfNode('td', 'num', hfMoney(r.price)));
            tr.appendChild(hfNode('td', 'num', Number(r.long || 0).toLocaleString()));
            tr.appendChild(hfNode('td', 'num', Number(r.short || 0).toLocaleString()));
            tr.appendChild(hfNode('td', 'num', hfMoney(r.position_value)));
            tbody.appendChild(tr);
        });
        const s = day.summary;
        const sum = hfNode('tr', 'hf-bt-summary');
        const td = hfNode('td', null, `淨值 ${hfMoney(s.total_value)}　現金 ${hfMoney(s.cash_balance)}　報酬 ${hfPct(s.return_pct)}`);
        td.colSpan = 8;
        sum.appendChild(td);
        tbody.appendChild(sum);
    });
    table.appendChild(tbody);
    const scroller = hfNode('div', 'hf-table-scroll');
    scroller.appendChild(table);
    card.appendChild(scroller);
    out.appendChild(card);
}

function hfLineChart(points, initial) {
    const NS = 'http://www.w3.org/2000/svg';
    const W = 1000, H = 260, P = { l: 64, r: 16, t: 14, b: 28 };
    const vals = points.map((p) => Number(p.value));
    let min = Math.min(...vals, initial), max = Math.max(...vals, initial);
    if (max - min < 1e-6) { max += 1; min -= 1; }
    const x = (i) => P.l + (i / (points.length - 1)) * (W - P.l - P.r);
    const y = (v) => P.t + (1 - (v - min) / (max - min)) * (H - P.t - P.b);

    const card = hfNode('section', 'hf-card hf-chart-card');
    card.appendChild(hfNode('h3', 'hf-section-title', '投組淨值'));
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.setAttribute('class', 'hf-chart');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', `投組淨值由 ${hfMoney(vals[0])} 到 ${hfMoney(vals[vals.length - 1])}`);

    const base = document.createElementNS(NS, 'line');
    base.setAttribute('x1', P.l); base.setAttribute('x2', W - P.r);
    base.setAttribute('y1', y(initial)); base.setAttribute('y2', y(initial));
    base.setAttribute('class', 'hf-chart-base');
    svg.appendChild(base);

    [max, initial, min].forEach((v) => {
        const t = document.createElementNS(NS, 'text');
        t.setAttribute('x', P.l - 6); t.setAttribute('y', y(v) + 4);
        t.setAttribute('class', 'hf-chart-label');
        t.setAttribute('text-anchor', 'end');
        t.textContent = Math.round(v).toLocaleString();
        svg.appendChild(t);
    });

    const path = document.createElementNS(NS, 'polyline');
    path.setAttribute('points', vals.map((v, i) => `${x(i)},${y(v)}`).join(' '));
    path.setAttribute('class', `hf-chart-line ${vals[vals.length - 1] >= initial ? 'up' : 'down'}`);
    svg.appendChild(path);

    const firstDate = points.find((p) => p.date)?.date;
    const lastDate = points[points.length - 1]?.date;
    [[firstDate, P.l, 'start'], [lastDate, W - P.r, 'end']].forEach(([d, px, anchor]) => {
        if (!d) return;
        const t = document.createElementNS(NS, 'text');
        t.setAttribute('x', px); t.setAttribute('y', H - 6);
        t.setAttribute('class', 'hf-chart-label');
        t.setAttribute('text-anchor', anchor);
        t.textContent = d;
        svg.appendChild(t);
    });
    card.appendChild(svg);
    return card;
}

// ── 綁定 ───────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
    hfEl('hedge-fund-btn')?.addEventListener('click', () => {
        showHedgeFundView();
        if (typeof closeSidebarDrawer === 'function') closeSidebarDrawer();
    });
    document.querySelectorAll('.hf-tab').forEach((btn) => {
        btn.addEventListener('click', () => { if (hfState.tab !== btn.dataset.tab) hfSwitchTab(btn.dataset.tab); });
    });
    document.querySelectorAll('.hf-preset').forEach((btn) => {
        btn.addEventListener('click', () => hfSelectPreset(btn.dataset.preset));
    });
    hfEl('hf-run')?.addEventListener('click', hfRun);
    hfEl('hf-bt-run')?.addEventListener('click', hfBacktest);
    hfEl('hf-stop')?.addEventListener('click', hfStop);
    hfEl('hf-bt-stop')?.addEventListener('click', hfStop);
    ['hf-tickers', 'hf-model', 'hf-cash'].forEach((id) => hfEl(id)?.addEventListener('change', hfSavePrefs));
    hfEl('hf-tickers')?.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); hfState.tab === 'run' ? hfRun() : hfBacktest(); }
    });
});
