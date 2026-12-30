[Freefall](../README.md) / [Guides](README.md) / Performance and project history

# Performance and project history

- [Why it feels fast](#why-it-feels-fast)
- [Freefall compared](#freefall-compared)
- [Roadmap](#roadmap)
- [Contributing](#contributing)
- [License](#license)

## Why it feels fast

- **Continuous screen, not screenshot turns.** Frames stream in as the screen changes, so the planner always sees a recent picture without waiting for a capture step.
- **Commands dispatched line by line.** The first click runs while the model is still writing the second line.
- **Quick judgments on a decision model.** Yes/no and pick-one questions go to a model built for them instead of the planner. On one screenshot, five typed judgments took 736 ms on the OpenAI Decisions API versus 2,619 ms to first text on the Responses API (single run, not a benchmark).
- **Risk checks overlap with streaming.** Each command is assessed as soon as its line arrives, so safety does not wait for the whole reply.

### Latency

From releasing the talk keys to the first acknowledged action, 20 runs each on an Apple M1 Pro, offline, with a simulated app that acknowledges in 20 ms:

| Request | Freefall alone (model answers at once) | With measured model times |
|---|---:|---:|
| Instant command ("scroll down"), no model | 23 ms p50, 27 ms p95 | 24 ms p50, 33 ms p95 |
| Type into a field (element command) | 46 ms p50, 56 ms p95 | 1,232 ms p50, 1,408 ms p95 |
| Click a pixel (waits for the safety decision) | 45 ms p50, 49 ms p95 | 1,678 ms p50, 1,816 ms p95 |

The model adds its time to first token: 1.2 s median for Gemini 3.1 Flash Lite through OpenRouter in our live runs. A pixel click also waits for one safety decision, about 0.4 s median on the OpenAI Decisions API; typing one plain line into an ordinary text field is checked locally instead, in microseconds. Speech to text is not included: add the time of the speech model you pick. Live mode (Gemini Live by default) hears, sees and answers in one session and is not in these numbers. Raw runs and the full tables: [BENCHMARKS.md](../BENCHMARKS.md), "Push to talk".

Measured from the end of speech to feedback, the first action and the first answer: [BENCHMARKS.md](../BENCHMARKS.md). The benchmark runs offline with no model or network (`make bench-speed`), and the page is rendered from the committed raw runs.

## Freefall compared

<p align="center">
  <img src="../assets/freefall-feature-compare.png" alt="Freefall compared with the two products in the table below on open source, models, platforms and price. Freefall: MIT, any model, macOS, free apart from your model usage.">
</p>

| | Freefall | OpenAI Skydive | HeyClicky |
|---|---|---|---|
| Open source | Yes, MIT | No | No (an old MIT snapshot exists) |
| Models | Any: OpenAI, Anthropic, Gemini, OpenRouter, local | OpenAI only | Chosen by the vendor |
| Platforms | macOS, Windows and Linux (Windows and Linux in preview) | macOS | macOS and Windows |
| Price | Free, you pay your model usage | ChatGPT Pro, from $100 a month | Free tier, $20 and $100 plans |

Details for other products as of December 2026.

## Roadmap

- Signed and notarized app downloads, so you do not need to build the app yourself.
- MCP server: more tools and remote brains.
- More providers and decision backends.
- Published latency benchmarks across models.

## Contributing

Pull requests are welcome. Tests run offline with no network and no real input. Read [CONTRIBUTING.md](../CONTRIBUTING.md) for setup and the rules that keep this safe to run on people's machines.

**How we review contributions.** Every change is reviewed by the maintainer before it lands. Since 15 December 2026, outside pull requests are not merged as they are: we port the change into our own tree with its tests, name the pull request in the commit and add its author as a co-author. Nothing lands unless `make ci` passes (every test offline, secret scan, dependency audit, workflow policy). The safety gate still asks before sends, deletes, purchases, payments and credentials, and no answer means no. Details in [CONTRIBUTING.md](../CONTRIBUTING.md#how-we-review-contributions).

```bash
make test                     # Python tests, then Swift tests (CI runs the same on macOS)
```

## License

MIT. See [LICENSE](../LICENSE).

The optional pointer lane talks to [Dexter-1 0.8B](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B) by Steelman Labs, whose model and [server code](https://github.com/Steelman-Labs/dexter) are licensed under Apache 2.0. Neither is bundled; you run the server yourself.

[All guides](README.md) · [Back to Freefall](../README.md)
