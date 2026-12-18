# `carplay/utils`

Cross-cutting utilities, without protocol dependencies.

- `__init__.py`: re-exports platform helpers and `start_daemon_timer`.
- `paths.py`: single source of truth for `data/` and `assets/`;
  `CARPLAY_DATA_DIR` allows the state directory to be moved.
- `json_store.py`: fault-tolerant JSON read/write used by settings, identity,
  and pairings.
- `platform.py`: operating system and interface detection, IPv4/IPv6 handling,
  Apple services on Windows, and tool availability.
- `redact.py`: masks identifiers and secrets in the console, UI, and reports;
  one output point for all emitted text.
