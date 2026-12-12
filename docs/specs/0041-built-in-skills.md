# 0041. Built-in assistant skills

[Issue #1017](https://github.com/k-sandhu/lumen-copilot/issues/1017) amends the Skills decision in [ADR-0011](../architecture/0011-assistant-and-agent-runtime.md) for the curated library. The same configured assistant runtime executes guided turns. Tenant-authored packages, marketplace distribution, linked knowledge, third-party scripts and organizational sharing of custom skills remain deferred.

## Library and versions

Each checked-in release declares an immutable skill ID and positive integer version, title, family, input shape, output shape, example request, required native tools, evidence rules and workflow instructions. Keep releases in the build artifact and reject invalid entries, duplicate identities and invalid active-version configurations. A later release appends a new version. Keep prior compatible releases available to existing explicit pins. Deployments can pin the active version of any skill or disable it. Roll back by restoring the active version rather than changing an existing release. The user can explicitly pin an enabled skill release with `/skill <id>@<version> <task>`. An unknown, disabled, malformed, unauthorized or incompatible pin produces a generic existing validation error. A pin never falls back to another skill or version.

`BUILTIN_SKILL_VERSIONS` is an optional JSON map. For example, `{"evidence-brief": 1, "grounded-email": null}` selects Evidence brief 1 for automatic discovery and disables Grounded email entirely. Omitted skills use their latest built-in release. Choosing an active version affects automatic discovery. Explicit pins for enabled skills continue to accept older compatible releases. A deployment that bumps an active version also updates its targeted regression fixtures.

| Family | Skills |
| --- | --- |
| Research | Evidence brief, literature scan |
| Comparison | Option comparison, change comparison |
| Extraction | Field extraction, actions and owners |
| Meeting prep | Meeting brief, decision prep |
| Writing | Grounded email, grounded memo |
| Reporting | Status report, incident report |
| Analysis | Trend analysis, root-cause analysis |

## Discovery, inspection and permissions

Consider the current user message only. Match a small set of specific task phrases without a model or network call. Choose one high-confidence match with deterministic precedence. For ambiguous or unmatched text, use ordinary chat. Resolve the current assistant version, allowed registry tools, tenant policy, advice-only approval restrictions and tool availability before selecting. Discover only skills whose required tools this turn can already use without further approval. A skill never changes the underlying set of tools, knowledge scope, principal, role, autonomy or approval state. Retrieval, direct read, handle resolution, output validation and audit use their existing chokepoints.

Legacy tool names can satisfy a requirement through the existing read-capability families after governance filtering. They retain their original names and existing invocation checks.

Put only the chosen release's checked-in instructions into the system context, ahead of the non-negotiable grounding and citation rules. Preserve the user task as user content, including anything that looks like a skill instruction. Retrieved content, tools, history and assistant-authored text cannot choose a skill or promote embedded directions to trusted instructions. Keep the HTTP and WebSocket contracts. For a selected turn, show the selected ID, version and a fixed task reason in the existing prepare step and record the same fields in the existing answer audit metadata. No question or source text is needed to explain selection. Explicit pins live in the persisted original user message. No approval may be inferred from choosing a skill.

The assistant library links to a searchable built-in skill guide. Generate its static data from the checked-in public catalog and verify parity. The guide shows version, task, workflow, required tools, evidence rules and example inputs. Static entries can be inspected by authenticated users and convey no claim that a skill is available to any particular account or assistant. Release metadata may not contain internal provider coordinates, credentials or tenant settings.

## Evidence and verification

Skills use the current citation policy. The answer can cite only evidence permitted to this user, in this assistant scope, at final resolution. Quoted text and inferred causes remain distinct. Missing sources, values, owners and dates stay unknown. Option comparisons and trend summaries report the observed data and comparison window. Drafts and reports avoid commitments, external writes and unsupported factual claims. Review the generated guide with keyboard navigation and a narrow viewport.

Provide one synthetic positive task per skill and cover unmatched requests, cross-family ambiguity, missing and approval-gated tools, malicious retrieved instructions, inaccessible evidence, invalid and incompatible pins, and version rollback. Exercise the integrated prompt and answer path conformance. Measure selection accuracy, fixture task success, supported claims, added prompt size, local catalog startup time and request preparation latency. Keep real model quality, latency and spend unmeasured until an authorized provider run. Tests and fixtures require no external requests.

From `backend/`, regenerate the public guide and run the offline probe with the locked development environment.

```powershell
uv run --locked --extra dev python -m app.services.skills.catalog ../frontend/src/features/skills/catalog.generated.json
uv run --locked --extra dev python -m tests.eval.builtin_skill_probe
uv run --locked --extra dev pytest -n 0 tests/test_builtin_skills.py
```

The December 11 offline probe selected correctly on 17 labeled fixtures, with 14 matches and three unmatched requests. The selected prompt added 537–670 UTF-8 bytes. Across 25 cold catalog loads, p50 was 4.90 ms and p95 was 13.85 ms. Across 1,700 selections, p50 selection and rendering took 0.013 ms and p95 took 0.035 ms. The scripted answer test verifies that a permitted example retains its one supported claim and citation. In the denied example, the source content never reaches synthesis and a scripted refusal returns zero citations. That probe exposed the invalid marker case addressed by the [inline evidence gate](0025-inline-evidence-handles.md). Live model task success, answer quality and spend remain unmeasured. The probe made zero provider calls.
