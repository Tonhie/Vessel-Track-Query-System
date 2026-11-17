// 海图引擎：离线矢量底图 + 经纬网 + 船标 + 轨迹 / 区域 / 事件图层 + 绘制工具
import { dms, fmt } from './util.js';

const L = window.L;

export const CAT = {
  CARGO: { c: '#1f4e79', n: '货船' }, TANKER: { c: '#b2452d', n: '油轮' }, PASSENGER: { c: '#0f7a64', n: '客船' },
  FISHING: { c: '#b8860b', n: '渔船' }, TUG: { c: '#6a4c93', n: '拖轮' }, OTHER: { c: '#55606e', n: '其他' },
};
export const SPEED_BINS = [
  { max: 1, c: '#a3abb3', l: '< 1' }, { max: 8, c: '#4a9aa5', l: '1 – 8' }, { max: 12, c: '#1f5f8b', l: '8 – 12' },
  { max: 16, c: '#6d3b93', l: '12 – 16' }, { max: 999, c: '#c2185b', l: '> 16' },
];
export const EVENT_GLYPH = { OVERSPEED: '速', ABNORMAL_STOP: '停', SIGNAL_LOSS: '失' };
const binOf = sog => { const s = sog ?? 0; return SPEED_BINS.findIndex(b => s < b.max); };
const SHIP = '<svg class="ship" viewBox="-8 -11 16 22"><path d="M0-10 L5.2 1.5 L4.2 9 L-4.2 9 L-5.2 1.5Z"/></svg>';
const MAGENTA = '#a8195f';

export class ChartMap {
  constructor(el) {
    const map = this.map = L.map(el, {
      center: [30.6, 123.2], zoom: 7, minZoom: 4, maxZoom: 13, zoomControl: false, attributionControl: false,
      maxBounds: [[8, 96], [48, 142]], maxBoundsViscosity: 0.8, zoomSnap: 0.5, wheelPxPerZoomLevel: 90, doubleClickZoom: false,
    });
    for (const [name, z] of [['sat', 150], ['land', 200], ['grid', 210], ['areas', 220], ['region', 380], ['tracks', 400], ['hot', 420]]) {
      map.createPane(name).style.zIndex = z;
    }
    this.rLand = L.canvas({ pane: 'land' });
    this.rTrack = L.canvas({ pane: 'tracks', tolerance: 6 });
    this.g = {};
    for (const k of ['grid', 'areas', 'ports', 'vessels', 'track', 'trackMarks', 'region', 'events', 'draw']) this.g[k] = L.layerGroup().addTo(map);
    this.vesselMarkers = new Map();
    this.padLeft = 0;
    map.on('moveend zoomend', () => this.drawGrid());
    map.on('zoomend', () => this.syncZoomClass());
    map.on('zoomstart', () => el.classList.remove('gliding'));
    map.on('mousemove', e => this.onMove && this.onMove(e.latlng));
    this.el = el;
    this.syncZoomClass();
  }

  syncZoomClass() {
    const z = this.map.getZoom();
    this.el.dataset.z = z < 6 ? 'far' : z < 8 ? 'mid' : 'near';
    if (this.glide) this.el.classList.add('gliding');
  }
  setGlide(on) { this.glide = on; this.el.classList.toggle('gliding', on); }

  // ---------------------------------------------------------------- 底图
  loadBase(land, meta) {
    const rings = land.map(poly => poly.map(r => r.map(([x, y]) => [y, x])));
    L.polygon(rings, { renderer: this.rLand, stroke: true, color: '#a9c9cf', weight: 7, opacity: 0.45, fill: false, interactive: false, smoothFactor: 0.6 }).addTo(this.map);
    this.land = L.polygon(rings, { renderer: this.rLand, color: '#8f7d52', weight: 0.9, fillColor: '#efe3c2', fillOpacity: 1, interactive: false, smoothFactor: 0.6 }).addTo(this.map);
    this.setMeta(meta);
    this.drawGrid();
  }

  setMeta(meta) {
    this.g.areas.clearLayers();
    this.g.ports.clearLayers();
    for (const a of meta.areas) {
      if (a.code === 'CN-COAST') continue;
      const ll = a.ring.map(([x, y]) => [y, x]);
      const zone = a.type === 'SPEED_ZONE';
      L.polygon(ll, {
        pane: 'areas', color: zone ? '#c2402a' : MAGENTA, weight: zone ? 1.2 : a.mine ? 1.6 : 0.9, opacity: zone ? 0.8 : a.mine ? 0.75 : 0.42,
        dashArray: zone ? '2 4' : '10 5 2 5', fillColor: zone ? '#c2402a' : MAGENTA, fillOpacity: zone ? 0.07 : a.mine ? 0.035 : 0, interactive: false,
      }).addTo(this.g.areas);
      const c = L.polygon(ll).getBounds().getCenter();
      const label = zone ? `${a.name}<i>限速 ${a.speed_limit} kn</i>` : a.name.split('').join(a.type === 'SEA' ? '&ensp;' : '');
      L.marker(c, { pane: 'areas', interactive: false, icon: L.divIcon({ className: `area-label t-${a.type}`, html: `<span>${label}</span>`, iconSize: [0, 0] }) }).addTo(this.g.areas);
    }
    for (const p of meta.ports) {
      L.marker([p.lat, p.lon], {
        interactive: false, keyboard: false,
        icon: L.divIcon({ className: 'port-mark', html: `<b></b><span>${p.name}<i>${p.code}</i></span>`, iconSize: [0, 0] }),
      }).addTo(this.g.ports);
    }
  }

  setSatellite(on) {
    if (on && !this.sat) {
      this.sat = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', { pane: 'sat', maxZoom: 13 });
    }
    if (this.sat) on ? this.sat.addTo(this.map) : this.sat.remove();
    this.map.getPane('land').style.display = on ? 'none' : '';
    this.el.classList.toggle('sat', on);
  }

  drawGrid() {
    const map = this.map, b = map.getBounds(), z = map.getZoom(), g = this.g.grid;
    g.clearLayers();
    const step = z < 5.5 ? 5 : z < 7 ? 2 : z < 8.5 ? 1 : z < 10 ? 0.5 : z < 11.5 ? 0.2 : 0.1;
    const style = { pane: 'grid', color: '#17263a', weight: 0.5, opacity: 0.16, interactive: false };
    const lab = (v, isLat) => {
      const a = Math.abs(v), d = Math.floor(a + 1e-9), m = Math.round((a - d) * 60);
      return `${d}°${m ? String(m).padStart(2, '0') + '′' : ''}${isLat ? 'N' : 'E'}`;
    };
    const inner = map.containerPointToLatLng([this.padLeft + 10, map.getSize().y - 16]);
    for (let x = Math.ceil(b.getWest() / step) * step; x <= b.getEast(); x += step) {
      L.polyline([[b.getSouth(), x], [b.getNorth(), x]], style).addTo(g);
      L.marker([inner.lat, x], { pane: 'grid', interactive: false, icon: L.divIcon({ className: 'grid-label gx', html: lab(x, false), iconSize: [0, 0] }) }).addTo(g);
    }
    for (let y = Math.ceil(b.getSouth() / step) * step; y <= b.getNorth(); y += step) {
      L.polyline([[y, b.getWest()], [y, b.getEast()]], style).addTo(g);
      L.marker([y, inner.lng], { pane: 'grid', interactive: false, icon: L.divIcon({ className: 'grid-label gy', html: lab(y, true), iconSize: [0, 0] }) }).addTo(g);
    }
    // 比例尺（海里）
    if (this.onScale) {
      const c = map.getCenter(), p1 = map.latLngToContainerPoint(c), p2 = L.point(p1.x + 100, p1.y);
      const nm100 = c.distanceTo(map.containerPointToLatLng(p2)) / 1852;
      const nice = [1, 2, 5, 10, 20, 50, 100, 200, 500].reduce((a, v) => (v <= nm100 * 1.2 ? v : a), 1);
      this.onScale({ nm: nice, px: Math.round(100 * nice / nm100) });
    }
  }

  fit(latlngs, maxZoom = 11) {
    if (!latlngs || !latlngs.length) return;
    this.map.flyToBounds(L.latLngBounds(latlngs).pad(0.12), { paddingTopLeft: [this.padLeft + 30, 60], paddingBottomRight: [40, 130], maxZoom, duration: 0.7 });
  }
  flyTo(lat, lon, zoom) {
    const z = Math.max(this.map.getZoom(), zoom || 9);
    const target = this.map.project([lat, lon], z).subtract([this.padLeft / 2, 0]);
    this.map.flyTo(this.map.unproject(target, z), z, { duration: 0.7 });
  }

  // ---------------------------------------------------------------- 船标
  setVessels(list, onClick, hidden = new Set()) {
    const seen = new Set();
    for (const v of list) {
      if (hidden.has(v.cat)) continue;
      seen.add(v.id);
      const moving = (v.sog ?? 0) >= 0.5;
      let m = this.vesselMarkers.get(v.id);
      if (!m) {
        m = L.marker([v.lat, v.lon], { icon: L.divIcon({ className: 'vm', html: SHIP + '<em></em>', iconSize: [22, 22], iconAnchor: [11, 11] }), riseOnHover: true });
        m.on('click', () => onClick && onClick(m.v));
        m.bindTooltip('', { direction: 'top', offset: [0, -10], className: 'chart-tip' });
        m.addTo(this.g.vessels);
        this.vesselMarkers.set(v.id, m);
      } else {
        m.setLatLng([v.lat, v.lon]);
      }
      m.v = v;
      m.setTooltipContent(`<b>${v.name}</b><span>${v.type} · ${moving ? (v.sog ?? 0).toFixed(1) + ' kn' : '停泊'}</span>`);
      const el = m.getElement();
      if (el) {
        el.style.setProperty('--c', (CAT[v.cat] || CAT.OTHER).c);
        el.classList.toggle('still', !moving);
        el.classList.toggle('sel', v.id === this.selectedId);
        el.firstChild.style.transform = `rotate(${Math.round(v.cog ?? 0)}deg)`;
      }
    }
    for (const [id, m] of this.vesselMarkers) if (!seen.has(id)) { m.remove(); this.vesselMarkers.delete(id); }
  }
  selectVessel(id) {
    this.selectedId = id;
    for (const [vid, m] of this.vesselMarkers) m.getElement()?.classList.toggle('sel', vid === id);
  }
  showVessels(on) { on ? this.g.vessels.addTo(this.map) : this.g.vessels.remove(); }

  // ---------------------------------------------------------------- 轨迹
  clearTrack() { this.g.track.clearLayers(); this.g.trackMarks.clearLayers(); this.track = null; this.head = null; }

  showTrack(data, cat, { showSuspect = true } = {}) {
    this.clearTrack();
    const pts = data.points;
    if (!pts.length) return;
    this.track = pts;
    const g = this.g.track, ll = p => [p[2], p[1]];
    // 底衬白线，再按航速分段着色；长时间无报文的间隙画成虚线
    L.polyline(pts.map(ll), { renderer: this.rTrack, color: '#fbf8f1', weight: 5.5, opacity: 0.85, interactive: false }).addTo(g);
    let run = [ll(pts[0])], bin = binOf(pts[0][3]);
    const flush = () => { if (run.length > 1) L.polyline(run, { renderer: this.rTrack, color: SPEED_BINS[bin].c, weight: 2.6, interactive: false }).addTo(g); };
    const step = pts.length > 2 ? (pts[pts.length - 1][0] - pts[0][0]) / pts.length : 180;
    const gapLimit = Math.max(3600, step * 6);
    for (let i = 1; i < pts.length; i++) {
      const gap = pts[i][0] - pts[i - 1][0] > gapLimit && (pts[i - 1][3] ?? 0) > 2;
      if (gap) {
        flush();
        L.polyline([ll(pts[i - 1]), ll(pts[i])], { renderer: this.rTrack, color: '#c2402a', weight: 1.6, dashArray: '3 6', interactive: false }).addTo(g);
        run = [ll(pts[i])]; bin = binOf(pts[i][3]);
        continue;
      }
      run.push(ll(pts[i]));
      const b = binOf(pts[i][3]);
      if (b !== bin) { flush(); run = [ll(pts[i])]; bin = b; }
    }
    flush();
    // 日界标注
    let day = null;
    for (const p of pts) {
      const d = fmt(p[0], 'MM-DD');
      if (d !== day) {
        if (day !== null) L.marker(ll(p), { interactive: false, icon: L.divIcon({ className: 'day-tick', html: `<b></b><span>${d}</span>`, iconSize: [0, 0] }) }).addTo(this.g.trackMarks);
        day = d;
      }
    }
    const end = (p, cls, text) => L.marker(ll(p), { interactive: false, icon: L.divIcon({ className: 'track-end ' + cls, html: `<span>${text}</span>`, iconSize: [0, 0] }) }).addTo(this.g.trackMarks);
    end(pts[0], 'a', '起 ' + fmt(pts[0][0]));
    end(pts[pts.length - 1], 'b', '讫 ' + fmt(pts[pts.length - 1][0]));
    if (showSuspect) {
      for (const s of data.suspect || []) {
        L.circleMarker([s.lat, s.lon], { renderer: this.rTrack, radius: 4, color: '#c2402a', weight: 1.2, fillColor: '#fbf8f1', fillOpacity: 1 })
          .bindTooltip(`<b>可疑点 · 位置跳变</b><span>${fmt(s.t, 'MM-DD HH:mm:ss')}</span>`, { className: 'chart-tip' }).addTo(g);
      }
    }
    for (const e of data.events || []) this.eventMarker(e).addTo(this.g.trackMarks);
    this.head = L.marker(ll(pts[0]), { zIndexOffset: 900, interactive: false, icon: L.divIcon({ className: 'vm head', html: SHIP + '<em></em>', iconSize: [26, 26], iconAnchor: [13, 13] }) }).addTo(this.g.trackMarks);
    this.head.getElement()?.style.setProperty('--c', (CAT[cat] || CAT.OTHER).c);
    this.fit(pts.map(ll));
  }

  // 回放：按时间在相邻两点间插值
  setPlayhead(t, follow) {
    const pts = this.track;
    if (!pts || !this.head) return null;
    let lo = 0, hi = pts.length - 1;
    while (hi - lo > 1) { const mid = (lo + hi) >> 1; pts[mid][0] <= t ? (lo = mid) : (hi = mid); }
    const a = pts[lo], b = pts[hi], f = b[0] === a[0] ? 0 : Math.min(1, Math.max(0, (t - a[0]) / (b[0] - a[0])));
    const lat = a[2] + (b[2] - a[2]) * f, lon = a[1] + (b[1] - a[1]) * f;
    this.head.setLatLng([lat, lon]);
    const el = this.head.getElement();
    if (el) el.firstChild.style.transform = `rotate(${a[4] ?? 0}deg)`;
    if (follow && !this.map.getBounds().pad(-0.25).contains([lat, lon])) this.map.panTo([lat, lon], { animate: true, duration: 0.4 });
    return { lat, lon, sog: a[3], cog: a[4], gap: b[0] - a[0] > 3600 && f > 0 && f < 1 };
  }

  // ---------------------------------------------------------------- 区域查询
  clearRegion() { this.g.region.clearLayers(); this.regionLines = new Map(); }

  showOutline(geojson) {
    return L.geoJSON(geojson, { pane: 'region', interactive: false, style: { color: MAGENTA, weight: 1.6, fillColor: MAGENTA, fillOpacity: 0.07 } });
  }

  showRegion(res, onClick) {
    this.clearRegion();
    const outline = this.showOutline(res.outline).addTo(this.g.region);
    for (const v of res.vessels) {
      const color = (CAT[v.cat] || CAT.OTHER).c, segs = [], limit = Math.max(2400, v.step * 1500);
      let cur = [];
      v.pts.forEach((p, i) => {
        if (i && p[0] - v.pts[i - 1][0] > limit) { segs.push(cur); cur = []; }
        cur.push([p[2], p[1]]);
      });
      segs.push(cur);
      const line = L.polyline(segs, { renderer: this.rTrack, color, weight: 1.8, opacity: 0.85 }).addTo(this.g.region);
      line.bindTooltip(`<b>${v.name}</b><span>${v.type} · 区域内 ${v.n} 点</span>`, { sticky: true, className: 'chart-tip' });
      line.on('click', () => onClick && onClick(v));
      line.on('mouseover', () => this.highlightRegion(v.id));
      line.on('mouseout', () => this.highlightRegion(null));
      this.regionLines.set(v.id, line);
    }
    this.fit(outline.getBounds().isValid() ? [outline.getBounds().getSouthWest(), outline.getBounds().getNorthEast()] : null, 10);
  }
  highlightRegion(id) {
    for (const [vid, line] of this.regionLines || []) {
      line.setStyle(id === null ? { weight: 1.8, opacity: 0.85 } : vid === id ? { weight: 3.6, opacity: 1 } : { weight: 1.2, opacity: 0.22 });
      if (vid === id) line.bringToFront();
    }
  }

  // ---------------------------------------------------------------- 事件
  eventMarker(e, onClick) {
    const m = L.marker([e.lat, e.lon], {
      icon: L.divIcon({ className: `seal s${e.severity} ${e.status !== 'OPEN' ? 'done' : ''}`, html: `<span>${EVENT_GLYPH[e.code] || '!'}</span>`, iconSize: [22, 22], iconAnchor: [11, 11] }),
    });
    m.bindTooltip(`<b>${e.name}${e.vessel ? ' · ' + e.vessel : ''}</b><span>${fmt(e.t1)} → ${fmt(e.t2, 'HH:mm')}</span>`, { direction: 'top', offset: [0, -10], className: 'chart-tip' });
    if (onClick) m.on('click', () => onClick(e));
    return m;
  }
  showEvents(list, onClick) {
    this.g.events.clearLayers();
    this.eventMarkers = new Map();
    for (const e of list) { const m = this.eventMarker(e, onClick).addTo(this.g.events); this.eventMarkers.set(e.id, m); }
  }
  focusEvent(id) {
    for (const [eid, m] of this.eventMarkers || []) m.getElement()?.classList.toggle('focus', eid === id);
  }

  // ---------------------------------------------------------------- 绘制工具
  cancelDraw() { if (this._endDraw) this._endDraw(null); }
  clearDraw() { this.g.draw.clearLayers(); }

  draw(type) {
    this.cancelDraw();
    this.clearDraw();
    const map = this.map, g = this.g.draw;
    const style = { pane: 'region', color: MAGENTA, weight: 1.6, dashArray: '6 4', fillColor: MAGENTA, fillOpacity: 0.08, interactive: false };
    return new Promise(resolve => {
      const off = [];
      const on = (ev, fn) => { map.on(ev, fn); off.push(() => map.off(ev, fn)); };
      const key = e => { if (e.key === 'Escape') this._endDraw(null); };
      document.addEventListener('keydown', key);
      map.dragging.disable();
      this.el.classList.add('drawing');
      this._endDraw = shape => {
        off.forEach(f => f());
        document.removeEventListener('keydown', key);
        map.dragging.enable();
        this.el.classList.remove('drawing');
        this._endDraw = null;
        if (!shape) g.clearLayers();
        resolve(shape);
      };
      const r4 = v => Math.round(v * 1e4) / 1e4;
      if (type === 'rect' || type === 'circle') {
        let a = null, layer = null;
        on('mousedown', e => { a = e.latlng; });
        on('mousemove', e => {
          if (!a) return;
          layer?.remove();
          layer = type === 'rect'
            ? L.rectangle([a, e.latlng], style).addTo(g)
            : L.circle(a, { ...style, radius: Math.max(200, a.distanceTo(e.latlng)) }).addTo(g);
          if (this.onDrawInfo) this.onDrawInfo(type === 'circle' ? `半径 ${(a.distanceTo(e.latlng) / 1852).toFixed(1)} 海里` : `${dms(e.latlng.lat, true)}  ${dms(e.latlng.lng, false)}`);
        });
        on('mouseup', e => {
          if (!a) return;
          const b = e.latlng, d = a.distanceTo(b);
          if (d < 800) { a = null; layer?.remove(); return; }
          if (type === 'rect') this._endDraw({ shape: 'rect', coords: [[r4(a.lng), r4(a.lat)], [r4(b.lng), r4(b.lat)]] });
          else this._endDraw({ shape: 'circle', center: [r4(a.lng), r4(a.lat)], radius_nm: Math.round(d / 185.2) / 10 });
        });
      } else {
        const pts = [];
        let poly = null, ghost = null;
        const redraw = cursor => {
          poly?.remove(); ghost?.remove();
          if (pts.length) poly = L.polygon(pts, style).addTo(g);
          if (cursor && pts.length) ghost = L.polyline([pts[pts.length - 1], cursor, pts[0]], { ...style, fill: false, opacity: 0.6 }).addTo(g);
        };
        const finish = () => {
          if (pts.length < 3) return;
          ghost?.remove();
          this._endDraw({ shape: 'polygon', coords: pts.map(p => [r4(p.lng), r4(p.lat)]) });
        };
        on('click', e => {
          if (pts.length >= 3 && map.latLngToContainerPoint(pts[0]).distanceTo(e.containerPoint) < 12) return finish();
          const last = pts[pts.length - 1];
          if (last && map.latLngToContainerPoint(last).distanceTo(e.containerPoint) < 4) return;
          pts.push(e.latlng);
          L.circleMarker(e.latlng, { pane: 'region', radius: 3.5, color: MAGENTA, weight: 1.5, fillColor: '#fbf8f1', fillOpacity: 1, interactive: false }).addTo(g);
          redraw();
          if (this.onDrawInfo) this.onDrawInfo(`已选 ${pts.length} 个顶点 · 双击或点击起点闭合`);
        });
        on('mousemove', e => redraw(e.latlng));
        on('dblclick', finish);
      }
    });
  }
}
