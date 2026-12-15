"""Monitoring: read-only tools over the house's Prometheus and Loki, for the local language model. "Is
anything down?", "why did the garage node restart?", "how's the network?". Nothing here changes
anything, so none of them asks for a yes.

The questions are fixed: the model picks a tool and fills in a host, a service, some words or a number
of hours, and never writes PromQL or LogQL, which a small model gets wrong. What comes back is a few
short lines, newest first where there's time.

Hosts are Prometheus's and Loki's `host` label, as Alloy sets it. The router is the host of the
`router` job, and the NAS is the `nas` job, which reports over SNMP and is named "nas" here."""

import asyncio, json, re, time
from datetime import datetime
from typing import Any

import aiohttp

from dispatcher.privacy import same
from dispatcher.tools import Tool, ToolError

# Each query has this long; a tool has 9 seconds in all (tools.TOOL_SECONDS)
QUERY_SECONDS = 4
# search_logs gives at most this many lines, each cut at LINE_CHARS
LOG_LINES = 25
LINE_CHARS = 200
# The furthest back a log tool looks, in hours
MAX_HOURS = 72
# How far back a machine that has stopped reporting is still known
KNOWN_FOR = "7d"
# A filesystem this full is a problem
FULL = 0.9
# Filesystems that aren't disks of the host: memory, containers, snaps, other machines' shares
NOT_DISKS = "tmpfs|devtmpfs|overlay|squashfs|nsfs|ramfs|fuse\\\\..*|cifs|smb3|nfs.*"
# What counts as an error in Loki's detected level
ERRORS = "error|err|critical|crit|alert|emerg|emergency|fatal"

# Synology's SNMP codes, as its MIB gives them
DISK_HEALTH = {1: "normal", 2: "warning", 3: "critical", 4: "failing"}
DISK_STATUS = {1: "normal", 2: "initialized", 3: "not initialized", 4: "system partition failed", 5: "crashed"}
RAID_STATUS = {1: "normal", 2: "repairing", 3: "migrating", 4: "expanding", 5: "being deleted", 6: "being created",
               7: "syncing", 8: "checking parity", 9: "assembling", 10: "cancelling", 11: "degraded", 12: "crashed",
               13: "scrubbing", 14: "deploying", 15: "undeploying", 16: "mounting cache", 17: "unmounting cache",
               18: "expanding unfinished SHR", 19: "converting SHR to pool", 20: "migrating SHR1 to SHR2",
               21: "migrating SHR1 to SHR3"}


def when(stamp: float, now: float | None = None) -> str:
    """A time as it's said: "today at 14:05 (3 hours ago)", "yesterday at 23:10 (15 hours ago)"."""
    now = time.time() if now is None else now
    at = datetime.fromtimestamp(stamp).astimezone()
    today = datetime.fromtimestamp(now).astimezone().date()
    days = (today - at.date()).days
    clock = f"{at:%H:%M}"
    day = f"today at {clock}" if days == 0 else f"yesterday at {clock}" if days == 1 else f"{at:%-d %B} at {clock}"
    return f"{day} ({ago(now - stamp)} ago)"


def ago(seconds: float) -> str:
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "under a minute"


def size(n: float) -> str:
    for unit, step in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if n >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n / 1e3:.0f} kB"


def rate(bytes_per_second: float) -> str:
    bits = bytes_per_second * 8
    return f"{bits / 1e6:.1f} Mbit/s" if bits >= 1e5 else f"{bits / 1e3:.0f} kbit/s"


def disk_name(disk_id: str) -> str:
    """A NAS disk's name: its SNMP id is the name in hex, 0x4469736B2031 being "Disk 1"."""
    try:
        return bytes.fromhex(disk_id.removeprefix("0x")).decode()
    except ValueError:
        return disk_id


def raw(text: str) -> str:
    """Text for a LogQL raw string, between backticks, which can't hold one."""
    return text.replace("`", "")


def hours(given: dict[str, Any], default: int) -> int:
    value = given.get("hours", default)
    if value < 1 or value > MAX_HOURS:
        raise ToolError(f"hours must be from 1 to {MAX_HOURS}")
    return value


def until(text: str, now: float | None = None) -> float:
    """The end of a window from "14:05" (today, or yesterday if that's still to come) or
    "2026-12-13 14:05", in the house's time zone."""
    now = time.time() if now is None else now
    text = text.strip()
    try:
        if re.fullmatch(r"\d{1,2}:\d{2}", text):
            today = datetime.fromtimestamp(now).astimezone()
            hour, minute = (int(p) for p in text.split(":"))
            at = today.replace(hour=hour, minute=minute, second=59, microsecond=0)
            stamp = at.timestamp()
            return stamp - 86400 if stamp > now + 60 else stamp
        return datetime.strptime(text, "%Y-%m-%d %H:%M").astimezone().timestamp() + 59
    except ValueError:
        raise ToolError(f"{text!r} isn't a time: give it as 14:05, or 2026-12-13 14:05") from None


class Monitoring:
    """`prometheus` and `loki` are their base URLs; either may be empty, and its tools are left out."""

    def __init__(self, prometheus: str, loki: str):
        self.prometheus = prometheus.rstrip("/")
        self.loki = loki.rstrip("/")
        self.session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    async def get(self, url: str, params: dict[str, str], what: str) -> Any:
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=QUERY_SECONDS))
        try:
            async with self.session.get(url, params=params) as response:
                body: Any = await response.json(content_type=None)
                if response.status >= 400 or not isinstance(body, dict) or body.get("status") != "success":
                    reason = body.get("error") if isinstance(body, dict) else None
                    raise ToolError(f"{what} refused the query" + (f": {reason}" if reason else f" (HTTP {response.status})"))
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ToolError(f"{what} can't be reached ({type(err).__name__})") from None
        return body["data"]

    async def query(self, promql: str) -> list[dict[str, Any]]:
        """An instant Prometheus query's series, each with its labels in "metric" and its number in "v"."""
        data = await self.get(f"{self.prometheus}/api/v1/query", {"query": promql}, "Prometheus")
        return [{"metric": r["metric"], "v": float(r["value"][1])} for r in data.get("result", [])]

    async def loki_metric(self, logql: str) -> list[dict[str, Any]]:
        data = await self.get(f"{self.loki}/loki/api/v1/query", {"query": logql, "time": str(time.time_ns())}, "Loki")
        return [{"metric": r["metric"], "v": float(r["value"][1])} for r in data.get("result", [])]

    async def lines(self, logql: str, start: float, end: float, limit: int) -> list[tuple[float, dict[str, str], str]]:
        """Log lines, newest first: (time, stream labels, line)."""
        data = await self.get(f"{self.loki}/loki/api/v1/query_range",
                              {"query": logql, "start": str(int(start * 1e9)), "end": str(int(end * 1e9)),
                               "limit": str(limit), "direction": "backward"}, "Loki")
        found = [(int(ns) / 1e9, stream["stream"], line) for stream in data.get("result", [])
                 for ns, line in stream["values"]]
        return sorted(found, key=lambda f: -f[0])[:limit]

    def tools(self) -> list[Tool]:
        host = {"type": "string", "description": "The machine's name"}
        span = {"type": "integer", "description": f"How many hours back to look, 1 to {MAX_HOURS}"}
        found: list[Tool] = []
        if self.prometheus:
            found += [
                Tool("whats_down", "Check whether anything is down or wrong: services that stopped answering, "
                     "machines or containers that stopped reporting, nearly full disks, and the NAS's disks and "
                     "storage pools.", self.whats_down),
                Tool("recent_restarts", "List the machines that booted and the containers that started recently, "
                     "with when.", self.recent_restarts, {"hours": span}),
                Tool("host_status", "How one machine is doing: what it runs, uptime, load, memory, disks and "
                     "temperatures.", self.host_status, {"host": host}, ("host",)),
                Tool("network_status", "How the home network is doing: the router, internet traffic now, Wi-Fi "
                     "devices, DHCP leases and DNS.", self.network_status)
            ]
        if self.loki:
            found += [
                Tool("log_errors", "Count the error lines in the logs by machine and service, with the latest few.",
                     self.log_errors, {"hours": span, "host": host}),
                Tool("search_logs", "Read log lines, newest first, from one machine or service, with some words in "
                     "them or only errors, up to a time.", self.search_logs,
                     {"host": host, "service": {"type": "string", "description": "A container, unit or program, "
                                                "such as llama-server or dnsmasq"},
                      "contains": {"type": "string", "description": "Words the lines must have, in any case"},
                      "errors_only": {"type": "boolean", "description": "Only error lines"},
                      "hours": span,
                      "until": {"type": "string", "description": "Look back from this time, as 14:05 or "
                                "2026-12-13 14:05, rather than from now"}})
            ]
        return found

    # Prometheus

    async def problems(self) -> list[str]:
        """Everything that's down or wrong, one line each."""
        down, silent, stopped, full, nas = await asyncio.gather(
            self.query("up == 0"),
            self.query("group by (host, job) (last_over_time(up[1d])) unless group by (host, job) (up)"),
            self.query('group by (host, container) (last_over_time(container_start_time_seconds{container!=""}[1d])) '
                       'unless group by (host, container) (container_start_time_seconds{container!=""})'),
            self.query(f'1 - node_filesystem_avail_bytes{{fstype!~"{NOT_DISKS}"}} / '
                       f'(node_filesystem_size_bytes{{fstype!~"{NOT_DISKS}"}} > 0) > {FULL}'),
            self.nas_problems())
        lines = [f"{s['metric'].get('job')} on {s['metric'].get('host') or s['metric'].get('instance')} isn't answering"
                 for s in down]
        lines += [f"{s['metric'].get('job')} on {s['metric'].get('host', 'an unknown host')} stopped reporting in the last day"
                  for s in silent]
        lines += [f"the {s['metric']['container']} container on {s['metric'].get('host')} stopped in the last day"
                  for s in stopped]
        lines += [f"{s['metric'].get('mountpoint')} on {s['metric'].get('host')} is {s['v']:.0%} full" for s in full]
        return lines + nas

    async def whats_down(self, given: dict[str, Any]) -> str:
        if lines := await self.problems():
            return "Problems:\n" + "\n".join(f"- {line}" for line in lines)
        up = await self.query("count(up == 1)")
        containers = await self.query('count(group by (host, container) (container_start_time_seconds{container!=""}))')
        count = int(up[0]["v"]) if up else 0
        running = int(containers[0]["v"]) if containers else 0
        return f"Nothing is down: all {count} services are answering and {running} containers are running."

    async def nas_problems(self) -> list[str]:
        found: list[str] = []
        for s in await self.query("diskHealthStatus != 1"):
            name = disk_name(s["metric"].get("diskID", ""))
            found.append(f"the NAS's {name} health is {DISK_HEALTH.get(int(s['v']), 'unknown')}")
        for s in await self.query("diskStatus != 1"):
            name = disk_name(s["metric"].get("diskID", ""))
            found.append(f"the NAS's {name} is {DISK_STATUS.get(int(s['v']), 'in an unknown state')}")
        for s in await self.query("raidStatus != 1"):
            found.append(f"the NAS's {s['metric'].get('raidName')} is {RAID_STATUS.get(int(s['v']), 'in an unknown state')}")
        return found

    async def recent_restarts(self, given: dict[str, Any]) -> str:
        span = hours(given, 24)
        now = time.time()
        booted = await self.query(f"node_boot_time_seconds > time() - {span * 3600}")
        started = await self.query(f'max by (host, container) (container_start_time_seconds{{container!=""}}) '
                                   f"> time() - {span * 3600}")
        events = [(s["v"], f"{s['metric'].get('host')} booted") for s in booted]
        events += [(s["v"], f"the {s['metric']['container']} container on {s['metric'].get('host')} started") for s in started]
        if not events:
            return f"Nothing restarted in the last {span} hours."
        return "\n".join(f"{what} {when(at, now)}" for at, what in sorted(events, reverse=True))

    async def machine(self, said: str) -> tuple[str, bool, float | None] | None:
        """The machine someone means, by its name with or without its separators, or a last word that was taken for
        what it is ("the render box"): that name, whether it's
        reporting, and when it booted if that's known. One that has stopped reporting is gone from what Prometheus
        has now, so names are looked for over the last week. None if there's no such machine."""
        known = {s["metric"]["host"] for s in await self.query(f"group by (host) (last_over_time(up[{KNOWN_FOR}]))")
                 if s["metric"].get("host")}
        called = same(said.lower().removeprefix("the "))
        name = next((h for end in ("", "box", "server", "node") for h in sorted(known) if same(h) == called + end), None)
        if name is None:
            if called != "nas":
                return None
            found = await self.query('up{job="nas"}')
            return "nas", any(s["v"] == 1 for s in found), None
        up, boot = await asyncio.gather(self.query(f'up{{host="{name}"}} == 1'),
                                        self.query(f'max by (host) (last_over_time(node_boot_time_seconds{{host="{name}"}}[{KNOWN_FOR}]))'))
        return name, bool(up), boot[0]["v"] if boot else None

    async def hosts(self) -> list[str]:
        found = {s["metric"]["host"] for s in await self.query("group by (host) (up)") if s["metric"].get("host")}
        if await self.query('up{job="nas"}'):
            found.add("nas")
        return sorted(found)

    async def host_status(self, given: dict[str, Any]) -> str:
        name = given["host"].strip().lower()
        known = await self.hosts()
        if name not in known:
            raise ToolError(f"there's no machine called {name}; there's {', '.join(known)}")
        if name == "nas":
            return await self.nas_status()
        h = f'host="{name}"'
        now = time.time()
        lines: list[str] = []
        targets = await self.query(f"up{{{h}}}")
        down = sorted(s["metric"].get("job", "?") for s in targets if s["v"] == 0)
        lines.append(f"{name}: {len(targets) - len(down)} of {len(targets)} services answering"
                     + (f"; not answering: {', '.join(down)}" if down else ""))
        boot = await self.query(f"node_boot_time_seconds{{{h}}}")
        if boot:
            lines.append(f"Up since {when(boot[0]['v'], now)}")
        load = await self.query(f"node_load1{{{h}}} / scalar(count(node_cpu_seconds_total{{{h},mode=\"idle\"}}))")
        if load:
            lines.append(f"Load: {load[0]['v']:.0%} of its CPUs")
        memory = await self.query(f"1 - node_memory_MemAvailable_bytes{{{h}}} / node_memory_MemTotal_bytes{{{h}}}")
        if memory:
            lines.append(f"Memory: {memory[0]['v']:.0%} used")
        disks = await self.query(f'1 - node_filesystem_avail_bytes{{{h},fstype!~"{NOT_DISKS}"}} / '
                                 f'(node_filesystem_size_bytes{{{h},fstype!~"{NOT_DISKS}"}} > 0)')
        if disks:
            lines.append("Disks: " + ", ".join(f"{s['metric'].get('mountpoint')} {s['v']:.0%} full"
                                               for s in sorted(disks, key=lambda s: s["metric"].get("mountpoint", ""))))
        hottest = await self.query(f"max by (chip) (node_hwmon_temp_celsius{{{h}}})")
        if hottest:
            top = max(hottest, key=lambda s: s["v"])
            lines.append(f"Hottest sensor: {top['v']:.0f} °C ({top['metric'].get('chip')})")
        containers = await self.query(f'group by (container) (container_start_time_seconds{{{h},container!=""}})')
        if containers:
            names = sorted(s["metric"]["container"] for s in containers)
            lines.append(f"Containers running ({len(names)}): {', '.join(names)}")
        return "\n".join(lines)

    async def nas_status(self) -> str:
        lines = ["nas (the NAS):"]
        cpu = await self.query('cpuUtilization{job="nas"}')
        if cpu:
            lines.append(f"CPU: {cpu[0]['v']:.0f}% busy")
        raids = await self.query('raidStatus{job="nas"}')
        lines += [f"{s['metric'].get('raidName')}: {RAID_STATUS.get(int(s['v']), 'unknown')}" for s in raids]
        health = {s["metric"].get("diskID"): s["v"] for s in await self.query('diskHealthStatus{job="nas"}')}
        for s in sorted(await self.query('diskTemperature{job="nas"}'), key=lambda s: s["metric"].get("diskID", "")):
            disk = s["metric"].get("diskID", "")
            state = DISK_HEALTH.get(int(health[disk]), "unknown") if disk in health else "unknown"
            lines.append(f"{disk_name(disk)}: {state}, {s['v']:.0f} °C")
        problems = await self.nas_problems()
        lines.append("No problems." if not problems else "Problems: " + "; ".join(problems))
        return "\n".join(lines)

    async def network_status(self, given: dict[str, Any]) -> str:
        router = await self.query('up{job="router"}')
        if not router:
            raise ToolError("there's no router in Prometheus (a `router` job)")
        name = router[0]["metric"].get("host", "the router")
        r = f'host="{name}"'
        now = time.time()
        lines = [f"The router, {name}, is " + ("answering" if router[0]["v"] == 1 else "NOT answering")]
        boot = await self.query(f"node_boot_time_seconds{{{r}}}")
        if boot:
            lines.append(f"Up since {when(boot[0]['v'], now)}")
        down = await self.query(f'rate(node_network_receive_bytes_total{{{r},device="wan"}}[5m])')
        out = await self.query(f'rate(node_network_transmit_bytes_total{{{r},device="wan"}}[5m])')
        if down and out:
            lines.append(f"Internet now: {rate(down[0]['v'])} down, {rate(out[0]['v'])} up")
        day = await self.query(f'increase(node_network_receive_bytes_total{{{r},device="wan"}}[1d])')
        if day:
            lines.append(f"Downloaded in the last day: {size(day[0]['v'])}")
        stations = await self.query(f"sum by (ssid) (wifi_stations_total{{{r}}} * on (ifname) group_left (ssid) "
                                    f"wifi_network_info{{{r}}})")
        if stations:
            lines.append("Wi-Fi: " + ", ".join(f"{s['metric'].get('ssid')} has {int(s['v'])} device(s)" for s in stations))
        leases = await self.query(f"dnsmasq_dhcp_lease_actve_total{{{r}}}")
        if leases:
            lines.append(f"DHCP leases: {int(leases[0]['v'])}")
        asked = await self.query(f"increase(dnsmasq_dns_queries_forwarded_total{{{r}}}[1h])")
        unanswered = await self.query(f"increase(dnsmasq_dns_unanswered_total{{{r}}}[1h])")
        if asked:
            lines.append(f"DNS in the last hour: {asked[0]['v']:.0f} lookups forwarded"
                         + (f", {unanswered[0]['v']:.0f} unanswered" if unanswered else ""))
        return "\n".join(lines)

    # Loki

    async def log_errors(self, given: dict[str, Any]) -> str:
        span = hours(given, 1)
        host = given.get("host", "").strip().lower()
        selector = f"{{host=`{raw(host)}`}}" if host else '{host=~".+"}'
        errors = f'{selector} | detected_level=~"{ERRORS}"'
        counts = await self.loki_metric(f"sum by (host, service_name) (count_over_time({errors} [{span}h]))")
        where = f" on {host}" if host else ""
        if not counts:
            return f"No errors in the logs{where} in the last {span} hour{'s' if span != 1 else ''}."
        counts.sort(key=lambda s: -s["v"])
        lines = [f"Errors in the logs{where} in the last {span} hour{'s' if span != 1 else ''}:"]
        lines += [f"- {s['metric'].get('service_name', '?')} on {s['metric'].get('host', '?')}: {int(s['v'])}"
                  for s in counts[:12]]
        now = time.time()
        latest = await self.lines(errors, now - span * 3600, now, 5)
        if latest:
            lines.append("The latest:")
            lines += [self.line(at, labels, text) for at, labels, text in latest]
        return "\n".join(lines)

    async def search_logs(self, given: dict[str, Any]) -> str:
        span = hours(given, 1)
        matchers = []
        if given.get("host", "").strip():
            matchers.append(f"host=`{raw(given['host'].strip().lower())}`")
        if given.get("service", "").strip():
            services = await self.services(given["service"])
            matchers.append(f"service_name=~`{'|'.join(re.escape(raw(s)) for s in services)}`")
        if not matchers:
            matchers.append('host=~".+"')
        logql = "{" + ", ".join(matchers) + "}"
        if given.get("contains", "").strip():
            logql += f' |~ `(?i){re.escape(raw(given["contains"].strip()))}`'
        if given.get("errors_only"):
            logql += f' | detected_level=~"{ERRORS}"'
        end = until(given["until"]) if given.get("until", "").strip() else time.time()
        found = await self.lines(logql, end - span * 3600, end, LOG_LINES)
        if not found:
            return "No log lines match that."
        return "\n".join(self.line(at, labels, text) for at, labels, text in found)

    async def services(self, name: str) -> list[str]:
        """The services Loki has that `name` means: the one called that, in any case, or else those whose
        name starts with it, or else those that have it in them, so "llama" is llama-server."""
        data = await self.get(f"{self.loki}/loki/api/v1/label/service_name/values",
                              {"start": str(int((time.time() - MAX_HOURS * 3600) * 1e9))}, "Loki")
        known = [s for s in data if isinstance(s, str)] if isinstance(data, list) else []
        wanted = name.strip().casefold()
        for test in (lambda s: s.casefold() == wanted, lambda s: s.casefold().startswith(wanted),
                     lambda s: wanted in s.casefold()):
            found = [s for s in known if test(s)]
            if found:
                return found
        raise ToolError(f"there's no service called {name.strip()} in the logs")

    def line(self, at: float, labels: dict[str, str], text: str) -> str:
        """One log line, with its time, host and service first, and its own timestamp taken off. A JSON
        line is cut down to its level and message."""
        if text.startswith("{"):
            try:
                fields = json.loads(text)
            except ValueError:
                fields = None
            if isinstance(fields, dict):
                message = next((fields[k] for k in ("msg", "message", "event") if isinstance(fields.get(k), str)), None)
                if message is not None:
                    level = fields.get("level") or fields.get("levelname")
                    text = f"{level}: {message}" if isinstance(level, str) else message
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"^(ts|time)=\S+\s+|^\[?\d{4}-\d\d-\d\d[T ][\d:.,]+Z?\]?\s+", "", text)
        if len(text) > LINE_CHARS:
            text = text[:LINE_CHARS] + "..."
        stamp = datetime.fromtimestamp(at).astimezone()
        source = labels.get("service_name") or labels.get("container") or labels.get("unit") or "?"
        return f"{stamp:%-d %b %H:%M:%S} {labels.get('host', '?')} {source}: {text}"