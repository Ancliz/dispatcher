"""The /metrics page: the service's current state, for Prometheus. What happened over time (jobs done,
failed, how long they took) is in the logs, for Loki."""

from dispatcher.announce.targets import TargetsError
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.service import VERSION
from dispatcher.service.app import Dispatcher, has_credentials


def gauge(name: str, description: str, *samples: tuple[str, object]) -> list[str]:
    """A gauge in Prometheus's text format. Each sample is its labels ("" for none) and its value,
    formatted."""
    return [f"# HELP {name} {description}", f"# TYPE {name} gauge",
            *(f"{name}{labels} {value}" for labels, value in samples)]


def render(d: Dispatcher) -> str:
    counts, oldest = d.jobs.snapshot()
    try:
        terms = d.ready_gateway().terms
    except PrivacyGatewayError:
        terms = None
    try:
        d.house.router.load()
        targets = 1
    except TargetsError:
        targets = 0
    lines = [
        *gauge("dispatcher_info", "The running version.", (f'{{version="{VERSION}"}}', 1)),
        *gauge("dispatcher_workers", "Jobs that can run at once (DISPATCH_CONCURRENCY).", ("", d.args.concurrency)),
        *gauge("dispatcher_jobs", "Jobs in the database, by status.", *((f'{{status="{s}"}}', n) for s, n in counts.items())),
        *gauge("dispatcher_oldest_job_seconds", "How long the oldest queued job has waited, the oldest held job has "
               "waited for approval, and the oldest running job has run.",
               *((f'{{status="{s}"}}', f"{age:.3f}") for s, age in oldest.items())),
        *gauge("dispatcher_gateway_ready", "1 if the redaction gateway can run; at 0 nothing can be sent to Claude.",
               ("", int(terms is not None)))
    ]
    if terms is not None:
        lines += gauge("dispatcher_terms", "Entries in the term list, by section; 'learned' counts identifiers from Home Assistant.",
                       ('{section="identifiers"}', sum(len(names) for names in terms.identifiers.values())),
                       ('{section="architecture"}', len(terms.architecture)),
                       ('{section="ignore"}', len(terms.ignore)),
                       ('{section="learned"}', terms.learned))
    lines += [
        *gauge("dispatcher_claude_ready", "1 if quick and think jobs can reach Claude: forward mode with a key. 0 in "
               "capture mode or without one.", ("", int(d.args.mode == "forward" and has_credentials()))),
        *gauge("dispatcher_ha_connected", "1 while following Home Assistant over the websocket, which tracks the "
               "satellite last spoken to. 0 if disconnected or HA_URL and HA_TOKEN aren't set.", ("", int(d.house.connected))),
        *gauge("dispatcher_targets_ready", "1 if targets.yaml can be read, so answers can be announced.", ("", targets))
    ]
    if d.learner.last is not None:
        lines += gauge("dispatcher_learned_timestamp_seconds", "When names were last learned from Home Assistant (Unix time).",
                       ("", f"{d.learner.last:.0f}"))
    return "\n".join(lines) + "\n"