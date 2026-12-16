# Comparing raw benchmark reports

This script only reads local JSON. No providers or clients run.

```sh
python scripts/bench_compare.py benchmarks/speed-step9-before.json benchmarks/speed-step9-after.json --left click --right click
python scripts/bench_compare.py results.json results.json --left planner/headless --right live/headless --metric end_to_first_ms --json
```

Use the first example on committed speed runs. For native `bench live`
files select one mode/client on each side. For a `click-v1` report select a
provider on each side. When one file holds several providers or clients,
supply the path twice. The two sides must use the same type of report and
clock. Endpoint-only replays have no task success flag and are not accepted.

## Interpretation

- Success counts include all recorded attempts, including failed ones.
  p50 and p95 are recomputed with inclusive linear interpolation over
  successes with a recorded time. This deliberately differs from the
  nearest-rank p95 displayed by `bench live`. Missing times stay missing.
- For click-v1, a provider with no position check or no passed check
  contributes no times, even if a fixed point hit one layout repeatedly.
  Pass counts, losses and improvements remain available. Each side uses
  its own position evidence. Inconsistent evidence is rejected. For older
  click-v1 reports without either position field, timings are withheld for
  the built-in fixed control and for a single point repeated across
  distinct positive frames with a miss. The check covers both pixels
  and model coordinates in the same space. A fixed `norm1000` point
  can map to different pixels on different frame sizes. Other legacy
  times are descriptive only and cannot establish a passed check.
- For the speed fixture, a click action series contributes times only if
  at least two planned runs all passed with action times. If any run
  records `acted`, every run must record exactly one left click and the
  series must cover both Search button placements. A fixed point or
  movement within one button withholds side percentiles and paired
  changes for that series (`unverified_click_positions`). If every
  click row omits `acted`, historical times remain descriptive only
  and cannot verify movement. Other scenarios and clocks keep their
  usual timing rules.
- The paired latency change is the median of right minus left for the same
  case and repeat, restricted to pairs where both succeeded and both
  produced the selected clock. A negative change is faster on the right.
  Never compare this value without the two success rates and paired count.
- JSON adds loss and recovery IDs, failure reasons and one-sided samples.
  Duplicate keys are errors. A mismatched trial plan, incompatible settings
  or differing input fingerprints suppresses paired estimates and exits 1.
  Parse or usage errors exit 2. A valid comparison exits 0 even if it
  identifies a regression.
- For 20 or more case families, the script resamples whole families 2,000
  times using a fixed seed and reports the central 95% interval for the
  difference in success rates in percentage points. Repeated trials of a
  single case do not count as new families.
- Legacy metadata is incomplete. Treat those results as descriptive.
  Compare one scenario at a time, and independently verify the same
  workload, endpoint, machine, model versions and a single changed
  condition. This script does not certify equivalence or declare a winner.
