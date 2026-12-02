# Motion-optimized continuous recording

Off by default. In Archive / Direct recording select the cameras under Motion optimization, sensitivity1..100(default60), and before/after margin0..120s(default15). This selection does not start recording. Only newly closed selected continuous segments are eligible; never SD copies or preexisting files.

A single low-priority FFmpeg decoder samples2fps at320x180. Whole static segments can be removed after a valid complete analysis, future-context check and90s grace. Motion/uncertain/error/queue overload keep the file. Neighbouring segments are retained for the chosen margin; no transcoding or slicing. Very short/small movement can be missed; lighting/noise can retain extra footage. Increase sensitivity to retain more.

Known saved plate events protect their interval from this optimization. Plate history/screenshots are untouched. Ordinary oldest-first continuous quota rotation still applies separately; SD and continuous quotas remain independent. CPU is bounded by one decoder/thread and20s deadline. Queue8/pending16; stalled decisions keep videos rather than blocking recording indefinitely. Counters reset with the server.

The implementation never infers no motion from missing plate recognition. Disable the camera checkbox to keep all subsequent continuous segments again.
