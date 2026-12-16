# Reaction trials

This offline reader accepts the FixtureApp JSONL events proposed in
[#167](https://github.com/walidboulanouar/freefall/pull/167). It does not
require that patch to run the included synthetic checks. It cannot start a
client, capture a screen or inject a click.

```sh
python scripts/bench_reaction.py --emit-demo 11 > demo.jsonl
python scripts/bench_reaction.py demo.jsonl
python scripts/bench_reaction.py headless.jsonl --compare overlay.jsonl
```

Without a path it scores the synthetic controls. All timings in those
controls are invented to test the arithmetic. The two inputs in the last
example must come from trials with identical stimuli. To compare a model
or client, keep the other setting and the machine, display scaling, input
mode and capture conditions fixed. Add non-sensitive model, client, device
and mode labels to the start record if available. Missing labels are listed
by the comparator.

An instrumented fixture can also put `scale` (positive display scale),
`overlay` (boolean), `controlledWindow` and `permissionsGranted` (booleans)
on its start event. These are optional extension fields. Missing evidence
remains null. A negative window or permission check on any event stops the
reader. A pair with different display scales or inconsistent checks is
rejected. Vary the client setup (including its overlay) or the model,
keeping the other fixed. These fields document what the recorder reported.
The reader never inspects live OS permissions or authenticates a log.

## Input

A start record contains `event` set to `start`, `seed` and `plannedTrials`.
Each `trial` record has a one-based trial number, `slot`, `delayMs`,
`outcome`, `misses`, and optional `visibleAtNs` and `hitAtNs`. A final
`summary` carries the number of recorded trials in `trials`. The reader
recomputes elapsed time from the fixture's monotonic timestamps, retaining
timeouts and cancellations. An incomplete run cannot be paired.

For changing targets the optional fields below form an extension for
synthetic or independently instrumented fixtures. They are not assumed
to exist in the native logs.

- `signal` identifies the source, such as ax or pixel. `variant` names the
  stimulus. `changes` and `attempts` contain objects with `atNs` and `slot`
  on the fixture clock. A change sets the current valid slot, or null when
  the original target disappears. A click on a retired position counts as
  stale. Without attempts the stale count stays unknown.
- A slot is a screen position. For replacements, give the initial trial,
  changes and attempts a nonempty `targetId` identifying the control
  instance. A new control in the same slot needs a new ID. Clicking the
  old instance counts as a stale attempt. Without these IDs such a change
  cannot be scored. An original stationary trial needs only the slot.
- `withheld` is only valid after disappearance with no attempted click.
  A clean hit and a recovery after a miss are always counted separately.
  An ambiguous event order, contradictory result or privacy stop invalidates
  the input. The reader cannot retroactively protect a capture.
- Optional `brainMarks` include `clock` set to `session` and the four mapped
  seconds `frame_t`, `decided_t`, `posted_t`, `acked_t` for the same action.
  The three stage intervals are computed within that clock. No timestamp
  from this group is subtracted from the native draw time.

The fixture's first draw is a proxy for visibility. Median and nearest-rank
p95 use successful activations, including recoveries. The comparison reports
the median of right-minus-left differences for paired hits only. Always
inspect misses, first hits, cancellations and timeouts as well. The 96
generated trials are contract checks, not real observations.
