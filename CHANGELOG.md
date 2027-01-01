<!-- A1_DELIVER_PRE: public changelog is UTF-8 BOM + CRLF. -->
# Changelog

## 3.10.50 - 2027-01-02

- Replaced the stale skill document with the v1.3.5 eleven-space,
  three-chamber contract.
- Documented `engine_state`, explicit read profiles, and migration-only
  `state` / `raw_file` handling.
- Removed historical development journals and unused installed-layout
  metadata from the public source tree.

## 3.10.49 - 2027-01-02

- Enforced the v1.3.5 space and read-scope contract.
- Added cache isolation by query, result count and selected spaces.
- Added backup-first, idempotent legacy-space migration with cold storage.

