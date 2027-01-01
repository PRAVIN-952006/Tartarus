import { parseRateLimit } from '../lib/rateLimit.js';

/**
 * Bit-plane catalogue, backend result normalization, download helper,
 * and opt-in client-side sample plane renderer for BitPlaneViewer.
 */

export const CHANNEL_GROUPS = [
  {
    id: 'r',
    name: 'Red',
    short: 'R',
    dotClass: 'bg-crimson',
    badgeClass: 'text-crimson',
  },
  {
    id: 'g',
    name: 'Green',
    short: 'G',
    dotClass: 'bg-green',
    badgeClass: 'text-green',
  },
  {
    id: 'b',
    name: 'Blue',
    short: 'B',
    dotClass: 'bg-ink',
    badgeClass: 'text-ink',
  },
  {
    id: 'a',
    name: 'Alpha',
    short: 'A',
    dotClass: 'bg-gold',
    badgeClass: 'text-gold',
  },
];

export const BIT_ORDER = [7, 6, 5, 4, 3, 2, 1, 0];

export const REMAP_SPECS = [
  {
    key: 'rgb_lsb',
    label: 'RGB LSB',
    title: 'Combined RGB LSB',
    subtitle: 'Low bits of R, G & B combined',
    filename: 'rgb_lsb.png',
  },
  {
    key: 'remap_0',
    label: 'Remap 1',
    title: 'Colour Remap 1',
    subtitle: 'Seeded 24-bit palette #1',
    filename: 'remap_0.png',
  },
  {
    key: 'remap_1',
    label: 'Remap 2',
    title: 'Colour Remap 2',
    subtitle: 'Seeded 24-bit palette #2',
    filename: 'remap_1.png',
  },
  {
    key: 'remap_2',
    label: 'Remap 3',
    title: 'Colour Remap 3',
    subtitle: 'Seeded 24-bit palette #3',
    filename: 'remap_2.png',
  },
  {
    key: 'remap_3',
    label: 'Remap 4',
    title: 'Colour Remap 4',
    subtitle: 'Seeded 24-bit palette #4',
    filename: 'remap_3.png',
  },
];

function resolveAssetUrl(rawPath, fileBaseUrl) {
  if (!rawPath || typeof rawPath !== 'string') return null;
  const trimmed = rawPath.trim();
  if (!trimmed) return null;
  if (
    trimmed.startsWith('http://') ||
    trimmed.startsWith('https://') ||
    trimmed.startsWith('data:') ||
    trimmed.startsWith('blob:') ||
    trimmed.startsWith('/')
  ) {
    return trimmed;
  }
  const base = (fileBaseUrl || '').replace(/\/+$/, '');
  const cleanPath = trimmed.replace(/^\/+/, '');
  return base ? `${base}/${cleanPath}` : `/${cleanPath}`;
}

export function appendRetryParam(url, retryCount) {
  if (!url || !retryCount || url.startsWith('data:') || url.startsWith('blob:')) {
    return url;
  }
  const separator = url.includes('?') ? '&' : '?';
  return `${url}${separator}retry=${retryCount}`;
}

function extractViewsMap(toolResult, explicitViews) {
  if (explicitViews && typeof explicitViews === 'object') {
    return explicitViews;
  }
  const output = toolResult?.output;
  if (output?.meta?.views && typeof output.meta.views === 'object') {
    return output.meta.views;
  }
  if (output?.views && typeof output.views === 'object') {
    return output.views;
  }
  const fullResFiles = output?.meta?.full_res_files;
  const previewFiles = output?.meta?.preview_files;
  if (Array.isArray(fullResFiles) && fullResFiles.length > 0) {
    const inferred = {};
    const previewByName = {};
    if (Array.isArray(previewFiles)) {
      for (const p of previewFiles) {
        if (typeof p !== 'string') continue;
        const stem = p.split('/').pop()?.replace(/\.[^.]+$/, '');
        if (stem) previewByName[stem] = p;
      }
    }
    for (const f of fullResFiles) {
      if (typeof f !== 'string') continue;
      const stem = f.split('/').pop()?.replace(/\.[^.]+$/, '');
      if (!stem || stem === 'contact_sheet') continue;
      inferred[stem] = { full: f, preview: previewByName[stem] || f };
    }
    if (Object.keys(inferred).length > 0) return inferred;
  }

  if (Array.isArray(toolResult?.files) && toolResult.files.length > 0) {
    const grouped = new Map();
    for (const filePath of toolResult.files) {
      if (typeof filePath !== 'string' || !filePath.endsWith('.png')) continue;
      if (filePath.endsWith('contact_sheet.png')) continue;
      const segments = filePath.split('/').filter(Boolean);
      const baseName = segments[segments.length - 1]?.replace(/\.png$/i, '');
      if (!baseName) continue;
      if (!grouped.has(baseName)) grouped.set(baseName, []);
      grouped.get(baseName).push({ filePath, depth: segments.length });
    }
    const inferred = {};
    for (const [key, candidates] of grouped.entries()) {
      candidates.sort((a, b) => a.depth - b.depth);
      const isPreviewCandidate = (c) => /(?:^|\/)previews?\//i.test(c.filePath) || c.depth > 2;
      const fullCandidates = candidates.filter((c) => !isPreviewCandidate(c));
      const previewCandidates = candidates.filter((c) => isPreviewCandidate(c));

      if (fullCandidates.length > 0) {
        const fullEntry = fullCandidates[0];
        const previewEntry = previewCandidates[0] || fullEntry;
        inferred[key] = { full: fullEntry.filePath, preview: previewEntry.filePath };
      } else if (previewCandidates.length > 0) {
        // Never promote an unverified preview-only path to full resolution.
        inferred[key] = { full: null, preview: previewCandidates[0].filePath };
      }
    }
    if (Object.keys(inferred).length > 0) return inferred;
  }
  return null;
}

/**
 * Build the canonical ordered list of 32 channel bit planes + 5 colour remap/LSB views.
 * Generated sample images are strictly reserved for explicit demoMode === true; real
 * submissions never silently substitute sample planes for missing artifacts.
 */
const ALL_CANONICAL_VIEW_KEYS = [
  ...CHANNEL_GROUPS.flatMap((ch) => BIT_ORDER.map((bit) => `${ch.id}_bit_${bit}`)),
  ...REMAP_SPECS.map((spec) => spec.key),
];

function escapeRegex(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/**
 * Resolve canonical view/stat keys even when worker password redaction replaced
 * a matching substring in dict keys with "[redacted]" (e.g. password "bit" or "0").
 * Uses exact matches first, then deterministic unique 1-to-1 pattern matching.
 */
export function resolveCanonicalMap(rawMap, canonicalKeys = ALL_CANONICAL_VIEW_KEYS) {
  if (!rawMap || typeof rawMap !== 'object') return {};

  const resolved = {};
  const usedRawKeys = new Set();
  const remainingCanonical = [];

  for (const key of canonicalKeys) {
    if (Object.prototype.hasOwnProperty.call(rawMap, key)) {
      resolved[key] = rawMap[key];
      usedRawKeys.add(key);
    } else {
      remainingCanonical.push(key);
    }
  }

  if (remainingCanonical.length === 0) return resolved;

  const redactedEntries = Object.keys(rawMap)
    .filter((k) => !usedRawKeys.has(k) && k.includes('[redacted]'))
    .map((rawKey) => ({
      rawKey,
      pattern: new RegExp(
        `^${rawKey.split('[redacted]').map(escapeRegex).join('.+')}$`,
      ),
    }));

  if (redactedEntries.length === 0) return resolved;

  const canonicalMatchesByRaw = new Map(
    redactedEntries.map((entry) => [
      entry.rawKey,
      remainingCanonical.filter((key) => entry.pattern.test(key)),
    ]),
  );

  for (const key of remainingCanonical) {
    const matches = redactedEntries.filter(({ pattern }) => pattern.test(key));
    if (matches.length === 1) {
      const matchedRawKey = matches[0].rawKey;
      const reverseMatches = canonicalMatchesByRaw.get(matchedRawKey) || [];
      if (reverseMatches.length === 1 && reverseMatches[0] === key) {
        resolved[key] = rawMap[matchedRawKey];
      }
    }
  }

  return resolved;
}

export function buildPlaneCatalog({
  toolResult,
  views,
  submissionId,
  fileBaseUrl,
  demoMode = false,
} = {}) {
  const isSample = Boolean(demoMode);
  const rawViewsMap = isSample ? null : extractViewsMap(toolResult, views);
  const viewsMap = isSample ? null : resolveCanonicalMap(rawViewsMap);
  const meta = isSample ? {} : toolResult?.output?.meta || toolResult?.output || {};
  const onesRatioMap = isSample ? {} : resolveCanonicalMap(meta.plane_ones_ratio);
  const entropyMap = isSample ? {} : resolveCanonicalMap(meta.plane_entropy_bits);
  const baseUrl =
    fileBaseUrl || (submissionId ? `/api/submissions/${encodeURIComponent(submissionId)}/files` : '');

  const items = [];

  for (const ch of CHANNEL_GROUPS) {
    for (const bit of BIT_ORDER) {
      const key = `${ch.id}_bit_${bit}`;
      const entry = viewsMap?.[key];
      const fullRaw = typeof entry === 'string' ? entry : entry?.full;
      const previewRaw = typeof entry === 'string' ? entry : entry?.preview || entry?.full;
      const previewSrc = isSample ? null : resolveAssetUrl(previewRaw, baseUrl);
      const fullSrc = isSample ? null : resolveAssetUrl(fullRaw, baseUrl);
      const hasFullRes = isSample || Boolean(fullSrc);
      const isPreviewOnly = !isSample && !fullSrc && Boolean(previewSrc);
      const bitTag = bit === 7 ? 'MSB' : bit === 0 ? 'LSB' : null;

      items.push({
        key,
        group: ch.id,
        channelName: ch.name,
        channelShort: ch.short,
        bit,
        bitTag,
        label: `${ch.short}${bit}`,
        title: `${ch.name} · Bit ${bit}${bitTag ? ` (${bitTag})` : ''}`,
        subtitle:
          bit === 7 ? 'Most significant bit' : bit === 0 ? 'Least significant bit' : `Bit plane ${bit}`,
        filename: `${key}.png`,
        previewSrc,
        fullSrc,
        hasFullRes,
        isPreviewOnly,
        available: isSample || Boolean(previewSrc || fullSrc),
        onesRatio: typeof onesRatioMap[key] === 'number' ? onesRatioMap[key] : null,
        entropyBits: typeof entropyMap[key] === 'number' ? entropyMap[key] : null,
        isSample,
      });
    }
  }

  for (const spec of REMAP_SPECS) {
    const entry = viewsMap?.[spec.key];
    const fullRaw = typeof entry === 'string' ? entry : entry?.full;
    const previewRaw = typeof entry === 'string' ? entry : entry?.preview || entry?.full;
    const previewSrc = isSample ? null : resolveAssetUrl(previewRaw, baseUrl);
    const fullSrc = isSample ? null : resolveAssetUrl(fullRaw, baseUrl);
    const hasFullRes = isSample || Boolean(fullSrc);
    const isPreviewOnly = !isSample && !fullSrc && Boolean(previewSrc);

    items.push({
      key: spec.key,
      group: 'remap',
      channelName: 'Colour Remap',
      channelShort: 'MAP',
      bit: null,
      bitTag: spec.key === 'rgb_lsb' ? 'LSB' : 'REMAP',
      label: spec.label,
      title: spec.title,
      subtitle: spec.subtitle,
      filename: spec.filename,
      previewSrc,
      fullSrc,
      hasFullRes,
      isPreviewOnly,
      available: isSample || Boolean(previewSrc || fullSrc),
      onesRatio: null,
      entropyBits: null,
      isSample,
    });
  }

  const availableCount = items.filter((item) => item.available).length;

  return {
    items,
    isSample,
    availableCount,
    dimensions: isSample
      ? { width: 224, height: 160 }
      : meta.width && meta.height
        ? { width: meta.width, height: meta.height }
        : null,
    sourceMode: isSample ? 'RGBA' : meta.source_mode || null,
  };
}

// ---------------------------------------------------------------------------
// Lazy client-side sample bit-plane generator (opt-in demo mode only)
// ---------------------------------------------------------------------------

const SAMPLE_W = 224;
const SAMPLE_H = 160;
const PIXEL_FONT = {
  T: ['11111', '00100', '00100', '00100', '00100'],
  A: ['01110', '10001', '11111', '10001', '10001'],
  R: ['11110', '10001', '11110', '10010', '10001'],
  U: ['10001', '10001', '10001', '10001', '01110'],
  S: ['01111', '10000', '01110', '00001', '11110'],
  '{': ['00110', '01000', '11000', '01000', '00110'],
  '}': ['01100', '00010', '00011', '00010', '01100'],
  '0': ['01110', '10011', '10101', '11001', '01110'],
};

let cachedSampleRgba = null;
const sampleDataUrlCache = new Map();

function buildSampleRgba() {
  if (cachedSampleRgba) return cachedSampleRgba;
  const data = new Uint8ClampedArray(SAMPLE_W * SAMPLE_H * 4);
  let seed = 1337;
  const nextRand = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed;
  };

  for (let y = 0; y < SAMPLE_H; y += 1) {
    for (let x = 0; x < SAMPLE_W; x += 1) {
      const idx = (y * SAMPLE_W + x) * 4;
      const nx = x / SAMPLE_W;
      const ny = y / SAMPLE_H;
      const dx = x - SAMPLE_W * 0.5;
      const dy = y - SAMPLE_H * 0.5;
      const dist = Math.hypot(dx, dy);

      let r = Math.round(28 + nx * 175 + Math.sin(dist * 0.14) * 32);
      let g = Math.round(36 + ny * 150 + Math.cos(x * 0.08) * 28);
      let b = Math.round(70 + (1 - nx) * 140 + Math.sin((x + y) * 0.06) * 24);
      let a = dist < 64 ? 255 : 254;

      if (Math.abs(dist - 46) < 4) {
        r = 196;
        g = 36;
        b = 62;
      }

      const noise = nextRand();
      r = Math.max(0, Math.min(255, (r & 0xfc) | (noise & 0x03)));
      g = Math.max(0, Math.min(255, (g & 0xfc) | ((noise >>> 2) & 0x03)));
      b = Math.max(0, Math.min(255, (b & 0xfc) | ((noise >>> 4) & 0x03)));

      r &= 0xfe;

      data[idx] = r;
      data[idx + 1] = g;
      data[idx + 2] = b;
      data[idx + 3] = a;
    }
  }

  const secret = 'TARTARUS{R0}';
  const scale = 3;
  const charW = 6 * scale;
  const startX = Math.floor((SAMPLE_W - secret.length * charW) / 2);
  const startY = Math.floor((SAMPLE_H - 5 * scale) / 2);

  for (let c = 0; c < secret.length; c += 1) {
    const glyph = PIXEL_FONT[secret[c]];
    if (!glyph) continue;
    for (let gy = 0; gy < glyph.length; gy += 1) {
      for (let gx = 0; gx < glyph[gy].length; gx += 1) {
        if (glyph[gy][gx] !== '1') continue;
        for (let sy = 0; sy < scale; sy += 1) {
          for (let sx = 0; sx < scale; sx += 1) {
            const px = startX + c * charW + gx * scale + sx;
            const py = startY + gy * scale + sy;
            if (px >= 0 && px < SAMPLE_W && py >= 0 && py < SAMPLE_H) {
              data[(py * SAMPLE_W + px) * 4] |= 1;
            }
          }
        }
      }
    }
  }

  cachedSampleRgba = data;
  return data;
}

const REMAP_PERMS = [
  [0, 1, 2],
  [1, 2, 0],
  [2, 0, 1],
  [0, 2, 1],
];

function buildRemapLut(seedOffset) {
  const lut = new Uint8Array(256);
  for (let i = 0; i < 256; i += 1) {
    lut[i] = i;
  }
  let state = (0x9e3779b9 ^ (seedOffset * 2654435761)) >>> 0;
  for (let i = 255; i > 0; i -= 1) {
    state = (state * 1664525 + 1013904223) >>> 0;
    const j = state % (i + 1);
    const tmp = lut[i];
    lut[i] = lut[j];
    lut[j] = tmp;
  }
  return lut;
}

/**
 * Lazily generate a crisp PNG data URL for a single sample plane or colour remap.
 * Only used when the user explicitly selects demo mode.
 */
export function renderSamplePlaneDataUrl(key) {
  if (sampleDataUrlCache.has(key)) {
    return sampleDataUrlCache.get(key);
  }
  if (typeof document === 'undefined') return '';

  const src = buildSampleRgba();
  const canvas = document.createElement('canvas');
  canvas.width = SAMPLE_W;
  canvas.height = SAMPLE_H;
  const ctx = canvas.getContext('2d');
  if (!ctx) return '';

  const out = ctx.createImageData(SAMPLE_W, SAMPLE_H);
  const dst = out.data;

  const bitMatch = /^([rgba])_bit_([0-7])$/.exec(key);
  if (bitMatch) {
    const chIndex = { r: 0, g: 1, b: 2, a: 3 }[bitMatch[1]];
    const bit = Number(bitMatch[2]);
    for (let i = 0; i < src.length; i += 4) {
      const val = ((src[i + chIndex] >> bit) & 1) * 255;
      dst[i] = val;
      dst[i + 1] = val;
      dst[i + 2] = val;
      dst[i + 3] = 255;
    }
  } else if (key === 'rgb_lsb') {
    for (let i = 0; i < src.length; i += 4) {
      dst[i] = (src[i] & 1) * 255;
      dst[i + 1] = (src[i + 1] & 1) * 255;
      dst[i + 2] = (src[i + 2] & 1) * 255;
      dst[i + 3] = 255;
    }
  } else if (key.startsWith('remap_')) {
    const remapIdx = Number(key.split('_')[1]) || 0;
    const lutR = buildRemapLut(101 + remapIdx * 31);
    const lutG = buildRemapLut(202 + remapIdx * 47);
    const lutB = buildRemapLut(303 + remapIdx * 61);
    const perm = REMAP_PERMS[remapIdx % REMAP_PERMS.length];
    for (let i = 0; i < src.length; i += 4) {
      const mapped = [lutR[src[i]], lutG[src[i + 1]], lutB[src[i + 2]]];
      dst[i] = mapped[perm[0]];
      dst[i + 1] = mapped[perm[1]];
      dst[i + 2] = mapped[perm[2]];
      dst[i + 3] = 255;
    }
  }

  ctx.putImageData(out, 0, 0);
  const url = canvas.toDataURL('image/png');
  sampleDataUrlCache.set(key, url);
  return url;
}

/**
 * Download an individual bit plane or colour remap PNG.
 * Never falls back to generated samples for real submissions and never opens
 * a failed URL directly; throws a descriptive Error so the UI can display it.
 */
export function buildDownloadFilename(plane, submissionId, isPreviewFallback = false) {
  const prefix = submissionId ? `${submissionId.replace(/[^a-zA-Z0-9_-]/g, '')}-` : 'tartarus-';
  const samplePrefix = plane?.isSample ? 'demo-' : '';
  const baseFilename = isPreviewFallback
    ? plane.filename.replace(/\.png$/i, '-preview.png')
    : plane.filename;
  return `${samplePrefix}${prefix}${baseFilename}`;
}

export async function fetchPlaneBlob(src, title, signal) {
  const response = await fetch(src, { signal });
  if (response.status === 429) {
    const body = await response.json().catch(() => null);
    const error = new Error('Too many artifact requests.');
    error.rateLimit = parseRateLimit(response.headers.get('Retry-After'), body, 'reads');
    throw error;
  }
  if (!response.ok) {
    throw new Error(`Request failed for ${title} (HTTP ${response.status}).`);
  }

  const contentType = (response.headers.get('content-type') || '').toLowerCase();
  if (contentType && !contentType.startsWith('image/') && !contentType.includes('octet-stream')) {
    throw new Error(`Unexpected response type (${contentType}) while loading ${title}.`);
  }

  const blob = await response.blob();
  if (!blob || blob.size === 0) {
    throw new Error(`Downloaded artifact for ${title} was empty.`);
  }
  return blob;
}

export async function downloadPlaneImage(plane, submissionId) {
  if (!plane) {
    throw new Error('No bit plane selected for download.');
  }

  const isPreviewFallback = !plane.isSample && !plane.fullSrc && Boolean(plane.previewSrc);
  const src = plane.isSample
    ? renderSamplePlaneDataUrl(plane.key)
    : plane.fullSrc || plane.previewSrc || '';

  if (!src) {
    throw new Error(`Artifact is unavailable for ${plane.title}.`);
  }

  const downloadName = buildDownloadFilename(plane, submissionId, isPreviewFallback);

  const triggerAnchor = (href) => {
    const link = document.createElement('a');
    link.href = href;
    link.download = downloadName;
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
  };

  if (src.startsWith('data:') || src.startsWith('blob:')) {
    triggerAnchor(src);
    return;
  }

  const blob = await fetchPlaneBlob(src, plane.title);
  const objectUrl = URL.createObjectURL(blob);
  triggerAnchor(objectUrl);
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 4000);
}
