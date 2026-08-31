---
name: Bug report
about: Report a problem with aifabric
title: "[Bug] "
labels: bug
assignees: ''
---

<!-- Thank you for reporting. Please fill in the fields below so we can
     reproduce the issue. Never paste real API keys, cluster keys, or config
     secrets into an issue. -->

**Describe the bug**

A clear and concise description of what went wrong.

**Reproduction**

Steps to reproduce the behavior:

1. Config used (sanitized, e.g. `self.node_id` / `cluster_key` redacted):
2. Command started (e.g. `aifabric serve --config ...`)
3. Request sent (the exact curl / client code and headers)
4. Observed vs. expected output

**Environment**

- aifabric version: `aifabric --version`
- Python version: `python --version`
- OS / distro:
- If GPU-related: `nvidia-smi` output summary
- Single node or multi-node mesh?

**Logs / stack trace**

Paste the relevant error output or `--log-level debug` logs.

**Screenshots / supporting files**

If applicable, add screenshots or redacted config to help explain.

**Additional context**

- Is this reproducible on a fresh clone with `./setup.sh`?
- Does it happen with a specific peer, model, or task type?
