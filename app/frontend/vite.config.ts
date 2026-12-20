// @ts-expect-error Node's own module: this project has no Node type definitions (only this build file needs them)
import { createHash } from "node:crypto";
// @ts-expect-error (the same)
import { readdirSync, readFileSync } from "node:fs";
// @ts-expect-error (the same)
import { brotliCompress } from "node:zlib";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

/** VERSION of the backend this site is built with (the Dockerfile copies version.py beside the frontend for this);
 *  "" when the file is not there: the pages then never compare versions (api.ts, site updates). */
function appVersion(): string {
  try {
    return /^VERSION = "([^"]+)"/m.exec(readFileSync(new URL("../backend/version.py", import.meta.url), "utf8"))?.[1] ?? "";
  } catch {
    return "";
  }
}

/** Lists every page's files in index.html (a JSON data block: the Content-Security-Policy allows no inline script),
 *  so public/early.js can ask for the opened page's file while the main script is still downloading. early.js itself gets a
 *  version in its address, so browsers keep it for good like the main script. Until 2026-12-19 they kept it 4 hours: for a
 *  visitor who came back later it arrived after the main script had started, too late to save any time. */
function pageFiles() {
  return {
    name: "page-files",
    transformIndexHtml: {
      order: "post" as const,
      handler(html: string, ctx: { bundle?: Record<string, { type: string; name?: string; isDynamicEntry?: boolean; fileName: string; imports?: string[] }> }) {
        const bundle = ctx.bundle;
        if (!bundle) return html; // the dev server: pages are not separate files there
        // a file with everything it imports, and what those import: one file left out (useFullscreen, behind
        // AchievementsView) kept the player and Challenges pages waiting for one more round trip (2026-12-20)
        const withImports = (file: string, found = new Set<string>()) => {
          if (!found.has(file)) {
            found.add(file);
            bundle[file]?.imports?.forEach((f) => withImports(f, found));
          }
          return found;
        };
        const main = new Set<string>();
        for (const c of Object.values(bundle)) if (c.type === "chunk" && !c.isDynamicEntry && html.includes(c.fileName)) withImports(c.fileName, main);
        const pages: Record<string, string[]> = {};
        for (const c of Object.values(bundle)) {
          if (c.type !== "chunk" || !c.isDynamicEntry || !c.name?.endsWith("Page")) continue;
          pages[c.name] = [...withImports(c.fileName)].filter((f) => !main.has(f)).map((f) => `/${f}`);
        }
        // before early.js in the page, so that script (async: it must not wait for the stylesheet) always finds it
        const block = `<script type="application/json" id="page-files">${JSON.stringify(pages)}</script>`;
        const tag = "<script async src=\"/early.js\">";
        const early = html.indexOf(tag);
        const version = createHash("sha256").update(readFileSync(new URL("public/early.js", import.meta.url))).digest("hex").slice(0, 10);
        return early < 0 ? html.replace("</head>", `  ${block}
  </head>`) : `${html.slice(0, early)}${block}
    ${tag.replace(".js", `.js?v=${version}`)}${html.slice(early + tag.length)}`;
      },
    },
  };
}

/** A brotli copy beside each 3D map model (surge.glb.br: 361 KB, with gzip 643 KB), sent by main.py to browsers that take it.
 *  Made here: it takes seconds (3.6 s for all of them, side by side), and Cloudflare does not compress this kind of file. */
function packModels() {
  return {
    name: "pack-models",
    apply: "build" as const,
    async generateBundle(this: { emitFile: (file: { type: "asset"; fileName: string; source: Uint8Array }) => void }) {
      const folder = new URL("public/maps3d/", import.meta.url);
      const models = (readdirSync(folder) as string[]).filter((name) => name.endsWith(".glb"));
      await Promise.all(models.map((name) => new Promise<void>((done, fail) => {
        brotliCompress(readFileSync(new URL(name, folder)), (error: Error | null, source: Uint8Array) => {
          if (error) return fail(error);
          this.emitFile({ type: "asset", fileName: `maps3d/${name}.br`, source });
          done();
        });
      })));
    },
  };
}

export default defineConfig({
  plugins: [react(), pageFiles(), packModels()],
  // answers saved in the browser (sessionStorage, api.ts) belong to one build: a new version never reads old ones
  define: { __BUILD_ID__: JSON.stringify(Date.now().toString(36)), __APP_VERSION__: JSON.stringify(appVersion()) },
  // the 3D playback chunk (three.js, ~620 kB) is loaded only when someone opens the 3D view
  build: { chunkSizeWarningLimit: 700 },
  server: {
    port: 5173,
    proxy: { "/api": "http://127.0.0.1:8000", "/achievements/custom": "http://127.0.0.1:8000" },
  },
});
