import L from "leaflet";
import { useCallback, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { MapContainer, Pane, TileLayer, useMap } from "react-leaflet";
import type { AlertState, EmapEvent, Regions } from "../../api/types";
import { regionName } from "../../geo/regions";
import { useIsMobile, useLatest } from "../../hooks";
import { isFresh } from "../../geo/time";
import {
  arrowHead,
  geometryBounds,
  isRay,
  markerPosition,
  visualGeometry,
  type LonLat,
} from "../../geo/vectors";
import { MAP_COLORS } from "../../theme/map";
import { arrowHtml, markerHtml } from "./markers";

// Defaults to standard OSM tiles darkened via CSS. To use an already-dark tile provider,
// set VITE_TILE_URL and VITE_TILE_DARKEN=false.
const TILE_URL = import.meta.env.VITE_TILE_URL || "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const TILE_ATTRIBUTION =
  import.meta.env.VITE_TILE_ATTRIBUTION ||
  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
const TILE_DARKEN = import.meta.env.VITE_TILE_DARKEN !== "false";

export const UKRAINE_BOUNDS: L.LatLngBoundsExpression = [
  [44.2, 22.1],
  [52.4, 40.3],
];
const MAX_BOUNDS: L.LatLngBoundsExpression = [
  [40.5, 14.0],
  [56.5, 48.0],
];

// Explicit pane stacking: oblasts < event polygons < vectors < markers < selection halo
const PANES = [
  { name: "regions", zIndex: 410 },
  { name: "eventAreas", zIndex: 420 },
  { name: "vectors", zIndex: 430 },
  { name: "eventMarkers", zIndex: 640 },
  { name: "halo", zIndex: 650 },
] as const;

const ll = ([lon, lat]: LonLat): L.LatLngTuple => [lat, lon];

export interface MapFocus {
  bounds: [[number, number], [number, number]];
  nonce: number;
}

export interface MapViewProps {
  events: EmapEvent[];
  regions: Regions | undefined;
  alertStates: Map<string, AlertState>;
  selectedOblast: string | null;
  selectedEventId: number | null;
  focus: MapFocus | null;
  padding: { topLeft: [number, number]; bottomRight: [number, number] };
  colorOf: (category: string) => string;
  iconOf: (category: string) => string;
  labelOf: (e: EmapEvent) => string;
  // True in live mode so newly arrived events pulse once; disabled when viewing history
  live: boolean;
  onSelectRegion: (code: string) => void;
  onSelectEvent: (id: number) => void;
}

export function MapView(props: MapViewProps) {
  const { t } = useTranslation();
  // Mobile uses pinch-to-zoom, and the zoom +/- buttons would get buried behind the bottom sheet anyway
  const isMobile = useIsMobile();
  return (
    <MapContainer
      bounds={UKRAINE_BOUNDS}
      maxBounds={MAX_BOUNDS}
      minZoom={5}
      maxZoom={13}
      zoomControl={false}
      worldCopyJump={false}
      className="map"
      attributionControl
      aria-label={t("map.label")}
    >
      <TileLayer
        url={TILE_URL}
        attribution={TILE_ATTRIBUTION}
        className={TILE_DARKEN ? "tiles-darkened" : ""}
      />
      {PANES.map((p) => (
        <Pane key={p.name} name={p.name} style={{ zIndex: p.zIndex }} />
      ))}
      {!isMobile && <ZoomControl />}
      <RegionsLayer {...props} />
      <EventsLayer {...props} />
      <Fitter {...props} />
    </MapContainer>
  );
}

function ZoomControl() {
  const map = useMap();
  useEffect(() => {
    const control = L.control.zoom({ position: "bottomright" });
    control.addTo(map);
    return () => {
      control.remove();
    };
  }, [map]);
  return null;
}

// Renders oblast boundaries: red fill on full air alert, stripes on partial, highlighted border when selected
function RegionsLayer({ regions, alertStates, selectedOblast, onSelectRegion }: MapViewProps) {
  const map = useMap();
  const { i18n } = useTranslation();
  const layerRef = useRef<L.GeoJSON | null>(null);
  const hoverRef = useRef<string | null>(null);
  const selectRef = useLatest(onSelectRegion);
  const stateRef = useLatest({ alertStates, selectedOblast });

  const styleFor = useCallback(
    (code: string): L.PathOptions => {
      const { alertStates: alerts, selectedOblast: selected } = stateRef.current;
      const alert = alerts.get(code) ?? "none";
      const style: L.PathOptions = {
        color: MAP_COLORS.regionStroke,
        weight: 1,
        opacity: 0.9,
        fillColor: "#000000",
        fillOpacity: 0,
        dashArray: undefined,
      };
      if (alert === "active") {
        Object.assign(style, {
          fillColor: MAP_COLORS.alertFill,
          fillOpacity: 0.2,
          color: MAP_COLORS.alertStroke,
        });
      } else if (alert === "partial") {
        Object.assign(style, { color: MAP_COLORS.alertStroke, dashArray: "4 4" });
      }
      if (hoverRef.current === code) {
        Object.assign(style, { color: MAP_COLORS.regionHover, weight: 2 });
      }
      if (selected === code) {
        Object.assign(style, { color: MAP_COLORS.selected, weight: 2.5, dashArray: undefined });
      }
      return style;
    },
    [stateRef],
  );

  const restyle = useCallback(() => {
    layerRef.current?.eachLayer((layer) => {
      const code = regionCode(layer);
      if (!(layer instanceof L.Path) || !code) {
        return;
      }
      layer.setStyle(styleFor(code));
      const partial = (stateRef.current.alertStates.get(code) ?? "none") === "partial";
      layer.getElement()?.classList.toggle("region--partial", partial);
    });
  }, [styleFor, stateRef]);

  useEffect(() => {
    if (!regions) {
      return;
    }
    const renderer = L.svg({ pane: "regions" });
    // Leaflet forwards `renderer` to child paths at runtime, even though @types/leaflet doesn't list it
    const options: L.GeoJSONOptions & { renderer: L.Renderer } = {
      pane: "regions",
      renderer,
      style: (f) => styleFor((f?.properties as { code: string }).code),
      onEachFeature: (feature, l) => {
        const code = (feature.properties as { code: string }).code;
        if (l instanceof L.Path) {
          l.options.className = "region";
        }
        l.on({
          mouseover: () => {
            hoverRef.current = code;
            restyle();
          },
          mouseout: () => {
            hoverRef.current = null;
            restyle();
          },
          click: () => {
            selectRef.current(code);
          },
        });
      },
    };
    const layer = L.geoJSON(regions as unknown as GeoJSON.FeatureCollection, options);
    layer.addTo(map);
    layerRef.current = layer;
    restyle();
    return () => {
      layer.remove();
      layerRef.current = null;
    };
  }, [map, regions, styleFor, restyle, selectRef]);

  useEffect(() => {
    restyle();
  }, [restyle, alertStates, selectedOblast]);

  useEffect(() => {
    layerRef.current?.eachLayer((layer) => {
      const code = regionCode(layer);
      if (code) {
        const name = featureProps(layer)?.name;
        layer.unbindTooltip();
        layer.bindTooltip(regionName(code, i18n.language, name), {
          sticky: true,
          direction: "top",
          className: "region-tooltip",
        });
      }
    });
  }, [regions, i18n.language]);

  return null;
}

type RegionFeatureProps = { code?: string; name?: string } | null;

// Pulls the GeoJSON properties that L.geoJSON attaches onto each child layer
function featureProps(layer: L.Layer): RegionFeatureProps {
  const feature = (layer as { feature?: GeoJSON.Feature<GeoJSON.Geometry, RegionFeatureProps> })
    .feature;
  return feature?.properties ?? null;
}

function regionCode(layer: L.Layer): string | null {
  return featureProps(layer)?.code ?? null;
}

interface Rendered {
  signature: string;
  layers: L.Layer[];
}

// Diffs and renders event polygons, vector lines + arrowheads, markers, and the selection halo by event ID
function EventsLayer({
  events,
  selectedEventId,
  colorOf,
  iconOf,
  labelOf,
  live,
  onSelectEvent,
}: MapViewProps) {
  const map = useMap();
  const renderedRef = useRef(new Map<number, Rendered>());
  const everSeenRef = useRef(new Set<number>());
  const selectRef = useLatest(onSelectEvent);

  useEffect(() => {
    const rendered = renderedRef.current;
    const keep = new Set<number>();
    for (const e of events) {
      keep.add(e.id);
      const selected = e.id === selectedEventId;
      const signature = [
        e.updatedAt,
        e.trust,
        e.lastSeenAt,
        e.expiresAt,
        selected,
        colorOf(e.category),
        labelOf(e),
      ].join("|");
      const existing = rendered.get(e.id);
      if (existing?.signature === signature) {
        continue;
      }
      existing?.layers.forEach((l) => l.remove());
      const firstSighting = !everSeenRef.current.has(e.id);
      everSeenRef.current.add(e.id);
      const layers = buildEventLayers(e, {
        color: colorOf(e.category),
        icon: iconOf(e.category),
        label: labelOf(e),
        selected,
        // Only pulse the very first time we see a fresh event, not on subsequent updates
        fresh: live && firstSighting && isFresh(e.startedAt),
        onSelect: () => {
          selectRef.current(e.id);
        },
      });
      layers.forEach((l) => l.addTo(map));
      rendered.set(e.id, { signature, layers });
    }
    for (const [id, r] of rendered) {
      if (!keep.has(id)) {
        r.layers.forEach((l) => l.remove());
        rendered.delete(id);
      }
    }
  }, [map, events, selectedEventId, colorOf, iconOf, labelOf, live, selectRef]);

  useEffect(() => {
    const rendered = renderedRef.current;
    return () => {
      rendered.forEach((r) => {
        r.layers.forEach((l) => {
          l.remove();
        });
      });
      rendered.clear();
    };
  }, []);

  return null;
}

interface BuildOptions {
  color: string;
  icon: string;
  label: string;
  selected: boolean;
  fresh: boolean;
  onSelect: () => void;
}

export function buildEventLayers(e: EmapEvent, o: BuildOptions): L.Layer[] {
  const layers: L.Layer[] = [];
  const geom = visualGeometry(e);
  const dashed = !e.isOfficial;

  if (geom && (geom.type === "Polygon" || geom.type === "MultiPolygon")) {
    const area = L.geoJSON(geom as GeoJSON.Geometry, {
      pane: "eventAreas",
      style: {
        color: o.color,
        weight: 1.5,
        opacity: 0.9,
        fillColor: o.color,
        fillOpacity: 0.14,
        dashArray: dashed ? "6 5" : undefined,
      },
    });
    area.on("click", o.onSelect);
    layers.push(area);
  }

  if (geom && (geom.type === "LineString" || geom.type === "MultiLineString")) {
    const ray = isRay(e);
    const line = L.geoJSON(geom as GeoJSON.Geometry, {
      pane: "vectors",
      style: {
        color: o.color,
        weight: 3,
        opacity: dashed ? 0.7 : 0.95,
        dashArray: ray ? "9 7" : undefined,
        lineCap: "round",
      },
    });
    line.on("click", o.onSelect);
    layers.push(line);
    const lines = geom.type === "LineString" ? [geom.coordinates] : geom.coordinates;
    for (const coords of lines) {
      const head = arrowHead(coords);
      if (head) {
        layers.push(
          L.marker(ll(head.at), {
            pane: "vectors",
            interactive: false,
            keyboard: false,
            icon: L.divIcon({
              className: "ev-arrow-icon",
              html: arrowHtml(o.color, head.bearing),
              iconSize: [14, 14],
              iconAnchor: [7, 7],
            }),
          }),
        );
      }
    }
  }

  const pos = isRay(e) && e.geometry?.type === "Point" ? e.geometry.coordinates : markerPosition(e);
  if (pos) {
    const marker = L.marker(ll(pos), {
      pane: "eventMarkers",
      keyboard: true,
      title: o.label,
      alt: o.label,
      riseOnHover: true,
      icon: L.divIcon({
        className: "ev-icon",
        html: markerHtml({
          color: o.color,
          icon: o.icon,
          official: e.isOfficial,
          trust: e.trust,
          impact: e.impact,
          fresh: o.fresh,
          selected: o.selected,
        }),
        iconSize: [30, 30],
        iconAnchor: [15, 15],
      }),
    });
    marker.on("click", o.onSelect);
    layers.push(marker);
    if (o.selected) {
      layers.push(
        L.circleMarker(ll(pos), {
          pane: "halo",
          radius: 24,
          color: MAP_COLORS.halo,
          weight: 2,
          fill: false,
          dashArray: "3 5",
          interactive: false,
        }),
      );
    }
  }
  return layers;
}

// Pans/zooms the map whenever the selected oblast changes or a specific focus target is requested
function Fitter({ regions, selectedOblast, focus, padding }: MapViewProps) {
  const map = useMap();
  const paddingRef = useLatest(padding);

  useEffect(() => {
    const opts: L.FitBoundsOptions = {
      paddingTopLeft: paddingRef.current.topLeft,
      paddingBottomRight: paddingRef.current.bottomRight,
      maxZoom: 9,
    };
    if (!selectedOblast) {
      map.fitBounds(UKRAINE_BOUNDS, opts);
      return;
    }
    const feature = regions?.features.find((f) => f.properties.code === selectedOblast);
    const bounds = feature ? geometryBounds(feature.geometry) : null;
    if (bounds) {
      map.fitBounds(bounds, opts);
    }
  }, [map, regions, selectedOblast, paddingRef]);

  useEffect(() => {
    if (!focus) {
      return;
    }
    map.fitBounds(focus.bounds, {
      paddingTopLeft: paddingRef.current.topLeft,
      paddingBottomRight: paddingRef.current.bottomRight,
      maxZoom: 10,
    });
  }, [map, focus, paddingRef]);

  return null;
}
