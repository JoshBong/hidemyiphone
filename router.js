// Works out routes on this computer, from the roads inside the map's own tiles, so no routing server is needed.
// Runs as a worker: post { stops: [[lat, lon], ...], mode: 'walk' | 'bike' | 'drive' }, get { points } or { error }.
//
// Roads in the tiles are only lines to look at, so first they are cut wherever they meet, which makes a network. Up to
// a city's size that uses full detail. A longer drive uses a coarser zoom, which only has the bigger roads, plus full
// detail around each stop.

const SIZE = 4096;  // units across a tile
const REACH = 3.2;  // units; how close two roads must come to count as meeting
const CELL = 48;    // units; roads are compared only with others in the same cell
const TILES = 'https://tiles.openfreemap.org/planet';

// ---- reading a vector tile ----

function reader(bytes) {
  let at = 0;
  const int = () => { let n = 0, unit = 1, b; do { b = bytes[at++]; n += (b & 127) * unit; unit *= 128; } while (b > 127); return n; };
  return {
    int,
    more: () => at < bytes.length,
    part: () => { const n = int(); at += n; return bytes.subarray(at - n, at); },
    skip: wire => { if (wire === 0) int(); else if (wire === 1) at += 8; else if (wire === 5) at += 4; else at += int(); },
  };
}
const text = new TextDecoder();
const signed = n => n % 2 ? -(n + 1) / 2 : n / 2;
function readValue(bytes) {
  const r = reader(bytes), field = r.int() >> 3;
  if (field === 1) return text.decode(r.part());
  if (field === 6) return signed(r.int());
  if (field === 4) { const n = r.int(); return n > 2 ** 63 ? n - 2 ** 64 : n; }
  return field === 5 || field === 7 ? r.int() : null;
}

/** The road lines of a tile: [{ props, line: [x, y, x, y, ...] }], in units from the tile's corner. */
function readRoads(bytes) {
  const roads = [], tile = reader(bytes);
  while (tile.more()) {
    const tag = tile.int();
    if (tag >> 3 !== 3) { tile.skip(tag & 7); continue; }
    const layer = reader(tile.part()), features = [], keys = [], values = [];
    let name = '';
    while (layer.more()) {
      const t = layer.int(), field = t >> 3;
      if (field === 1) { name = text.decode(layer.part()); if (name !== 'transportation') break; }
      else if (field === 2) features.push(layer.part());
      else if (field === 3) keys.push(text.decode(layer.part()));
      else if (field === 4) values.push(readValue(layer.part()));
      else layer.skip(t & 7);
    }
    if (name !== 'transportation') continue;
    for (const f of features) {
      const r = reader(f);
      let type, tags, shape;
      while (r.more()) {
        const t = r.int(), field = t >> 3;
        if (field === 2) tags = reader(r.part()); else if (field === 3) type = r.int(); else if (field === 4) shape = reader(r.part()); else r.skip(t & 7);
      }
      if (type !== 2) continue;  // only lines
      const props = {};
      while (tags?.more()) { const key = keys[tags.int()]; props[key] = values[tags.int()]; }
      let x = 0, y = 0, line;
      while (shape.more()) {
        const command = shape.int(), start = (command & 7) === 1;
        for (let n = command >> 3; n > 0; n--) {
          x += signed(shape.int()); y += signed(shape.int());
          if (start) roads.push({ props, line: line = [] });
          line.push(x, y);
        }
      }
    }
  }
  return roads;
}

// ---- from lines to a network ----

const DRIVE_KMH = { motorway: 105, trunk: 80, primary: 50, secondary: 42, tertiary: 36, minor: 26, service: 12, track: 5 };

/** Speeds along a road's direction and against it, in km/h. 0 means not allowed. */
function speeds({ class: kind = '', subclass, oneway = 0, ramp, access, foot, bicycle }, mode) {
  if (!(kind in DRIVE_KMH) && (mode === 'drive' || kind !== 'path' && kind !== 'pier')) return [0, 0];
  if (mode === 'drive') {
    const v = access === 'no' ? 3 : DRIVE_KMH[kind] * (ramp ? .7 : 1);
    return [oneway === -1 ? 0 : v, oneway === 1 ? 0 : v];
  }
  if (kind === 'motorway' || (mode === 'walk' ? foot : bicycle) === 'no') return [0, 0];
  const quiet = kind === 'trunk' ? .5 : kind === 'primary' ? .85 : 1;  // prefer smaller streets
  if (mode === 'walk') return [5 * quiet, 5 * quiet];
  const v = quiet * (subclass === 'steps' ? 2 : kind === 'path' && subclass !== 'cycleway' ? 10 : 16);
  return [oneway === -1 ? 4 : v, oneway === 1 ? 4 : v];
}

/**
 * Cuts roads where they meet. `tiles` is [{ x, y, roads }] at one zoom. Roads inside `holes` ([x1, y1, x2, y2] in
 * tiles) are left out. Positions come back as `scale` times the tile units, so different zooms can be joined.
 */
function network(tiles, mode, scale = 1, holes = []) {
  const pieces = [], grid = new Map();
  const add = (x1, y1, x2, y2, road, end1, end2) => {
    if (x1 === x2 && y1 === y2) return;
    const id = pieces.push({ x1, y1, x2, y2, road, end1, end2, cuts: [0, 1] }) - 1;
    const dx = x2 - x1, dy = y2 - y1, length = Math.hypot(dx, dy), near = CELL * .71 + REACH;
    const right = Math.floor((Math.max(x1, x2) + REACH) / CELL), bottom = Math.floor((Math.max(y1, y2) + REACH) / CELL);
    for (let cx = Math.floor((Math.min(x1, x2) - REACH) / CELL); cx <= right; cx++) {
      for (let cy = Math.floor((Math.min(y1, y2) - REACH) / CELL); cy <= bottom; cy++) {
        if (Math.abs(dx * (y1 - (cy + .5) * CELL) - dy * (x1 - (cx + .5) * CELL)) > near * length) continue;  // passes by
        const key = cx * 2 ** 26 + cy, cell = grid.get(key);
        if (cell) cell.push(id); else grid.set(key, [id]);
      }
    }
  };
  /** The part of a piece inside a box, as how far along it enters and leaves, or null. */
  const inside = (x, y, dx, dy, [l, t, r, b]) => {
    let from = 0, to = 1;
    for (const [d, room] of [[-dx, x - l], [dx, r - x], [-dy, y - t], [dy, b - y]]) {
      if (d === 0) { if (room < 0) return null; } else if (d < 0) from = Math.max(from, room / d); else to = Math.min(to, room / d);
    }
    return from < to ? [from, to] : null;
  };
  for (const { x: tx, y: ty, roads } of tiles) {
    const left = tx * SIZE, top = ty * SIZE;
    const cutouts = holes.map(h => h.map((v, i) => v * SIZE - (i % 2 ? top : left))).filter(h => h[0] < SIZE && h[1] < SIZE && h[2] > 0 && h[3] > 0);
    for (const { props, line } of roads) {
      const [ahead, back] = speeds(props, mode);
      if (!ahead && !back) continue;
      // Bridges and tunnels pass over or under other roads, so they only meet them at their ends.
      const { brunnel, layer } = props;
      const level = brunnel === 'bridge' ? layer || 1 : brunnel === 'tunnel' ? layer || -1 : 0;
      const road = { ahead, back, level, big: DRIVE_KMH[props.class] >= 50 };
      for (let i = 0; i < line.length - 2; i += 2) {
        const x = line[i], y = line[i + 1], dx = line[i + 2] - x, dy = line[i + 3] - y;
        const part = inside(x, y, dx, dy, [0, 0, SIZE, SIZE]);  // neighbouring tiles repeat what's past the edge
        if (!part) continue;
        let parts = [part];
        for (const hole of cutouts) {
          const gone = inside(x, y, dx, dy, hole);
          if (gone) parts = parts.flatMap(([a, b]) => [[a, Math.min(b, gone[0])], [Math.max(a, gone[1]), b]]).filter(([a, b]) => a < b);
        }
        for (const [a, b] of parts) {
          add(left + x + a * dx, top + y + a * dy, left + x + b * dx, top + y + b * dy, road, i === 0 || a > 0, i === line.length - 4 || b < 1);
        }
      }
    }
  }

  const touch = (p, x, y) => {  // cut p next to a point it runs past
    const dx = p.x2 - p.x1, dy = p.y2 - p.y1, t = ((x - p.x1) * dx + (y - p.y1) * dy) / (dx * dx + dy * dy);
    if (t > 0 && t < 1 && Math.hypot(p.x1 + t * dx - x, p.y1 + t * dy - y) < REACH) p.cuts.push(t);
  };
  const done = new Set();
  for (const cell of grid.values()) for (let i = 1; i < cell.length; i++) for (let j = 0; j < i; j++) {
    const a = pieces[cell[i]], b = pieces[cell[j]];
    if (Math.min(a.x1, a.x2) - REACH > Math.max(b.x1, b.x2) || Math.min(b.x1, b.x2) - REACH > Math.max(a.x1, a.x2)
        || Math.min(a.y1, a.y2) - REACH > Math.max(b.y1, b.y2) || Math.min(b.y1, b.y2) - REACH > Math.max(a.y1, a.y2)) continue;
    const pair = cell[i] * 2 ** 26 + cell[j];
    if (done.has(pair)) continue;
    done.add(pair);
    const level = a.road.level === b.road.level;
    if (level || a.end1) touch(b, a.x1, a.y1);
    if (level || a.end2) touch(b, a.x2, a.y2);
    if (level || b.end1) touch(a, b.x1, b.y1);
    if (level || b.end2) touch(a, b.x2, b.y2);
    if (!level) continue;
    const adx = a.x2 - a.x1, ady = a.y2 - a.y1, bdx = b.x2 - b.x1, bdy = b.y2 - b.y1, cross = adx * bdy - ady * bdx;
    if (!cross) continue;
    const t = ((b.x1 - a.x1) * bdy - (b.y1 - a.y1) * bdx) / cross, u = ((b.x1 - a.x1) * ady - (b.y1 - a.y1) * adx) / cross;
    if (t > 0 && t < 1 && u > 0 && u < 1) { a.cuts.push(t); b.cuts.push(u); }
  }

  const xs = [], ys = [], links = [], big = [], at = new Map();
  const node = (x, y) => {  // points closer than REACH are one
    const cx = Math.round(x / 2), cy = Math.round(y / 2);
    for (let i = -1; i <= 1; i++) for (let j = -1; j <= 1; j++) {
      const n = at.get((cx + i) * 2 ** 26 + cy + j);
      if (n !== undefined && Math.hypot(xs[n] / scale - x, ys[n] / scale - y) < REACH) return n;
    }
    at.set(cx * 2 ** 26 + cy, xs.length);
    xs.push(x * scale); ys.push(y * scale); links.push([]); big.push(false);
    return xs.length - 1;
  };
  for (const p of pieces) {
    let from = -1;
    for (const t of p.cuts.sort((a, b) => a - b)) {
      const to = node(p.x1 + t * (p.x2 - p.x1), p.y1 + t * (p.y2 - p.y1));
      if (p.road.big) big[to] = true;
      if (from >= 0 && from !== to) {
        const length = Math.hypot(xs[to] - xs[from], ys[to] - ys[from]);
        if (p.road.ahead) links[from].push(to, length / p.road.ahead);
        if (p.road.back) links[to].push(from, length / p.road.back);
      }
      from = to;
    }
  }
  return { xs, ys, links, big };
}

/** Joins the big roads of `fine` to `coarse` where they cross the edge of the fine area. */
function join(coarse, fine, [l, t, r, b], reach) {
  const offset = coarse.xs.length, onEdge = net => net.xs.flatMap((x, n) => {
    const y = net.ys[n], near = v => Math.abs(v) < 12;
    return net.big[n] && x > l - 12 && x < r + 12 && y > t - 12 && y < b + 12 && (near(x - l) || near(x - r) || near(y - t) || near(y - b)) ? [n] : [];
  });
  const outer = onEdge(coarse), inner = onEdge(fine);
  for (const key of ['xs', 'ys', 'big']) for (const v of fine[key]) coarse[key].push(v);
  for (const list of fine.links) { for (let i = 0; i < list.length; i += 2) list[i] += offset; coarse.links.push(list); }
  for (const a of outer) for (const n of inner) {
    const b = n + offset, gap = Math.hypot(coarse.xs[a] - coarse.xs[b], coarse.ys[a] - coarse.ys[b]);
    if (gap < reach) { coarse.links[a].push(b, gap / 20); coarse.links[b].push(a, gap / 20); }
  }
}

// ---- finding the way ----

/** Marks the biggest group of points that can all reach each other, so a stop never lands on a cut-off scrap of road. */
function mainland({ links }) {
  const count = links.length, reverse = Array.from({ length: count }, () => []);
  links.forEach((list, n) => { for (let i = 0; i < list.length; i += 2) reverse[list[i]].push(n, 0); });
  const flood = (start, graph) => {
    const seen = new Uint8Array(count), todo = [start];
    seen[start] = 1;
    while (todo.length) { const list = graph[todo.pop()]; for (let i = 0; i < list.length; i += 2) if (!seen[list[i]]) { seen[list[i]] = 1; todo.push(list[i]); } }
    return seen;
  };
  let best = null, most = 0;
  const tried = new Uint8Array(count);
  for (let k = 0; k < 60 && most < count / 2; k++) {
    const start = Math.floor((k * .618034 % 1) * count);
    if (tried[start]) continue;
    const out = flood(start, links), into = flood(start, reverse);
    let size = 0;
    for (let n = 0; n < count; n++) if (out[n] &= into[n]) { tried[n] = 1; size++; }
    if (size > most) { most = size; best = out; }
  }
  return best;
}

class Queue {  // smallest first
  constructor() { this.keys = []; this.items = []; }
  push(key, item) {
    const { keys, items } = this;
    let i = keys.length;
    for (let up; i && keys[up = (i - 1) >> 1] > key; i = up) { keys[i] = keys[up]; items[i] = items[up]; }
    keys[i] = key; items[i] = item;
  }
  pop() {
    const { keys, items } = this, first = items[0], key = keys.pop(), item = items.pop();
    if (keys.length) {
      let i = 0;
      for (let c; (c = 2 * i + 1) < keys.length; i = c) {
        if (c + 1 < keys.length && keys[c + 1] < keys[c]) c++;
        if (keys[c] >= key) break;
        keys[i] = keys[c]; items[i] = items[c];
      }
      keys[i] = key; items[i] = item;
    }
    return first;
  }
}

function fastest({ xs, ys, links }, main, from, to, topSpeed) {  // A*
  const nearest = ([x, y]) => {
    let best = -1, least = Infinity;
    for (let n = 0; n < xs.length; n++) if (main[n]) { const d = (xs[n] - x) ** 2 + (ys[n] - y) ** 2; if (d < least) { least = d; best = n; } }
    return best;
  };
  const start = nearest(from), goal = nearest(to), cost = new Float64Array(xs.length).fill(Infinity), came = new Int32Array(xs.length).fill(-1);
  const closed = new Uint8Array(xs.length), queue = new Queue(), left = n => Math.hypot(xs[n] - xs[goal], ys[n] - ys[goal]) / topSpeed;
  cost[start] = 0;
  queue.push(left(start), start);
  while (queue.keys.length) {
    const n = queue.pop();
    if (n === goal) break;
    if (closed[n]) continue;
    closed[n] = 1;
    const list = links[n];
    for (let i = 0; i < list.length; i += 2) {
      const next = list[i], c = cost[n] + list[i + 1];
      if (c < cost[next]) { cost[next] = c; came[next] = n; queue.push(c + left(next), next); }
    }
  }
  if (cost[goal] === Infinity) throw new Error('no way through');
  const path = [];
  for (let n = goal; n >= 0; n = came[n]) path.push([xs[n], ys[n]]);
  return path.reverse();
}

// ---- which tiles to use ----

const toTile = ([lat, lon], z) => {
  const r = lat * Math.PI / 180;
  return [(lon + 180) / 360 * 2 ** z, (1 - Math.asinh(Math.tan(r)) / Math.PI) / 2 * 2 ** z];
};
const BASE = 14, UNITS = 2 ** BASE * SIZE;  // all positions are in units at this zoom
const toLatLon = ([x, y]) => [Math.atan(Math.sinh(Math.PI * (1 - 2 * y / UNITS))) * 180 / Math.PI, x / UNITS * 360 - 180];
const km = (a, b) => {
  const k = Math.PI / 180, h = Math.sin((b[0] - a[0]) * k / 2) ** 2 + Math.cos(a[0] * k) * Math.cos(b[0] * k) * Math.sin((b[1] - a[1]) * k / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(h));
};

let template;
const kept = new Map();  // tiles already read, for the next leg
async function load(z, x, y) {
  const key = `${z}/${x}/${y}`;
  if (!kept.has(key)) {
    template ??= (await (await fetch(TILES)).json()).tiles[0];
    const r = await fetch(template.replace('{z}', z).replace('{x}', x).replace('{y}', y));
    if (!r.ok && r.status !== 404) throw new Error(`map tile: ${r.status}`);
    kept.set(key, r.ok ? readRoads(new Uint8Array(await r.arrayBuffer())) : []);
  }
  return { x, y, roads: kept.get(key) };
}
async function loadAll(z, wanted) {
  const list = [...new Map(wanted.map(t => [t.join('/'), t])).values()].filter(([x, y]) => x >= 0 && y >= 0 && x < 2 ** z && y < 2 ** z), out = [];
  await Promise.all(Array.from({ length: 8 }, async () => { while (list.length) out.push(await load(z, ...list.pop())); }));
  return out;
}
/** The tiles within `margin` tiles of the straight line. */
function along(a, b, z, margin) {
  const [ax, ay] = toTile(a, z), [bx, by] = toTile(b, z), steps = Math.ceil(Math.hypot(bx - ax, by - ay) * 3) + 1, out = [];
  for (let i = 0; i <= steps; i++) {
    const x = ax + (bx - ax) * i / steps, y = ay + (by - ay) * i / steps;
    for (let tx = Math.floor(x - margin); tx <= x + margin; tx++) for (let ty = Math.floor(y - margin); ty <= y + margin; ty++) out.push([tx, ty]);
  }
  return out;
}

async function leg(a, b, mode) {
  const distance = km(a, b), top = mode === 'drive' ? 105 : mode === 'bike' ? 16 : 5;
  const spot = p => toTile(p, BASE).map(v => v * SIZE);
  let net;
  if (distance < (mode === 'drive' ? 12 : 25)) net = network(await loadAll(14, along(a, b, 14, 1.2)), mode);
  else if (mode !== 'drive') throw new Error('too far to work out here');
  else if (distance < 60) net = network(await loadAll(12, along(a, b, 12, 1)), mode, 4);
  else if (distance < 900) {
    const z = distance < 250 ? 10 : distance < 500 ? 9 : 8, f = 2 ** (12 - z);
    const areas = [a, b].map(p => { const [x, y] = toTile(p, 12).map(Math.floor); return [x - 1, y - 1, x + 2, y + 2]; });
    const [far, ...near] = await Promise.all([
      loadAll(z, along(a, b, z, .6)),
      ...areas.map(([l, t, r, b]) => loadAll(12, Array.from({ length: 9 }, (_, i) => [l + i % 3, t + Math.floor(i / 3)]))),
    ]);
    net = network(far, mode, 2 ** (BASE - z), areas.map(area => area.map(v => v / f)));
    areas.forEach((area, i) => join(net, network(near[i], mode, 4), area.map(v => v * 4 * SIZE), 60 * f));
  } else throw new Error('too far to work out here');
  const path = fastest(net, mainland(net), spot(a), spot(b), top);
  return path.map(p => toLatLon(p).map(v => +v.toFixed(6)));
}

async function route(stops, mode) {
  const points = [];
  for (let i = 1; i < stops.length; i++) points.push(...await leg(stops[i - 1], stops[i], mode));
  return points;
}

if (typeof WorkerGlobalScope !== 'undefined') {
  onmessage = async ({ data }) => {
    try { postMessage({ points: await route(data.stops, data.mode) }); }
    catch (e) { postMessage({ error: e.message }); }
  };
}
