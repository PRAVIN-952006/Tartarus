import { parseRateLimit } from '../lib/rateLimit.js';

export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024; // 20 MB

export const SUPPORTED_FORMATS = ['PNG', 'JPEG', 'BMP', 'GIF', 'WEBP', 'TIFF'];

export const ACCEPT_IMAGE_TYPES =
  '.png,.jpg,.jpeg,.bmp,.gif,.webp,.tiff,.tif,image/png,image/jpeg,image/bmp,image/gif,image/webp,image/tiff';

export const ANALYZER_TOOLS = [
  'file',
  'exiftool',
  'pngcheck',
  'strings',
  'zsteg',
  'bit planes',
  'binwalk',
  'steghide',
];

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb >= 100 ? Math.round(kb) : kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  return `${mb.toFixed(1)} MB`;
}

function toHex(bytes, count = 4) {
  return Array.from(bytes.slice(0, count))
    .map((b) => b.toString(16).padStart(2, '0').toUpperCase())
    .join(' ');
}

function matchesSequence(bytes, seq, offset = 0) {
  if (bytes.length < offset + seq.length) return false;
  return seq.every((val, idx) => bytes[offset + idx] === val);
}

export function detectImageFormatFromBytes(bytes) {
  if (matchesSequence(bytes, [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])) {
    return 'PNG';
  }
  if (matchesSequence(bytes, [0xff, 0xd8, 0xff])) {
    return 'JPEG';
  }
  if (matchesSequence(bytes, [0x42, 0x4d])) {
    return 'BMP';
  }
  if (
    matchesSequence(bytes, [0x47, 0x49, 0x46, 0x38, 0x37, 0x61]) ||
    matchesSequence(bytes, [0x47, 0x49, 0x46, 0x38, 0x39, 0x61])
  ) {
    return 'GIF';
  }
  if (
    matchesSequence(bytes, [0x52, 0x49, 0x46, 0x46], 0) &&
    matchesSequence(bytes, [0x57, 0x45, 0x42, 0x50], 8)
  ) {
    return 'WEBP';
  }
  if (
    matchesSequence(bytes, [0x49, 0x49, 0x2a, 0x00]) ||
    matchesSequence(bytes, [0x4d, 0x4d, 0x00, 0x2a])
  ) {
    return 'TIFF';
  }
  return null;
}

function describeNonImageBytes(bytes, fileName) {
  const extMatch = /\.([a-z0-9]+)$/i.exec(fileName || '');
  const extLabel = extMatch ? `.${extMatch[1].toLowerCase()}` : 'this file';

  if (matchesSequence(bytes, [0x50, 0x4b, 0x03, 0x04])) {
    return {
      title: extMatch ? `This is a ZIP, not a ${extMatch[1].toUpperCase()}` : 'This is a ZIP archive, not an image',
      detail: `Its name ends in ${extLabel}, but its bytes start with ${toHex(bytes)}. Unzip it and upload the image inside.`,
    };
  }
  if (matchesSequence(bytes, [0x25, 0x50, 0x44, 0x46])) {
    return {
      title: 'This is a PDF, not an image',
      detail: `Header bytes start with ${toHex(bytes)}. Tartarus analyzes PNG, JPEG, BMP, GIF, WEBP, or TIFF images.`,
    };
  }
  if (matchesSequence(bytes, [0x4d, 0x5a]) || matchesSequence(bytes, [0x7f, 0x45, 0x4c, 0x46])) {
    return {
      title: 'Executable files cannot be uploaded',
      detail: `Header bytes (${toHex(bytes)}) do not match an image format. Select PNG, JPEG, BMP, GIF, WEBP, or TIFF.`,
    };
  }

  return {
    title: 'Wrong file type',
    detail: `Header bytes (${toHex(bytes) || 'empty'}) do not match PNG, JPEG, BMP, GIF, WEBP, or TIFF.`,
  };
}

/**
 * Validates image size (<= 20 MB) and verifies real header magic bytes
 * before queuing an upload.
 */
export async function validateImageFile(file) {
  if (!file) {
    return {
      ok: false,
      kind: 'empty',
      title: 'No file selected',
      detail: 'Drop or choose a PNG, JPEG, BMP, GIF, WEBP, or TIFF image.',
    };
  }

  if (file.size === 0) {
    return {
      ok: false,
      kind: 'empty',
      title: 'This file is empty (0 B)',
      detail: 'Choose a valid PNG, JPEG, BMP, GIF, WEBP, or TIFF image up to 20 MB.',
    };
  }

  if (file.size > MAX_UPLOAD_BYTES) {
    return {
      ok: false,
      kind: 'too-large',
      title: `${formatBytes(file.size)} is over the 20 MB limit`,
      detail:
        'Crop or re-export the image. Tartarus never resizes it for you, because that would destroy hidden bits.',
    };
  }

  try {
    const headerBuffer = await file.slice(0, 16).arrayBuffer();
    const headerBytes = new Uint8Array(headerBuffer);
    const detected = detectImageFormatFromBytes(headerBytes);
    if (!detected) {
      const msg = describeNonImageBytes(headerBytes, file.name);
      return {
        ok: false,
        kind: 'wrong-type',
        title: msg.title,
        detail: msg.detail,
      };
    }

    return { ok: true, format: detected };
  } catch {
    return {
      ok: false,
      kind: 'wrong-type',
      title: 'Could not read file header',
      detail: 'Ensure the file is accessible and is a valid PNG, JPEG, BMP, GIF, WEBP, or TIFF image.',
    };
  }
}

/**
 * Sends a multipart FormData payload via XMLHttpRequest and streams upload progress.
 * Activated when VITE_UPLOAD_API_URL is configured (after #UPLOAD is merged).
 */
function uploadWithXhr(endpoint, formData, onProgress) {
  const xhr = new XMLHttpRequest();

  const promise = new Promise((resolve, reject) => {
    xhr.upload.addEventListener('progress', (event) => {
      if (!event.lengthComputable) return;
      const percent = Math.min(100, Math.round((event.loaded / event.total) * 100));
      onProgress({ loaded: event.loaded, total: event.total, percent });
    });

    xhr.addEventListener('load', () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const parsed = JSON.parse(xhr.responseText || '{}');
          if (!parsed?.submission_id) {
            reject(new Error('Upload succeeded, but server response did not include a submission_id.'));
            return;
          }
          resolve(parsed);
        } catch {
          reject(new Error('Upload succeeded, but the server returned an unexpected response.'));
        }
        return;
      }

      let message =
        xhr.status === 413
          ? 'File exceeds the server upload size limit (413 Payload Too Large).'
          : `Upload failed with status ${xhr.status}.`;
      let body;
      try {
        body = JSON.parse(xhr.responseText || '{}');
        if (body.detail) message = body.detail;
      } catch {
        // Keep status message if response body is not JSON.
      }
      const error = new Error(message);
      if (xhr.status === 429) {
        error.rateLimit = parseRateLimit(xhr.getResponseHeader('Retry-After'), body, 'upload');
      }
      reject(error);
    });

    xhr.addEventListener('error', () => {
      reject(new Error('Network error while uploading the image. Check your connection and try again.'));
    });

    xhr.addEventListener('abort', () => {
      reject(new DOMException('Upload cancelled', 'AbortError'));
    });

    xhr.open('POST', endpoint);
    xhr.send(formData);
  });

  return {
    promise,
    abort: () => xhr.abort(),
  };
}

/**
 * Mock XHR progress adapter used until #UPLOAD (#157) backend endpoint is merged.
 */
function uploadWithMock({ file, format, passphrase, deepAnalysis, onProgress }) {
  let cancelled = false;
  let completed = false;
  let timerId = null;
  let rejectPromise = null;

  const total = Math.max(file.size, 1);
  const steps = 12;
  let currentStep = 0;

  const promise = new Promise((resolve, reject) => {
    rejectPromise = reject;

    const tick = () => {
      if (cancelled) return;

      currentStep += 1;
      const ratio = Math.min(1, currentStep / steps);
      const loaded = Math.round(total * ratio);
      const percent = Math.round(ratio * 100);
      onProgress({ loaded, total, percent });

      if (currentStep >= steps) {
        completed = true;
        const suffix = Math.random().toString(36).slice(2, 8);
        resolve({
          submission_id: `demo-${suffix}`,
          fileName: file.name,
          format,
          size: file.size,
          deep: Boolean(deepAnalysis),
          hasPassword: Boolean(passphrase),
          mocked: true,
        });
        return;
      }

      timerId = window.setTimeout(tick, 80);
    };

    timerId = window.setTimeout(tick, 60);
  });

  return {
    promise,
    abort: () => {
      if (cancelled || completed) return;
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
      rejectPromise?.(new DOMException('Upload cancelled', 'AbortError'));
    },
  };
}

export function buildUploadForm(file, passphrase, deepAnalysis) {
  const formData = new FormData();
  // A File can carry its name in both multipart headers, including a MIME
  // name parameter. Send only the bytes. The API detects the format from them.
  const bytes = file.slice(0, file.size, 'application/octet-stream');
  formData.append('file', bytes, 'upload.bin');
  if (passphrase) formData.append('password', passphrase);
  formData.append('deep', String(Boolean(deepAnalysis)));
  return formData;
}

export function startUpload({ file, format, passphrase, deepAnalysis, onProgress }) {
  const endpoint = import.meta.env?.VITE_UPLOAD_API_URL;
  if (endpoint) {
    const formData = buildUploadForm(file, passphrase, deepAnalysis);
    return uploadWithXhr(endpoint, formData, onProgress);
  }

  return uploadWithMock({ file, format, passphrase, deepAnalysis, onProgress });
}
