# Minimal local benchmark summary

Run in Freefall's Python environment with one explicitly selected JSON
report. Review the result yourself before deciding whether to share it.

```sh
python scripts/bench_export.py benchmarks/speed-baseline.json --out summary.json
python scripts/bench_export.py benchmarks/speed-baseline.json --fixture-ids --out reproduction.json
```

The script recognizes speed, endpoint-replay, Live and click-v1 reports.
It does not scan a runs folder, read neighboring files, follow input
symlinks, post an issue or send anything over the network. The output is
a new local file. It will not overwrite an existing path. Publication
uses a hard link from a temporary directory on the same filesystem. An
unsupported filesystem returns an error instead of a partial export.

A fresh object is built from counts, one named clock, the median of
successful measured trials and a digest of that derived summary. The
digest is not a fingerprint of the source. Input paths, provider names,
model prose, notes, captions, actions, free-form errors, screenshots and
audio are never copied. Aggregation combines all groups, so keep one
condition per file if a comparison is intended. No tool can infer whether
a user considers even a count or timing sensitive.

## Locate an example in a known public fixture

Copy `summary_sha256` from a shared summary and check an explicitly chosen
candidate with the same export options. For the example above:

```sh
python scripts/bench_export.py benchmarks/speed-baseline.json --fixture-ids --match "$SUMMARY_SHA256"
```

The check writes nothing. Exit 0 means the derived fields match, exit 1
means they differ. Multiple inputs may have the same summary. Verify the
published commit, seed and the scenario/run pairs in `failed_fixture_runs`
before reproducing the case. An `aggregate_only` summary cannot locate a
particular trial. The file SHA-256 printed when writing an export covers
the entire exported JSON, including its wrapper. It differs from the
summary digest used for matching.

## Scope

- For speed, success uses the fixture result. For endpoint-only runs it
  means a detected end without an early cut. Live uses the verified outcome.
  Click uses the final trial verdict. A missing clock is not zero.
- Click-v1 timing is checked separately for each provider. A provider
  without a passed position check contributes no times. All its trials
  still count toward success and failure totals. Invalid or inconsistent
  checks stop the export. For older files without either position field,
  the built-in fixed control and a single point repeated across distinct
  positive frames with a miss still get no timing. The check covers
  pixels and model coordinates in the same space. One `norm1000`
  point can map to several pixels as frame size changes. Remaining
  legacy times are descriptive only.
- In a speed file, click action times require at least two planned runs,
  each successful with an action clock. If any click run records
  `acted`, each must contain exactly one left click and the series must
  cover both Search button placements. Movement within a single button
  is insufficient. If the field is absent throughout, legacy clocks
  remain descriptive only and cannot verify movement. Other scenarios
  are unaffected. `timing_withheld_groups` counts affected providers or
  scenarios without naming them or including any recorded action.
- Only `--fixture-ids` adds the seed and failed scenario/run pairs. It is
  limited to the known speed fixtures. Do not use this option with private
  data. A seed alone does not reconstruct hardware, versions or run order.
- Unknown report shapes, invalid row fields, duplicate trials or JSON keys,
  inconsistent counts and reported privacy stops refuse the export. A new
  format must be reviewed before adding it. The exporter is not intended
  for arbitrary untrusted files or a guarantee of anonymization.

Exit 2 means that no summary was published. The input is never modified.
