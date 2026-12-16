# Planner adapter checks

Run from the checkout with the Freefall virtual environment active.

```sh
python scripts/bench_provider.py > adapters.json
python scripts/bench_provider.py --profile openai-compatible --profile vercel
```

This command always runs offline, with a generated JPEG, dummy credentials
and HTTPX mock responses. It never captures a screen, posts input, reads a
model list or writes to `tested_models.json`. A pass means that the adapter
met the fixture's expectations. It says nothing about a particular hosted
model. An unexpected observation exits 1 and does not stop later probes.

## Reading a row

The transport inspects the actual outgoing image bytes and the optional
function schema. For the fake control it checks the image count at the
provider boundary instead. A text-command adapter can pass while
`tool_schema_sent` is false. Sending a tool declaration is also distinct
from converting a returned function call into a command.

The profiles exercise a single reply, fragments, an empty reply, missing
usage, an HTTP refusal and a read timeout. Fake has no HTTP refusal or
timeout. Those cases are marked not applicable. The Vercel and Gemini
Computer Use fixtures also check that incomplete arguments cannot produce
an action. An empty stream or a refusal passes its negative control only
when it produces no action and the expected error behavior.

For positive controls the parser must receive one left click at the center
of a 64 × 32 frame. Gemini text uses a 0–1000 grid. Gemini Computer Use
already converts its native action into pixels. Usage must remain unknown
when the fixture omits it. Timing checks cover event order only.

## Registering a profile

For another already-registered Chat Completions adapter with the same
contract, add its vendor to `PROFILES` with the value `"chat"`. For a new
protocol add the smallest representative events in `events`, teach
`sent_image` and `has_tool` the request shape and set explicit expectations
in `probe`. Include a negative test that removes the image or changes the
returned command. Keep vendor fixtures synthetic. Do not put keys or real
provider responses in tests. The mock client overrides are scoped to this
serial CLI. Do not run probes inside a live brain process.
