// The 3D map, shared by the app (index.html) and the website. Needs maplibre-gl and an element with the id "map".

// Basemap: OpenFreeMap's 3D style in Apple-like colors, following system light/dark.
const STYLE = 'https://tiles.openfreemap.org/styles/liberty';
const CITY = 11, CLOSE = 15.3;  // zoom levels
const darkMQ = matchMedia('(prefers-color-scheme: dark)');
const PALETTES = {
  dark: {
    land: '#2a3140', resid: '#2d3545', area: '#333b4d', water: '#16264d', park: '#23443c', path: '#465066',
    bldg: '#414d64', tall: '#7686a5', minor: '#55617b', major: '#6f7c98', roadCase: '#232937', hwy: '#8a7d62', hwyCase: '#232937',
    rail: '#46506a', boundary: '#6b7390', text: '#eef1f8', soft: '#aeb8ce', waterText: '#7f9be6',
    halo: 'rgba(24,29,40,.9)', shade: .38, space: '#0d1118', glow: '#33507e',
  },
  light: {
    land: '#f5f3ee', resid: '#f1eee8', area: '#ece8e0', water: '#a3d0f5', park: '#cde8bb', path: '#e4dfd5',
    bldg: '#ebe7df', tall: '#fbf9f5', minor: '#ffffff', major: '#ffffff', roadCase: '#d9d3c8', hwy: '#ffd98e', hwyCase: '#e6b866',
    rail: '#c9c4ba', boundary: '#b3b0aa', text: '#333336', soft: '#6e6e73', waterText: '#3f78c2',
    halo: 'rgba(255,255,255,.9)', shade: .28, space: '#dfe6ee', glow: '#ffffff',
  },
};
// Most places in the data are bus stops, benches and bins, so list what's worth showing.
const LANDMARKS = ['attraction', 'museum', 'stadium', 'castle', 'zoo', 'theme_park', 'monument', 'aquarium', 'university', 'station'];
const PLACES = ['restaurant', 'cafe', 'bar', 'hotel', 'supermarket', 'mall', 'cinema', 'theatre', 'library', 'college', 'hospital', 'townhall'];

function recolor(style) {
  const P = PALETTES[darkMQ.matches ? 'dark' : 'light'];
  const paintFor = ({ id, type }) => {
    if (type === 'background') return { 'background-color': P.land };
    if (type === 'fill-extrusion') return {
      // Taller is lighter, so a skyline doesn't melt into one gray block.
      'fill-extrusion-color': ['interpolate', ['linear'], ['get', 'render_height'], 0, P.bldg, 250, P.tall], 'fill-extrusion-opacity': 1,
    };
    if (type === 'symbol') return {
      'text-color': /water/.test(id) ? P.waterText : /^poi|airport|highway-name/.test(id) ? P.soft : P.text, 'text-halo-color': P.halo,
    };
    if (type === 'fill') return {
      'fill-color': id === 'water' ? P.water : id === 'building' ? P.bldg : id === 'landuse_residential' ? P.resid
        : /park|grass|wood|wetland|pitch|track|cemetery/.test(id) ? P.park : P.area,
    };
    return {
      'line-color': /waterway/.test(id) ? P.water : id === 'park_outline' ? P.park : /boundary/.test(id) ? P.boundary : /rail/.test(id) ? P.rail
        : /casing/.test(id) ? (/motorway/.test(id) ? P.hwyCase : P.roadCase) : /motorway/.test(id) ? P.hwy
        : /path|pedestrian|service/.test(id) ? P.path : /trunk|primary|secondary|link/.test(id) ? P.major : P.minor,
    };
  };
  const poi = style.layers.find(l => l.id === 'poi_r1');
  const places = (id, minzoom, subclasses) => ({
    ...poi, id, minzoom, filter: ['match', ['get', 'subclass'], subclasses, true, false],
    layout: { ...poi.layout, 'symbol-sort-key': ['get', 'rank'] },
  });
  const layers = style.layers
    .filter(l => l.type !== 'raster' && l.id !== 'road_area_pattern' && !/^poi|one_way|shield/.test(l.id))
    .flatMap(l => poi && l.id === 'highway-name-path' ? [places('poi_small', 16, PLACES), places('poi_big', 13, LANDMARKS), l] : [l])
    // Areas keep nothing of their own: some are drawn with a bright picture pattern that ignores colors.
    .map(l => ({ ...l, paint: { ...(l.type === 'fill' ? {} : l.paint), ...paintFor(l) } }));
  return {
    ...style, layers,
    projection: { type: 'globe' },
    light: { anchor: 'map', position: [1.3, 215, 35], color: '#fff', intensity: P.shade },
    sky: { 'sky-color': P.space, 'horizon-color': P.glow, 'fog-color': P.land, 'fog-ground-blend': .8, 'atmosphere-blend': ['interpolate', ['linear'], ['zoom'], 0, .2, 6, 0] },
  };
}

// If the vector map can't load (blocked or down), use Esri's muted gray picture tiles.
function useFallbackMap() {
  const shade = darkMQ.matches ? 'Dark' : 'Light';
  const esri = name => ({
    type: 'raster', tileSize: 256, maxzoom: 16, attribution: 'Esri, HERE, Garmin, &copy; OpenStreetMap contributors',
    tiles: [`https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_${shade}_Gray_${name}/MapServer/tile/{z}/{y}/{x}`],
  });
  map.setStyle({
    version: 8, sources: { base: esri('Base'), names: esri('Reference') },
    layers: ['base', 'names'].map(id => ({ id, type: 'raster', source: id })),
  });
}
let map;
/** Throws if this browser can't use the graphics card. */
function startMap(options) {
  map = new maplibregl.Map({ container: 'map', maxZoom: 18.5, maxPitch: 70, attributionControl: { compact: false }, ...options });
  map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), 'bottom-right');
  let mapWorks = false, fallback = false;
  const loadStyle = () => fallback ? useFallbackMap() : map.setStyle(STYLE, { diff: false, transformStyle: (_, next) => recolor(next) });
  loadStyle();
  darkMQ.addEventListener('change', loadStyle);
  // Only a real map tile arriving counts as working; "idle" also fires when every one of them failed.
  map.on('data', e => { if (e.sourceId === 'openmaptiles' && e.tile) mapWorks = true; });
  map.on('error', e => console.warn('hidemyiphone map:', e.error?.message));
  setTimeout(() => {
    if (mapWorks) return;
    console.warn('hidemyiphone: vector map did not load, using the gray fallback map');
    fallback = true;
    loadStyle();
  }, 12000);
}

const tilt = zoom => zoom > 14 ? 50 : 0;
const jumpTo = (lat, lon, zoom) => map.jumpTo({ center: [lon, lat], zoom, pitch: tilt(zoom) });
const flyTo = (lat, lon, zoom) => map.flyTo({ center: [lon, lat], zoom, pitch: tilt(zoom), duration: 2000 });
