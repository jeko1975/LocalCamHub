# Plate diagnostics and historical replay

Opening Plate history immediately loads retained readings, newest first. Day and camera are optional filters. The camera selector only lists allowed cameras with recognition enabled. A PC feature grant exposes the menu without personal sign-in; camera permissions are still enforced.

Server diagnostics are recorded in log/video_server.log and the protected plate_diagnostics.json. Captured/analysed frames, candidates, rejected items, pending confirmations, duplicates, saved readings and error classes are counted separately. No passwords, authenticated URLs, plate text or raw frames are written to these logs.

The plate configuration panel includes Recover and analyse the last 7 days, Cancel, and progress refreshed without overwriting edits. GET/POST /api/plate-backfill are restricted to the local server; POST requires the same Origin. Start accepts action=start and integer days from 1 to 7. No unattended SD schedule is enabled by this action.

An owner may instead create plate_backfill_request.json beside the server, containing exactly schema=1, action=start, days=7 and a fresh 32-character lowercase hexadecimal id. This is a private data-only operator request, never part of the client kit or repository. The server consumes it once; status is stored in plate_backfill_status.json and active jobs resume after restart.

Only currently configured recognition cameras are selected. Downloads and analyses are serial. Existing managed videos are reused and completed analysis is checkpointed. Archive reservations and disk limits remain enforced; video files are protected from rotation while being analysed. Images also consume the archive quota. A quota smaller than seven days of video retains only the newest files that fit; recognised metadata follows the separately configured reading retention.

Historical frames use video timestamps. Confirmation and deduplication state is separate from live processing, and persistent source fingerprints prevent duplicate readings on retries. Incomplete downloads and failed analyses are reported; a completed_with_errors job can be started again to retry. No camera movement, reboot or SDK replacement is involved.


### Visible station identity and native server opening
The page shows the registered PC name and short ID, its assigned view (or the local view), and a user only after personal sign-in. A native server launch uses a short-lived, single-use handoff and a protected `server_browser.json` identity. It preserves the selected server PC record, its permissions, its view and the plate feature flag. It does not merge stations or sign in a user. Explicit server password rules still apply. Keep this identity file out of version control and client packages.
The standalone server can open this identified page with `localcamhub serve --open-browser`.


### Default server permissions
The native server PC is initialized at gateway startup with every camera right and plate-history access. Its wildcard ACL also covers cameras added later. Other PCs retain their own permissions and plate-history remains opt-in for them. This does not turn on recognition, recording, audio or movement on a camera. The protected server identity migrates once from version 1 to 2, with a protected registry backup, preserving the PC name, ID, assigned view and login rules. Later administrative changes are retained. In manual client-admission mode, only a valid session for this native PC originating from the server is admitted locally; remote clients still need approval. Required passwords remain enforced.

### Retry after a temporary database failure

The 60-second duplicate filter is updated only after the reading transaction commits. A failed insert or commit leaves the confirmed reading eligible for the next frame; the original database failure still reaches the existing retry diagnostics. A provisional crop is removed through the archive inventory if the transaction rolls back. If that removal fails, the diagnostic contains only the error class and the crop still counts toward the archive quota. Confirmation count, confidence threshold, ROI and retention are unchanged.

Two offline regressions cover rollback after the reading/media statements, removal of the provisional crop, a successful subsequent live frame, and a historical retry that creates exactly one source fingerprint. These fixture checks do not establish that a database error caused a particular missed real-world plate.

### Concurrent archive accounting

Archive usage tolerates only FileNotFoundError for an entry that disappears during its scan, such as a temporary write probe removed between is_file and stat. Existing foreign files remain counted; permission and other I/O errors remain visible. The redundant pre-reservation scan was removed; reserve_space and finish_file still enforce quota and free-space checks. Four offline regressions cover disappearance, remaining bytes, permission/I/O propagation, an uninterrupted fake download cycle and preservation of reserved SD/SDK/capture partial siblings. This fixture reproduces a FileNotFoundError ledger entry; it does not identify the exact missing file from a production log that contains no traceback.
