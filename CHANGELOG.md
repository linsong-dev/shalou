<!-- A1_DELIVER_PRE: public changelog is UTF-8 BOM + CRLF. -->
# Changelog

## 3.10.51 - 2027-01-02

- Added database-authoritative UID access, updates, deletion, space listing and statistics for unloaded objects.
- Added explicit per-operation space loading while keeping adapter instances empty by default.
- Added target relation indexing, endpoint validation, dangling-relation reporting and cascading relation deletion.
- Moved decay to a full authoritative database scan that can share the caller's single writer transaction.
- Removed wall-clock retrieval cancellation and made relation expansion use targeted database endpoint reads.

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

