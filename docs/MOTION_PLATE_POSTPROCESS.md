# Plate OCR after motion detection

New camera option `postprocess_motion`, off by default, in Plate recognition.
Requires continuous recording already selected manually or via `record_video`;
this option never starts recording. New closed segments with positive motion
are queued for detailed local OCR. Motion pruning remains an independent choice.

One low-priority consumer, eight pending videos, one retry per file per run.
An independent lease protects each queued/active file within the existing quota.
Journal replay restores only already queued IDs, never scans the old archive.
Queue overload, failures and skipped motion checks are shown in the panel.
The file is retained on failure; ordinary oldest-first quota rotation can act
again once its analysis lease is released. No SD recovery is started or reset.

The existing live OCR remains active. Confidence, confirmations, ROI and history
retention stay configured by the same controls. Detailed OCR uses the established
worker capability handshake. Saved passages retain video time and exact same
text/camera/lens within less than60s is deduplicated in both live/post orderings
before allocating another JPEG. Every config change/revocation is rechecked
through the final write under the recognition lock. Frames outside the actual
catalogued video interval are rejected rather than creating unplayable passages.

No guarantee every plate is readable; resolution, lighting and camera view still
matter. SDK selection, PC identities/permissions/views and two independent archive
quotas are unchanged. New installations leave the option disabled.
