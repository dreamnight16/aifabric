# Security Policy

aifabric is **Alpha** software. Its peer-to-peer routing, announce/peers control
plane, and cloud delegation are under active development and have not been
hardened for adversarial multi-tenant use. The detailed security model lives in
[docs/security.md](docs/security.md); this file is the reporting policy.

## Supported versions

| Version | Supported |
|---------|-----------|
| 0.1.x   | Yes (active development) |

## Reporting a vulnerability

Please **do not open a public issue** for a suspected security bug — it would
give attackers a head start.

- **Preferred:** open a **private security advisory** on the repository
  (GitHub → Security → "Report a vulnerability",
  <https://github.com/dreamnight16/aifabric/security/advisories/new>). Private
  advisories are only visible to you and the maintainers.
- **If private advisories are not enabled**, or for immediate contact, send a
  report to the project maintainers by email so a fix can be coordinated before
  disclosure.

Please include, where possible:

- The component / endpoint / module and aifabric version.
- Steps to reproduce (a minimal config.yaml + request body is ideal).
- Whether the issue could be triggered by an untrusted peer or only by a
  `cluster_key` holder.
- Any mitigation you already applied.

We aim to acknowledge reports within a few days and to post a coordinated
disclosure once a fix ships.

## Best-effort support

Security issues are triaged on a **best-effort basis** — this is an Alpha
project with no SLA. We appreciate a private report and a reasonable disclosure
window; in exchange we will make every effort to confirm, fix, and credit you.

## Scope: use on trusted networks only

aifabric does **not** provide end-to-end encryption. `cluster_key` and provider
credentials are carried in plaintext HTTP headers, and peers may bind on
non-loopback interfaces.

- Use the loopback default, or a private authenticated overlay (Tailscale,
  WireGuard, ZeroTier), or terminate mTLS in front of `:4000` and `:9888`.
- **Do not expose the gateway or node-agent directly to the public internet.**
  A public bind requires strong `api_key`/`cluster_key`, a present rate limit,
  and the request-body cap, and should still be behind an encrypted transport.
