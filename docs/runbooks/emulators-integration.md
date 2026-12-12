# Local Integration with `emulators`

This runbook explains how to run **Lumen Copilot** locally against the
[k-sandhu/emulators](https://github.com/k-sandhu/emulators) Docker stack so
OAuth connectors (`gdrive`, `notion`, `confluence`, `jira`, `github`), mirrored
ACLs, and Direct PostgreSQL analytics can be exercised end-to-end without real
vendor accounts.

> **Security boundary:** `ALLOW_PRIVATE_EGRESS=true` permits RFC-1918 and IPv6
> ULA addresses so containers can reach `emulators` on Docker bridge networks.
> Loopback (`127.0.0.1`/`::1`), link-local / cloud metadata (`169.254.169.254`),
> CGNAT (`100.64.0.0/10`), unspecified, reserved, and multicast remain strictly
> blocked, and `Settings` refuses to boot if `ALLOW_PRIVATE_EGRESS=true` outside
> `ENVIRONMENT=local` or `ENVIRONMENT=test`. Never enable it in deployed
> environments.

## 1. Start the `emulators` stack

From the sibling `emulators` repository:

```powershell
docker compose up -d --build
```

Verify health:

```powershell
Invoke-RestMethod http://127.0.0.1:44080/_emulator/health
```

This creates the external `emulators-vendors` Docker network (with vendor
hostname aliases) and the `emulators-certs` volume containing the local CA
bundle (`/certs/ca-bundle.pem`).

## 2. Start Lumen Copilot with the emulators overlay

From the `lumen-copilot` repository root:

```powershell
docker compose -f docker-compose.yml -f docker-compose.emulators.yml up -d
```

The overlay (`docker-compose.emulators.yml`):
- Attaches `backend` and `worker` to the external `emulators-vendors` network.
- Mounts `emulators-certs` read-only and sets `SSL_CERT_FILE` /
  `REQUESTS_CA_BUNDLE` to `/emulator-certs/ca-bundle.pem`.
- Enables `ALLOW_PRIVATE_EGRESS=true` (local dev only) and wires the emulator
  OAuth client credentials for Google Drive, Confluence, Jira, Notion, and
  GitHub.
- Starts `halcyon-analytics-db` (`halcyon-analytics.internal:5432`), a
  TLS-enabled PostgreSQL 16 analytics database seeded with **Halcyon Advisory
  Group** clients, engagements, and invoices and a least-privilege read-only
  role (`halcyon_ro`) for Lumen Copilot's Direct PostgreSQL workspace.
- Loads optional `.env.emulators` (git-ignored) into `backend` and `worker` so
  Docker-only settings like `DIRECT_POSTGRES_TARGETS` (which reference container
  paths such as `/pg-certs/ca.crt`) stay out of the host `.env` file.

## 3. Matching Halcyon Advisory Group personas (ACL mirroring)

Because managed connectors mirror permissions by **attested email address**
(ADR-0019 §2), seed a tenant (`Halcyon Advisory Group`) with email-attested
users matching `emulators`'s synthetic org:

| Email | Role in `emulators` | Lumen roles |
| --- | --- | --- |
| `maya.chen@halcyonadvisory.example` | Advisory Partner (`p018`) | `member, admin, security` |
| `eleanor.whitfield@halcyonadvisory.example` | CEO / Managing Partner (`p001`) | `member, admin` |
| `arjun.mehta@halcyonadvisory.example` | Director of Technology (`p035`) | `member, admin, security` |
| `olivia.grant@halcyonadvisory.example` | People & Culture Lead | `member` |
| `victoria.hale@halcyonadvisory.example` | Finance Lead | `member` |
| `liam.fitzgerald@halcyonadvisory.example` | Staff (TECH / OPS) | `member` |
| `ryan.murphy@halcyonadvisory.example` | Non-leadership staff (`p008`) | `member` |

## 4. Provider support & tracked `emulators` gaps

| System | Status with `emulators` | Notes |
| --- | --- | --- |
| Google Drive (`gdrive`) | Connected & synced | Real OAuth 2.0 + PKCE, My Drive + Shared Drives + mirrored ACLs |
| Notion (`notion`) | Connected & synced | Real Basic + JSON OAuth 2.0, Databases/Pages/Blocks synced |
| Confluence (`confluence`) | OAuth connected; sync blocked on emulator v1 endpoints | Tracked in `k-sandhu/emulators#22` |
| Jira (`jira`) | OAuth connected; ACL sync blocked on emulator v3 scheme endpoints | Tracked in `k-sandhu/emulators#22` |
| GitHub (`github`) | Connector ready; emulator compose aliases need refresh | Tracked in `k-sandhu/emulators#22` |
| Direct PostgreSQL (`halcyon_analytics`) | Live via `docker-compose.emulators.yml` | TLS + `halcyon_ro` read-only role & view attestation |
| Remote MCP (`streamable_http`/`sse`) | Pending in `emulators` (stdio-only today) | Tracked in `k-sandhu/emulators#21` |
| GitLab, Bitbucket, ServiceNow, Intercom, Figma | Seeded as uploaded collections | Tracked in `k-sandhu/emulators#23`, `#24`, `#25` |
