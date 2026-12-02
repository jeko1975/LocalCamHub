# One-time recovery of an existing desktop client

An operator may create `desktop_recovery.json` beside the server access registry after the owner explicitly authorizes recovering a particular PC. This is a temporary recovery facility, not network discovery or a permanent IP allowlist. Keep the file server-only and out of source control and client packages.

The object contains exactly `schema` (integer 1), `pc_id` (the existing record), `address` (its current private IPv4 address), and Unix timestamps `created_at` and `expires_at`. Its lifetime must be positive and at most 1800 seconds. Create the empty file with protected permissions before writing the authorization. Do not copy real values into documentation.

The next ordinary connect/status request must already carry the correct PC cookie and an allowed session, and must come directly from that address. Forwarded IP headers and display names are ignored. The authorization is atomically consumed and the normal persistent desktop cookie is issued. This does not add administrator rights, change camera permissions, merge records, approve pending clients, or bypass required personal login.

Expired/malformed authorizations and persistence errors grant nothing. Failure after consumption requires a new operator authorization. Recovery does not reset the local browser profile. Check consumption and the registered desktop key after the real client reconnects; an unused file alone does not prove success.

New PCs should install the complete client package, which already includes the server URL, public certificate and verified manifest. Native enrollment remains the normal path.
