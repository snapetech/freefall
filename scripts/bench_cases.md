# Reproducible button cases

Run these from a checkout with Freefall's Python environment active.
All data is generated locally. The destination must not already exist.

```sh
python scripts/bench_cases.py build .scratch/buttons --seed 11
python scripts/bench_cases.py validate .scratch/buttons
python scripts/bench_cases.py export .scratch/buttons --split regression > .scratch/regression.json
python scripts/bench_cases.py validate .scratch/regression.json
```

The generator draws three labeled controls. It creates 60 layouts, then
changes button order and instruction language independently. Each family
has two images and four questions. The target is unique, absent or ambiguous.
One seed gives 144 development cases, 48 regression cases and 48 holdout
cases. Compare configurations on identical file hashes. These are synthetic
variants, not 240 independent observations. The public seed provides no
protection against training contamination.

- `manifest.json` records seed, format, source, license, renderer and SHA-256
  digests. The root JSON files use stable key order.
- `cases.json` contains task text, pixel dimensions, visual controls and
  content-addressed JPEG references. Send only the task and JPEG to a
  vision model. Keep family, split and geometry on the scoring side.
- `answers.json` maps case IDs to a zero-based control index or the expected
  abstention. Bounds include the top and left and exclude bottom and right.
- `validate` checks the manifest, frames, geometry, label agreement, IDs and
  separation of families and images between splits. It re-renders frames,
  so use the same Pillow version and JPEG build. Digest checks establish
  consistency, not authorship. Use data from a trusted source.
- `validate` on a standalone JSON list checks dimensions, non-overlapping
  controls, IDs and target references for a scorer handoff. A hand-written
  task has no generator oracle, so this does not validate its meaning.
- `export` gives the local scorer a list of cases including answers, omitting
  image files and bookkeeping. Never use that list as a model prompt.

## Try twelve cases first

Use the pack built above. Both commands run in this checkout.

```sh
python scripts/bench_cases.py export .scratch/buttons --split regression --starter > .scratch/starter.json
python scripts/bench_cases.py validate .scratch/starter.json
```

Expect 12 cases and four position groups. Two layout families each supply
an English and a Chinese request, each repeated with the requested button
in a different, disjoint position. The four remaining cases show a missing
button and two identically named buttons, each in both languages. This
checks the handoff and the scoring setup. It gives no model accuracy data.

The exporter sorts by family and ID within the selected split. It takes
the first two distinct requested labels with paired positions and one
bilingual image for each negative case. It rejects incomplete pairs,
changed geometry or insufficient coverage. It never fills gaps from
another split. Omit `--starter` to export the entire split. Both exports
include answers and belong only on the scorer side.

With the optional [first-click scorer](https://github.com/walidboulanouar/freefall/pull/830)
in `../first-click`, preview its schedule without contacting a model.

```sh
python ../first-click/scripts/bench_click.py --suite .scratch/starter.json --plan
```

## Check a grounder's points offline

This uses only the current checkout and the starter above. Each call to
`ProviderGrounder.locate` gets the task and a frame built from the JPEG
at its original dimensions.

```sh
python - <<'PY'
import asyncio
import json
from collections import defaultdict
from pathlib import Path

from freefall.live import ProviderGrounder
from freefall.types import Frame
from scripts.bench_cases import jpeg


async def check(grounder, rows):
    pairs = defaultdict(list)
    for row in rows:
        i = row["target"]
        if type(i) is not int:
            continue
        frame = Frame(jpeg(row), *row["size"], t=0)
        p = await grounder.locate(row["task"], frame)
        left, top, right, bottom = row["controls"][i][2:]
        hit = p is not None and left <= p[0] < right and top <= p[1] < bottom
        pairs[row["family"], row["task"]].append(hit)
    return sum(map(sum, pairs.values())), sum(pair == [True, True] for pair in pairs.values())


rows = json.loads(Path(".scratch/starter.json").read_text())
g = ProviderGrounder("fake:scripted", None)
g.provider.scripts = ["click 1203 546"]
print(asyncio.run(check(g, rows)))
PY
```

Expect `(2, 0)` for seed 11 regression. The fixed point hits Edit in both
languages on one layout but misses after it moves. A pair requires both
positions for the same request. The maximum is eight hits and four pairs.

For a [local vision comparison](https://github.com/walidboulanouar/freefall/pull/1107),
pass your configured grounder to `check`. It makes eight calls. Use the
returned pixels directly, even for grid models. A `None` counts as a miss
on these positives. It can mean malformed output or an explicit refusal,
so this example skips the four missing or ambiguous cases.

This checks point location only. `locate` can return a point from `move`
or skip an invalid line before finding a pointer command. It reads the
whole response. Keep request times separate from the time to the first
command in #830.

## Derive one case

For the seed 11 pack above, crop out the first button and rescale the
remaining layout. The Edit button moves from index 2 to index 1.

```sh
python scripts/bench_cases.py derive .scratch/buttons --id layout-36-en-0 \
    --crop 971 514 1271 594 --size 225 60 > .scratch/view.json
python scripts/bench_cases.py validate .scratch/view.json
```

Try the same command with `--cover 1135 522 1136 523`. The overlapping
Edit button is now omitted and the answer is `TARGET_ABSENT`. Both
rectangles use left, top, right and bottom in original pixels. Only fully
visible buttons are redrawn. This transforms a synthetic layout, without
resampling a screenshot. Edges round to the nearest output pixel. The
command rejects an empty view or buttons too small for their labels.
Keep the new ID in the source family's split and retain the command to
reproduce the change.

For a hand-written task, start with a one-element scorer list like this:

```json
[{"id":"extra-1","family":"extra","size":[320,200],"task":"Click Next.","controls":[["button","Next",12,20,108,60]],"target":0}]
```

Validate the list file before use. Changing the target to 1 should fail
because there is only one visible button. Check the wording yourself.

To add an English button label to the generator, add a short distinct word
to `WORDS` and build into a new directory. Check that the text fits. For a
new layout keep its variants in one split and test that at least one
incorrect label and overlapping rectangle are rejected. Bump the format
version if the scoring semantics change. Generated packs belong outside the
top-level benchmark report directory. No screen, provider or key is used.
