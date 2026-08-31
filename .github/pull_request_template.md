## What does this PR do? / Summary

<!-- A short description of the change and why it's needed. -->

## Related issue(s)

<!-- Reference any issues closed or addressed, e.g. Fixes #123 / Closes #123. -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Refactor / internal cleanup
- [ ] Docs / config / packaging
- [ ] Test-only

## Test plan

<!-- How is this verified? Be specific and copy-pasteable. -->

- [ ] `./setup.sh` (or `pip install -e '.[dev]'`) succeeds
- [ ] `python -m pytest` passes (add/update tests as needed)
- [ ] `ruff check .` is clean
- [ ] If behavior changed, `python -m pytest --cov=aifabric --cov-fail-under=80` passes

Describe manual steps if relevant:

```bash
# e.g. start a single-node mesh and curl the gateway
```

## Security / compatibility notes

<!-- All contributions are held to the security and topology rules in
     docs/security.md. Flag any of these that changed. -->

- [ ] No config.yaml, `.env`, or real secrets committed.
- [ ] No new endpoint/model field leaks peer hostname or identity (de-identified).
- [ ] No ambient proxy dependency (all httpx clients `trust_env=False`).
- [ ] Non-loopback bind guards / auth behavior unchanged or intentionally updated.

## Checklist

- [ ] Code follows the repo style (ruff/black/isort; small focused files).
- [ ] Adds or updates tests for new behavior.
- [ ] Updates README / docs / CHANGELOG where user-facing.
- [ ] No unrelated changes bundled in this PR.
