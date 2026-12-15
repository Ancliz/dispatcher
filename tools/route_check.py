"""Checks which way the local model routes sentences: to Claude, to the house, or answered itself.

It rebuilds Home Assistant's chat request from the instructions and tools ollama-primer last saw,
so the model sees exactly what it sees in use, and sends each sentence through the primer. Only the
model's first choice is read: no tool is ever run, so nothing in the house changes.

    docker exec ollama-primer cat /data/last_request.json > /tmp/request.json
    python tools/route_check.py /tmp/request.json data/private/routes.yaml
    python tools/route_check.py /tmp/request.json data/private/routes.yaml \\
        --instructions data/private/instructions.md

--instructions replaces your own part of the agent's instructions (everything before Home
Assistant's "You ARE equipped" text) with the file's text. The package's scripts then take their
descriptions from homeassistant/config/packages/claude.yaml, and the ones Home Assistant doesn't
offer yet are added, so both can be tried before Home Assistant is changed. Run the candidate first
and the real prompt last, so the model's cache and the primer's last_request.json are left holding
the prompt Home Assistant actually uses.

The cases file is a list of {say, route}, where route is claude (handed to Claude), answer
(Claude's last answer repeated), create (a new project), one of the dispatcher's tools (list_projects,
read_project, search_memory, read_memory, remember, forget, list_jobs, cancel_job, where_answers_go, send_answers_to,
start_conversation, end_conversation), house (any other tool) or local (no tool), or a list of those, and an optional before: [question, reply, ...]
for the conversation so far.
"""

import argparse, json, time, urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent / "homeassistant" / "config" / "packages" / "claude.yaml"
HA_TEXT = "You ARE equipped"  # where Home Assistant's own instructions start
# Marks these requests as tests, so ollama-primer doesn't tell the dispatcher the turns, which would log
# them in the notes as conversations
HEADERS = {"Content-Type": "application/json", "X-Route-Check": "1"}


def package_scripts():
    """The package's scripts, by name."""
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_constructor("!secret", lambda loader, node: None)  # Home Assistant's tag, not needed here
    return yaml.load(PACKAGE.read_text(), Loader)["script"]


def tool_of(script):
    """The dispatcher tool a script calls, such as list_jobs, or None if it isn't a tool script."""
    body = script["sequence"][0].get("data", {}).get("body", {})
    return body.get("tool") if body.get("action") == "tool" else None


# A script field's selector, as the JSON Schema type Home Assistant gives the model
SELECTOR_TYPES = {"text": "string", "number": "integer", "boolean": "boolean"}


def with_package(tools):
    """The tools with every package script's descriptions taken from the package, and the scripts
    Home Assistant doesn't offer yet added, after the other scripts, as Home Assistant describes them."""
    scripts = package_scripts()
    offered = {t["function"]["name"]: t for t in tools}
    added = []
    for name, script in scripts.items():
        if name == "claude_voice":
            continue  # not exposed: the other scripts call it
        description = " ".join(script["description"].split())
        fields = script.get("fields") or {}
        tool = offered.get(f"script__{name}")
        if tool is not None:
            tool["function"]["description"] = description
            props = tool["function"]["parameters"]["properties"]
            for field, spec in fields.items():
                if field in props:
                    props[field]["description"] = spec["description"]
            continue
        properties = {field: {"type": SELECTOR_TYPES.get(next(iter(spec["selector"])), "string"),
                              "description": spec["description"]} for field, spec in fields.items()}
        added.append({"type": "function", "function": {
            "name": f"script__{name}", "description": description,
            "parameters": {"type": "object", "required": [f for f, spec in fields.items() if spec.get("required")],
                           "properties": properties}}})
    at = max((i for i, t in enumerate(tools) if t["function"]["name"].startswith("script__")), default=len(tools) - 1)
    return tools[:at + 1] + added + tools[at + 1:]


def route_of(message, names):
    """claude (handed to Claude), answer (Claude's last answer repeated), create (a new project), the
    dispatcher tool a script calls (list_jobs, read_project and so on), house (any other tool), local
    (no tool) or invalid (a tool that doesn't exist), and the call made."""
    calls = message.get("tool_calls") or []
    if not calls:
        return "local", ""
    name = calls[0]["function"]["name"]
    call = f"{name} {json.dumps(calls[0]['function'].get('arguments', {}))}"
    if name not in names:
        return "invalid", call
    if name in ("script__ask_claude", "intent_script__ClaudeAsk", "intent_script__ClaudeThink"):
        return "claude", call
    if name == "script__claude_answer":
        return "answer", call
    if name in ("script__claude_create_project", "intent_script__ClaudeCreateProject"):
        return "create", call
    script = package_scripts().get(name.removeprefix("script__"))
    if script is not None and tool_of(script):
        return tool_of(script), call
    return "house", call


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("request", help="the primer's last_request.json")
    p.add_argument("cases", help="YAML list of sentences and the route each should take")
    p.add_argument("--instructions", help="your part of the agent's instructions, to try in place of the current one")
    p.add_argument("--ollama", default="http://127.0.0.1:11435", help="the primer, or another Ollama API")
    p.add_argument("--think", action="store_true", help="let the model think first")
    p.add_argument("--temperature", type=float, help="sampling temperature, if not the model's own")
    p.add_argument("--reply", action="store_true",
                   help="when it hands a request to Claude, send back the acknowledgement and show what it says or calls next")
    p.add_argument("--result", default='{"speech": "Will do, sir."}', help="the result ask_claude gives back, as JSON")
    p.add_argument("--repeat", type=int, default=1, help="run each case this many times, since replies are sampled")
    args = p.parse_args()

    saved = json.loads(Path(args.request).read_text())
    tools, system = saved["tools"], saved["system"]
    if args.instructions:
        new = Path(args.instructions).read_text().strip()
        system = new + "\n" + system[system.index(HA_TEXT):]
        tools = with_package(tools)

    cases = [case for case in yaml.safe_load(Path(args.cases).read_text()) for _ in range(args.repeat)]
    wrong = replies = called = 0
    for case in cases:
        messages = [{"role": "system", "content": system}]
        before = case.get("before") or []
        for i, text in enumerate(before):
            messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": text})
        messages.append({"role": "user", "content": case["say"]})
        body = {"model": saved["model"], "messages": messages, "tools": tools, "stream": False,
                "think": args.think, "options": {**(saved.get("options") or {}),
                **({} if args.temperature is None else {"temperature": args.temperature})}}
        start = time.perf_counter()
        request = urllib.request.Request(args.ollama + "/api/chat", json.dumps(body).encode(),
                                         HEADERS)
        with urllib.request.urlopen(request, timeout=180) as r:
            reply = json.load(r)
        seconds = time.perf_counter() - start
        route, call = route_of(reply["message"], {t["function"]["name"] for t in tools})
        if args.reply and route == "claude":
            # As Home Assistant passes a script's result back to the model
            messages += [reply["message"], {"role": "tool", "tool_name": reply["message"]["tool_calls"][0]["function"]["name"],
                                            "content": json.dumps({"success": True, "result": json.loads(args.result)})}]
            request = urllib.request.Request(args.ollama + "/api/chat", json.dumps({**body, "messages": messages}).encode(),
                                             HEADERS)
            with urllib.request.urlopen(request, timeout=180) as r:
                next_message = json.load(r)["message"]
            replies += 1
            if next_message.get("tool_calls"):
                # It should only say the acknowledgement, not fetch or look anything up
                called += 1
                f = next_message["tool_calls"][0]["function"]
                call += f"\n      REPLY then called {f['name']} {json.dumps(f.get('arguments', {}))}"
            else:
                after = " ".join(next_message.get("content", "").split())
                call += f"\n      then said ({len(after.split())} words): {after[:160]}"
        expected = case["route"] if isinstance(case["route"], list) else [case["route"]]
        ok = route in expected
        wrong += not ok
        said = call or " ".join(reply["message"].get("content", "").split())[:90]
        print(f"{'ok  ' if ok else 'WRONG'} {seconds:5.1f}s {route:6} {case['say'][:48]:48} {said}", flush=True)
    print(f"\n{len(cases) - wrong} of {len(cases)} routed as expected")
    if replies:
        print(f"{called} of {replies} replies after asking Claude called another tool")


if __name__ == "__main__":
    main()