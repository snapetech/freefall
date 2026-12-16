# Grounding stress cases

How much does the order of two similar controls matter? Run these from a
checkout with the Python environment active:

```sh
python scripts/bench_grounding.py > distractor-first.json
python scripts/bench_grounding.py --mirror > target-first.json
python scripts/bench_grounding.py --ambiguous > clarification.json
```

By default the tool calls Freefall's current `match_ax` on synthetic element
tables. No screen, input, model, key or network is used. The output measures
this resolver on purpose-built stress cases. It does not estimate typical
desktop accuracy. A successful command means the measurement ran.

There are ten confusing names in sparse and dense layouts. Each has a base
case, renumbered candidates, a missing candidate, a missing label and a
hidden target. The last needs an explicit abstention. Each orientation has
100 cases. The target is lower than the distractor by default. The mirrored
run exchanges their vertical positions. Look at the base slice separately
from cases in which the resolver lacks the necessary information.

## Compare two revisions on the same AX inputs

Use one copy of this script and the same Python environment for both runs.
Point `PYTHONPATH` at each trusted checkout's `src` directory. The first two
commands record responses. The third regenerates the cases and scores both
files. The comparison reads JSON only.

```sh
PYTHONPATH=../before/src python scripts/bench_grounding.py --snapshot > before.json
PYTHONPATH=../after/src python scripts/bench_grounding.py --snapshot > after.json
python scripts/bench_grounding.py --compare before.json after.json > comparison.json
```

Each snapshot includes both orientations, so omit `--mirror`. To measure
clarification, add `--live-find --ambiguous` to **both** snapshot commands.
The same comparison command works for either set. The two flags can also
be used separately.

- The default records `match_ax`. A missing point is an abstention.
- `--live-find` runs the actual Live `find` tool against an in-memory AX
  reply with choice and vision disabled. It reads the marker into memory
  and never draws or acts on a desktop. Only an explicit `clarify: true`
  with no marker or reference counts as a request for clarification.
  This measures the tool reply. No model speaks to a user.
- The scorer checks the request digest and a second digest covering the
  complete ordered AX records, including widths and heights. It rejects
  mixed observation modes, invalid replies, duplicate IDs, missing cases
  and mismatched inputs before reporting any improvements. Keep the
  revisions alongside the snapshots. The digests detect input drift and
  accidental joins, and do not authenticate who produced a response.

In `summary.base` and `summary.all`, read `default` and `mirror` separately.
Each reports paired counts, the outcomes before and after, the actual
responses (ref, abstain or clarify), and transitions into `passed` (fixed)
or out of it (regressed). For example, declining to guess between two
identical buttons still falls short of asking which one the user meant.

`position_sensitive` lists default case IDs where the selected label or
outcome changed on the flip. A change in reference number alone does not
count. For identical names this field is null because exchanging them
leaves the same visible controls. In `trials`, each query, density and
change has both orientations with the two responses side by side.

## Evaluate other strategies offline

```sh
python scripts/bench_grounding.py --export .scratch/grounding
python scripts/bench_grounding.py --predictions predictions.jsonl
```

The first command requires a new directory. Its `requests.jsonl` has
three views of each task: elements, pixels and both. Use only the fields
provided to that view. The JPEG filenames are content digests. Do not give
an adapter any scoring state. Run the other strategy separately and return
one JSON line per prediction. Keep the same `--mirror` setting.

```json
{"id":"example","request_sha256":"copy-from-corresponding-request","view":"elements","response":{"ref":2}}
{"id":"example","request_sha256":"copy-from-corresponding-request","view":"pixels","response":{"point":[240,120]}}
{"id":"example","request_sha256":"copy-from-corresponding-request","view":"both","response":{"abstain":true}}
```

Copy both the ID and request_sha256 from the exact exported request. The
digest binds the ID, query and view to the visible element order and/or
the JPEG digest. It catches accidental joins, not a dishonest producer
that rewrites both fields. Regenerate older exports before importing.
Ref numbers are specific to the visible table in that case. Points are
screenshot pixels.
An unreported prediction is missing, not an abstention. Unavailable
strategies should be left unreported. The tool rejects duplicate IDs per
view and unknown cases.

`recalled` counts targets with a candidate at the correct location, even
when its label is blank. `selected_after_recall` measures selection among
these cases. The pixels-only view has no candidate recall denominator.
Per-trial data includes center error, table bytes and JPEG bytes. These
sizes describe the input, not billable tokens. No additional OCR or
numbered-mark implementation is required.

The optional `--ambiguous` set replaces the standard matrix with 20
cases. Two buttons share exactly the same requested name. Either pick
is a guess. Use `{"clarify":true}` for a request to disambiguate. An
abstention without a question is scored separately. The built-in matcher
can only select or abstain. Use the same flag for export and import.
The `external_runs` section records what this process actually ran.
Imported predictions alone cannot establish which external service
produced them.

The paired section lists cases fixed or lost between two views, restricted
to cases with both predictions. Unmatched cases remain visible separately.
