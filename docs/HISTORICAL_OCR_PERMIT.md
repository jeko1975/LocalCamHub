# Historical OCR permit and ordinary Backfill hook

The source Backfill owns one `ocr_permit` and holds it throughout ordinary
`process_file`, including decoder cleanup and record-thread drain. Idle workers
remain reusable on success; cancellation and failures stop decoder/worker before
release. Repeated cancellation cannot detach cleanup. Unknown child state closes
the permit instead of allowing a second analysis. Queue leases remain unchanged.

No replay runner, scheduler, UI, persisted pass cursor or active-recovery gate
relaxation exists. A future replay must use this SAME Backfill instance/worker,
revalidate under existing configuration/storage locks, and manage confirmation
and configuration context. Do not call ordinary process_file inside replay hold.

This is in-process, same-event-loop cooperative exclusion; not a cross-process
lock. The active clip is not preempted and queued ordinary work has priority.
No production replacement SDK, network change or additional SD transfer is enabled.
The compiled production gateway is unchanged by this source-only integration.
