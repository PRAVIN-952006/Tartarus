// The API uses delay-seconds. Reject invalid values before computing a deadline.
function positiveSeconds(value) {
  if (typeof value === 'string') {
    if (!/^\d+$/.test(value.trim())) return null;
    value = Number(value);
  }
  if (!Number.isSafeInteger(value) || value <= 0) return null;
  return Number.isFinite(new Date(Date.now() + value * 1000).getTime()) ? value : null;
}

export function parseRateLimit(header, body, scope) {
  const delay = positiveSeconds(header) ?? positiveSeconds(body?.retry_after) ?? 60;
  return {
    scope,
    rule: typeof body?.limit === 'string' ? body.limit : undefined,
    until: Date.now() + delay * 1000,
  };
}
