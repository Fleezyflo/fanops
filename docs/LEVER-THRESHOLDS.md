# Lever thresholds — selection-layer mechanics

> generated; ENGINEER-owned mechanics — to change one, edit the named symbol + regenerate. Listed for operator review + approval.

| NAME | current value | what it controls | raising | lowering | edit |
|------|---------------|------------------|---------|----------|------|
| `MAX_OVERLAP_FRAC` | 0.5 | two picks overlapping more than this fraction of the shorter span are deduped | fewer near-duplicate picks survive | more overlap allowed | `src/fanops/moments.py::MAX_OVERLAP_FRAC` |
| `filter_peaks_by_intensity` terciles | `lo_thr = scores[n//3]`, `hi_thr = scores[(2*n)//3]` | what score counts as high/low energy for the peak filter | stricter slice (fewer peaks kept) | looser slice | `src/fanops/signals.py` → `filter_peaks_by_intensity` |
| `EOF_TOLERANCE_S` | 0.5s | pick may extend past probed EOF by this much | more EOF overrun tolerated | stricter EOF bound | `src/fanops/moments.py::EOF_TOLERANCE_S` |
