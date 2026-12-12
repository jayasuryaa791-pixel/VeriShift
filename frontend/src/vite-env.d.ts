/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Base URL of the VeriShift API. Default "/api" (same origin; proxied by the Vite dev server). */
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
