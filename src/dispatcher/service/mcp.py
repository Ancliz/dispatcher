"""MemoryServer: the shared memory as an MCP server, for Claude Code: by voice through claude-runner, and
at the keyboard in the CLI or an editor. It's served at /mcp over MCP's Streamable HTTP transport,
stateless: each POST is one JSON-RPC message, answered with JSON, and there's no event stream.

    claude mcp add --transport http --scope user memory http://127.0.0.1:11437/mcp \\
        --header "Authorization: Bearer $DISPATCH_MCP_TOKEN"

Every request needs the bearer token (DISPATCH_MCP_TOKEN; without it /mcp is off), and one with an
Origin header, which only a browser sends, is refused, so a web page can't reach it.

What it reads has the real names put back, as decided for Claude Code (full context), with secrets and
personal details taken out again (the gateway's secrets-only mode). If the gateway can't run, notes go
as they're stored, with placeholders. Everything it writes is fully redacted, as all notes are, and
left uncommitted for review. Its calls are logged by name, never what they were given or returned."""

import hmac, json, logging
from datetime import datetime
from typing import Any, cast

from aiohttp import web

from dispatcher.notes import NotesError
from dispatcher.notes.index import Index
from dispatcher.notes.links import link, relate
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.service import VERSION
from dispatcher.tools import Tool, ToolError, call
from dispatcher.tools.toolbox import Toolbox

log = logging.getLogger("dispatcher.mcp")

# The protocol versions it speaks; a client asking for another is answered with the newest
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "The household's shared memory: notes on its projects (where each stands, its decisions), Claude Code "
    "work sessions, and every question asked by voice and its answer, from any model. Search it whenever the "
    "user refers to something from before, or before deciding something that may have been decided already. "
    "Notes are named by ids that are their paths in the notes repo; read_memory shows a note's links. Link "
    "notes that belong together, propose a decision when something is settled, and remember a fact the user "
    "asks to be remembered: all are left for the household to review.")

# JSON-RPC's error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


def rpc_error(id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}


def rpc_result(id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id, "result": result}


class MemoryServer:
    """`gateway()` gives the redaction gateway, or raises PrivacyGatewayError."""

    def __init__(self, token: str, toolbox: Toolbox, notes: Notes, index: Index):
        self.token = token
        self.toolbox = toolbox
        self.notes = notes
        self.index = index
        self.tools = {tool.name: tool for tool in self.make_tools()}

    def make_tools(self) -> list[Tool]:
        # Forgetting isn't here: it waits for a spoken yes, which only a satellite can hear
        read = [self.toolbox.core[name] for name in ("search_memory", "read_memory", "remember")]
        note = {"type": "string", "description": "A note's id, as search_memory or read_memory gives it"}
        return [
            *read,
            Tool("link_memory", "Link one note to another that belongs with it, saying why, in the first note's related "
                 "block. The first must be a decision, work session or project state (an exchange in a day's log "
                 "can be linked to, but not from). Left for the household to review.", self.link_memory,
                 {"source": note, "target": note, "why": {"type": "string", "description": "Why they belong together, briefly"}},
                 ("source", "target", "why")),
            Tool("propose_decision", "Propose a decision in a project, when something is settled, for the household to "
                 "review: written with status proposed, uncommitted, and linked to the notes most like it.",
                 self.propose_decision,
                 {"project": {"type": "string", "description": "The project's name, as list_projects or search_memory gives it"},
                  "title": {"type": "string", "description": "The decision, in a few words"},
                  "body": {"type": "string", "description": "What was decided and why, in Markdown"},
                  "supersedes": {"type": "string", "description": "The number of a decision it would replace, like 0003"}},
                 ("project", "title", "body"))
        ]

    def add_routes(self, app: web.Application) -> None:
        app.router.add_post("/mcp", self.post)
        app.router.add_get("/mcp", self.no_stream)
        app.router.add_delete("/mcp", self.no_stream)

    def allowed(self, request: web.Request) -> web.Response | None:
        """A refusal for a request without the token, or from a browser; None if it may go on."""
        if request.headers.get("Origin"):
            log.warning("refused a memory request from a browser", extra={"event": "mcp_refused", "reason": "origin"})
            return web.json_response(rpc_error(None, INVALID_REQUEST, "requests from a browser aren't accepted"), status=403)
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {self.token}".encode()):
            log.warning("refused a memory request without the token", extra={"event": "mcp_refused", "reason": "token"})
            return web.json_response(rpc_error(None, INVALID_REQUEST, "the bearer token is missing or wrong"), status=401)
        return None

    async def no_stream(self, request: web.Request) -> web.Response:
        """There's no event stream to open, and no session to end: each POST stands alone."""
        return self.allowed(request) or web.Response(status=405, headers={"Allow": "POST"})

    async def post(self, request: web.Request) -> web.Response:
        refused = self.allowed(request)
        if refused is not None:
            return refused
        try:
            message: Any = json.loads(await request.read())
        except ValueError:
            return web.json_response(rpc_error(None, PARSE_ERROR, "the body isn't JSON"), status=400)
        batch = isinstance(message, list)
        messages = cast(list[Any], message) if batch else [message]
        answers = [answer for m in messages if (answer := await self.handle(m)) is not None]
        if not answers:
            return web.Response(status=202)  # only notifications or responses
        return web.json_response(answers if batch else answers[0])

    async def handle(self, message: Any) -> dict[str, Any] | None:
        """The answer to one JSON-RPC message, or None for a notification or a response."""
        if not isinstance(message, dict) or cast(dict[str, Any], message).get("jsonrpc") != "2.0":
            return rpc_error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        m = cast(dict[str, Any], message)
        method, id = m.get("method"), m.get("id")
        if not isinstance(method, str):
            return None  # a response to something it never asked; nothing to do
        if "id" not in m:
            return None  # a notification, such as notifications/initialized
        params = m.get("params") if isinstance(m.get("params"), dict) else {}
        params = cast(dict[str, Any], params)
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            log.info("a memory client connected", extra={"event": "mcp_initialized", "version": version})
            return rpc_result(id, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                                   "serverInfo": {"name": "household-memory", "version": VERSION},
                                   "instructions": INSTRUCTIONS})
        if method == "ping":
            return rpc_result(id, {})
        if method == "tools/list":
            return rpc_result(id, {"tools": [self.described(t) for t in self.tools.values()]})
        if method == "tools/call":
            name, given = params.get("name"), params.get("arguments")
            if not isinstance(name, str) or name not in self.tools:
                return rpc_error(id, INVALID_PARAMS, f"there's no tool called {name}")
            text, failed = await self.run(self.tools[name], given)
            return rpc_result(id, {"content": [{"type": "text", "text": text}], "isError": failed})
        return rpc_error(id, METHOD_NOT_FOUND, f"{method} isn't supported")

    @staticmethod
    def described(tool: Tool) -> dict[str, Any]:
        return {"name": tool.name, "description": tool.description,
                "inputSchema": {"type": "object", "properties": tool.properties, "required": list(tool.required),
                                "additionalProperties": False}}

    async def run(self, tool: Tool, given: Any) -> tuple[str, bool]:
        """Run a call (checked, timed and logged as the local model's are), and give back what it says
        with the real names and without secrets."""
        text, failed = await call(tool, tool.name, given)
        log.info("memory tool %s %s", tool.name, "failed" if failed else "answered",
                 extra={"event": "mcp_called", "tool": tool.name, "ok": not failed})
        try:
            gw = self.toolbox.gateway()
            return gw.redact(gw.restore(text), names=False).text, failed
        except PrivacyGatewayError:
            return text, failed  # as the notes have it, with placeholders

    def redacted(self, *texts: str) -> list[str]:
        """Texts to write in the notes, fully redacted. Raises ToolError if the gateway can't run, so
        nothing is written with real names in it."""
        try:
            return self.toolbox.gateway().redact_parts(*texts)[0]
        except PrivacyGatewayError:
            raise ToolError("the redaction gateway can't run, so nothing can be written to the notes") from None

    async def link_memory(self, given: dict[str, Any]) -> str:
        source, target = given["source"].strip().removesuffix(".md"), given["target"].strip().removesuffix(".md")
        [why] = self.redacted(given["why"])
        try:
            added = link(self.notes, self.index, source, target, why)
        except NotesError as err:
            raise ToolError(str(err)) from None
        return f"Linked {source} to {target}." if added else f"{source} already links to {target}."

    async def propose_decision(self, given: dict[str, Any]) -> str:
        project = self.toolbox.project(given)
        supersedes = given.get("supersedes", "").strip() or None
        if supersedes is not None and not (supersedes.isdigit() and len(supersedes) <= 4):
            raise ToolError("supersedes is a decision's number, like 0003")
        title, body = self.redacted(given["title"].strip(), given["body"].strip())
        if not title or not body:
            raise ToolError("a decision needs a title and a body")
        try:
            name = self.notes.write_decision(project, title, body, supersedes.zfill(4) if supersedes else None,
                                             "Claude Code", datetime.now().date())
        except NotesError as err:
            raise ToolError(str(err)) from None
        id = f"{project}/decisions/{name.removesuffix('.md')}"
        try:
            relate(self.notes, self.index, id)
        except NotesError as err:
            log.warning("couldn't relate %s: %s", id, err, extra={"event": "links_failed", "note": id, "reason": str(err)})
        return f"Proposed {id}, for the household to review."