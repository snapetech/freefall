"""The model reads which control each past line was for, not only its number.

"Tell Ben and Anna that dinner is at seven": a chat app moves the chat just
written in to the top, so `press #2 (ok)` was Ben when it ran and is Anna in
the next list. A model that believed the line wrote to Ben twice and never to
Anna.
"""

from __future__ import annotations

import asyncio
import json
import re
from io import BytesIO

import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.safety.gate import SafetyGate
from freefall.server import Hub
from freefall.server.session import HEADER
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

TEXT = "Dinner is at seven"


class Chat:
    """The chat just written in goes to the top, as in WhatsApp or Teams."""

    def __init__(self, names):
        self.names, self.open, self.draft = list(names), None, ""
        self.sent: list[str] = []

    def controls(self):
        rows = [("row", name) for name in self.names]
        return rows + [("text", f"Chat with {self.open}"), ("field", "Message"), ("button", "Send")]

    def table(self):
        return [
            dict(n=i + 1, role=role, title=title, x=100, y=20 + 40 * i, w=400, h=30)
            for i, (role, title) in enumerate(self.controls())
        ]

    def run(self, line):
        if "#" not in line:
            return  # done
        role, title = self.controls()[int(re.search(r"#(\d+)", line)[1]) - 1]
        if role == "field":
            self.draft = json.loads(line.split(" ", 2)[2])
        elif role == "row":
            self.open = title
        elif self.draft and self.open:
            self.sent.append(self.open)
            self.names.remove(self.open)
            self.names.insert(0, self.open)
            self.draft = ""


class Checker(LocalDecider):
    """The built-in rules, and a made-up window counts as finished."""

    async def decide(self, questions, **kwargs):
        answers = await super().decide(questions, **kwargs)
        for answer in answers:
            if answer.name == "step_done":
                answer.probability = 0.7
        return answers


class Reader:
    """Knows only what the request says: who has the message is read from the
    confirmed commands, a bare number is looked up in this turn's list."""

    name = "fake:test"
    timing = None

    def __init__(self, who):
        self.who, self.history = who, []

    async def stream(self, messages, **kwargs):
        text = str(messages[-1].content)
        rows = dict(re.findall(r'#(\d+) row "([^"]+)"', text))
        self.history.append(re.search(r"Confirmed commands: (.*)", text)[1])
        pressed = re.findall(r'press #(\d+)(?: \(row "([^"]+)"\))? \(ok', self.history[-1])
        done = [name or rows.get(number) for number, name in pressed]
        left = [name for name in self.who if name not in done]
        if not left:
            yield 'done "Everybody has it."\n'
            return
        row = next(number for number, name in rows.items() if name == left[0])
        field = re.search(r'#(\d+) field "Message"', text)[1]
        send = re.search(r'#(\d+) button "Send"', text)[1]
        # Use a distinct message per chat so the task's duplicate-text guard
        # doesn't mask the stale-row-number bug this test isolates.
        yield f'press #{row}\ntype #{field} "{TEXT} for {left[0]}"\npress #{send}\n'


async def tell(monkeypatch, who, names):
    as_brain_host(monkeypatch, "windows")
    app, model = Chat(names), Reader(who)
    contexts, asked, state = [], [], None
    assess = SafetyGate.assess

    async def spy(self, cmd, frame, context="", **kwargs):
        contexts.append(context)
        return await assess(self, cmd, frame, context, **kwargs)

    monkeypatch.setattr(SafetyGate, "assess", spy)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *a, **k: model)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *a: Checker())
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")  # never used: the stub plans
    hub = Hub(Config(provider="openai:gpt-6-luna", decider="local", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
    seq = 0

    async def send(ws, kind, **data):
        await ws.send(json.dumps(dict(type=kind, data=data)))

    async def show(ws):
        nonlocal seq
        seq += 1
        buf = BytesIO()
        Image.new("RGB", (640, 640), (seq * 37 % 256, seq * 91 % 256, 60)).save(buf, "JPEG")
        await ws.send(HEADER.pack(1, float(seq), seq) + buf.getvalue())
        await send(ws, "media.frame.meta", seq=seq, display=1, width=640, height=640)
        await send(ws, "ax.elements", table=f"t{seq}", frame_seq=seq, frame=[640, 640], elements=app.table())

    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                client="freefall-windows/0.3",
                platform="windows",
                target_app="Chat",
                capture="app",
                mode="background",
                modes=["dry-run", "background"],
                capabilities=["ax.elements"],
                **owner_fields(),
                displays=[dict(id=1, width_pt=640, height_pt=640, scale=1, origin=[0, 0])],
            )
            while not hub.sessions:
                await asyncio.sleep(0.01)
            session = next(iter(hub.sessions))
            await show(ws)
            await session.ring.wait_first()
            await send(ws, "input.text.append", text=f"Tell {' and '.join(who)} that dinner is at seven")
            while state not in ("done", "stopped", "failed"):
                raw = await asyncio.wait_for(ws.recv(), 20)
                if isinstance(raw, bytes):
                    continue
                event = json.loads(raw)
                kind, data = event["type"], event["data"]
                if kind == "task.updated":
                    state = data["state"]
                elif kind == "confirm.request":
                    asked.append(data["summary"])
                    await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=True)
                elif kind == "computer.commands":
                    for c in data["cmds"]:
                        app.run(c["line"])
                        done = dict(cmd_id=c["cmd_id"], ok=True, at=float(seq))
                        await send(ws, "computer.command.results", results=[done])
                    await show(ws)
    return app, model, contexts, asked, state


@pytest.mark.parametrize("who", [["Ben", "Anna"], ["Anna", "Ben", "Carla"], ["Carla", "Ben", "Anna"]])
def test_everybody_gets_the_message_once(monkeypatch, who):
    app, model, contexts, asked, state = asyncio.run(tell(monkeypatch, who, ["Anna", "Ben", "Carla", "Dana"]))
    assert (app.sent, state) == (who, "done")
    assert f'press #{1 + ["Anna", "Ben", "Carla"].index(who[0])} (row "{who[0]}") (ok)' in model.history[1]
    # The gate reads the plain lines, so it asks about the sends and nothing else.
    assert len(asked) == len(who) and all("Send" in question for question in asked), asked
    recent = [context.split("Recent: ")[1] for context in contexts]
    assert any("press #" in lines for lines in recent)
    assert not any("Send" in lines or 'row "' in lines for lines in recent)
