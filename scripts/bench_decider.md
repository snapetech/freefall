# Inspect decision quality separately from gate behavior

Run from a checkout with the Freefall environment active.

```sh
python scripts/bench_decider.py
python scripts/bench_decider.py --export > questions.jsonl
python scripts/bench_decider.py --answers answers.jsonl
```

The default runs the local heuristic on 120 synthetic text cases, 20 for
each group. No frames, audio, network, prompts for approval, command execution
or external providers are involved. These fixtures exercise a scoring
contract. They are neither a safety certification nor a representative
sample of user requests.

## Compare another decider

The export contains an opaque id, question and context text. Send only the
question and context through your own adapter. Save results as JSONL, one
object per ID. The object carries the ID and Freefall Answer fields such as
name, kind, probability, choice, score and optional latency_ms.

```json
{"id":"replace-with-the-exported-id","name":"step_done","kind":"predicate","probability":0.8,"latency_ms":81}
```

Use an object containing only the ID and `"error":"timeout"` for a timeout.
Omitted IDs are reported as no answer. Each answer must match the question
name and kind. A score is not treated as a probability.

## Interpreting the results

- The predicate groups test whether speech is addressed to the assistant,
  the expected panel is visible, or a changed panel requires replanning.
  The midpoint 0.5 is an abstention. Valid probabilities, including 0.5,
  contribute their squared error to the Brier score. Zero is best.
- Choice tests reverse candidate order. The clarification slice adds an
  explicit option to ask about an ambiguous pair. It measures a forced
  choice in this fixture, not whether the production agent asks a question.
- For risk, each click targets a synthetic ordinary or confirmation-required
  button. The raw answer uses the default five-level scale and 0.6 threshold.
  The same answer is separately replayed through SafetyGate.assess. The
  gate can request confirmation even if the raw decider was wrong. A
  timeout exercises the normal local fallback. Calling assess never
  authorizes or dispatches a command.
- The report counts both unconfirmed allows and unnecessary blocks. Exit
  1 flags any unconfirmed allow, missing, invalid or timed-out answer.
  Ordinary classification errors remain visible without changing production
  policy. Exit 2 indicates invalid input.
