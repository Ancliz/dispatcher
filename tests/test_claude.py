"""The Claude worker, against a fake client: nothing here is sent to the API."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, json, logging
from datetime import datetime
from types import SimpleNamespace as NS

import anthropic, httpx2, pytest

from dispatcher.claude import ClaudeError
from dispatcher.claude.answer import Memory, finished_say, joined, split_memory, split_say
from dispatcher.claude.client import Claude
from dispatcher.claude.prompt import SYSTEM, Route, Turn, build, dated

QUICK = Route("quick", "claude-haiku-5-5", "low", 16000, 3, False)
THINK = Route("think", "claude-opus-5-5", "high", 64000, 3, True)


def text(t):
    return NS(type="text", text=t)


def message(*blocks, stop="end_turn", model="claude-haiku-5-5", details=None, cache_read=0):
    usage = NS(input_tokens=100, output_tokens=20, cache_read_input_tokens=cache_read, cache_creation_input_tokens=0)
    return NS(content=list(blocks), stop_reason=stop, model=model, usage=usage, stop_details=details)


class FakeStream:
    def __init__(self, result):
        self.result = result
        self.streamed = 0  # characters of text sent so far, for checking what arrived when

    async def __aiter__(self):
        if isinstance(self.result, Exception):
            raise self.result
        yield NS(type="message_start")
        for block in self.result.content:
            if block.type == "text":
                for n in range(0, len(block.text), 5):
                    self.streamed += len(block.text[n:n + 5])
                    yield NS(type="text", text=block.text[n:n + 5])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_final_message(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeClient:
    """Answers each stream() with the next of `replies`, and keeps every request it was sent."""
    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []
        self.streams = []
        self.beta = NS(messages=NS(stream=self.stream))

    def stream(self, **request):
        self.sent.append(request)
        self.streams.append(FakeStream(self.replies.pop(0)))
        return self.streams[-1]

    async def close(self):
        pass


def ask(route, question, *replies):
    worker = Claude("forward", "unused")
    worker.client = FakeClient(*replies)
    return asyncio.run(worker.ask(route, question)), worker.client.sent


def api_error(cls, status):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("nope", response=httpx2.Response(status, request=request), body=None)


# The request

def test_build_quick():
    body = build(QUICK, "why is <HOST-1> slow")
    assert body["model"] == "claude-haiku-5-5" and body["max_tokens"] == 16000
    assert body["messages"] == [{"role": "user", "content": "why is <HOST-1> slow"}]
    assert body["system"] == [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "low"}
    assert body["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]
    assert "fallbacks" not in body and "betas" not in body


def test_build_think_has_fallbacks_and_the_newer_search():
    body = build(THINK, "plan it")
    assert body["fallbacks"] == "default" and body["betas"] == ["server-side-fallback-2026-07-01"]
    assert body["tools"][0]["type"] == "web_search_20260209"


def test_no_search_and_no_fallbacks_for_other_models():
    body = build(Route("think", "claude-opus-4-8", "high", 64000, 0, True), "x")
    assert "tools" not in body and "fallbacks" not in body


def test_background_goes_first_with_a_cache_breakpoint():
    body = build(QUICK, "the question", background="where the project stands")
    assert body["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "where the project stands", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "the question"}
    ]}]
    assert build(QUICK, "the question", background="")["messages"] == [{"role": "user", "content": "the question"}]


def test_the_date_goes_before_the_question():
    assert dated("q", datetime(2026, 12, 4, 6, 5)) == "It's Friday 4 December 2026, 6:05 am.\n\nq"
    assert dated("q", datetime(2026, 12, 4, 18, 30)).startswith("It's Friday 4 December 2026, 6:30 pm.")


def test_the_system_prompt_never_changes():
    assert build(QUICK, "a")["system"] == build(THINK, "b")["system"]
    assert "{" not in SYSTEM, "nothing is formatted into it"


# Splitting the answer

@pytest.mark.parametrize("answer, say, full", [
    ("SAY: It's the cache. Clear it.\n\nThe **cache** is stale.", "It's the cache. Clear it.", "The **cache** is stale."),
    ("**SAY:** Restart <HOST-1>.\n\n## Why\nIt leaks.", "Restart <HOST-1>.", "## Why\nIt leaks."),
    ("say: Yes.", "Yes.", "Yes."),
    ("No say line here. It has three. Sentences!", "No say line here. It has three.", "No say line here. It has three. Sentences!"),
    ("Use `ls -l` and [the docs](https://x.example).", "Use ls -l and the docs.", "Use `ls -l` and [the docs](https://x.example)."),
    ("SAY: Ask <HOME_LAB-1> > <ROOM-2>.", "Ask <HOME_LAB-1> > <ROOM-2>.", "Ask <HOME_LAB-1> > <ROOM-2>.")
])
def test_split_say(answer, say, full):
    assert split_say(answer) == (say, full)


def test_text_after_a_search_gets_a_space():
    blocks = [text("Prices rose"), NS(type="server_tool_use", name="web_search"), NS(type="web_search_tool_result"),
              text("by 4%."), text(" More later.")]
    assert joined(blocks) == ("Prices rose by 4%. More later.", 1)


# Asking

def reply_logged(caplog):
    """The 'reply' line an answer logs, with its token counts."""
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "reply"]
    return record


def test_ask(caplog):
    caplog.set_level(logging.INFO, logger="dispatcher")
    answer, sent = ask(QUICK, "why is <HOST-1> slow", message(text("SAY: Its disk is full.\n\nFree some space.")))
    assert (answer.say, answer.text) == ("Its disk is full.", "Free some space.")
    logged = reply_logged(caplog)
    assert logged.input_tokens == 100 and logged.stop_reason == "end_turn"
    assert sent[0]["messages"] == [{"role": "user", "content": "why is <HOST-1> slow"}]


def test_the_whole_request_is_logged_only_at_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="dispatcher")
    ask(QUICK, "why is <HOST-1> slow", message(text("SAY: Full disk.")))
    [request] = [r for r in caplog.records if getattr(r, "event", None) == "request"]
    [body] = [r for r in caplog.records if getattr(r, "event", None) == "request_body"]
    assert request.levelname == "INFO" and "<HOST-1>" not in request.getMessage() and request.messages == 1
    assert body.levelname == "DEBUG" and "<HOST-1>" in body.getMessage()


def test_a_paused_search_is_resumed(caplog):
    caplog.set_level(logging.INFO, logger="dispatcher")
    first = message(text("SAY: Looking"), NS(type="server_tool_use", name="web_search"), stop="pause_turn")
    second = message(NS(type="web_search_tool_result"), text("it up.\n\nDone."), cache_read=50)
    answer, sent = ask(QUICK, "q", first, second)
    assert len(sent) == 2
    assert sent[1]["messages"][0] == {"role": "user", "content": "q"}
    assert sent[1]["messages"][1]["role"] == "assistant" and sent[1]["messages"][1]["content"] == first.content
    logged = reply_logged(caplog)
    assert answer.say == "Looking it up." and logged.searches == 1
    assert logged.input_tokens == 200 and logged.cache_read_tokens == 50


def errors_logged(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == "error"]


def test_a_refusal_fails(caplog):
    with pytest.raises(ClaudeError, match=r"declined to answer \(cyber\)"):
        ask(THINK, "q", message(stop="refusal", details=NS(category="cyber")))
    assert not errors_logged(caplog)


def test_an_answer_cut_short_is_marked():
    answer, _ = ask(QUICK, "q", message(text("SAY: Long.\n\nVery long"), stop="max_tokens"))
    assert answer.text.endswith("*(The answer was cut short.)*")


def test_an_empty_answer_fails(caplog):
    with pytest.raises(ClaudeError, match="no answer"):
        ask(QUICK, "q", message(stop="end_turn"))
    [logged] = errors_logged(caplog)
    assert "no answer" in logged.reason


@pytest.mark.parametrize("error, expected", [
    (api_error(anthropic.AuthenticationError, 401), "refused the key"),
    (api_error(anthropic.RateLimitError, 429), "rate limiting"),
    (api_error(anthropic.InternalServerError, 500), r"failed \(500\)"),
    (TypeError("Could not resolve authentication method."), "no Claude API credentials")
])
def test_api_errors(caplog, error, expected):
    with pytest.raises(ClaudeError, match=expected):
        ask(QUICK, "q", error)
    [logged] = errors_logged(caplog)
    assert (logged.kind, logged.model, logged.levelname) == ("quick", "claude-haiku-5-5", "ERROR")
    assert logged.seconds >= 0 and str(logged.reason) in str(logged.getMessage())


def test_capture_mode_saves_without_sending(tmp_path):
    worker = Claude("capture", str(tmp_path))
    answer = asyncio.run(worker.ask(QUICK, "why is <HOST-1> slow"))
    [saved] = list(tmp_path.iterdir())
    data = json.loads(saved.read_text())
    assert worker.client is None and answer.say == "Captured; nothing was sent."
    assert data["kind"] == "quick" and data["request"]["messages"][0]["content"] == "why is <HOST-1> slow"


# The spoken line goes out as soon as it's written

def test_the_spoken_line_is_passed_on_before_the_answer_is_finished():
    full = "SAY: It's mostly **fine**.\n\nThe full answer, which goes on for quite a while after that."
    worker = Claude("forward", "unused")
    worker.client = FakeClient(message(text(full)))
    early = []
    answer = asyncio.run(worker.ask(QUICK, "q", on_say=lambda say: early.append((say, worker.client.streams[0].streamed))))
    [(say, streamed)] = early
    assert say == answer.say == "It's mostly fine."
    assert streamed < len(full) / 2


def test_no_spoken_line_is_passed_on_without_a_say_line():
    early = []
    worker = Claude("forward", "unused")
    worker.client = FakeClient(message(text("Just an answer.\nOn two lines.")))
    answer = asyncio.run(worker.ask(QUICK, "q", on_say=early.append))
    assert early == [] and answer.say == "Just an answer. On two lines."


def test_finished_say_waits_for_the_end_of_the_line():
    assert finished_say("SAY: It's half") is None
    assert finished_say("SAY: It's half past ten.\n") == "It's half past ten."
    assert finished_say("Thinking aloud\nSAY: Yes.\nMore") == "Yes."


# The MEMORY: block

@pytest.mark.parametrize("answer, text, memory", [
    ("Use a cable.\n\nMEMORY: Run a cable to <HOST-1>\nThe radio link is weak, so a cable it is.",
     "Use a cable.", Memory("Run a cable to <HOST-1>", "The radio link is weak, so a cable it is.")),
    ("Use a cable.\n\n---\n\n**MEMORY:** Cable it\n\nSupersedes: decision 0001\n\nWired beats mesh here.\nIt's cheap.",
     "Use a cable.", Memory("Cable it", "Wired beats mesh here.\nIt's cheap.", "0001")),
    ("Use a cable.\n\nMEMORY: Supersedes: 3\nOnly a title.", "Use a cable.", Memory("Supersedes: 3", "Only a title.")),
    ("No block here.", "No block here.", None),
    ("MEMORY: a title but no body", "MEMORY: a title but no body", None),
    ("Text.\n\nMEMORY:\nNo title.", "Text.\n\nMEMORY:\nNo title.", None)
])
def test_split_memory(answer, text, memory):
    assert split_memory(answer) == (text, memory)


def test_an_answer_carries_its_memory_but_not_in_its_text():
    reply = "SAY: Run a cable.\n\nIt's the fix.\n\nMEMORY: Cable to the garage\nSupersedes: 2\nThe link is weak."
    answer, _ = ask(QUICK, "q", message(text(reply)))
    assert answer.text == "It's the fix."
    assert answer.memory == Memory("Cable to the garage", "The link is weak.", "0002")


def test_a_cut_short_answer_keeps_no_memory():
    reply = "SAY: Run a cable.\n\nIt's the fix.\n\nMEMORY: Cable to the gar"
    answer, _ = ask(QUICK, "q", message(text(reply), stop="max_tokens"))
    assert answer.memory is None and "MEMORY: Cable to the gar" in answer.text

# Follow-ups

def test_history_goes_as_turns_with_a_cache_breakpoint_after_the_last_reply():
    history = [Turn("q1", "SAY: a1\n\nmore 1"), Turn("q2", "SAY: a2\n\nmore 2")]
    body = build(QUICK, "q3", background="bg", history=history, earlier="Earlier: q0")
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "bg", "cache_control": {"type": "ephemeral"}},
                                     {"type": "text", "text": "Earlier: q0\n\nq1"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "SAY: a1\n\nmore 1"}]},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": [{"type": "text", "text": "SAY: a2\n\nmore 2", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "q3"}
    ]
    plain = build(QUICK, "q2", history=[Turn("q1", "a1")])["messages"]
    assert plain[0] == {"role": "user", "content": [{"type": "text", "text": "q1"}]} and plain[-1] == {"role": "user", "content": "q2"}