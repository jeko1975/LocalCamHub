# Recovery and plate post-processing — 2026-10-24

## Measured bottleneck

Twenty completed clips from the existing recovery log contained 904 analysed
frames. Acquisition/preparation took 653.357 seconds and decoding/OCR took
74.864 seconds: approximately 90% of the observed wall time preceded OCR.
Acquisition includes device transfer, waits, remuxing and quota handling; this
measurement does not attribute the entire interval to Wi-Fi.

The diagnostic PC separately read three already acquired clips once (59.6 MB).
Model initialization took 0.817 seconds once; warm FFmpeg startup took
0.038–0.102 seconds. Recognition was about 36 ms/frame. Production already
reuses the historical OCR worker between clips, so another model pool would
not remove a repeated per-clip startup cost.

Overlapping the smaller stage can save roughly 10% on that initial sample;
even removing it entirely would yield only about an 11.5% throughput increase.
This is a bound from the sample, not a promised speed-up or a seven-day ETA.

## Implemented behavior

One SD transfer overlaps one historical OCR task, with at most two clips in
the handoff window. Metadata-only pending records, distinct read leases and
atomic completion checkpoints protect restart and quota behavior. Startup
contains a bad pending record within the historical job; it does not prevent
the gateway from starting. Cancellation cannot be cleared by a new deferred
cycle. Failed files are not marked as analysed.

Historical processes use below-normal Windows priority and a single decoder
thread. The live path and recording settings are unchanged. Completed-file
timings separate decoder wait and inference; diagnostic counters contain no
plate text, image, credentials or private camera metadata.

The new worker advertises its capabilities on the private pipe. Historical
detail uses the configured ROI plus four overlapping detail views, with at
most five detector calls and 32 OCR crops. Older workers retain the legacy
request format. Confidence 0.8 and two independent confirmations were preserved
in the field study. Adjacent chronological clips of the same lens now share
pending confirmations; overlapping timestamps cannot count twice.

## Quality findings and limits

The reviewed SD motion clips included non-vehicle activity. A private replay
of 108 frames from three clips gave four versus eight accepted frame votes
on the same known vehicle at 2 fps; two reviewed negative clips still yielded
no proposals. This proves improved margin on one positive, **not** a measured
increase in distinct vehicles or an overall precision/recall score.

Another inspected image contained a real but small plate on a stationary van.
Its detector/OCR scores remained below threshold even with detail. Repeated
candidates therefore cannot be counted as distinct vehicles. The historical
job had not yet reached its second camera; one stored historical reading was
not a complete seven-day result.

Already completed legacy analysis checkpoints are retained. The new detail
applies to subsequent processing; a versioned second pass over previously
analysed clips is separate follow-up work and has not been silently simulated
by resetting counters or deleting checkpoints.

## Field verification after deployment

Both expected executable hashes matched the server. Camera settings, archive
configuration, plate settings, gateway configuration, certificate/key and the
official SDK file remained unchanged. The same recovery resumed, and continuous
recording timestamps advanced. The first six measured new analysis completions
processed 183 frames in 37.745 seconds including 35.298 seconds of inference,
with zero reported job errors. The queue was empty at the check; later clips
continued to arrive. No additional confirmed historical plate was found in
those first six clips.

Three bounded load snapshots before deployment had maximum CPU 21%, versus
29% in three snapshots afterwards; disk queue remained zero and available RAM
remained over 11 GB. These are limited observations, not a guarantee about all
future load or every client's playback. Additional detail costs CPU and must
be assessed together with the independent recording workload.

A separate short comparison on the owner's first reference camera completed
at approximately 12 Mbps without a speed command. Sending the SDK-derived
speed command before START closed that camera's transfer. That candidate
remains off and was not included in the deployed transfer path. It does not
establish that every order of the SDK speed API is unsupported. Device/link
specific throughput on the slower camera still needs investigation.

## Validation

473 Python tests passed in the application tree and 475 in the generalized
tree, including two synthetic real-FFmpeg codec roundtrips in each. The
required three browser test files passed 36 checks per tree. Fourteen new
worker regressions and 23 queue/restart/confirmation regressions are included.
Two independently reproduced staging startup/cancellation findings were fixed
before integration. The final frozen CPU worker passed legacy and detail
requests on one private existing frame; no camera or database was involved.

The official SDK remains the production default for settings. Full replacement
is still incomplete; see [SDK coverage](SDK_COVERAGE.md) and the separate
[open-source reference review](SDK_OPEN_SOURCE_RESEARCH.md).


## Versioned reanalysis foundation — 2026-10-24

Private `plate_secondpass.py` adds an additive, explicit version ledger, a bounded
read-only selector with continuation after 1,000 scanned rows, and one-file
read-lease/revalidation. Unversioned completion never proves detailed analysis.
Marking a version requires actual EOF, no error/cancellation, the actual mode and
an exact worker capability. Existing job/pending/checkpoints are preserved.

The opt-in `Recognition.record(..., history={..., 'analysis_pass': token})`
checks the current semantic profile and configuration signature. Event aliases
deduplicate the same camera/lens/text at a symmetric strict distance below 60s,
before any snapshot/quota allocation. Different texts/lenses or returns at 60s
remain distinct. No real second pass or server DB migration was started.

Missing: runner, global historical-OCR exclusion, scheduling/UI, persistent pass
cursor/cancel lifecycle and EOF hook. A selector result is not an atomic snapshot
across databases. A future runner must acquire the shared exclusion and recheck
the recovery state, retention, signature, capability, completion and pending
state, then pin/revalidate the file. Old multi-lens records are conservatively
excluded. The existing seven-day acquisition keeps priority; no SD redownload is
needed for a future analysis of retained files. Model changes require a semantic
profile bump; a runtime model-file digest is not included in this foundation.

Field check at 14:22 UTC: the unchanged job had analyzed 317 clips, reaching
19 October 06:37 UTC on its first camera, with zero errors and two historical
readings (two different OCR strings). The second camera had not started.
Both retained readings had valid JPEG crops and an existing indexed video.
One additional reading appeared after the detailed worker upgrade, but this is
not a controlled before/after recall comparison or human plate confirmation.
The running service and both continuous recordings remained active.


## Ordinary historical analysis now records verified versions

`Backfill.process_file` returns an explicit ProcessOutcome. New ordinary clips
record a semantic version only after a complete decoder EOF, successful finalizer,
stable configuration/mode and a single transaction covering version, legacy
completion and pending removal. Zero exit with a truncated final JPEG is rejected.
Old completed markers are preserved without promotion. Schema migration failure
degrades the historical job and leaves the gateway startable.

DETAILv1 certification requires its capability and debug metrics, five detector
calls per frame, bounded integer OCR calls and zero detail errors. Partial or
unverifiable detail retains valid readings and ordinary file completion, with
no certified version, attempted_spec preserved and no false LEGACY certification.
Actual legacy mode records LEGACY. These hooks apply to new ordinary analyses;
the second-pass runner/shared OCR exclusion/cancel lifecycle remain unimplemented.

Deployment check at 15:33 UTC: same seven-day job, 362 completed clips, three
historical automatic readings, zero errors. The first new DETAILv1 version row
was committed for an indexed 78,213,309-byte, 300-second recording; its signature
matches the current settings, its legacy marker is present and pending is absent.
All previous completion markers were preserved. The large first transfer kept
writing while the file count stayed still, explaining that pause in the count;
this was not a stopped job. Network versus SD/device cause remains unproved.
The official SDK, OCR worker, TLS and configuration hashes stayed unchanged.
The gateway alone was restarted by the existing deployer. Both continuous
recordings advanced. Offline verification: 558/560 Python tests (two optional
AAC tests skipped per project), 36 required browser tests per project, private
repository CI successful and source-tree hygiene clear for 145 tracked files.
No second-pass runner was enabled and XML device_info remains a synthetic-only
candidate with a recorded first-camera wire rejection; no replacement SDK was
selected in production.
