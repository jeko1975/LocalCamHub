# Grouped plate history

The history opens with one entry per exact OCR plate text, newest passage first. The count applies to the selected date/camera filters and to cameras the current PC/user may access. Opening **Mostra tutti i passaggi** lists the retained readings across all authorized cameras and dates, newest first, with their original image and video link. **Tutte le targhe** returns to the overview.

The overview image belongs to the newest passage with a video still available in the server archive. If that passage has no image, the UI says so instead of substituting an older image. With no retained video, the group still opens its readings. Each passage preserves the existing archived playback / supported microSD lookup behavior.

Grouping does not remove database records, merge similar OCR strings, modify recognition thresholds or start recording. Retention and archive quota are unchanged. Authorization is checked before and after background reads, and media requests retain their existing checks. Pagination is applied after grouping. Older clients may continue using the flat history endpoint.

API: `GET /api/plate-events?group=plate` returns groups and their `preview`; `GET /api/plate-events?passages=<opaque-reading-id>` returns occurrences of the selected plate. The actual plate text is never needed in a URL. Existing camera/day/offset parameters remain supported.

The isolated production gateway was reconstructed from the previously verified base `04c247eea`, the existing day-first patch and `grouped-plates-production.patch` (apply zero-context patches with `git apply --unidiff-zero`). This release changes only the history handler in `plate_recognition` and `site/events.js`. The Recognition class, official SDK selection, import set, recording and recovery modules were compared against the previous executable. Source-only SDK candidates and the private replay permit remain excluded from production.

Validation: full Python and browser-script suites, eight HTTP grouping/permission tests, navigation/race/crop UI tests, synthetic browser preview, frozen-module comparisons and official SDK gate check. Test videos and plate texts are artificial.
