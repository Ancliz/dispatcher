"""Checks which way the local model routes sentences: to Claude, to the house, or answered itself.

It rebuilds Home Assistant's chat request from the system turn ollama-primer last saw, so the
model sees exactly what it sees in use, and sends each sentence to Ollama through the primer. Only
the model's first choice is read: no tool is ever run, so nothing in the house changes.

    docker exec ollama-primer cat /data/last_prefix.json > /tmp/prefix.json
    python tools/route_check.py /tmp/prefix.json data/private/routes.yaml
    python tools/route_check.py /tmp/prefix.json data/private/routes.yaml \\
        --instructions data/private/instructions.md

--instructions replaces your own part of the agent's instructions (everything before Home
Assistant's "You ARE equipped" text) with the file's text, and the ask_claude tool always takes
its descriptions from homeassistant/config/packages/claude.yaml, so both can be tried before Home
Assistant is changed. Run the candidate first and the real prompt last, so the primer is left
primed with the prompt Home Assistant actually uses.

The cases file is a list of {say, route}, where route is claude (handed to Claude), answer
(Claude's last answer repeated), create (a new project), house (any other tool) or local (no tool),
or a list of those, and an optional before: [question, reply, ...]
for the conversation so far.
"""

import argparse, json, sys, time, urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "ollama-primer"))
from qwen35_prefix import system_prefix  # noqa: E402

PACKAGE = HERE.parent / "homeassistant" / "config" / "packages" / "claude.yaml"
HA_TEXT = "You ARE equipped"  # where Home Assistant's own instructions start


def split_prefix(prefix):
    """The tools and system message a rendered system turn was made from."""
    head, rest = prefix.split("<tools>\n", 1)
    listing, rest = rest.split("\n</tools>", 1)
    tools = [json.loads(line) for line in listing.split("\n")]
    system = rest.split("</IMPORTANT>\n\n", 1)[1].removesuffix("<|im_end|>\n")
    return tools, system


def with_package(tools):
    """The tools with ask_claude's descriptions taken from the package, and the package's
    claude_create_project added if Home Assistant doesn't offer it yet."""
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_constructor("!secret", lambda loader, node: None)  # Home Assistant's tag, not needed here
    scripts = yaml.load(PACKAGE.read_text(), Loader)["script"]
    script = scripts["ask_claude"]
    for tool in tools:
        f = tool["function"]
        if f["name"] == "script__ask_claude":
            f["description"] = " ".join(script["description"].split())
            props = f["parameters"]["properties"]
            for name, field in script["fields"].items():
                if name in props:
                    props[name]["description"] = field["description"]
    if not any(t["function"]["name"] == "script__claude_create_project" for t in tools):
        create = scripts["claude_create_project"]
        # As Home Assistant describes a script with fields; it goes with the other scripts
        tool = {"type": "function", "function": {
            "name": "script__claude_create_project", "description": " ".join(create["description"].split()),
            "parameters": {"type": "object", "required": list(create["fields"]),
                           "properties": {n: {"type": "string", "description": f["description"]} for n, f in create["fields"].items()}}}}
        at = next((i for i, t in enumerate(tools) if t["function"]["name"] == "script__claude_pick_project"), len(tools))
        tools.insert(at + 1, tool)
    return tools


def route_of(message, names):
    """claude (handed to Claude), answer (Claude's last answer repeated), house (any other tool),
    local (no tool) or invalid (a tool that doesn't exist), and the call made."""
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
    return "house", call


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("prefix", help="the primer's last_prefix.json")
    p.add_argument("cases", help="YAML list of sentences and the route each should take")
    p.add_argument("--instructions", help="your part of the agent's instructions, to try in place of the current one")
    p.add_argument("--ollama", default="http://127.0.0.1:11435", help="Ollama, or the primer in front of it")
    p.add_argument("--think", action="store_true", help="let the model think first")
    p.add_argument("--temperature", type=float, help="sampling temperature, if not the model's own")
    p.add_argument("--reply", action="store_true",
                   help="when it hands a request to Claude, send back the acknowledgement and show what it says next")
    p.add_argument("--result", default='{"speech": "Will do, sir."}', help="the result ask_claude gives back, as JSON")
    p.add_argument("--repeat", type=int, default=1, help="run each case this many times, since replies are sampled")
    args = p.parse_args()

    saved = json.loads(Path(args.prefix).read_text())
    tools, system = split_prefix(saved["prefix"])
    if system_prefix([{"role": "system", "content": system}], tools) != saved["prefix"]:
        sys.exit("The system turn couldn't be rebuilt exactly; check qwen35_prefix matches Ollama.")
    if args.instructions:
        new = Path(args.instructions).read_text().strip()
        system = new + "\n" + system[system.index(HA_TEXT):]
        tools = with_package(tools)

    cases = [case for case in yaml.safe_load(Path(args.cases).read_text()) for _ in range(args.repeat)]
    wrong = 0
    for case in cases:
        messages = [{"role": "system", "content": system}]
        before = case.get("before") or []
        for i, text in enumerate(before):
            messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": text})
        messages.append({"role": "user", "content": case["say"]})
        body = {"model": saved["model"], "messages": messages, "tools": tools, "stream": False,
                "think": args.think, "options": {**(saved.get("options") or {}),
                **({} if args.temperature is None else {"temperature": args.temperature})}}
        if saved.get("keep_alive") is not None:
            body["keep_alive"] = saved["keep_alive"]
        start = time.perf_counter()
        request = urllib.request.Request(args.ollama + "/api/chat", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=180) as r:
            reply = json.load(r)
        seconds = time.perf_counter() - start
        route, call = route_of(reply["message"], {t["function"]["name"] for t in tools})
        if args.reply and route == "claude":
            # As Home Assistant passes a script's result back to the model
            messages += [reply["message"], {"role": "tool", "tool_name": reply["message"]["tool_calls"][0]["function"]["name"],
                                            "content": json.dumps({"success": True, "result": json.loads(args.result)})}]
            request = urllib.request.Request(args.ollama + "/api/chat", json.dumps({**body, "messages": messages}).encode(),
                                             {"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=180) as r:
                after = " ".join(json.load(r)["message"].get("content", "").split())
            call += f"\n      then said ({len(after.split())} words): {after[:160]}"
        expected = case["route"] if isinstance(case["route"], list) else [case["route"]]
        ok = route in expected
        wrong += not ok
        said = call or " ".join(reply["message"].get("content", "").split())[:90]
        print(f"{'ok  ' if ok else 'WRONG'} {seconds:5.1f}s {route:6} {case['say'][:48]:48} {said}", flush=True)
    print(f"\n{len(cases) - wrong} of {len(cases)} routed as expected")


if __name__ == "__main__":
    main()