# Local model evidence cards

This is a review aid. It never edits the catalog, declares a model tested
or contacts a provider. A model name, ping or mocked transport report alone
is insufficient. Supply a native Live report or a click-v1 task report
together with an explicit manifest.

```sh
python scripts/bench_model_card.py evidence/manifest.json > card.json
python scripts/bench_model_card.py evidence/manifest.json --previous card.json --as-of 2026-12-16
```

The manifest and reports stay local. Report paths are relative to the
manifest directory. Replace each placeholder with the actual value,
including SHA-256 digests of the exact raw files. Use short, non-sensitive
labels for the gateway, device and policy. Never put an endpoint URL, local
path, private data or credential in a metadata label.

```json
{
  "provider":"openrouter:MODEL",
  "revision":"MODEL_REVISION",
  "gateway":"public-route-alias",
  "role":"planner",
  "client":"headless",
  "device":"test-machine-class",
  "checkout":"FULL_COMMIT_SHA",
  "coordinate_space":"pixels",
  "policy":"default-profile-v1",
  "prompt_sha256":"PROMPT_DIGEST",
  "dataset_sha256":"DATASET_DIGEST",
  "source":"model",
  "recorded_on":"2026-12-01",
  "expires_on":"2027-01-01",
  "report":{"file":"results.json","sha256":"REPORT_DIGEST"}
}
```

Set source to `control` for scripted controls, and to `model` only for real
observations. The optional expiry date is set by the reviewer. The example
dates do not prescribe any lifetime. A native report is selected by role
(live or planner) and client (headless or overlay). It lacks an authoritative
model ID, so the card always flags that the binding comes from the supplied
manifest. For click-v1 reports the provider, prompt and dataset must match.
Use a separate manifest for each provider.

Optional supporting entries (adapter, tools, share) can each supply a
relative file and digest for a provider-contract-v1, tool-traces-v1 or
benchmark-summary-v1 artifact. They are identified as context only, never
counted as additional successful model trials.

The card separates recorded success from completion over the planned set.
Missing evidence, expiration, failures and scripted responses are visible.
The nominal 95% Wilson interval is shown only for at least 20 complete
observations, one per distinct family. Distinct names alone cannot prove
independence. Only independently sampled families justify interpretation.
Median latency uses successful timed rows. For click-v1, the selected
provider must have passed a position check. A provider with no check or
no passed check keeps its success counts and gets a flag explaining the
missing median. Other providers cannot supply that evidence. Inconsistent
checks are errors. For older click-v1 reports without either position
field, the card flags `legacy_fixed_point` for the built-in fixed control
or for a single point repeated across distinct positive frames with a
miss. It checks both pixels and model coordinates in the same coordinate
space. For example, a constant `norm1000` point can map to different
pixels as frame size changes. Other legacy times remain descriptive only.
They cannot establish a passed position check.
Scripted speed reports are outside the card's two input formats.

A prior identity comparison
requires matching route, revision, policy, environment, code and test
configuration. A descriptive percentage-point change additionally needs
two complete reports with the same clock and planned count. It is not a
paired estimate. The card never transfers a prior verdict. Click conditions
are recorded as data for reproducing the run, never as a command to execute.

An exit of 0 means a card was generated, even if it flags problems. All
cards require manual review. Exit 2 indicates malformed or inconsistent
evidence. File digests detect accidental mismatches and cannot authenticate
the source of a report.
