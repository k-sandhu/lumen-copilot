import { extractReadablePage } from './extractorCore';

/**
 * On-demand active-tab page extractor entrypoint.
 *
 * This script is NEVER declared in `manifest.json` `content_scripts` and NEVER
 * runs automatically on page load. It is injected strictly on explicit user action
 * via `chrome.scripting.executeScript({ target: { tabId }, files: ['pageExtractor.js'] })`,
 * returning a bounded, sanitized `ExtractedPageContext` snapshot directly to the
 * MV3 service worker.
 */
export default extractReadablePage(document, window);
