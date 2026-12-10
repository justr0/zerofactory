import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));

// Desktop Plugin SDK host build: one minified ES module at desktop/plugin.js,
// loaded uncompiled by the Hermes Desktop runtime loader. `react`,
// `react/jsx-runtime` and `@hermes/plugin-sdk` stay external — the loader
// rewrites them onto the host's live modules (globalThis.__HERMES_REACT__ /
// __HERMES_PLUGIN_SDK__) — and `sdk.js` is mapped to the Desktop SDK module
// whose fetchJSON is bound to ctx.rest inside register(ctx). The legacy and
// standalone hosts keep their own entry, alias and IIFE output.
export default defineConfig({
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  plugins: [react({ jsxRuntime: 'classic' })],
  resolve: {
    alias: [
      {
        // Every sdk.js import in the graph is relative and resolves to
        // dashboard/src/sdk.js, which captures window.__HERMES_PLUGIN_SDK__
        // during module evaluation. On Desktop that global is the plugin SDK
        // namespace, so bind fetchJSON/utils through desktop-sdk.js instead.
        find: /^\.\.?(?:\/[^/]+)*\/sdk\.js$/,
        replacement: path.resolve(root, 'dashboard/src/desktop-sdk.js'),
      },
    ],
  },
  build: {
    outDir: path.resolve(root, 'desktop'),
    emptyOutDir: true,
    lib: {
      entry: path.resolve(root, 'dashboard/src/desktop.jsx'),
      formats: ['es'],
      fileName: () => 'plugin.js',
    },
    rollupOptions: {
      external: ['react', 'react/jsx-runtime', 'react/jsx-dev-runtime', '@hermes/plugin-sdk'],
      output: {
        // Single file for the runtime loader (inlineDynamicImports is the
        // deprecated spelling of this option in Vite 8).
        codeSplitting: false,
        // Vite's lib-ESM default keeps whitespace and region comments
        // (minify resolves to {compress, mangle, codegen: false}); the disk
        // plugin ships as one minified file, so minify fully and drop the
        // annotation comments.
        minify: true,
        comments: false,
      },
    },
    minify: true,
  },
});
