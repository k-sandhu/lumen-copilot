# Spec 0047 — Browser content boundary

[Issue #1057](https://github.com/k-sandhu/lumen-copilot/issues/1057) applies
to both production SPA edges. Serve a restrictive
[Content Security Policy](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy)
on normal, redirected and error responses. Allow only same-origin script and
the SHA-256 digest of the pre-paint theme bootstrap. Keep runtime styles working.
Restrict images to local, data and blob content. Restrict connections to the app
and explicitly named operator object storage. Deployments using custom object
storage must set that exact origin at the edge. Reject embedding, child frames,
plug-ins, foreign form targets and base URL changes. Set no-referrer and nosniff.

Apply the same policy inside locations that set cache headers, because local
[nginx header rules](https://nginx.org/en/docs/http/ngx_http_headers_module.html)
replace inherited rules. Verify static, missing, navigation and API responses
without weakening the immutable asset cache. When editing the bootstrap update
the hashes in both templates and rerun the digest check.

Render Markdown images as inert alternative text throughout streaming and
replay. No automatic remote favicon lookup on web citations. User-initiated
links retain their existing behavior. Account and tenant images are explicitly
selected application resources. For signed storage URLs load them without
credentials through the configured connection allowlist and use transient
blob URLs. Clear these on source changes and unmount.

HTML and SVG artifact downloads use authenticated attachment responses even
with storage redirects enabled. Enforce [attachment disposition](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Disposition)
and nosniff. Authorization and auditing still run once. Inert downloads may
redirect. Auth refresh cookies remain [host-only](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie)
on issue and rotation. A separate interactive artifact origin belongs to #1071.
