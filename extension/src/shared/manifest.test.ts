import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

interface ExtensionManifest {
  manifest_version: number;
  permissions: string[];
  host_permissions?: string[];
  content_scripts?: unknown[];
  side_panel?: { default_path?: string };
  commands?: Record<string, { suggested_key?: { default?: string; mac?: string } }>;
  content_security_policy?: { extension_pages?: string };
}

describe('Manifest V3 least-privilege contract', () => {
  const manifestPath = resolve(__dirname, '../../manifest.json');
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf-8')) as ExtensionManifest;

  it('declares Manifest V3 with required sidePanel, activeTab, storage, contextMenus, and Ctrl+Shift+L shortcut', () => {
    expect(manifest.manifest_version).toBe(3);
    expect(manifest.side_panel?.default_path).toBe('sidepanel.html');
    expect(manifest.permissions).toEqual(
      expect.arrayContaining(['sidePanel', 'activeTab', 'storage', 'contextMenus']),
    );
    expect(manifest.commands?._execute_action?.suggested_key?.default).toBe('Ctrl+Shift+L');
    expect(manifest.commands?._execute_action?.suggested_key?.mac).toBe('Command+Shift+L');
  });

  it('enforces least-privilege permissions with zero <all_urls> host permissions or background content scripts', () => {
    expect(manifest.host_permissions).toBeUndefined();
    expect(manifest.content_scripts).toBeUndefined();
    expect(manifest.permissions).not.toContain('<all_urls>');
    expect(manifest.permissions).not.toContain('cookies');
    expect(manifest.permissions).not.toContain('tabs');
  });

  it('sets strict extension CSP preventing remote script execution and framing', () => {
    const csp = manifest.content_security_policy?.extension_pages ?? '';
    expect(csp).toContain("script-src 'self'");
    expect(csp).toContain("object-src 'none'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).not.toContain('unsafe-eval');
    expect(csp).not.toContain('unsafe-inline');
  });
});
