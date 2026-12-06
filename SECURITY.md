# Security Policy

## Supported Versions

Only the latest release line receives security fixes. Please upgrade to the newest release
(`agentstore-*-<platform>.tar.xz` on the Releases page) before reporting.

| Version        | Supported |
| -------------- | --------- |
| Latest release | yes       |
| Older releases | no        |

## Reporting a Vulnerability

**Please do NOT open public issues for security reports.**

Report vulnerabilities privately via
[GitHub Security Advisories](../../security/advisories/new). You will get an acknowledgment as
soon as practicable, and we will coordinate a fix and disclosure timeline with you.

When reporting, please include:

- A clear description of the issue and its impact
- Steps to reproduce / a minimal proof of concept
- Affected versions and environment (platform, deployment topology)

## Scope Notes

- **Credentials**: AgentStore keeps object-storage credentials in the user's own config
  (`~/.agentstore/config.yaml` / `exports`) -- never paste real keys, tokens, or bucket names into
  issues. Our repo runs secret scanning (gitleaks) in pre-commit and CI; report suspected leaks
  privately.
- **Data plane**: memories, sessions, and artifacts are stored in the user's own bucket
  (MinIO/EOS/S3-compatible). Transport security, bucket ACLs, and endpoint TLS are deployment
  concerns outside the project's code scope, but design-level weaknesses in how AgentStore uses
  them are in scope.
- **Plugin / MCP surface**: hook-driven OpenCode plugin and MCP endpoints run locally by default;
  treat untrusted content from tool outputs as untrusted input.

Thank you for helping keep AgentStore and its users safe.
