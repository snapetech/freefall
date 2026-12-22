"""Room for a model that thinks before it writes, on servers that count the
thought into max_tokens."""

from __future__ import annotations

import functools
from contextlib import aclosing

from .base import ProviderError

# LM Studio, vLLM, llama.cpp and Vercel's gateway count what a model thinks
# into max_tokens, so a thought longer than the planner's 600 tokens left no
# room for a command, and the task ended with "the planner returned no text".
# A reply that ends that way is asked for again with this much on top, and so
# is every later one. Not from the start: a server with a small context
# refuses a limit it cannot fit, and a model that does not think keeps the
# limit it always had.
THOUGHT_ROOM = 8192
# (server, model) -> the room it needs, or 0 when the server refused it. For
# as long as the brain runs: every task makes its own provider.
_rooms: dict[tuple[str, str], int] = {}


def has_thought(event: dict) -> bool:
    """A stream event with some of the model's thinking, under the names
    these servers use. It is never shown or run."""
    return any(
        choice.get("index", 0) == 0
        and isinstance(delta := choice.get("delta"), dict)
        and bool(delta.get("reasoning_content") or delta.get("reasoning"))
        for choice in event.get("choices") or []
        if isinstance(choice, dict)
    )


def with_thought_room(stream):
    """For a provider's `stream`, when it has a `thought_room`: ask again with
    that room when a thought reached the limit before any text. Nothing was
    shown or run by then. An empty reply without a thought ends the turn as
    before: more room would not change it (public #832). The empty chunks let
    the brain see a stop, which it looks for at every chunk."""

    @functools.wraps(stream)
    async def wrapped(self, messages, *, images=(), tools=(), max_tokens=800):
        def ask(room: int):
            self.thought = False
            return aclosing(stream(self, messages, images=images, tools=tools, max_tokens=max_tokens + room))

        server = (self.base_url, self.model)
        room = _rooms.get(server, 0) if self.thought_room else 0
        wrote = False
        try:
            async with ask(room) as reply:
                async for text in reply:
                    wrote = wrote or bool(text.strip())
                    yield text
        except ProviderError as exc:
            if wrote or not room or exc.status not in (400, 422):
                raise
            # The conversation grew and the room no longer fits this server.
            _rooms[server] = 0
            async with ask(0) as reply:
                async for text in reply:
                    yield text
            return
        refused = _rooms.get(server) == 0
        if wrote or room or refused or not self.thought_room or not (self.thought and self.timing.truncated):
            return
        first = self.timing
        yield ""  # stopped by now: the screen is not sent again
        try:
            async with ask(self.thought_room) as reply:
                async for text in reply:
                    _rooms[server] = self.thought_room  # the server took it
                    self.timing.request_start = first.request_start  # the wait includes both
                    yield text
        except ProviderError as exc:
            if exc.status not in (400, 422):
                raise
            # No room to give here: the reply stays the empty one it was.
            _rooms[server] = 0
            self.timing = first

    return wrapped
