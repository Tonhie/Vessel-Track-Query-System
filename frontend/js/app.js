import { api, auth, compact, dayStart, debounce, dms, duration, fmt, fromInput, num, toInput } from './util.js';
import { CAT, ChartMap, EVENT_GLYPH, SPEED_BINS } from './chart.js';

const { createApp, reactive, computed, watch, nextTick, onMounted } = window.Vue;

const MODES = [
  { id: 'overview', name: '态势', en: 'Overview', icon: 'M12 2a10 10 0 100 20 10 10 0 000-20zm0 4l2.6 6L12 18l-2.6-6z' },
  { id: 'track', name: '轨迹', en: 'Track', icon: 'M4 19c4-1 3-7 7-8s3-6 9-7M4 19a1.6 1.6 0 110-.01M20 4a1.6 1.6 0 110-.01' },
  { id: 'region', name: '区域', en: 'Region', icon: 'M4 6l7-2 9 3-2 11-9 2-5-4z' },
  { id: 'vessels', name: '船舶', en: 'Vessels', icon: 'M3 15h18l-2.5 5h-13zM6 15V9h9l3 6M10 9V4h3v5' },
  { id: 'events', name: '事件', en: 'Events', icon: 'M12 3l9.5 17h-19zM12 10v5M12 17.5v.5' },
  { id: 'import', name: '导入', en: 'Import', icon: 'M12 3v11m0 0l-4-4m4 4l4-4M4 16v4h16v-4' },
  { id: 'system', name: '审计', en: 'Audit', icon: 'M12 3l8 3v6c0 4.5-3.2 7.8-8 9-4.8-1.2-8-4.5-8-9V6zM9 12l2.2 2.2L15.5 10' },
];
const DEMO = [
  { u: 'admin', role: '系统管理员', note: '全部功能 · 全域数据' },
  { u: 'msa', role: '海事监管', note: '辖区：东海' },
  { u: 'port', role: '港口管理', note: '辖区：长江口 · 舟山' },
  { u: 'analyst', role: '航运分析', note: '全域只读' },
];
const LOG_TYPES = { LOGIN: '登录', TRACK: '轨迹查询', REGION: '区域查询', IMPORT: '数据导入', ROLLBACK: '批次回滚' };
const SHAPES = { rect: '矩形', polygon: '多边形', circle: '圆形', area: '预置海域' };

createApp({
  setup() {
    const S = reactive({
      user: null, meta: null, ready: false, mode: 'overview', toast: null, sat: false,
      cursor: null, scale: { nm: 50, px: 100 }, sel: null,
      login: { username: '', password: '', busy: false, err: '' },
      ov: { at: 0, vessels: [], stats: null, daily: [], playing: false, hidden: {}, q: '' },
      tk: { q: '', options: [], open: false, vessel: null, t1: '', t2: '', busy: false, res: null, err: '', showSuspect: true,
            t: 0, playing: false, speed: 900, follow: true, cur: null },
      rg: { tool: null, shape: null, areaId: '', t1: '', t2: '', explain: true, busy: false, res: null, err: '', hint: '', planOpen: false },
      vs: { q: '', cat: '', list: [], detail: null, editing: false, form: {}, busy: false },
      ev: { code: '', status: '', items: [], summary: [], focus: null, noteFor: null, note: '' },
      im: { items: [], pending: [], busy: null, last: null, drag: false },
      sys: { tab: 'logs', logs: { items: [], summary: [] }, info: null, qtype: '' },
    });
    let chart = null, ovTimer = null, ovBusy = false, raf = 0, toastTimer = 0;

    const toast = (msg, type = 'ok') => { S.toast = { msg, type }; clearTimeout(toastTimer); toastTimer = setTimeout(() => (S.toast = null), 4200); };
    const guard = async fn => { try { return await fn(); } catch (e) { toast(e.message, 'err'); return null; } };
    const range = computed(() => S.meta?.range || {});
    const wide = computed(() => S.mode === 'import' || S.mode === 'system');
    const modes = computed(() => MODES.filter(m => m.id !== 'system' || S.user?.can_audit));

    // ------------------------------------------------------------ 登录 / 初始化
    async function doLogin() {
      S.login.busy = true; S.login.err = '';
      try {
        const r = await api('/auth/login', { method: 'POST', body: { username: S.login.username, password: S.login.password } });
        auth.set(r.token);
        sessionStorage.setItem('vtqs_user', JSON.stringify(r.user));
        S.user = r.user;
        await boot();
      } catch (e) { S.login.err = e.message; }
      S.login.busy = false;
    }
    function pickDemo(d) { S.login.username = d.u; S.login.password = 'vtqs2026'; S.login.err = ''; }
    function logout() {
      stopOverviewPlay(); stopPlay();
      auth.set(''); sessionStorage.removeItem('vtqs_user');
      S.user = null; S.ready = false; S.sel = null; S.mode = 'overview';
      S.tk.res = null; S.rg.res = null; S.vs.detail = null;
      chart?.clearTrack(); chart?.clearRegion(); chart?.clearDraw(); chart?.setVessels([]); chart?.showEvents([]);
    }
    auth.onExpire(() => { if (S.user) { logout(); S.login.err = '登录已过期，请重新登录'; } });

    async function loadMeta() {
      S.meta = await api('/meta');
      chart.setMeta(S.meta);
    }
    async function boot() {
      await guard(async () => {
        await loadMeta();
        const r = range.value;
        if (r.t_max) {
          S.ov.at = Math.floor(r.t_max / 600) * 600;
          S.tk.t2 = S.rg.t2 = toInput(r.t_max + 60);
          S.tk.t1 = toInput(Math.max(r.t_min, r.t_max - 3 * 86400));
          S.rg.t1 = toInput(Math.max(r.t_min, r.t_max - 2 * 86400));
        }
        await loadOverview(false);
        S.ready = true;
        setMode('overview');
        drawFleet();           // 船标图层此刻才加到地图上，重绘一次让船型颜色生效
        chart.map.flyTo(S.user.role === 'PORT' ? [30.7, 122.1] : [30.2, 122.6], S.user.role === 'PORT' ? 8.5 : 6.5, { duration: 1.2 });
      });
    }

    // ------------------------------------------------------------ 模式切换
    function setMode(id) {
      if (id !== 'overview') stopOverviewPlay();
      if (id !== 'track') stopPlay();
      if (id !== 'region') chart.cancelDraw();
      S.mode = id;
      const g = chart.g, show = (layer, on) => (on ? layer.addTo(chart.map) : layer.remove());
      show(g.vessels, id === 'overview' || id === 'vessels');
      show(g.track, id === 'track'); show(g.trackMarks, id === 'track');
      show(g.region, id === 'region'); show(g.draw, id === 'region');
      show(g.events, id === 'events');
      if (id !== 'overview' && id !== 'vessels') S.sel = null;
      chart.padLeft = 452;
      chart.drawGrid();
      if (id === 'vessels') loadVessels();
      if (id === 'events') loadEvents();
      if (id === 'import') loadBatches();
      if (id === 'system') loadSystem();
    }

    // ------------------------------------------------------------ 态势
    async function loadOverview(lite = true) {
      if (ovBusy) return;
      ovBusy = true;
      try {
        const r = await api('/overview', { query: { at: S.ov.at || undefined, lite: lite ? 1 : undefined } });
        S.ov.vessels = r.vessels;
        if (!lite) { S.ov.stats = r.stats; S.ov.daily = r.daily; S.ov.at = S.ov.at || r.at; }
        drawFleet();
        if (S.sel) { const v = r.vessels.find(x => x.id === S.sel.id); if (v) S.sel = v; }
      } catch (e) { stopOverviewPlay(); toast(e.message, 'err'); }
      ovBusy = false;
    }
    const hiddenSet = () => new Set(Object.keys(S.ov.hidden).filter(k => S.ov.hidden[k]));
    function drawFleet() { chart.setVessels(S.ov.vessels, pickVessel, hiddenSet()); }
    function toggleCat(c) { S.ov.hidden[c] = !S.ov.hidden[c]; drawFleet(); }
    function pickVessel(v) { S.sel = v; chart.selectVessel(v.id); }
    function locate(v) { pickVessel(v); chart.flyTo(v.lat, v.lon, 9); }
    const seekOverview = debounce(() => loadOverview(true), 120);
    function onOvSlide() { stopOverviewPlay(); seekOverview(); }
    function toggleOverviewPlay() {
      if (S.ov.playing) return stopOverviewPlay();
      if (S.ov.at >= range.value.t_max - 600) S.ov.at = Math.max(range.value.t_min, range.value.t_max - 2 * 86400);
      S.ov.playing = true;
      chart.setGlide(true);
      ovTimer = setInterval(() => {
        if (ovBusy) return;
        S.ov.at += 600;
        if (S.ov.at >= range.value.t_max) { S.ov.at = Math.floor(range.value.t_max / 600) * 600; stopOverviewPlay(); }
        loadOverview(true);
      }, 420);
    }
    function stopOverviewPlay() { S.ov.playing = false; clearInterval(ovTimer); chart?.setGlide(false); }
    const fleetCats = computed(() => Object.entries(CAT).map(([k, c]) => ({
      k, ...c, n: S.ov.vessels.filter(v => v.cat === k).length, moving: S.ov.vessels.filter(v => v.cat === k && (v.sog ?? 0) >= 0.5).length,
    })).filter(c => c.n));
    const fleetList = computed(() => {
      const q = S.ov.q.trim().toUpperCase();
      return S.ov.vessels.filter(v => !S.ov.hidden[v.cat] && (!q || v.name.includes(q) || v.mmsi.startsWith(q)))
        .sort((a, b) => (b.sog ?? 0) - (a.sog ?? 0));
    });
    const underway = computed(() => S.ov.vessels.filter(v => (v.sog ?? 0) >= 0.5).length);
    const dailyMax = computed(() => Math.max(1, ...S.ov.daily.map(d => d.n)));

    // ------------------------------------------------------------ 轨迹查询与回放
    const searchVessel = debounce(async () => {
      const list = await guard(() => api('/vessels', { query: { q: S.tk.q, limit: 8 } }));
      if (list) { S.tk.options = list; S.tk.open = true; }
    }, 180);
    function chooseVessel(v) { S.tk.vessel = v; S.tk.q = ''; S.tk.open = false; }
    function quickRange(target, days) {
      const r = range.value;
      if (!r.t_max) return;
      target.t2 = toInput(r.t_max + 60);
      target.t1 = toInput(days ? Math.max(r.t_min, r.t_max - days * 86400) : r.t_min);
    }
    async function runTrack() {
      const k = S.tk;
      if (!k.vessel) { k.err = '请先选择船舶'; return; }
      const t1 = fromInput(k.t1), t2 = fromInput(k.t2);
      if (!t1 || !t2 || t2 <= t1) { k.err = '请检查时间范围'; return; }
      stopPlay(); k.busy = true; k.err = '';
      try {
        const r = await api('/track', { query: { vessel_id: k.vessel.id, t1, t2 } });
        k.res = r;
        if (r.points.length) {
          chart.showTrack(r, k.vessel.cat, { showSuspect: k.showSuspect });
          k.t = r.points[0][0];
          k.cur = chart.setPlayhead(k.t, false);
        } else { chart.clearTrack(); k.cur = null; }
      } catch (e) { k.err = e.message; }
      k.busy = false;
    }
    function openTrack(v, t1, t2) {
      S.tk.vessel = { id: v.id ?? v.vessel_id, name: v.name ?? v.vessel, mmsi: v.mmsi, cat: v.cat, type: v.type };
      const r = range.value;
      S.tk.t1 = toInput(Math.max(r.t_min ?? t1, t1));
      S.tk.t2 = toInput(Math.min((r.t_max ?? t2) + 60, t2));
      setMode('track');
      runTrack();
    }
    function redrawTrack() { if (S.tk.res?.points.length) { chart.showTrack(S.tk.res, S.tk.vessel.cat, { showSuspect: S.tk.showSuspect }); seek(); } }
    const span = computed(() => { const p = S.tk.res?.points; return p?.length ? { a: p[0][0], b: p[p.length - 1][0] } : null; });
    function seek() { S.tk.cur = chart.setPlayhead(Number(S.tk.t), S.tk.playing && S.tk.follow); }
    function togglePlay() {
      const k = S.tk;
      if (k.playing) return stopPlay();
      if (!span.value) return;
      if (k.t >= span.value.b) k.t = span.value.a;
      k.playing = true;
      let last = performance.now();
      const tick = now => {
        if (!k.playing) return;
        k.t = Math.min(span.value.b, Number(k.t) + (now - last) / 1000 * k.speed);
        last = now;
        seek();
        if (k.t >= span.value.b) return stopPlay();
        raf = requestAnimationFrame(tick);
      };
      raf = requestAnimationFrame(tick);
    }
    function stopPlay() { S.tk.playing = false; cancelAnimationFrame(raf); }
    function jumpTo(t) { stopPlay(); S.tk.t = Math.min(span.value.b, Math.max(span.value.a, t)); seek(); const c = S.tk.cur; if (c) chart.flyTo(c.lat, c.lon, 9); }
    const profile = computed(() => {
      const p = S.tk.res?.points, sp = span.value;
      if (!p?.length || !sp || sp.b === sp.a) return null;
      const W = 1000, H = 46, max = Math.max(6, ...p.map(x => x[3] ?? 0)), X = t => ((t - sp.a) / (sp.b - sp.a)) * W;
      let d = `M0 ${H}`;
      for (const x of p) d += `L${X(x[0]).toFixed(1)} ${(H - ((x[3] ?? 0) / max) * (H - 4)).toFixed(1)}`;
      d += `L${W} ${H}Z`;
      const days = [];
      for (let t = dayStart(sp.a) + 86400; t < sp.b; t += 86400) days.push({ x: X(t), label: fmt(t, 'MM-DD') });
      const stepDays = Math.ceil(days.length / 10);
      return {
        d, max, days: days.filter((_, i) => i % stepDays === 0),
        events: (S.tk.res.events || []).map(e => ({ x: X(Math.max(sp.a, e.t1)), w: Math.max(3, X(Math.min(sp.b, e.t2)) - X(Math.max(sp.a, e.t1))), e })),
        head: X(Number(S.tk.t)),
      };
    });

    // ------------------------------------------------------------ 区域查询
    async function startDraw(type) {
      const g = S.rg;
      g.tool = type; g.areaId = ''; g.shape = null; g.err = '';
      g.hint = type === 'polygon' ? '在海图上依次点击顶点，双击闭合' : type === 'rect' ? '按住鼠标拖出矩形' : '按住鼠标，从圆心向外拖出半径';
      const shape = await chart.draw(type);
      g.hint = '';
      if (shape) g.shape = shape; else if (g.tool === type && !g.shape) g.tool = null;
    }
    function pickArea() {
      const g = S.rg;
      chart.cancelDraw(); chart.clearDraw();
      if (!g.areaId) { g.shape = null; g.tool = null; return; }
      g.tool = 'area'; g.shape = { shape: 'area', area_id: Number(g.areaId) };
      const a = S.meta.areas.find(x => x.id === Number(g.areaId));
      chart.showOutline({ type: 'Polygon', coordinates: [a.ring] }).addTo(chart.g.draw);
      chart.fit(a.ring.map(([x, y]) => [y, x]), 10);
    }
    const shapeText = computed(() => {
      const s = S.rg.shape;
      if (!s) return '';
      if (s.shape === 'circle') return `圆心 ${dms(s.center[1], true)} ${dms(s.center[0], false)} · 半径 ${s.radius_nm} 海里`;
      if (s.shape === 'rect') return `${dms(s.coords[0][1], true)} ${dms(s.coords[0][0], false)} — ${dms(s.coords[1][1], true)} ${dms(s.coords[1][0], false)}`;
      if (s.shape === 'polygon') return `${s.coords.length} 个顶点的多边形`;
      return S.meta.areas.find(a => a.id === s.area_id)?.name || '';
    });
    async function runRegion() {
      const g = S.rg;
      if (!g.shape) { g.err = '请先在海图上绘制区域，或选择预置海域'; return; }
      const t1 = fromInput(g.t1), t2 = fromInput(g.t2);
      if (!t1 || !t2 || t2 <= t1) { g.err = '请检查时间范围'; return; }
      g.busy = true; g.err = '';
      try {
        const r = await api('/region', { method: 'POST', body: { ...g.shape, t1, t2, explain: g.explain } });
        g.res = r; g.planOpen = false;
        chart.clearDraw();
        chart.showRegion(r, v => openTrack(v, v.t_in - 6 * 3600, v.t_out + 6 * 3600));
      } catch (e) { g.err = e.message; }
      g.busy = false;
    }
    function clearRegion() { S.rg.res = null; S.rg.shape = null; S.rg.tool = null; S.rg.areaId = ''; chart.cancelDraw(); chart.clearDraw(); chart.clearRegion(); }
    const funnel = computed(() => {
      const s = S.rg.res?.stats;
      if (!s) return [];
      return [
        { k: '时间窗内轨迹段', v: s.seg_total, w: 100 },
        { k: '包围盒预筛命中', v: s.seg_cand, w: s.seg_total ? Math.max(4, (s.seg_cand / s.seg_total) * 100) : 0 },
        { k: '候选船舶', v: s.vessel_cand, of: s.vessel_total, w: s.vessel_total ? Math.max(4, (s.vessel_cand / s.vessel_total) * 100) : 0 },
        { k: '点级精算命中船舶', v: s.vessel_hit, of: s.vessel_total, w: s.vessel_total ? Math.max(s.vessel_hit ? 4 : 0, (s.vessel_hit / s.vessel_total) * 100) : 0 },
      ];
    });

    // ------------------------------------------------------------ 船舶资料
    const loadVessels = debounce(async () => {
      const list = await guard(() => api('/vessels', { query: { q: S.vs.q, category: S.vs.cat } }));
      if (list) S.vs.list = list;
    }, 150);
    async function openVessel(id) {
      const d = await guard(() => api('/vessels/' + id));
      if (!d) return;
      S.vs.detail = d; S.vs.editing = false;
      if (S.mode !== 'vessels') setMode('vessels');
      const live = S.ov.vessels.find(v => v.id === id);
      if (live) locate(live);
    }
    function editVessel() {
      const d = S.vs.detail;
      S.vs.form = { name: d.name, call_sign: d.call_sign || '', imo: d.imo || '', type_code: d.type_code, flag: d.flag, length_m: d.length_m, width_m: d.width_m, draught_m: d.draught_m };
      S.vs.editing = true;
    }
    async function saveVessel() {
      S.vs.busy = true;
      const f = S.vs.form, n = v => (v === '' || v === null ? null : Number(v));
      const ok = await guard(() => api('/vessels/' + S.vs.detail.id, { method: 'PUT', body: { ...f, flag: f.flag || null, length_m: n(f.length_m), width_m: n(f.width_m), draught_m: n(f.draught_m) } }));
      S.vs.busy = false;
      if (ok) { toast('资料已保存，旧版本已写入变更历史'); await openVessel(S.vs.detail.id); loadVessels(); loadOverview(true); }
    }
    function voyageTrack(y) { const d = S.vs.detail; openTrack(d, y.depart - 3600, (y.arrive || range.value.t_max) + 3600); }

    // ------------------------------------------------------------ 异常事件
    async function loadEvents() {
      const r = await guard(() => api('/events', { query: { code: S.ev.code, status: S.ev.status } }));
      if (!r) return;
      S.ev.items = r.items; S.ev.summary = r.summary;
      chart.showEvents(r.items, focusEvent);
    }
    function focusEvent(e) { S.ev.focus = e.id; chart.focusEvent(e.id); chart.flyTo(e.lat, e.lon, 8.5); nextTick(() => document.querySelector('.evt.focus')?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })); }
    function eventText(e) {
      const d = e.detail || {};
      if (e.code === 'OVERSPEED') return `${d.area || '限速区'} · 限速 ${d.limit_kn} kn，最高 ${d.max_sog} kn`;
      if (e.code === 'ABNORMAL_STOP') return `港外低速停留 ${d.hours} 小时`;
      if (e.code === 'SIGNAL_LOSS') return `报文中断 ${d.gap_min} 分钟，期间位移 ${d.gap_nm} 海里`;
      return '';
    }
    const evCount = (code, status) => S.ev.summary.filter(s => (!code || s.code === code) && (!status || s.status === status)).reduce((a, s) => a + s.n, 0);
    async function handleEvent(e, status) {
      const ok = await guard(() => api(`/events/${e.id}/handle`, { method: 'POST', body: { status, note: S.ev.note } }));
      if (ok) { S.ev.noteFor = null; S.ev.note = ''; toast(status === 'OPEN' ? '已重新打开' : '已记录处置结果'); loadEvents(); }
    }
    function eventTrack(e) { openTrack({ id: e.vessel_id, name: e.vessel, mmsi: e.mmsi, cat: e.cat, type: e.type }, e.t1 - 4 * 3600, e.t2 + 4 * 3600); }

    // ------------------------------------------------------------ 数据导入
    async function loadBatches() {
      const r = await guard(() => api('/batches'));
      if (r) { S.im.items = r.items; S.im.pending = r.pending; }
    }
    async function afterImport(r) {
      S.im.last = r;
      toast(`批次 #${r.batch_id} 导入完成：有效 ${num(r.valid_rows)} 点`);
      await loadBatches(); await loadMeta();
      S.ov.at = Math.floor(range.value.t_max / 600) * 600;
      loadOverview(false);
    }
    async function importFile(name) {
      S.im.busy = name;
      const r = await guard(() => api('/import/file', { method: 'POST', body: { file_name: name } }));
      S.im.busy = null;
      if (r) afterImport(r); else loadBatches();
    }
    async function uploadFile(file) {
      if (!file) return;
      S.im.busy = file.name;
      const form = new FormData(); form.append('file', file);
      const r = await guard(() => api('/import/upload', { method: 'POST', form }));
      S.im.busy = null;
      if (r) afterImport(r); else loadBatches();
    }
    async function rollback(b) {
      if (!confirm(`确定回滚批次 #${b.id}（${b.file_name}）？\n该批次的 ${num(b.valid_rows + b.suspect_rows)} 个轨迹点将被删除，轨迹段、航次与事件会随之重建。`)) return;
      S.im.busy = 'rb' + b.id;
      const r = await guard(() => api(`/batches/${b.id}/rollback`, { method: 'POST' }));
      S.im.busy = null;
      if (r) { toast(`批次 #${b.id} 已回滚，删除 ${num(r.deleted)} 个轨迹点`); await loadBatches(); await loadMeta(); S.ov.at = Math.floor(range.value.t_max / 600) * 600; loadOverview(false); }
    }
    const quality = b => {
      const t = b.total_rows || 1;
      return [['valid', b.valid_rows], ['suspect', b.suspect_rows], ['dup', b.duplicate_rows], ['invalid', b.invalid_rows]].map(([k, v]) => ({ k, w: (v / t) * 100 }));
    };
    const imTotals = computed(() => S.im.items.filter(b => b.status === 'DONE').reduce((a, b) => {
      a.total += b.total_rows; a.valid += b.valid_rows; a.suspect += b.suspect_rows; a.dup += b.duplicate_rows; a.invalid += b.invalid_rows; a.n++;
      return a;
    }, { total: 0, valid: 0, suspect: 0, dup: 0, invalid: 0, n: 0 }));

    // ------------------------------------------------------------ 审计 / 系统
    async function loadSystem() {
      const [logs, info] = await Promise.all([guard(() => api('/logs', { query: { qtype: S.sys.qtype } })), S.sys.info ? null : guard(() => api('/system'))]);
      if (logs) S.sys.logs = logs;
      if (info) {
        const sum = info.partitions.reduce((a, p) => a + Math.max(0, p.rows), 0);
        const tp = info.tables.find(t => t.name === 'trajectory_point');
        if (tp) { tp.rows = sum; tp.size = `${info.partitions.length} 个分区`; }
        S.sys.info = info;
      }
    }
    function logText(l) {
      const p = l.params || {};
      if (l.type === 'TRACK') return `船舶 #${p.vessel_id} · ${fmt(p.t1)} → ${fmt(p.t2)}`;
      if (l.type === 'REGION') return `${SHAPES[p.shape] || ''}${p.radius_nm ? ' ' + p.radius_nm + ' 海里' : ''}${p.area_id ? ' #' + p.area_id : ''} · ${fmt(p.t1)} → ${fmt(p.t2)}`;
      if (l.type === 'IMPORT') return p.file || '';
      if (l.type === 'ROLLBACK') return `批次 #${p.batch_id}`;
      return '—';
    }
    const partMax = computed(() => Math.max(1, ...(S.sys.info?.partitions || []).map(p => p.rows)));

    // ------------------------------------------------------------ 挂载
    onMounted(async () => {
      chart = new ChartMap(document.getElementById('chart'));
      chart.onMove = ll => { S.cursor = { lat: ll.lat, lon: ll.lng }; };
      chart.onScale = s => { S.scale = s; };
      chart.onDrawInfo = t => { S.rg.hint = t; };
      const land = await fetch('assets/land.json').then(r => r.json()).catch(() => []);
      chart.loadBase(land, { areas: [], ports: [] });
      const saved = sessionStorage.getItem('vtqs_user');
      if (auth.token && saved) { S.user = JSON.parse(saved); await boot(); if (!S.ready) logout(); }
    });
    watch(() => S.sat, on => chart.setSatellite(on));
    const zoom = d => chart.map.setZoom(chart.map.getZoom() + d);
    const hl = id => chart.highlightRegion(id);
    const unsel = () => chart.selectVessel(null);
    const closeDrop = () => setTimeout(() => { S.tk.open = false; }, 180);

    return {
      S, MODES, modes, DEMO, CAT, SPEED_BINS, EVENT_GLYPH, LOG_TYPES, SHAPES, range, wide,
      fmt, num, compact, duration, dms, toast, zoom, hl, unsel, closeDrop,
      doLogin, pickDemo, logout, setMode,
      toggleCat, locate, pickVessel, onOvSlide, toggleOverviewPlay, fleetCats, fleetList, underway, dailyMax,
      searchVessel, chooseVessel, quickRange, runTrack, openTrack, redrawTrack, span, seek, togglePlay, jumpTo, profile,
      startDraw, pickArea, shapeText, runRegion, clearRegion, funnel,
      loadVessels, openVessel, editVessel, saveVessel, voyageTrack,
      loadEvents, focusEvent, eventText, evCount, handleEvent, eventTrack,
      loadBatches, importFile, uploadFile, rollback, quality, imTotals,
      loadSystem, logText, partMax,
    };
  },
  template: '#tpl',
}).mount('#app');
