import { validateServerOrigin } from './origin';
import type {
  EffectiveExtensionPolicy,
  ManagedExtensionPolicy,
  TenantExtensionPolicy,
} from './types';

/**
 * Resolve the effective extension security policy with monotonic tightening.
 *
 * Security invariants (Issue #1133 AC-N, INV-4, INV-6):
 * - Either enterprise MDM (`chrome.storage.managed` `DisablePageContextCapture: true`)
 *   OR tenant admin policy (`allowPageContextCapture: false`) disables active-tab
 *   page-context capture fail-closed.
 * - If MDM pins `ServerUrl`, users cannot redirect the extension to a different origin.
 * - Invalid managed `ServerUrl` values fail closed (ignored for unlock, surfaced clearly).
 */
export function resolveEffectivePolicy(
  managed: ManagedExtensionPolicy | null | undefined,
  tenant: TenantExtensionPolicy | null | undefined,
): EffectiveExtensionPolicy {
  const allowLocalDevAllowed = managed?.AllowLocalDev === true || managed?.AllowLocalDev === undefined;

  let lockedServerOrigin: string | null = null;
  if (typeof managed?.ServerUrl === 'string' && managed.ServerUrl.trim().length > 0) {
    try {
      lockedServerOrigin = validateServerOrigin(managed.ServerUrl, {
        allowLocalDev: managed.AllowLocalDev === true,
      });
    } catch {
      lockedServerOrigin = null;
    }
  }

  if (managed?.DisablePageContextCapture === true) {
    return {
      pageContextCaptureAllowed: false,
      pageContextDisabledReason: 'Disabled by browser enterprise policy (DisablePageContextCapture).',
      lockedServerOrigin,
      allowLocalDevAllowed,
    };
  }

  if (tenant && tenant.allowPageContextCapture === false) {
    return {
      pageContextCaptureAllowed: false,
      pageContextDisabledReason:
        tenant.reason ?? 'Disabled by your Lumen tenant administrator policy.',
      lockedServerOrigin,
      allowLocalDevAllowed,
    };
  }

  return {
    pageContextCaptureAllowed: true,
    pageContextDisabledReason: null,
    lockedServerOrigin,
    allowLocalDevAllowed,
  };
}

/**
 * Read optional browser-managed enterprise policy (`chrome.storage.managed`).
 * Fails open to `{}` only when the managed storage API is absent (unmanaged browser);
 * when present and populated, values are parsed strictly.
 */
export async function readManagedPolicy(): Promise<ManagedExtensionPolicy> {
  if (typeof chrome === 'undefined' || !chrome.storage?.managed) {
    return {};
  }
  try {
    const raw = await chrome.storage.managed.get([
      'ServerUrl',
      'DisablePageContextCapture',
      'AllowLocalDev',
    ]);
    return {
      ServerUrl: typeof raw.ServerUrl === 'string' ? raw.ServerUrl : undefined,
      DisablePageContextCapture:
        typeof raw.DisablePageContextCapture === 'boolean'
          ? raw.DisablePageContextCapture
          : undefined,
      AllowLocalDev: typeof raw.AllowLocalDev === 'boolean' ? raw.AllowLocalDev : undefined,
    };
  } catch {
    return {};
  }
}
