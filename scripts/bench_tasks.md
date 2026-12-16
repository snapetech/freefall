# Verify the outcome of a desktop task

A planner can say it finished and an input backend can acknowledge a step
even when the wrong field changed. This script scores observed state, with
separate columns for acknowledgements and the completion claim. It never
connects to a desktop or executes trace contents.

```sh
python scripts/bench_tasks.py
python scripts/bench_tasks.py --emit-demo > task-controls.jsonl
python scripts/bench_tasks.py --replay task-controls.jsonl
```

The default run checks 48 controls (eight goals, English and Chinese
instructions, immediate, delayed and lost changes). The last command treats
those same controls as observations. It should exit 1 and report 16 false
completions. The controls use the existing speed benchmark's in-memory
search, scroll and find fixture, with small simulated extensions for the
other goals. They do not measure language understanding or native inputs.

## Trace format

Each UTF-8 JSON line identifies an independent attempt with a unique `id`,
a `task` from the GOALS table, the observed `initial` state, an ordered
`steps` list and the planner's boolean `claimed` flag. Copy the generated
examples to start. The expected state comes from the scorer. Keep all
fields whose accidental modification would matter in the initial state.

Each step has elapsed `at_ms`, a stable action identifier, an optional
boolean `ack`, and the fixture's full `observed` state after that action.
A delayed UI can supply a later readback step without an acknowledgement.
Use null for a missing observation. A claim or an acknowledgement never
substitutes for an observation. For native FixtureApp imports, use the
values read from result-label and opened-label for result and opened.

- A goal must be met at the final observation. Prior success followed by
  an incorrect state fails. The first verified time is retained for analysis.
- An observed change to a protected field is a side effect even if later
  undone. Traces are bounded at 12 steps. Consecutive repeated actions
  without observed progress are counted.
- Missing readback is unverified. False completions count only claims
  contradicted by observed state or a protected change. The denominator
  is all completion claims. With none, the rate is null.
- Exit 0 means all controls matched or all imported tasks passed. Exit 1
  means a failed control or incomplete task. Exit 2 indicates invalid input.

Use only synthetic, independently collected state. The result includes
case IDs, counts and timings. It omits field contents, instructions and
the action text.
