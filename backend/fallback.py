"""One more try: a step whose model fails before it says anything moves to the next model, once.

Only before the first output event (text, a tool call, thinking): after that the first model has been
paid for part of the answer, and a second model would bill the whole answer again.
No host imports, so test_fallback.py runs with plain Python.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

Route = tuple[str, str]  # (gateway, model)

# Event kinds that cost nothing and say nothing: a failure after only these is still "before any text".
QUIET_KINDS = frozenset({"status", "usage", "ping", "heartbeat"})


@dataclass
class Switched:
    """The first model failed before any output; the step goes on on ``to``."""
    from_route: Route
    to: Route
    why: str


@dataclass
class GaveUp:
    """Every model tried failed before any output: (route, its error) in the order tried."""
    errors: list[tuple[Route, str]] = field(default_factory=list)

    def message(self) -> str:
        """The real errors, each with the model that gave it."""
        parts = []
        for i, ((_g, m), why) in enumerate(self.errors):
            parts.append(f"{m} failed: {why}" if i == 0 else f"then {m} also failed: {why}")
        return "Ducky Auto: " + "; ".join(parts) if parts else "Ducky Auto: no model answered."


def kind_name(event: Any) -> str:
    """'text_delta' for StreamEventKind.TEXT_DELTA or a plain string kind."""
    k = getattr(event, "kind", "")
    return str(getattr(k, "name", None) or getattr(k, "value", None) or k).lower()


async def stream_with_retry(
    first: Route,
    open_stream: Callable[[str, str], AsyncIterator[Any]],
    next_route: Callable[[Route, str], Awaitable[Route | None]],
    *,
    error_of: Callable[[Any], str] = lambda ev: str(getattr(ev, "error", "") or ""),
    cancelled: Callable[[], bool] = lambda: False,
    tries: int = 2,
) -> AsyncIterator[tuple[Route, Any]]:
    """Yields (route, event) for each event passed on, a (route, Switched) before a second try and a
    (route, GaveUp) when no try said anything. An error before any output is held back, never yielded,
    so the chat shows one answer or one error. An exception after output re-raises for the caller."""
    route = first
    errors: list[tuple[Route, str]] = []
    for attempt in range(max(1, tries)):
        started, failure = False, ""
        stream = open_stream(*route)
        try:
            async for ev in stream:
                kind = kind_name(ev)
                if kind == "error" and not started:
                    failure = error_of(ev) or "error"
                    break
                if kind not in QUIET_KINDS:
                    started = True
                yield route, ev
        except Exception as exc:
            if started:
                raise
            failure = str(exc) or type(exc).__name__
        finally:
            close = getattr(stream, "aclose", None)
            if failure and close is not None:
                try:
                    await close()
                except Exception:
                    pass
        if not failure:
            return
        errors.append((route, failure))
        if attempt + 1 >= tries or cancelled():
            break
        nxt = await next_route(route, failure)
        if not nxt or nxt == route:
            break
        yield route, Switched(route, nxt, failure)
        route = nxt
    yield route, GaveUp(errors)
