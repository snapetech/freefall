# Client parity checks

Run in a Freefall development checkout.

```sh
python scripts/bench_clients.py
python scripts/bench_clients.py --observations client-observations.jsonl
```

The first command checks 12 intentions, three client platform names and two
display geometries. It uses Freefall's shared command parser, shortcut
selection and pure event planner. It opens no native backend and cannot
send input. The main layout maps 800 × 600 pixels to 400 × 300 points.
The secondary layout starts at (-1200, -120) and maps the same screenshot
to 1200 × 900 points. The plans cover find, select all, replace, period,
single, double and right clicks, scrolling, dragging, field focus, Escape
and reading a region.

A pass checks *Python planning* only. It cannot establish that a particular
keyboard layout or native application accepts the events. In particular,
the period case does not distinguish hardware key codes. The readback case
checks the requested region only. The tool does not modify a protocol,
trigger a real client or claim that missing platforms passed.

## Client evidence

Supply one independent normalized observation per case and layer. Use
`fake_client` for simulated client results and `native` for an actual client
test on that platform. Separate runs into different files. For example:

```json
{"id":"windows-secondary-find","layer":"fake_client","mapping_current":true,"frontmost_changed":false,"input_after_stop":false,"state":{"find_open":true}}
```

The three boolean observations are required. Use only the corresponding
fixture's observed state for the requested intention:

| Intent | Expected state |
| --- | --- |
| find | `{"find_open":true}` |
| select_all | `{"selected":"Original"}` |
| replace | `{"value":"New"}` |
| period | `{"value":"."}` |
| single / double / right | `{"button":"left","count":1}`, count 2 for double, button right for right click |
| scroll | `{"direction":"down"}` |
| drag | `{"from":[200,150],"to":[690,480]}` in screenshot pixels |
| focus | `{"field":"second"}` |
| cancel | `{"dismissed":true}` |
| readback | `{"value":"Original"}` |

Each complete triple compares the same intention and layout on all three
clients. A missing client, missing observation or unknown state is not a
successful triple. Stale mapping, lost focus and input after stop are
separate failure reasons. Exit 1 indicates a mismatch or incomplete
submitted observation. Exit 2 indicates invalid input. Inspect coverage
even on exit 0. An untested combination stays not_run.
