`hoglint check` exited 1. It fails this check on the problems under **Problems that block**.

**Problems that block**

```text
hoglint.ledger records 1 finding that the code no longer has.
  stale  model-registrations products.actions.backend.models.action.Action posthog.api.file_system.deletion registered  2 -> 1
  why: the ledger must equal the scan, so a fixed finding leaves the ledger.
  fix (safe): run `hoglint ledger shrink`, then stage hoglint.ledger. It removes stale lines and never adds one.
```

**From this PR: blocks**

hoglint blocks the rows in this section.

- None.

**From this PR: reports only**

These rows never block.

- None.

**From this PR: for a person's review**

These rows do not block by themselves.

- None.

**Not on lines this PR changes**

- None.

Advisory rows, which never block: 4863.
