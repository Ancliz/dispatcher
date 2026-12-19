"""Claude: sends a question to the Claude API, or in capture mode saves what would be sent instead."""

import json, logging, os, time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import anthropic

from dispatcher.claude import ClaudeError
from dispatcher.claude.answer import Answer, finished_say, joined, split_memory, split_say
from dispatcher.claude.prompt import Route, Turn, build

log = logging.getLogger("dispatcher.claude")

# Server-side tool loops pause after 10 steps; resuming more than this many times means something's wrong
MAX_CONTINUATIONS = 5


class Claude:
    """`mode` is forward (send) or capture (save each request in `captures`, without sending it)."""

    def __init__(self, mode: str, captures: str):
        self.mode = mode
        self.captures = captures
        self.client: anthropic.AsyncAnthropic | None = None
        if mode == "forward":
            self.client = anthropic.AsyncAnthropic()

    async def close(self) -> None:
        if self.client:
            await self.client.close()

    def capture(self, route: Route, body: dict[str, Any]) -> Answer:
        os.makedirs(self.captures, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
        path = os.path.join(self.captures, f"{stamp.replace(':', '').replace('.', '-')}-{route.name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"time": stamp, "kind": route.name, "request": body}, f, indent=2, ensure_ascii=False)
        log.info("captured a %s request to %s, without sending it", route.name, os.path.basename(path),
                 extra={"event": "captured", "kind": route.name})
        return Answer("Captured; nothing was sent.", f"Captured to {path}; nothing was sent to Claude.")

    def failed(self, route: Route, reason: str, began: float | None = None) -> ClaudeError:
        """Logs a request that got no answer, and returns the error to raise. A refusal logs `refused` instead."""
        extra: dict[str, Any] = {"event": "error", "kind": route.name, "model": route.model, "reason": reason}
        if began is not None:
            extra["seconds"] = round(time.perf_counter() - began, 3)
        log.error("a %s request failed: %s", route.name, reason, extra=extra)
        return ClaudeError(reason)

    async def ask(self, route: Route, text: str, on_say: Callable[[str], object] | None = None,
                  background: str | None = None, history: Sequence[Turn] = (), earlier: str | None = None) -> Answer:
        """Ask Claude. `text` and `background` must already be redacted. Raises ClaudeError if there's no
        usable answer. `on_say`, if given, gets the SAY: line as soon as it's written, while the rest is
        still coming. `background`, `history` and `earlier` go before `text` (see prompt.build())."""
        body = build(route, text, background, history, earlier)
        sent = json.dumps(body, ensure_ascii=False)
        log.info("sending a %s request to %s: %d message(s), %d characters", route.name, route.model,
                 len(body["messages"]), len(sent), extra={"event": "request", "kind": route.name, "model": route.model,
                                                          "messages": len(body["messages"]), "chars": len(sent)})
        # The whole request is the audit of what was sent, but too long to log at info every time
        log.debug("sending %s", sent, extra={"event": "request_body", "kind": route.name, "model": route.model})
        if self.mode == "capture":
            return self.capture(route, body)
        if self.client is None:
            raise self.failed(route, "there's no Claude client")
        began = time.perf_counter()
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
        content: list[Any] = []
        messages: list[dict[str, Any]] = list(body["messages"])
        message: Any = None
        written, said = "", on_say is None
        try:
            for _ in range(MAX_CONTINUATIONS + 1):
                request: dict[str, Any] = {**body, "messages": messages}
                async with self.client.beta.messages.stream(**request) as stream:
                    if not said:
                        # Read as it arrives, so the spoken line can go out before the full answer is written
                        async for event in stream:
                            if event.type == "text" and not said:
                                written += event.text
                                say = finished_say(written)
                                if say is not None and on_say is not None:
                                    said = True
                                    on_say(say)
                    message = await stream.get_final_message()
                content += message.content
                tokens = message.usage
                usage["input_tokens"] += tokens.input_tokens or 0
                usage["output_tokens"] += tokens.output_tokens or 0
                usage["cache_read_tokens"] += tokens.cache_read_input_tokens or 0
                usage["cache_write_tokens"] += tokens.cache_creation_input_tokens or 0
                if message.stop_reason != "pause_turn":
                    break
                # A server tool (web search) paused; sending its turn back resumes it
                messages = [*body["messages"], {"role": "assistant", "content": list(content)}]
        except anthropic.AuthenticationError:
            raise self.failed(route, "the Claude API refused the key; check ANTHROPIC_API_KEY", began) from None
        except anthropic.RateLimitError:
            raise self.failed(route, "the Claude API is rate limiting; try again shortly", began) from None
        except anthropic.BadRequestError as err:
            raise self.failed(route, f"the Claude API rejected the request: {err.message}", began) from None
        except anthropic.APIStatusError as err:
            raise self.failed(route, f"the Claude API failed ({err.status_code}): {err.message}", began) from None
        except anthropic.APIConnectionError:
            raise self.failed(route, "cannot reach the Claude API", began) from None
        except TypeError as err:
            # The SDK raises this, not an API error, when it finds no credentials at all
            if "authentication" not in str(err):
                raise
            raise self.failed(route, "there are no Claude API credentials; set ANTHROPIC_API_KEY", began) from None

        answer, searches = joined(content)
        stop = message.stop_reason if message is not None else None
        seconds = round(time.perf_counter() - began, 3)
        stats = {"kind": route.name, "model": getattr(message, "model", route.model), "stop_reason": stop,
                 "searches": searches, "seconds": seconds, **usage}
        if stop == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) or "no category given"
            log.warning("Claude declined a %s request (%s)", route.name, category,
                        extra={"event": "refused", "category": category, **stats})
            raise ClaudeError(f"Claude declined to answer ({category})")
        if not answer.strip():
            raise self.failed(route, f"Claude gave no answer (it stopped with {stop})", began)
        say, full = split_say(answer)
        # An answer cut short may have half a block, so it's left as it is
        full, memory = split_memory(full) if stop != "max_tokens" else (full, None)
        if stop == "max_tokens":
            full += "\n\n*(The answer was cut short.)*"
            log.warning("a %s answer was cut short at %d tokens", route.name, route.max_tokens,
                        extra={"event": "cut_short", **stats})
        tokens_in = usage["input_tokens"] + usage["cache_read_tokens"] + usage["cache_write_tokens"]
        log.info("%s answer from %s in %.1f s: %d tokens in (%d from cache), %d out, %d search(es)", route.name,
                 stats["model"], seconds, tokens_in, usage["cache_read_tokens"], usage["output_tokens"], searches,
                 extra={"event": "reply", **stats})
        return Answer(say, full, memory)