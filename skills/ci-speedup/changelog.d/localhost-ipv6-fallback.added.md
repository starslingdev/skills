- **2026-12-30** — OPT127 reports a drilled test step that passed after its
  connections to the IPv6 loopback address `::1` were refused or timed out and
  then reached `127.0.0.1` on the same port. A server announcing the address it
  listens on is not read as a connection, and one replayed cached test task
  withholds the log. It credits no saving, and its agent prompt asks for a
  timed `localhost` against `127.0.0.1` comparison before the client and server
  are made to agree (#664).
