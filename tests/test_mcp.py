"""The memory's MCP server, over real HTTP, as Claude Code reaches it. Every name here is made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false

from datetime import datetime

import aiohttp
from aiohttp import web

from dispatcher.notes.conversations import write_exchange
from dispatcher.service.api import Api
from dispatcher.service.mcp import PROTOCOL_VERSIONS, MemoryServer
from support import projects, run_dispatcher

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def serve_memory(tmp_path, body, token=TOKEN):
    """Run a dispatcher with notes in homelab, serve its memory on a free port, and run
    `body(url, dispatcher)`."""
    projects(tmp_path, "homelab")
    (tmp_path / "notes" / "homelab" / "state.md").write_text("# Homelab\n\nBackups go to <HOST-1> nightly.")

    async def main(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host: [fileserver]\n  person: [Robin]")
        gw = d.ready_gateway()
        gw.redact("fileserver Robin robin@example.com")  # <HOST-1>, <PERSON-1> and <EMAIL-1>, as the notes have them
        app = web.Application()
        d.args.mcp_token = token
        d.memory_server = MemoryServer(token, d.toolbox, d.notes, d.index) if token else None
        Api(d).add_routes(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # pyright: ignore[reportAttributeAccessIssue, reportOptionalMemberAccess]
        try:
            return await body(f"http://127.0.0.1:{port}/mcp", d)
        finally:
            await runner.cleanup()
    return run_dispatcher(tmp_path, main)


async def rpc(url, message, headers=None):
    """POST one JSON-RPC message (or a batch); returns (status, JSON or None)."""
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=message, headers=AUTH if headers is None else headers) as r:
            json_body = r.content_type == "application/json"
            return r.status, (await r.json() if json_body else None)


async def call(url, name, **arguments):
    status, answer = await rpc(url, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}})
    assert status == 200
    result = answer["result"]
    return result["content"][0]["text"], result["isError"]


def test_it_starts_a_session_and_lists_its_tools(tmp_path):
    async def body(url, d):
        known = await rpc(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "test", "version": "1"}}})
        unknown = await rpc(url, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        note = await rpc(url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        ping = await rpc(url, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
        tools = await rpc(url, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        return known, unknown, note, ping, tools

    known, unknown, note, ping, tools = serve_memory(tmp_path, body)
    assert known[0] == 200 and known[1]["id"] == 1
    result = known[1]["result"]
    assert result["protocolVersion"] == "2025-06-18" and result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "household-memory" and "shared memory" in result["instructions"]
    assert unknown[1]["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]
    assert note == (202, None)
    assert ping == (200, {"jsonrpc": "2.0", "id": 3, "result": {}})
    listed = {t["name"]: t for t in tools[1]["result"]["tools"]}
    assert set(listed) == {"search_memory", "read_memory", "remember", "link_memory", "propose_decision"}
    assert listed["link_memory"]["inputSchema"] == {
        "type": "object", "required": ["source", "target", "why"], "additionalProperties": False,
        "properties": listed["link_memory"]["inputSchema"]["properties"]}


def test_what_it_reads_has_real_names_but_no_secrets(tmp_path):
    async def body(url, d):
        write_exchange(d.notes, datetime(2026, 12, 14, 9, 0), 1, "homelab", "who looks after <HOST-1>",
                       "<PERSON-1>, at <EMAIL-1>.", "")
        found = await call(url, "search_memory", query="who looks after fileserver")
        read = await call(url, "read_memory", id="homelab/conversations/2026-12-14#e0900")
        missing = await call(url, "read_memory", id="homelab/nope")
        return found, read, missing

    (found, ok), (read, _), (missing, failed) = serve_memory(tmp_path, body)
    assert not ok and "who looks after fileserver" in found
    assert "Robin, at <EMAIL-1>." in read and "robin@example.com" not in read + found
    assert failed and "there's no note homelab/nope" in missing


def test_it_links_notes_and_proposes_decisions_redacted(tmp_path):
    async def body(url, d):
        write_exchange(d.notes, datetime(2026, 12, 14, 9, 0), 1, "homelab", "move the backups?", "Yes.", "")
        proposed = await call(url, "propose_decision", project="homelab", title="Move backups off fileserver",
                              body="Robin agreed.")
        linked = await call(url, "link_memory", source="homelab/decisions/0001-move-backups-off-host-1",
                            target="homelab/conversations/2026-12-14#e0900", why="Robin asked here")
        again = await call(url, "link_memory", source="homelab/decisions/0001-move-backups-off-host-1",
                           target="homelab/conversations/2026-12-14#e0900", why="again")
        from_log = await call(url, "link_memory", source="homelab/conversations/2026-12-14#e0900",
                              target="homelab/state", why="x")
        bad = await call(url, "propose_decision", project="homelab", title="x", body="y", supersedes="three")
        return proposed, linked, again, from_log, bad

    proposed, linked, again, from_log, bad = serve_memory(tmp_path, body)
    assert proposed == ("Proposed homelab/decisions/0001-move-backups-off-host-1, for the household to review.", False)
    assert linked == ("Linked homelab/decisions/0001-move-backups-off-host-1 to homelab/conversations/2026-12-14#e0900.", False)
    assert again[0].endswith("already links to homelab/conversations/2026-12-14#e0900.")
    assert from_log[1] and "isn't written to" in from_log[0]
    assert bad == ("supersedes is a decision's number, like 0003", True)
    written = (tmp_path / "notes" / "homelab" / "decisions" / "0001-move-backups-off-host-1.md").read_text()
    assert "status: proposed\nproposed_by: Claude Code\n" in written
    assert "# Move backups off <HOST-1>\n\n<PERSON-1> agreed." in written
    assert "(../conversations/2026-12-14.md#^e0900) (conversation, 2026-12-14): <PERSON-1> asked here" in written
    assert "Robin" not in written and "fileserver" not in written


def test_it_refuses_what_it_should(tmp_path):
    async def body(url, d):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        out = {
            "no token": await rpc(url, ping, headers={}),
            "wrong token": await rpc(url, ping, headers={"Authorization": "Bearer nope"}),
            "browser": await rpc(url, ping, headers={**AUTH, "Origin": "https://example.com"}),
            "unknown method": await rpc(url, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"}),
            "unknown tool": await rpc(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "rm"}}),
            "not json-rpc": await rpc(url, {"id": 4, "method": "ping"}),
            "batch": await rpc(url, [ping, {"jsonrpc": "2.0", "method": "notifications/initialized"}])
        }
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=b"{nope", headers=AUTH) as r:
                out["bad json"] = (r.status, await r.json())
            async with s.get(url, headers=AUTH) as r:
                out["stream"] = (r.status, r.headers.get("Allow"))
            async with s.get(url) as r:
                out["stream without token"] = (r.status, None)
        return out

    out = serve_memory(tmp_path, body)
    assert out["no token"][0] == out["wrong token"][0] == 401
    assert out["browser"][0] == 403
    assert out["unknown method"][1]["error"]["code"] == -32601
    assert out["unknown tool"][1]["error"] == {"code": -32602, "message": "there's no tool called rm"}
    assert out["not json-rpc"][1]["error"]["code"] == -32600
    assert out["batch"] == (200, [{"jsonrpc": "2.0", "id": 1, "result": {}}])
    assert out["bad json"] == (400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "the body isn't JSON"}})
    assert out["stream"] == (405, "POST")
    assert out["stream without token"][0] == 401


def test_without_a_token_there_s_no_memory_server(tmp_path):
    async def body(url, d):
        return await rpc(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})

    status, _ = serve_memory(tmp_path, body, token="")
    assert status == 404

def test_it_remembers_facts_redacted(tmp_path):
    async def body(url, d):
        return await call(url, "remember", fact="Robin keeps the fileserver key in the shed, mail robin@example.com")

    said, failed = serve_memory(tmp_path, body)
    assert not failed and said.startswith("Remembered: Robin keeps the fileserver key in the shed")
    assert "robin@example.com" not in said  # secrets stay out of what goes to Claude Code
    kept = (tmp_path / "notes" / "facts.md").read_text()
    assert "<PERSON-1> keeps the <HOST-1> key in the shed, mail <EMAIL-1>" in kept