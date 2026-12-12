# On-demand visual and workflow review

Use this two-step review for significant navigation, workflow or layout changes
and for occasional health checks. There is no timer. Issue #1029 extends the
synthetic journey measurements in #950 with visual evidence.

## 1. Verify the build and exercise it

Record the exact SHA, deployed image IDs, running services, data boundary,
browser version and relevant offline and live test results. Check the real
API health and an unauthenticated denial. Use a fresh browser and synthetic
roles. Never record a real account, private data, credentials or token URL.
Start with a new output directory. From the repository root run

```powershell
New-Item -ItemType Directory -Force output/playwright
playwright-cli --session=lumen-qa open about:blank --browser chrome
playwright-cli --session=lumen-qa run-code --filename scripts/visual-qa.js
playwright-cli --session=lumen-qa close
```

The script targets the local Docker UI on port 47180. It must abort if the
build is unavailable. Browser roles and document responses are **fixtures**.
They verify the deployed client and its navigation, not server enforcement.
Run the real API permission and revocation tests separately. Never treat a
missing role, screenshot, layout, route or inaccessible backend as a pass.

| Required coverage | Failure conditions |
|---|---|
| Desktop 1440×900, laptop 1280×800, mobile 390×844 in light and dark | Body overflow, unreadable or clipped controls, sticky content covering a target, focus loss or broken images |
| Member, security and administrator | Out-of-role navigation or fetches, incorrect direct-link denial, leaked metadata, access retained after account change |
| Chat, search, Spaces, upload, open citation, settings and the changed workflow | Broken deep link, stale data, dead control, duplicate actions, unhandled error, missing cancel or retry |
| Every available Home layout | Lost user selection or unrelated preference changes, stale previews after access changes, incorrect route after switching layouts |
| Console, requests and performance | Exceptions, unexpected errors, fallback content, unexpected 4xx/5xx, significant regression on matched #950 runs |

The helper exercises a repeatable subset. Complete the remaining rows in a
disposable live stack with test-only identities. Test Tab, Shift+Tab, Enter,
Escape, advertised shortcuts and mouse or touch. Verify persistent theme and
layout after reload, narrow-screen reflow and text zoom. Check actual body
text contrast of at least 4.5 to 1 and visible focus in both modes. Exercise
empty, loading, denied and recovery states. Confirm no new background jobs,
orphaned fixtures, test routes or accounts survive teardown.

## 2. Review the experience

After the functional pass, inspect each primary screenshot as a simulated
long-shift user. Within three seconds, can a member see how to resume work
and verify a source, an administrator find the correct control and its impact,
and a security reviewer identify the relevant event and evidence? Check the
main action, supporting evidence and secondary details in that order. Assess
glare, hierarchy, density, readable language and keyboard reach. Reduce clutter
without losing power-user functionality. Distinguish simulated feedback from
an actual human evaluation.

Return the build and environment, the pass/fail/untested matrix with sample
counts, timings and sanitized screenshot paths, then group findings by severity.
P0 blocks release for broken workflows, access leaks or inaccessible controls.
P1 identifies high-impact friction to fix promptly. P2 records longer-term
polish. Link reproducible issues and retest after fixes. Any missing evidence
keeps that part of the review open.
