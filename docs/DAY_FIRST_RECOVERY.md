# Calendar-day historical recovery

Manual SD recovery processes each server-local calendar day across selected
cameras, then advances to the next day. First/last windows are clipped; local
midnight is converted separately across 23/25-hour daylight-saving days.

The existing job, per-camera cursors, file IDs, pending journal and quota are
preserved. A camera already ahead skips only its own completed windows. There
is still one transfer, one cycle ID and cumulative counters. Scheduled archive
behavior is unchanged. Previously completed files are not downloaded again.

Historical confirmation state is isolated per camera/lens within the same job,
bounded to configured channels (maximum 64). Alternating cameras at midnight
does not discard valid consecutive votes. Gap/order, job/error/restart reset,
confidence, confirmation count and duplicate-timestamp rules remain unchanged.

The production hotfix is based on 04c247eea plus only camera_archive and the
history block in plate_backfill; it excludes later undeployed SDK candidates
and ordinary-permit changes. The official SDK stays selected in production.

On Windows the DST test requires the optional timezone database `tzdata`.
LocalCamHub CI installs `.[test]`; this is not a production dependency.
