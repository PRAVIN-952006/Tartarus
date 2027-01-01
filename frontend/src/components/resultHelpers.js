import { buildPlaneCatalog } from './bitPlaneHelpers.js';
import { formatBytes } from './uploadHelpers.js';

const list = (value) => (Array.isArray(value) ? value : []);
const text = (value) => (typeof value === 'string' ? value.trim() : '');
const count = (value) => Number.isSafeInteger(value) && value >= 0;
const flagPattern = /\b(?:flag|[a-z0-9_]{0,20}ctf|tartarus|htb|oc)\{[^{}\r\n]+\}/gi;

// The same report can belong to many uploads. Only this history entry knows its name.
export function uploadFilename(state, id, submission) {
  const { uploadResult, uploadName } = state ?? {};
  if (
    !id ||
    uploadResult?.submission_id !== id ||
    submission?.submission_id !== id ||
    submission.status === 'expired' ||
    !text(uploadResult.sha256) ||
    uploadResult.sha256 !== submission.sha256 ||
    !text(uploadName)
  ) {
    return 'Untitled image';
  }
  return uploadName;
}

function fileDetails(data, results) {
  // An extracted file can have its own size and digest. Only consult upload analyzers.
  const sources = [data, data.file, data.file_info, data.hashes];
  for (const { tool, output } of results) {
    if (/^(file|file_size|file_info|hash|hashes|sha256)$/.test(text(tool))) {
      sources.push(output, output?.meta, output?.file_info, output?.hashes);
    }
  }
  const values = (...keys) => sources.flatMap((source) => keys.map((key) => source?.[key]));
  const size = values('size_bytes', 'size').find(count);
  return {
    mime: values('mime_type', 'mime', 'file_type').map(text).find(Boolean) || 'Unknown type',
    size: size == null ? 'Size unknown' : formatBytes(size),
    sha256: values('sha256', 'sha_256')
      .map(text)
      .find((s) => /^[a-f0-9]{64}$/i.test(s)),
  };
}

export function artifactUrl(id, path) {
  if (!text(id) || !text(path) || !path.isWellFormed() || /[\\:\0]/.test(path)) return null;
  const parts = path.trim().split('/');
  if (parts.some((part) => !part || part === '.' || part === '..')) return null;
  return '/api/submissions/' + encodeURIComponent(id) + '/files/' + parts.map(encodeURIComponent).join('/');
}

function outputText(output) {
  if (typeof output === 'string') return output;
  if (typeof output?.text === 'string') return output.text;
  if (output && Object.keys(output).length) return JSON.stringify(output, null, 2);
  return '';
}

function evidence(result, summary, output) {
  const flags = new Set();
  const weak = new Set();
  const highlights = new Set();
  const meta = result.output?.meta;
  const fields = [result, result.output, meta];
  const entries = (key) => fields.flatMap((field) => field?.[key] ?? []);
  const findings = entries('findings');
  const valueOf = (item) => text(item) || text(item?.value ?? item?.flag ?? item?.text ?? item?.match);

  for (const item of entries('flags')) {
    const value = valueOf(item);
    if (value) {
      flags.add(value);
      highlights.add(value);
    }
  }
  // The strings analyzer can report a flag beyond its first 200 lines of text.
  for (const item of [...list(meta?.highlights), ...findings]) {
    const value = valueOf(item);
    if (!value) continue;
    highlights.add(value);
    if (item.kind === 'flag' || item.type === 'flag' || item.flag) {
      if (item.confidence === 'low') weak.add(value);
      else flags.add(value);
    }
  }
  for (const source of [output, summary, ...highlights]) {
    for (const match of source.matchAll(flagPattern)) {
      if (!weak.has(match[0])) flags.add(match[0]);
    }
  }
  return {
    flags: [...flags],
    weak: [...weak],
    highlights: Array.from(highlights, (value) => ({ value, flag: flags.has(value) || weak.has(value) })),
    found:
      flags.size > 0 ||
      weak.size > 0 ||
      findings.some(Boolean) ||
      result.found === true ||
      result.output?.found === true,
  };
}

function flagRanges(line, values = []) {
  const spans = Array.from(line.matchAll(flagPattern), (match) => ({
    start: match.index,
    end: match.index + match[0].length,
    flag: true,
  }));
  for (const item of values) {
    const value = typeof item === 'string' ? item : item?.value;
    if (!value) continue;
    // Analyzer strings are literals, even when they contain regex metacharacters.
    let start = line.indexOf(value);
    while (start !== -1) {
      spans.push({ start, end: start + value.length, flag: item.flag });
      start = line.indexOf(value, start + value.length);
    }
  }

  // Resolve overlaps before pagination. Keep the earliest, longest match at a
  // given start, but never let a URL or other finding swallow a flag.
  spans.sort((a, b) => a.start - b.start || b.end - a.end);
  const matches = [];
  for (const span of spans) {
    const previous = matches.at(-1);
    if (previous && span.start < previous.end) {
      if (previous.flag || !span.flag) continue;
      matches.pop();
    }
    matches.push(span);
  }
  return matches;
}

export function highlightParts(line, values, spans = flagRanges(line, values)) {
  const parts = [];
  let cursor = 0;
  for (const { start, end } of spans) {
    parts.push(line.slice(cursor, start), line.slice(start, end));
    cursor = end;
  }
  return [...parts, line.slice(cursor)];
}

function toolStatus(result, found) {
  // Workers collapse timeout into error and both found and nothing into ok.
  const status = text(result.output?.analyzer_status || result.status).toLowerCase();
  switch (status) {
    case 'timed_out':
    case 'timed out':
    case 'timeout':
      return 'timeout';
    case 'skip':
    case 'skipped':
      return 'skipped';
    case 'found':
      return 'found';
    case 'clean':
    case 'nothing':
      return 'nothing';
    case 'success':
    case 'ok':
      return found ? 'found' : 'nothing';
    default:
      return 'error';
  }
}

function normalizeTool(raw, index) {
  const output = outputText(raw.output);
  const summary =
    text(raw.summary) ||
    text(raw.reason) ||
    text(raw.error) ||
    text(raw.output?.meta?.reason) ||
    text(raw.output?.error);
  const { flags, weak, highlights, found } = evidence(raw, summary, output);
  return {
    raw,
    output,
    summary,
    flags,
    weak,
    highlights,
    name: text(raw.tool) || 'Analyzer ' + (index + 1),
    duration: count(raw.duration_ms) ? raw.duration_ms : null,
    status: toolStatus(raw, found),
  };
}

function verdict(data, tools, flags, total) {
  if (data.status === 'expired') return 'Expired';
  if (data.status === 'failed') return 'Analysis failed';
  if (data.status === 'queued') return 'Queued';
  if (data.status === 'running') return 'In progress';
  if (flags.length) return flags.length === 1 ? 'Flag found' : 'Flags found';
  if (tools.some((tool) => tool.weak.length)) return 'Possible flag';
  if (tools.some((tool) => tool.status === 'found')) return 'Findings detected';
  if (tools.length < total) return 'Partial results';
  if (!tools.length) return text(data.verdict) || 'No results';
  if (tools.every((tool) => tool.status === 'skipped')) return 'All tools skipped';
  if (tools.some((tool) => tool.status !== 'nothing')) return 'Partial results';
  return 'Nothing found';
}

export function normalizeSubmission(payload, id = payload?.submission_id) {
  const data = payload?.status === 'expired' ? { status: 'expired' } : (payload ?? {});
  const results = list(data.results).filter((item) => item && typeof item === 'object');
  const tools = results.map(normalizeTool);
  const files = new Map();
  const occurrences = new Map();
  for (const tool of tools) {
    const occurrence = (occurrences.get(tool.name) || 0) + 1;
    occurrences.set(tool.name, occurrence);
    tool.key = tool.name + ':' + occurrence;
    for (const path of list(tool.raw.files)) {
      const href = artifactUrl(id, path);
      if (href && !files.has(href)) files.set(href, { path, href, tool: tool.name });
    }
  }
  const flags = [...new Set(tools.flatMap((tool) => tool.flags))];
  const candidates = [...new Set(tools.flatMap((tool) => tool.weak))];
  const completed = count(data.completed_tools) ? Math.max(tools.length, data.completed_tools) : tools.length;
  const total = count(data.total_tools) ? Math.max(completed, data.total_tools) : completed;
  const planes = tools.find((tool) => tool.name === 'bitplanes');
  return {
    file: fileDetails(data, results),
    tools,
    flags: flags.length ? flags : candidates,
    planes,
    files: [...files.values()],
    planeCount: planes
      ? buildPlaneCatalog({ toolResult: planes.raw, submissionId: id }).items.filter(
          (item) => item.available && item.bit != null,
        ).length
      : 0,
    verdict: verdict(data, tools, flags, total),
    completed,
    pending: data.status === 'queued' || data.status === 'running',
    progress: count(data.progress) ? Math.min(data.progress, 100) : 0,
    total,
  };
}

// Bound both the number of lines and the size of an unbroken line in each render.
// Only the display is normalized. Copy uses the untouched string from the response.
export function outputPages(raw, highlights = []) {
  const lines = raw.split(/\r\n?|\n/);
  if (!lines.at(-1)) lines.pop();
  const pages = [];
  const limit = 32768;
  let page;
  for (const [index, line] of lines.entries()) {
    if (line.length <= limit) {
      if (!page || page.lines.length >= 120 || page.size + line.length > limit) {
        page = { first: index + 1, lines: [], size: 0 };
        pages.push(page);
      }
      page.lines.push(line);
      page.size += line.length;
      continue;
    }

    // Split a single long line using its original matches, including every literal
    // highlight. A match larger than one page stays marked on both sides of the cut.
    page = null;
    const ranges = flagRanges(line, highlights);
    let next = 0;
    let start = 0;
    while (start < line.length) {
      let end = Math.min(start + limit, line.length);
      const spans = [];
      while (next < ranges.length && ranges[next].start < end) {
        const { start: left, end: right, flag } = ranges[next];
        if (right > end && left > start && right - left <= limit) {
          end = left;
          break;
        }
        spans.push({ start: Math.max(0, left - start), end: Math.min(end, right) - start, flag });
        if (right > end) break;
        next++;
      }
      if (end - start > 1 && end < line.length && /[\uD800-\uDBFF]/.test(line[end - 1])) end--;
      pages.push({ first: index + 1, lines: [line.slice(start, end)], size: end - start, spans });
      start = end;
    }
  }
  // The jump target is the ordinal of a rendered mark, including clipped flags.
  for (const page of pages) {
    page.spans ??= flagRanges(page.lines.join('\n'), highlights);
    page.flagIndex = page.spans.findIndex((span) => span.flag);
  }
  return pages;
}

export function planePreview(id, tool, key) {
  const meta = tool?.raw.output?.meta;
  const entry = meta?.views?.[key];
  const matches = (p) => text(p).split('/').at(-1) === key + '.png';
  const paths = list(tool?.raw.files).filter(matches);
  const preview =
    entry?.preview ||
    list(meta?.preview_files).find(matches) ||
    paths.find((p) => /(^|\/)previews?\//.test(p));
  // A full-size plane can be very large. Leave it to the viewer if there is no thumbnail.
  if (preview && preview !== entry?.full) return artifactUrl(id, preview);
  if (meta?.width > 4096 || meta?.height > 4096) return null;
  return artifactUrl(id, entry?.full || text(entry) || paths[0]);
}
