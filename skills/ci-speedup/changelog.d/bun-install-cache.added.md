- **2026-12-01** — OPT61 detects Bun installs whose install cache is not
  persisted, resolving the cache directory the way Bun does
  (`BUN_INSTALL_CACHE_DIR`, `bunfig.toml`, `BUN_INSTALL`, `XDG_CACHE_HOME`,
  then `~/.bun/install/cache`) and counting a cached `node_modules`, a sticky
  disk or a local action as persistence (#521).
