import { describe, expect, it } from 'vitest';
import {
  extractReadablePage,
  isExtractableUrl,
  scrubSensitiveText,
} from './extractorCore';

function buildDocument(html: string, title = 'Acme Architecture Doc'): Document {
  const doc = document.implementation.createHTMLDocument(title);
  doc.body.innerHTML = html;
  return doc;
}

describe('isExtractableUrl', () => {
  it('accepts standard http and https pages', () => {
    expect(isExtractableUrl('https://docs.google.com/document/d/123')).toBe(true);
    expect(isExtractableUrl('http://localhost:3000/page')).toBe(true);
  });

  it('rejects browser internal, extension, file, and script schemes', () => {
    expect(isExtractableUrl('chrome://settings')).toBe(false);
    expect(isExtractableUrl('edge://extensions')).toBe(false);
    expect(isExtractableUrl('about:blank')).toBe(false);
    expect(isExtractableUrl('chrome-extension://abcdef/sidepanel.html')).toBe(false);
    expect(isExtractableUrl('file:///C:/Users/alice/secrets.txt')).toBe(false);
    expect(isExtractableUrl('javascript:alert(1)')).toBe(false);
    expect(isExtractableUrl('')).toBe(false);
  });
});

describe('scrubSensitiveText', () => {
  it('redacts JWTs, Bearer headers, API keys, private keys, and inline secret assignments', () => {
    const fakeJwt =
      'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U';
    const raw = [
      `Token: ${fakeJwt}`,
      'Header: Bearer super_secret_token_value_123456',
      'OpenAI: sk-live1234567890abcdef1234',
      'GitHub: ghp_1234567890abcdefghij1234567890',
      'AWS: AKIAIOSFODNN7EXAMPLE',
      'Inline: api_key="my_super_secret_key_99"',
      '-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----',
    ].join('\n');

    const { text, redactedCount } = scrubSensitiveText(raw);
    expect(text).not.toContain(fakeJwt);
    expect(text).not.toContain('super_secret_token_value_123456');
    expect(text).not.toContain('sk-live1234567890abcdef1234');
    expect(text).not.toContain('ghp_1234567890abcdefghij1234567890');
    expect(text).not.toContain('AKIAIOSFODNN7EXAMPLE');
    expect(text).not.toContain('my_super_secret_key_99');
    expect(text).not.toContain('MIIEvQIBADANBgkqhkiG9w0BAQEF');
    expect(text).toContain('[REDACTED_JWT]');
    expect(text).toContain('[REDACTED_SECRET]');
    expect(text).toContain('[REDACTED_PRIVATE_KEY]');
    expect(redactedCount).toBeGreaterThanOrEqual(7);
  });
});

describe('extractReadablePage', () => {
  it('strips password inputs, hidden inputs, scripts, styles, iframes, and hidden nodes without mutating live DOM', () => {
    const doc = buildDocument(`
      <main>
        <h1>Q4 Incident Runbook</h1>
        <p>Follow the escalation checklist before paging on-call engineering.</p>
        <form>
          <input type="password" value="Hunter2Password!" />
          <input type="hidden" name="csrf_token" value="csrf-secret-value-999999" />
          <textarea>Do not leak form draft text</textarea>
        </form>
        <script>window.__TOKEN__ = "secret-script-token";</script>
        <style>.secret { display: none; }</style>
        <iframe src="https://evil.example/embed"></iframe>
        <div hidden>Hidden attribute secret</div>
        <div aria-hidden="true">Aria hidden secret</div>
        <div style="display: none">Display none secret</div>
        <div style="visibility: hidden">Visibility hidden secret</div>
        <div data-lumen-ignore="true">Ignored section</div>
        <p>Recovery SLA is 15 minutes for Sev-1 outages.</p>
      </main>
    `);

    const extracted = extractReadablePage(doc, null, {
      urlOverride:
        'https://wiki.acme.com/runbooks/sev1?tab=overview&access_token=should-strip&code=oauth123#section-2',
    });

    expect(extracted.title).toBe('Acme Architecture Doc');
    expect(extracted.host).toBe('wiki.acme.com');
    expect(extracted.url).toBe('https://wiki.acme.com/runbooks/sev1?tab=overview');
    expect(extracted.text).toContain('Q4 Incident Runbook');
    expect(extracted.text).toContain('Recovery SLA is 15 minutes for Sev-1 outages.');
    expect(extracted.text).not.toContain('Hunter2Password!');
    expect(extracted.text).not.toContain('csrf-secret-value-999999');
    expect(extracted.text).not.toContain('Do not leak form draft text');
    expect(extracted.text).not.toContain('secret-script-token');
    expect(extracted.text).not.toContain('Hidden attribute secret');
    expect(extracted.text).not.toContain('Aria hidden secret');
    expect(extracted.text).not.toContain('Display none secret');
    expect(extracted.text).not.toContain('Visibility hidden secret');
    expect(extracted.text).not.toContain('Ignored section');
    // Live DOM remained intact
    expect(doc.querySelector('input[type="password"]')).not.toBeNull();
    expect(doc.querySelector('script')).not.toBeNull();
  });

  it('truncates oversized pages to maxChars and reports truncated=true', () => {
    const longParagraph = 'Enterprise compliance architecture details. '.repeat(40);
    const doc = buildDocument(`<article><p>${longParagraph}</p></article>`);

    const extracted = extractReadablePage(doc, null, {
      urlOverride: 'https://docs.acme.com/long',
      maxChars: 300,
    });

    expect(extracted.truncated).toBe(true);
    expect(extracted.text.length).toBeLessThanOrEqual(301);
    expect(extracted.text.endsWith('…')).toBe(true);
    expect(extracted.charCount).toBe(extracted.text.length);
  });

  it('throws on restricted non-http(s) URLs', () => {
    const doc = buildDocument('<p>Internal settings</p>');
    expect(() =>
      extractReadablePage(doc, null, { urlOverride: 'chrome://settings/passwords' }),
    ).toThrow(/not eligible/i);
  });

  it('ignores selections inside form input elements', () => {
    const doc = buildDocument('<input id="pwd" type="password" value="topsecret" /><p>Hello</p>');
    const input = doc.getElementById('pwd');
    const fakeWin = {
      getSelection: () => ({
        rangeCount: 1,
        anchorNode: input,
        focusNode: input,
        toString: () => 'topsecret',
      }),
    } as unknown as Window;

    const extracted = extractReadablePage(doc, fakeWin, {
      urlOverride: 'https://app.acme.com/login',
    });
    expect(extracted.selectedText).toBe('');
  });
});
