"""Run: py -3 -I backend/test_fallback.py"""

from __future__ import annotations

import asyncio
import enum
import os
import sys
import tempfile
import types
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from fallback import GaveUp, Switched, stream_with_retry  # noqa: E402


@dataclass
class Ev:
    kind: str
    text: str = ""
    error: str = ""


def collect(agen) -> list:
    async def go():
        return [x async for x in agen]
    return asyncio.run(go())


def scripted(plan: dict):
    """open_stream for stream_with_retry: each model plays its script; ``calls`` records who ran."""
    calls: list[str] = []

    async def open_stream(_g: str, m: str):
        calls.append(m)
        for step in plan[m]:
            if isinstance(step, Exception):
                raise step
            yield step
    return open_stream, calls


def nexts(*routes):
    queue = list(routes)

    async def next_route(_failed, _why):
        return queue.pop(0) if queue else None
    return next_route


def test_error_before_text_tries_the_next_model_once() -> None:
    open_stream, calls = scripted({"a": [Ev("status"), Ev("error", error="429 busy")],
                                   "b": [Ev("text_delta", "hi"), Ev("done")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts(("g", "b"))))
    assert calls == ["a", "b"]
    events = [e for _r, e in out]
    assert [type(e).__name__ for e in events] == ["Ev", "Switched", "Ev", "Ev"], events
    assert events[1].to == ("g", "b") and events[1].why == "429 busy"
    assert not any(isinstance(e, Ev) and e.kind == "error" for e in events)  # the held error never shows
    assert out[-1][0] == ("g", "b")


def test_exception_before_text_also_moves_on() -> None:
    open_stream, calls = scripted({"a": [RuntimeError("connection reset")], "b": [Ev("text_delta", "hi")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts(("g", "b"))))
    assert calls == ["a", "b"] and isinstance(out[0][1], Switched)


def test_both_failing_gives_one_error_with_the_real_reasons() -> None:
    open_stream, calls = scripted({"a": [Ev("error", error="boom one")], "b": [Ev("error", error="boom two")],
                                   "c": [Ev("text_delta", "never")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts(("g", "b"), ("g", "c"))))
    assert calls == ["a", "b"]  # once, never a third model
    last = out[-1][1]
    assert isinstance(last, GaveUp) and sum(isinstance(e, GaveUp) for _r, e in out) == 1
    assert last.message() == "Ducky Auto: a failed: boom one; then b also failed: boom two"


def test_error_after_text_is_passed_on_and_not_retried() -> None:
    open_stream, calls = scripted({"a": [Ev("text_delta", "half"), Ev("error", error="cut off")],
                                   "b": [Ev("text_delta", "never")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts(("g", "b"))))
    assert calls == ["a"]
    assert [e.kind for _r, e in out] == ["text_delta", "error"]


def test_no_next_model_or_a_stopped_chat_gives_up_without_a_second_try() -> None:
    open_stream, calls = scripted({"a": [Ev("error", error="404 not found")], "b": [Ev("text_delta", "x")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts()))
    assert calls == ["a"] and isinstance(out[-1][1], GaveUp)
    open_stream, calls = scripted({"a": [Ev("error", error="stopped")], "b": [Ev("text_delta", "x")]})
    out = collect(stream_with_retry(("g", "a"), open_stream, nexts(("g", "b")), cancelled=lambda: True))
    assert calls == ["a"] and isinstance(out[-1][1], GaveUp)


# --- The whole step through AutoProvider.stream_turn, with a stand-in app and gateway -----------

class Kind(enum.Enum):
    STATUS = "status"
    TEXT_DELTA = "text_delta"
    TOOL_CALLS = "tool_calls"
    ERROR = "error"
    DONE = "done"


@dataclass
class StreamEvent:
    kind: Kind
    text: str = ""
    error: str = ""
    tool_calls: list | None = None
    usage: dict | None = None
    stop_reason: str = ""
    routed_model: str = ""


@dataclass
class ProviderMessage:
    role: str
    content: str
    thinking_blocks: list = field(default_factory=list)


class ModelInfo:
    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


MODELS = ["m-3", "m-2", "m-1"]  # Auto ranks newest first: m-3, then m-2, then m-1


def fake_host(script: dict, real_calls: list, keys: bool = True, models_load: bool = True) -> None:
    """A stand-in for the app's backend.plugin_api: one gateway "ga" with three models.
    ``keys=False``: a new PC with no AI connected. ``models_load=False``: its model list fails to load."""

    class Inner:
        def __init__(self, model: str) -> None:
            self.model = model

        async def stream_turn(self, *, system, messages, tools, cancel_event=None, cache=None):
            if system.startswith("Reply with the single word OK"):  # the health check passes for all
                yield StreamEvent(Kind.TEXT_DELTA, text="OK")
                yield StreamEvent(Kind.DONE, stop_reason="end_turn")
                return
            real_calls.append(self.model)
            how = script.get(self.model, "ok")
            if how == "raise":
                raise RuntimeError(f"{self.model} connection reset")
            if how == "fail":
                yield StreamEvent(Kind.ERROR, error=f"{self.model} said 500 overloaded")
                return
            yield StreamEvent(Kind.TEXT_DELTA, text=f"hello from {self.model}")
            if how == "text_then_fail":
                yield StreamEvent(Kind.ERROR, error="stream cut off")
                return
            yield StreamEvent(Kind.DONE, stop_reason="end_turn", usage={"input_tokens": 10, "output_tokens": 3})

    host = types.ModuleType("backend.plugin_api")
    host.ModelInfo, host.StreamEvent, host.StreamEventKind, host.ProviderMessage = (
        ModelInfo, StreamEvent, Kind, ProviderMessage)
    host.identity = types.SimpleNamespace(current=lambda: None)
    host.prefs_plugin_get = lambda _pid: {}
    host.resolve_gateway_credential = lambda g: "key" if g == "ga" and keys else ""
    host.gateway_providers = lambda: ["ga", "ducky_auto"]

    def fetch_models(_g, _key):
        if not models_load:
            raise ConnectionError("no network")
        return [ModelInfo(id=m) for m in MODELS]
    host.fetch_models = fetch_models
    host.get_model_info = lambda _g, _m: None
    host.get_llm_provider_registration = lambda g: (
        {"factory": lambda _key, model, **_kw: Inner(model), "plugin_id": "ga"} if g == "ga" else {})
    host.current_mode = lambda: "agent"
    sys.modules["backend.plugin_api"] = host


class Data:
    def __init__(self) -> None:
        self.d: dict = {}

    def get(self, k, default=None):
        return self.d.get(k, default)

    def put(self, k, v) -> None:
        self.d[k] = v

    def items(self, prefix: str = "") -> dict:
        return {k: v for k, v in self.d.items() if k.startswith(prefix)}


class FakeApi:
    plugin_id = "ducky-auto"

    def __init__(self, folder: str) -> None:
        self.folder, self.data, self.providers = folder, Data(), {}

    def local_dir(self, name: str) -> str:
        path = os.path.join(self.folder, name)
        os.makedirs(path, exist_ok=True)
        return path

    def register_llm_provider(self, pid, factory, **_kw) -> None:
        self.providers[pid] = factory

    def tool(self, **_kw):
        return lambda f: f

    def register_pipeline_node(self, *_a, **_kw):
        return lambda f: f

    def register_panel_rpc(self, *_a, **_kw) -> None:
        pass

    def log(self, *_a) -> None:
        pass

    def http_json(self, *_a, **_kw):
        raise AssertionError("a test never sends anything")


def run_turn(script: dict, **host) -> tuple[list, list, dict]:
    """(events the chat got, models that ran the real step, the logged row)."""
    sys.path.insert(0, os.path.dirname(HERE))
    real_calls: list = []
    fake_host(script, real_calls, **host)
    import backend  # the plugin package; backend.plugin_api above is the stand-in app
    from backend.analytics import StepLog

    with tempfile.TemporaryDirectory() as tmp:
        api = FakeApi(tmp)
        backend.register(api)
        provider = api.providers["ducky_auto"]("", "ducky-auto")

        async def go():
            return [ev async for ev in provider.stream_turn(
                system="You are Ducky.", messages=[ProviderMessage("user", "the timer never stops")], tools=[])]

        events = asyncio.run(go())
        rows = StepLog(api.local_dir("analytics")).rows(limit=5)
    return events, real_calls, (rows[0] if rows else {})


def texts(events: list) -> list[str]:
    return [e.text for e in events if e.kind == Kind.TEXT_DELTA]


def test_turn_first_model_fails_second_answers() -> None:
    events, calls, row = run_turn({"m-3": "fail"})
    assert calls == ["m-3", "m-2"], calls
    assert not [e for e in events if e.kind == Kind.ERROR], events
    assert texts(events) == ["Ducky Auto: m-3 failed before answering, so m-2 answered.\n\n", "hello from m-2"]
    routed = [e.routed_model for e in events if e.kind == Kind.STATUS]
    assert routed == ["ga:m-3", "ga:m-2"], routed  # the chat shows the switch to the model that answered
    assert row.get("retried") == 1 and row.get("model") == "m-2" and row.get("switched_from") == "ga:m-3", row
    assert not row.get("error") and "overloaded" in row.get("first_error", ""), row


def test_turn_exception_before_text_also_switches() -> None:
    events, calls, row = run_turn({"m-3": "raise"})
    assert calls == ["m-3", "m-2"] and texts(events)[-1] == "hello from m-2"
    assert row.get("retried") == 1


def test_turn_both_fail_shows_one_clear_error() -> None:
    events, calls, row = run_turn({"m-3": "fail", "m-2": "fail"})
    assert calls == ["m-3", "m-2"], calls  # one more try, never a third
    errors = [e.error for e in events if e.kind == Kind.ERROR]
    assert errors == ["Ducky Auto: m-3 failed: m-3 said 500 overloaded; then m-2 also failed: m-2 said 500 overloaded"], errors
    assert not texts(events) and row.get("error") == errors[0]


def test_turn_error_after_text_is_not_paid_twice() -> None:
    events, calls, row = run_turn({"m-3": "text_then_fail"})
    assert calls == ["m-3"], calls
    assert texts(events) == ["hello from m-3"]
    assert [e.error for e in events if e.kind == Kind.ERROR] == ["stream cut off"]
    assert row.get("retried") == 0


def test_turn_that_works_runs_once() -> None:
    events, calls, row = run_turn({})
    assert calls == ["m-3"] and texts(events) == ["hello from m-3"] and row.get("retried") == 0


def test_nothing_to_route_names_what_is_missing() -> None:
    from router import nothing_to_route

    assert nothing_to_route([], {})[0] == "no_ai"
    assert nothing_to_route(["ga"], {"ga": []})[0] == "no_models"
    assert "ga sent no list of models" in nothing_to_route(["ga"], {"ga": []})[1]
    assert nothing_to_route(["ga"], {"ga": ["m-1"]})[0] == "no_fit"  # models, but none could take the chat


def test_first_message_with_no_ai_connected_says_so() -> None:
    events, calls, row = run_turn({}, keys=False)
    assert calls == []  # nothing was sent to any model
    errors = [e.error for e in events if e.kind == Kind.ERROR]
    assert len(errors) == 1 and errors[0].startswith("Ducky Auto: No AI is connected yet"), errors
    assert "Settings → LLMs" in errors[0] and "Pick a model" not in errors[0], errors
    assert row.get("reason") == "no_ai" and row.get("error") == errors[0], row


def test_first_message_when_the_model_list_fails_says_so() -> None:
    events, calls, row = run_turn({}, models_load=False)
    errors = [e.error for e in events if e.kind == Kind.ERROR]
    assert calls == [] and len(errors) == 1 and "Ga sent no list of models" in errors[0], errors
    assert row.get("reason") == "no_models", row


def test_shared_event_names_no_ai_instead_of_other() -> None:
    from share import event_for

    row = {"task": "quick", "gateway": "", "model": "", "reason": "no_ai", "error": "Ducky Auto: No AI is connected yet."}
    ev = event_for(row, version="1", install_id="0" * 32, custom_rules=False)
    assert ev["props"]["error"] == "no_ai"  # was "other" before


def test_shared_event_counts_the_retry_without_error_text() -> None:
    from share import event_for

    ev = event_for({"task": "coding", "decision": "first", "gateway": "openai", "model": "gpt-x", "retried": 1,
                    "first_error": "C:/secret path said 429"}, version="1", install_id="0" * 32, custom_rules=False)
    assert ev["props"]["retried"] == 1 and ev["props"]["first_error"] == "rate_limit"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok")
