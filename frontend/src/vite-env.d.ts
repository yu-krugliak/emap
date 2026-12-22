/// <reference types="vite/client" />

interface ImportMetaEnv {
  // Tile URL template for the basemap (defaults to standard OpenStreetMap tiles)
  readonly VITE_TILE_URL?: string;
  // HTML attribution string shown for the tile layer
  readonly VITE_TILE_ATTRIBUTION?: string;
  // Set to "false" if your tiles are already dark; otherwise we darken them via CSS filters
  readonly VITE_TILE_DARKEN?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
