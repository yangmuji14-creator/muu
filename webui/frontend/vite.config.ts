import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

const BACKEND = 'http://127.0.0.1:8000';

const MARKDOWN_PACKAGES = [
  'react-markdown',
  'remark-',
  'rehype-',
  'unified',
  'micromark',
  'mdast-',
  'hast-',
  'unist-',
  'vfile',
  'property-information',
  'comma-separated-tokens',
  'space-separated-tokens',
  'decode-named-character-reference',
  'character-entities',
  'ccount',
  'escape-string-regexp',
  'markdown-table',
  'zwitch',
  'longest-streak',
  'devlop',
  'trim-lines',
  'bail',
  'is-plain-obj',
  'trough',
  'html-url-attributes',
];

function getManualChunk(id: string): string | undefined {
  if (!id.includes('node_modules')) return undefined;
  const normalized = id.replace(/\\/g, '/');

  if (
    normalized.includes('/node_modules/react/') ||
    normalized.includes('/node_modules/react-dom/') ||
    normalized.includes('/node_modules/scheduler/')
  ) {
    return 'react-vendor';
  }

  if (
    normalized.includes('/node_modules/motion/') ||
    normalized.includes('/node_modules/motion-dom/') ||
    normalized.includes('/node_modules/motion-utils/') ||
    normalized.includes('/node_modules/framer-motion/')
  ) {
    return 'motion-vendor';
  }

  if (normalized.includes('/node_modules/@phosphor-icons/')) {
    return 'icons-vendor';
  }

  if (normalized.includes('/node_modules/@radix-ui/')) {
    return 'radix-vendor';
  }

  for (const pkg of MARKDOWN_PACKAGES) {
    if (normalized.includes(`/node_modules/${pkg}`)) {
      return 'markdown-vendor';
    }
  }

  return undefined;
}

export default defineConfig({
  base: '/static/',
  plugins: [react(), tailwindcss()],
  build: {
    outDir: '../static',
    emptyOutDir: true,
    assetsDir: 'assets',
    rollupOptions: {
      output: {
        manualChunks: getManualChunk,
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: BACKEND, changeOrigin: true },
      '/avatars': { target: BACKEND, changeOrigin: true },
      '/attachments': { target: BACKEND, changeOrigin: true },
      '/stickers': { target: BACKEND, changeOrigin: true },
    },
  },
});
