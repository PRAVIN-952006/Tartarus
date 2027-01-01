import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

const rootDir = path.dirname(fileURLToPath(import.meta.url));
const tokensPath = path.join(rootDir, 'src/styles/tokens.css');
const markSimplePath = path.join(rootDir, 'src/assets/brand/mark-simple.svg');

function readThemePalette(css, selectorPattern, label) {
  const blockMatch = css.match(selectorPattern);
  if (!blockMatch) {
    throw new Error(`Missing ${label} theme block in tokens.css`);
  }
  const block = blockMatch[1];
  const paper = block.match(/--paper:\s*([^;]+);/)?.[1]?.trim();
  const crimson = block.match(/--crimson:\s*([^;]+);/)?.[1]?.trim();
  if (!paper || !crimson) {
    throw new Error(`Missing --paper or --crimson in ${label} block of tokens.css`);
  }
  return { paper, crimson };
}

function buildFaviconSvg() {
  const tokensCss = fs.readFileSync(tokensPath, 'utf8');
  const markSvg = fs.readFileSync(markSimplePath, 'utf8');
  const light = readThemePalette(tokensCss, /:root,\s*\.light\s*\{([\s\S]*?)\}/, 'light');
  const dark = readThemePalette(tokensCss, /\.dark\s*\{([\s\S]*?)\}/, 'dark');

  const viewBox = markSvg.match(/viewBox="([^"]+)"/)?.[1] || '0 0 64 64';
  const [vbX = '0', vbY = '0', vbW = '64', vbH = '64'] = viewBox.split(/\s+/);
  const inner = markSvg
    .replace(/^[\s\S]*?<svg[^>]*>/, '')
    .replace(/<\/svg>\s*$/, '')
    .trim();

  return [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}" fill="none">`,
    '  <style>',
    `    .bg { fill: ${light.paper}; }`,
    `    .mark { color: ${light.crimson}; }`,
    '    @media (prefers-color-scheme: dark) {',
    `      .bg { fill: ${dark.paper}; }`,
    `      .mark { color: ${dark.crimson}; }`,
    '    }',
    '  </style>',
    `  <rect class="bg" x="${vbX}" y="${vbY}" width="${vbW}" height="${vbH}" />`,
    '  <g class="mark">',
    `    ${inner}`,
    '  </g>',
    '</svg>',
    '',
  ].join('\n');
}

function faviconFromTokens() {
  return {
    name: 'favicon-from-tokens',
    configureServer(server) {
      server.middlewares.use('/favicon.svg', (_req, res) => {
        res.setHeader('Content-Type', 'image/svg+xml; charset=utf-8');
        res.end(buildFaviconSvg());
      });
    },
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'favicon.svg',
        source: buildFaviconSvg(),
      });
    },
  };
}

const apiProxyTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000';

export default defineConfig({
  plugins: [react(), tailwindcss(), faviconFromTokens()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy: {
      '/api': {
        target: apiProxyTarget,
        changeOrigin: true,
        // Replace caller-supplied headers before the proxy builds its request.
        bypass(req) {
          req.headers['x-forwarded-for'] = req.socket.remoteAddress;
          req.headers['x-forwarded-proto'] = req.socket.encrypted ? 'https' : 'http';
        },
      },
    },
  },
});
