"""Exercise the registered planner adapters against local protocol fixtures.

    python scripts/bench_provider.py --profile openai-compatible

All profiles are offline. The report distinguishes declared image support,
the actual request, and the command parsed from a controlled response. It
makes no claim about a hosted model or a provider's availability.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from functools import partial
from io import BytesIO
from unittest.mock import patch

import httpx
from PIL import Image

from freefall.commands import MUTATING, Command, LineParser, coordinate_space
from freefall.config import Config
from freefall.providers import Frame, Message, ProviderError, ToolSpec, _http, get_provider
from freefall.providers.fake import FakeProvider

# Vendor -> wire format. Profiles are reviewed code, never modules from an input file.
PROFILES = {
    "openai-compatible": "chat",
    "openrouter": "chat",
    "vercel": "vercel",
    "openai": "responses",
    "gemini": "gemini",
    "gemini-computer-use": "cu",
    "anthropic": "messages",
    "fake": "fake",
}
SCENARIOS = ("single", "fragmented", "empty", "no_usage", "refused", "timeout")
CLICK = ToolSpec(
    "click",
    "Click a point",
    {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
)


def events(wire: str, scenario: str) -> list[dict]:
    """The same point sent through text, a native action, or tool arguments."""
    text = "click 500 500\n" if wire == "gemini" else "click 32 16\n"
    pieces = [] if scenario == "empty" else [text[:3], text[3:]] if scenario == "fragmented" else [text]
    usage = scenario != "no_usage"
    tokens = {"input_tokens": 17, "output_tokens": 5} if usage else {}
    if wire == "responses":
        return [dict(type="response.output_text.delta", delta=x) for x in pieces] + [
            dict(type="response.completed", response={"usage": tokens})
        ]
    if wire == "messages":
        return (
            [dict(type="message_start", message={"usage": tokens})]
            + [dict(type="content_block_delta", delta={"type": "text_delta", "text": x}) for x in pieces]
            + [dict(type="message_delta", usage=tokens), dict(type="message_stop")]
        )
    if wire in ("gemini", "cu"):
        if wire == "cu":
            args = {"x": 500} if scenario == "bad_tool" else {"x": 500, "y": 500}
            parts = [{"functionCall": {"name": "click_at", "args": args}}] if pieces else []
            if scenario == "fragmented":
                parts.insert(0, {"thought": True, "text": "ignored"})
        else:
            parts = [{"text": x} for x in pieces]
        result = [{"candidates": [{"content": {"parts": [part]}}]} for part in parts]
        if usage:
            result.append({"usageMetadata": {"promptTokenCount": 17, "candidatesTokenCount": 5}})
        return result
    if wire == "vercel" and scenario in {"fragmented", "bad_tool"}:
        args = ['{"x":32,', '"y":16}'] if scenario == "fragmented" else ['{"x":32}']
        deltas = [
            {"tool_calls": [{"index": 0, "function": {"name": "click" if i == 0 else "", "arguments": s}}]}
            for i, s in enumerate(args)
        ]
    else:
        deltas = [{"content": s} for s in pieces]
    result = [{"choices": [{"delta": delta}]} for delta in deltas]
    if usage:
        result.append({"choices": [], "usage": {"prompt_tokens": 17, "completion_tokens": 5}})
    return result


def image_frame() -> Frame:
    buf = BytesIO()
    Image.new("RGB", (64, 32), "white").save(buf, "JPEG")
    return Frame(buf.getvalue(), 64, 32, t=0)


def sent_image(body: dict, frame: Frame) -> bool:
    """Inspect the actual image part, not an input flag or model name."""
    for msg in body.get("messages", []) + body.get("input", []) + body.get("contents", []):
        parts = msg.get("parts", msg.get("content"))
        if not isinstance(parts, list):
            continue
        for part in parts:
            image = part.get("image_url", {})
            if (image.get("url") if isinstance(image, dict) else image) == frame.data_url():
                return True
            for key in ("source", "inline_data", "inlineData"):
                if part.get(key, {}).get("data") == frame.b64():
                    return True
    return False


def has_tool(body: dict) -> bool:
    for spec in body.get("tools", []):
        functions = spec.get("functionDeclarations", [spec.get("function", spec)])
        if any(fn.get("name") == CLICK.name and fn.get("parameters") == CLICK.parameters for fn in functions):
            return True
    return False


async def probe(vendor: str, scenario: str) -> dict:
    wire = PROFILES[vendor]
    row = dict(profile=vendor, scenario=scenario, live_model="untested")
    if wire == "fake" and scenario in {"timeout", "refused"}:
        return dict(row, verdict="not_applicable")
    body = {}
    frame = image_frame()

    def reply(request):
        body.update(json.loads(request.content))
        if scenario == "refused":
            return httpx.Response(403, json={"error": {"message": "fixture refusal"}})
        if scenario == "timeout":
            raise httpx.ReadTimeout("fixture timeout")
        stream = "".join("data: " + json.dumps(event) + "\n\n" for event in events(wire, scenario))
        return httpx.Response(200, text=stream + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    # CLI-only, serial probes. Isolate both the client pool and adapters which
    # instantiate their own client. All credentials and base URLs are synthetic.
    cfg = Config(key_envs={})
    cfg.base_urls = {k: "http://127.0.0.1:1" for k in cfg.base_urls}
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reply), trust_env=False)
    with (
        patch.object(httpx, "AsyncClient", client),
        patch.object(_http, "_clients", {}),
        patch.object(cfg, "api_key", return_value="fixture"),
    ):
        if wire == "fake":
            model = FakeProvider(
                script=" " if scenario == "empty" else "click 32 16\n", chunk=3 if scenario == "fragmented" else 64
            )
        else:
            model = get_provider(vendor + ":fixture", cfg)
        parser = LineParser(width=64, height=32, space=coordinate_space(model))
        commands = []
        chunks = 0
        error = None
        try:
            async for chunk in model.stream([Message("user", "Click the center")], images=[frame], tools=[CLICK]):
                chunks += 1
                commands.extend(parser.feed(chunk))
            commands.extend(parser.flush())
        except ProviderError:
            error = "provider_error"
        except (TimeoutError, httpx.TimeoutException):
            error = "timeout"
        finally:
            await _http.aclose_all()

    clicks = [(c.args["x"], c.args["y"]) for c in commands if isinstance(c, Command) and c.verb == "click"]
    requested = bool(model.calls and model.calls[0]["images"] == 1) if wire == "fake" else sent_image(body, frame)
    forwarded = has_tool(body) if wire != "fake" else None
    timing = model.timing
    tokens = [timing.input_tokens, timing.output_tokens]
    expected_error = {"refused": "provider_error", "timeout": "timeout"}.get(scenario)
    expected_click = scenario in {"single", "fragmented", "no_usage"}
    operations = [c for c in commands if isinstance(c, Command) and c.verb in MUTATING | {"release", "point"}]
    checks = {
        "images": bool(model.supports_images and requested),
        "tool_schema": forwarded is None or forwarded == (wire in {"vercel", "cu", "responses"}),
        "error": error == expected_error,
        "command": (
            len(commands) == 1
            and clicks == [(32, 16)]
            and commands[0].args["button"] == "left"
            and commands[0].args["count"] == 1
        )
        if expected_click
        else not operations,
    }
    if expected_click:
        checks["timing"] = (
            timing.first_token_at is not None
            and timing.done_at is not None
            and timing.request_start <= timing.first_token_at <= timing.done_at
        )
        checks["usage"] = tokens == ([None, None] if wire == "fake" or scenario == "no_usage" else [17, 5])
        if scenario == "fragmented" and wire not in {"cu", "vercel"}:
            checks["incremental"] = chunks > 1
    return dict(
        row,
        declared_images=model.supports_images,
        image_in_request=requested,
        tool_schema_sent=forwarded,
        coordinate_space=parser.space,
        chunks=chunks,
        parsed_clicks=clicks,
        usage=tokens,
        error=error,
        failures=[k for k, v in checks.items() if not v],
        verdict="passed" if all(checks.values()) else "failed",
    )


async def report(profiles):
    rows = []
    for vendor in profiles:
        cases = list(SCENARIOS)
        if PROFILES[vendor] in {"vercel", "cu"}:
            cases.append("bad_tool")
        for scenario in cases:
            try:
                rows.append(await probe(vendor, scenario))
            except Exception:
                # An adapter exception must not leak credentials or hide subsequent probes.
                rows.append(
                    dict(
                        profile=vendor,
                        scenario=scenario,
                        verdict="failed",
                        failures=["adapter_error"],
                        live_model="untested",
                    )
                )
    counts = {key: sum(r["verdict"] == key for r in rows) for key in ("passed", "failed", "not_applicable")}
    return dict(schema="provider-contract-v1", offline=True, summary=counts, trials=rows)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--profile", action="append", choices=PROFILES, help="repeat to select adapters (default all)")
    args = p.parse_args(argv)
    out = asyncio.run(report(dict.fromkeys(args.profile or PROFILES)))
    print(json.dumps(out, indent=2))
    return int(any(row["verdict"] == "failed" for row in out["trials"]))


if __name__ == "__main__":
    sys.exit(main())
