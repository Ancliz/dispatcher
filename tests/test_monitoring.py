"""The local model's monitoring tools, against a fake Prometheus and Loki. Every name here is made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false, reportArgumentType=false

import asyncio, json, time
from datetime import datetime

import pytest
from aiohttp import web

from dispatcher.tools import call
from dispatcher.tools.monitoring import Monitoring, disk_name, rate, until, when

NOW = time.time()


def series(value, **labels):
    return {"metric": labels, "value": [NOW, str(value)]}


class FakeStack:
    """Prometheus answers a query with the series in `prom` under the first key the query contains,
    or nothing; Loki answers from `counts`, `streams` and `services`. Every query is kept."""

    def __init__(self):
        self.prom = {}
        self.counts = []
        self.streams = []
        self.services = ["llama-server", "ollama-primer", "dnsmasq"]
        self.asked = []

    async def prometheus(self, request):
        query = request.query["query"]
        self.asked.append(query)
        result = next((v for k, v in self.prom.items() if k in query), [])
        return web.json_response({"status": "success", "data": {"resultType": "vector", "result": result}})

    async def loki_query(self, request):
        self.asked.append(request.query["query"])
        return web.json_response({"status": "success", "data": {"resultType": "vector", "result": self.counts}})

    async def loki_range(self, request):
        self.asked.append(request.query["query"])
        return web.json_response({"status": "success", "data": {"resultType": "streams", "result": self.streams}})

    async def loki_services(self, request):
        return web.json_response({"status": "success", "data": self.services})


def run(stack, name, **given):
    """Call one monitoring tool against the fake stack; returns (what it says, whether it failed)."""
    async def main():
        app = web.Application()
        app.router.add_get("/api/v1/query", stack.prometheus)
        app.router.add_get("/loki/api/v1/query", stack.loki_query)
        app.router.add_get("/loki/api/v1/query_range", stack.loki_range)
        app.router.add_get("/loki/api/v1/label/service_name/values", stack.loki_services)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        m = Monitoring(f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}")
        try:
            tool = next(t for t in m.tools() if t.name == name)
            return await call(tool, name, given)
        finally:
            await m.close()
            await runner.cleanup()
    return asyncio.run(main())


@pytest.fixture
def stack():
    return FakeStack()


def test_only_the_configured_tools_are_offered():
    assert [t.name for t in Monitoring("", "").tools()] == []
    assert [t.name for t in Monitoring("http://p", "").tools()] == ["whats_down", "recent_restarts", "host_status",
                                                                    "network_status"]
    assert [t.name for t in Monitoring("", "http://l").tools()] == ["log_errors", "search_logs"]
    assert all(t.confirm is None for t in Monitoring("http://p", "http://l").tools())  # reading needs no yes


def test_how_things_are_said():
    stamp = datetime.now().astimezone().replace(hour=9, minute=5).timestamp()
    assert when(stamp, stamp + 3 * 3600) == "today at 09:05 (3 hours ago)"
    assert when(stamp - 86400, stamp + 60) == "yesterday at 09:05 (1 day ago)"
    assert disk_name("0x4469736B2031") == "Disk 1" and disk_name("0xzz") == "0xzz"
    assert rate(125000) == "1.0 Mbit/s" and rate(1000) == "8 kbit/s"


def test_until_reads_a_time():
    noon = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
    assert until("11:30", noon) == noon - 30 * 60 + 59
    assert until("13:00", noon) == noon + 3600 + 59 - 86400  # still to come today, so yesterday's
    with pytest.raises(Exception, match="isn't a time"):
        until("teatime", noon)


def test_nothing_down(stack):
    stack.prom = {"count(up == 1)": [series(20)], "count(group by": [series(24)]}
    assert run(stack, "whats_down") == ("Nothing is down: all 20 services are answering and 24 containers are running.",
                                        False)


def test_whats_down(stack):
    stack.prom = {
        "up == 0": [series(0, job="llama-server", host="attic")],
        "last_over_time(up[1d])": [series(1, job="node", host="garage")],
        "last_over_time(container_start_time_seconds": [series(1, container="whisper", host="attic")],
        "node_filesystem_avail_bytes": [series(0.95, mountpoint="/media/hdd2", host="attic")],
        "diskHealthStatus != 1": [series(2, diskID="0x4469736B2033")],
        "raidStatus != 1": [series(11, raidName="Volume 1")]
    }
    said, failed = run(stack, "whats_down")
    assert not failed
    assert said.splitlines() == [
        "Problems:",
        "- llama-server on attic isn't answering",
        "- node on garage stopped reporting in the last day",
        "- the whisper container on attic stopped in the last day",
        "- /media/hdd2 on attic is 95% full",
        "- the NAS's Disk 3 health is warning",
        "- the NAS's Volume 1 is degraded"
    ]


def test_recent_restarts(stack):
    stack.prom = {"node_boot_time_seconds": [series(NOW - 7200, host="attic")],
                  "container_start_time_seconds": [series(NOW - 600, container="whisper", host="attic")]}
    said, _ = run(stack, "recent_restarts", hours=6)
    lines = said.splitlines()
    assert lines[0].startswith("the whisper container on attic started ") and lines[0].endswith("(10 minutes ago)")
    assert lines[1].startswith("attic booted ") and lines[1].endswith("(2 hours ago)")
    assert "time() - 21600" in stack.asked[0]
    assert run(FakeStack(), "recent_restarts") == ("Nothing restarted in the last 24 hours.", False)
    assert run(stack, "recent_restarts", hours=100) == ("hours must be from 1 to 72", True)


def test_host_status(stack):
    stack.prom = {
        "group by (host) (up)": [series(1, host="attic")],
        'up{host="attic"}': [series(1, job="node"), series(0, job="whisper")],
        "node_boot_time_seconds": [series(NOW - 3 * 86400)],
        "node_load1": [series(0.25)],
        "node_memory": [series(0.5)],
        "node_filesystem": [series(0.4, mountpoint="/")],
        "node_hwmon_temp_celsius": [series(55, chip="cpu"), series(70, chip="nvme")],
        "container_start_time_seconds": [series(1, container="whisper")]
    }
    said, _ = run(stack, "host_status", host="Attic")
    assert said.splitlines()[0] == "attic: 1 of 2 services answering; not answering: whisper"
    assert "Load: 25% of its CPUs" in said and "Memory: 50% used" in said and "Disks: / 40% full" in said
    assert "Hottest sensor: 70 °C (nvme)" in said and "Containers running (1): whisper" in said
    assert run(stack, "host_status", host="garage") == ("there's no machine called garage; there's attic", True)


def test_the_nas(stack):
    stack.prom = {
        'up{job="nas"}': [series(1)],
        "cpuUtilization": [series(5)],
        'raidStatus{job="nas"}': [series(1, raidName="Volume 1")],
        'diskHealthStatus{job="nas"}': [series(1, diskID="0x4469736B2031")],
        'diskTemperature{job="nas"}': [series(36, diskID="0x4469736B2031")]
    }
    said, _ = run(stack, "host_status", host="nas")
    assert said.splitlines() == ["nas (the NAS):", "CPU: 5% busy", "Volume 1: normal", "Disk 1: normal, 36 °C",
                                 "No problems."]


def test_network_status(stack):
    stack.prom = {
        'up{job="router"}': [series(1, host="gate")],
        "node_boot_time_seconds": [series(NOW - 2 * 86400)],
        "rate(node_network_receive_bytes_total": [series(250000)],
        "rate(node_network_transmit_bytes_total": [series(12500)],
        "increase(node_network_receive_bytes_total": [series(3.5e9)],
        "wifi_stations_total": [series(4, ssid="Home")],
        "dnsmasq_dhcp_lease_actve_total": [series(17)],
        "dnsmasq_dns_queries_forwarded_total": [series(1286)],
        "dnsmasq_dns_unanswered_total": [series(2)]
    }
    said, _ = run(stack, "network_status")
    lines = said.splitlines()
    assert lines[0] == "The router, gate, is answering" and lines[1].startswith("Up since ")
    assert lines[2:] == ["Internet now: 2.0 Mbit/s down, 0.1 Mbit/s up", "Downloaded in the last day: 3.5 GB",
                         "Wi-Fi: Home has 4 device(s)", "DHCP leases: 17",
                         "DNS in the last hour: 1286 lookups forwarded, 2 unanswered"]
    assert run(FakeStack(), "network_status") == ("there's no router in Prometheus (a `router` job)", True)


def stream(labels, *lines):
    return {"stream": labels, "values": [[str(int((NOW - age) * 1e9)), text] for age, text in lines]}


def test_log_errors(stack):
    stack.counts = [series(3, host="attic", service_name="whisper"), series(40, host="gate", service_name="dnsmasq")]
    stack.streams = [stream({"host": "gate", "service_name": "dnsmasq"},
                            (60, "ts=2026-12-13T01:00:00Z level=error msg=\"no lease\""))]
    said, _ = run(stack, "log_errors", hours=2, host="Gate")
    lines = said.splitlines()
    assert lines[:3] == ["Errors in the logs on gate in the last 2 hours:", "- dnsmasq on gate: 40", "- whisper on attic: 3"]
    assert lines[3] == "The latest:" and lines[4].endswith(' gate dnsmasq: level=error msg="no lease"')
    assert stack.asked[0].startswith("sum by (host, service_name) (count_over_time({host=`gate`} | detected_level=~")
    assert run(FakeStack(), "log_errors") == ("No errors in the logs in the last 1 hour.", False)


def test_search_logs(stack):
    stack.streams = [stream({"host": "attic", "service_name": "llama-server"},
                            (30, json.dumps({"time": "x", "level": "info", "msg": "model loaded"})),
                            (90, "x" * 300))]
    said, _ = run(stack, "search_logs", service="llama", contains="load`ed", errors_only=True, host="attic")
    lines = said.splitlines()
    assert lines[0].endswith(" attic llama-server: info: model loaded")
    assert lines[1].endswith("x" * 200 + "...")
    assert stack.asked[0] == ('{host=`attic`, service_name=~`llama\\-server`} |~ `(?i)loaded` '
                              '| detected_level=~"error|err|critical|crit|alert|emerg|emergency|fatal"')
    run(stack, "search_logs", service="LLAMA-SERVER")
    assert stack.asked[-1] == "{service_name=~`llama\\-server`}"  # the exact name, not ollama-primer too
    run(stack, "search_logs", service="primer")
    assert stack.asked[-1] == "{service_name=~`ollama\\-primer`}"
    assert run(stack, "search_logs", service="kettle") == ("there's no service called kettle in the logs", True)
    assert run(FakeStack(), "search_logs") == ("No log lines match that.", False)


def test_an_unreachable_stack_says_so():
    m = Monitoring("http://127.0.0.1:9", "")
    tool = m.tools()[0]

    async def main():
        try:
            return await call(tool, tool.name, {})
        finally:
            await m.close()
    assert asyncio.run(main()) == ("Prometheus can't be reached (ClientConnectorError)", True)