"""Puts the package's scripts into categories (for the Scripts page) and labels (for the Entities
page) in Home Assistant, which YAML can't set: Assistant, Notes and jobs, and Monitoring. Reads HA_URL
and HA_TOKEN from .env. Without --apply it only says what it would do; it's safe to run again, after
new scripts are added to GROUPS and the package.

    .venv/bin/python tools/script_groups.py            # what's there and what's missing
    .venv/bin/python tools/script_groups.py --apply    # create and assign
"""

import asyncio, sys
import aiohttp
from dispatcher.homeassistant.client import websocket_url

env = dict(l.split("=", 1) for l in open(".env").read().splitlines() if "=" in l and not l.startswith("#"))
GROUPS = {
    ("Assistant", "mdi:robot"): ["ask_claude", "claude_answer", "claude_create_project", "claude_pick_project", "claude_voice",
                                   "start_conversation", "end_conversation"],
    ("Notes and jobs", "mdi:notebook-multiple"): ["list_projects", "read_project", "search_memory", "read_memory", "remember", "forget", "list_jobs",
                                                  "cancel_job", "where_answers_go", "send_answers_to"],
    ("Monitoring", "mdi:monitor-dashboard"): ["whats_down", "recent_restarts", "host_status", "network_status",
                                             "log_errors", "search_logs"]
}
APPLY = "--apply" in sys.argv

async def main():
    async with aiohttp.ClientSession() as s, s.ws_connect(websocket_url(env["HA_URL"])) as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": env["HA_TOKEN"]})
        assert (await ws.receive_json())["type"] == "auth_ok"
        n = 0
        async def cmd(**msg):
            nonlocal n; n += 1
            await ws.send_json({"id": n, **msg})
            while True:
                r = await ws.receive_json()
                if r.get("id") == n:
                    if not r.get("success"): raise SystemExit(f"{msg['type']} failed: {r.get('error')}")
                    return r["result"]
        labels = {l["name"]: l["label_id"] for l in await cmd(type="config/label_registry/list")}
        cats = {c["name"]: c["category_id"] for c in await cmd(type="config/category_registry/list", scope="script")}
        entities = {e["entity_id"]: e for e in await cmd(type="config/entity_registry/list")}
        for (name, icon), scripts in GROUPS.items():
            missing = [x for x in scripts if f"script.{x}" not in entities]
            have = [x for x in scripts if name in labels and labels[name] in entities.get(f"script.{x}", {}).get("labels", [])]
            print(f"{name}: category {'exists' if name in cats else 'to create'}, label {'exists' if name in labels else 'to create'}, "
                  f"{len(have)} of {len(scripts)} labelled; missing scripts: {missing or 'none'}")
            if not APPLY: continue
            if name not in cats:
                cats[name] = (await cmd(type="config/category_registry/create", scope="script", name=name, icon=icon))["category_id"]
            if name not in labels:
                labels[name] = (await cmd(type="config/label_registry/create", name=name, icon=icon))["label_id"]
            for x in scripts:
                entity = entities.get(f"script.{x}")
                if entity:
                    kept = [l for l in entity.get("labels", []) if l not in labels.values()]
                    await cmd(type="config/entity_registry/update", entity_id=f"script.{x}",
                              categories={"script": cats[name]}, labels=[*kept, labels[name]])
        print("applied" if APPLY else "dry run")
asyncio.run(main())