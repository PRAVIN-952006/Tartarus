// The retention endpoint lives on the same backend that receives uploads.
// VITE_UPLOAD_API_URL may be that backend's base URL or its full upload URL.
export function retentionUrl(uploadUrl) {
  if (!uploadUrl) return '/api/retention';
  const url = new URL(uploadUrl, 'http://same-origin.invalid');
  const prefix = url.pathname.replace(/\/api(\/.*)?$/, '').replace(/\/+$/, '');
  const path = `${prefix}/api/retention`;
  // Keep the backend host, including for protocol-relative URLs (//host/...).
  const origin = uploadUrl.match(/^(?:https?:)?\/\/[^/?#]+/i)?.[0];
  return origin ? `${origin}${path}` : path;
}
