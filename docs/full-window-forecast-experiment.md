# Full-window historical-forecast experiment

## What we tested

The lag-only model uses forecasts at the prediction hour and the preceding three hours to predict rain over the next four hours. This experiment asked how held-out historical performance changes when a freshly trained model can also use forecasts for the rest of that window. It compared lag-only features (A) with forward-window forecasts (B), retraining and testing both at several historical cutoffs. The production pipeline now implements versioned full-window features, but these numbers are **not** a measurement of its live performance.

**This is not a test of live prediction performance.** Open-Meteo's historical feed stitches together successive forecast runs, so later-hour inputs in the archive may include updates that were not available when a live prediction would have been made. This input-provenance skew means an improvement here does not establish the same gain with one live forecast. The production implementation also enforces exact UTC hourly gaps, complete COSMOS half-hour labels, an exclusive daily cutoff and purged fixed split boundaries; these results do not measure that exact production path or the weekly champion comparison.

**Method.** One frozen Open-Meteo historical-forecast and COSMOS snapshot, 2023-05-12 00:00 UTC to 2026-12-01 00:00 UTC (exclusive). Preselected exclusive cutoffs: 2026-06-01, 2026-09-01, 2026-12-01. Each run starts 2023-05-12, makes fresh chronological 60/20/20 splits, purges four-hour boundary crossings, and retrains both arms with the same seed and the production train/calibration recipe. A uses anchor/lag inputs; B adds timestamp-aligned leads, including the end-hour precipitation totals. Both use the same complete COSMOS-labelled anchors; test was not used to tune either model. Input hashes, full feature lists, split boundaries, per-anchor outputs and runs are in the **private directory outside the checkout**, not in this note. All three fits were replayed from that snapshot with identical per-anchor scores.

| Cutoff (exclusive) | Train end / validation end (UTC, first next-fold anchor) | Test period (UTC) | Test hours / rain hours | A F1 | B F1 | ΔF1 (pp) | A / B precision | A / B recall | A / B FP; missed rain | A / B Brier | A / B threshold |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026-06-01 | 2025-03-12 04:00 / 2025-10-22 02:00 | 2025-10-22 02:00–2026-05-31 19:00 | 5,322 / 1,375 (25.8%) | .605 | .726 | +12.17 | .447 / .582 | .932 / .967 | 1,584 / 956; 93 / 46 | .120 / .096 | .23 / .28 |
| 2026-09-01 | 2025-05-05 23:00 / 2026-01-03 03:00 | 2026-01-03 03:00–2026-08-31 19:00 | 5,760 / 1,268 (22.0%) | .576 | .651 | +7.51 | .422 / .489 | .907 / .972 | 1,578 / 1,289; 118 / 35 | .121 / .096 | .29 / .28 |
| 2026-12-01 | 2025-06-29 11:00 / 2026-03-16 19:00 | 2026-03-16 19:00–2026-11-30 19:00 | 6,196 / 1,001 (16.2%) | .589 | .688 | +9.97 | .489 / .570 | .738 / .868 | 771 / 655; 262 / 132 | .102 / .075 | .34 / .36 |

B improved F1 at every cutoff, averaging about **10 percentage points** higher than A: from just below 0.6 to nearly 0.7. False positives and missed rain were also lower in every run. The test periods overlap, so these are not three independent estimates of the gain.

The experiment did not deploy a model or move `@production`. The private input snapshot and per-anchor scores remain outside the checkout; no live-performance delta is established here. See [deployment.md](deployment.md#full-window-model-rollout) for the release and rollback procedure.
