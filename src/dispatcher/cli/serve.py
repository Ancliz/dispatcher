"""Running the service: its options, which default to the environment (see .env.example)."""

import argparse, logging, os, sys

from aiohttp import web

from dispatcher import logsetup
from dispatcher.cli.defaults import DEFAULTS, ROOT
from dispatcher.homeassistant import HAAccess
from dispatcher.service import VERSION
from dispatcher.service.api import make_app

log = logging.getLogger("dispatcher")

EFFORTS = ("low", "medium", "high", "xhigh", "max")


def names(text: str) -> list[str]:
    """A comma-separated list, without blanks."""
    return [name.strip() for name in text.split(",") if name.strip()]


def parser() -> argparse.ArgumentParser:
    env = os.environ.get
    parser = argparse.ArgumentParser(prog="dispatcher", description="Hands heavy questions from the house assistant to Claude, and brings "
                                            "the answers back to the room you're in.",
                                epilog="Also: 'dispatcher redact TEXT' shows what would be sent; 'dispatcher learn' reads names "
                                       "from Home Assistant now; 'dispatcher notes init|check|redact|proposed|search' works on the notes repo; "
                                       "'dispatcher restore FILE' shows a note with the real names")
    parser.add_argument("--data", default=DEFAULTS.data, help="where jobs and private files live")
    parser.add_argument("--host", default=env("DISPATCH_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(env("DISPATCH_PORT", "11437")))
    parser.add_argument("--concurrency", type=int, default=int(env("DISPATCH_CONCURRENCY", "2")), help="jobs run at once")
    parser.add_argument("--echo-seconds", type=float, default=float(env("DISPATCH_ECHO_SECONDS", "5")),
                   help="how long the test 'echo' kind waits")
    parser.add_argument("--learn-hours", type=float, default=float(env("DISPATCH_LEARN_HOURS", "6")),
                   help="hours between reading names from Home Assistant, 0 for never")
    parser.add_argument("--mode", choices=("forward", "capture"), default=env("DISPATCH_MODE", "forward"),
                   help="capture saves what would be sent to Claude, without sending it")
    parser.add_argument("--quick-model", default=env("DISPATCH_QUICK_MODEL", "claude-haiku-5-5"))
    parser.add_argument("--quick-effort", choices=EFFORTS, default=env("DISPATCH_QUICK_EFFORT", "low"))
    parser.add_argument("--think-model", default=env("DISPATCH_THINK_MODEL", "claude-opus-5-5"))
    parser.add_argument("--think-effort", choices=EFFORTS, default=env("DISPATCH_THINK_EFFORT", "high"))
    parser.add_argument("--search-uses", type=int, default=int(env("DISPATCH_SEARCH_USES", "3")),
                   help="web searches per answer, 0 for none")
    parser.add_argument("--override-entity", default=env("DISPATCH_OVERRIDE_ENTITY", "input_select.claude_updates_to"),
                   help="the input_select that sends spoken answers to one place; its options are filled from targets.yaml")
    parser.add_argument("--project-entity", default=env("DISPATCH_PROJECT_ENTITY", "input_select.claude_project"),
                   help="the input_select that sets the notes project new questions belong to; its options are the notes projects")
    parser.add_argument("--notes", default=DEFAULTS.notes, help="the notes repo")
    parser.add_argument("--url", default=env("DISPATCH_URL", ""),
                   help="where satellites reach the dispatcher, e.g. http://192.168.1.20:11437; conversation mode needs it")
    parser.add_argument("--talk-entity", default=env("DISPATCH_TALK_ENTITY", "input_boolean.claude_conversation"),
                   help="the input_boolean that turns conversation mode on and off")
    parser.add_argument("--local-entity", default=env("DISPATCH_LOCAL_ENTITY", "input_boolean.claude_local_only"),
                   help="the input_boolean that, while on, stops questions going to Claude so the local model answers them; empty for none")
    parser.add_argument("--talk-minutes", type=float, default=float(env("DISPATCH_TALK_MINUTES", "3")),
                   help="minutes without anything said before conversation mode turns itself off")
    parser.add_argument("--listen-seconds", type=float, default=float(env("DISPATCH_LISTEN_SECONDS", "15")),
                   help="the longest Home Assistant listens for, so conversation mode doesn't cut in on a listen still open")
    parser.add_argument("--no-conversations", dest="conversations", action="store_false",
                   default=env("DISPATCH_CONVERSATIONS", "1").lower() not in ("0", "false", "no", "off"),
                   help="don't keep a daily log of what was asked and answered in the notes repo")
    parser.add_argument("--state-budget", type=int, default=int(env("DISPATCH_STATE_BUDGET", "8000")),
                   help="characters of a project's state.md before a warning to trim it")
    parser.add_argument("--no-fallbacks", dest="fallbacks", action="store_false",
                   default=env("DISPATCH_THINK_FALLBACKS", "on") not in ("", "0", "false", "no", "off"),
                   help="don't let a declined 'think' request be answered by another model")
    parser.add_argument("--prometheus-url", default=env("DISPATCH_PROMETHEUS_URL", ""),
                   help="Prometheus, for the local model's monitoring tools; empty for none")
    parser.add_argument("--loki-url", default=env("DISPATCH_LOKI_URL", ""),
                   help="Loki, for the local model's log tools; empty for none")
    parser.add_argument("--primer-url", default=env("DISPATCH_PRIMER_URL", ""),
                   help="ollama-primer, for saying whether the local model is up and what it's doing; empty for none")
    parser.add_argument("--no-embeddings", dest="embeddings", action="store_false",
                   default=env("DISPATCH_EMBEDDINGS", "1").lower() not in ("0", "false", "no", "off"),
                   help="search the notes by words only, without the embedding model that finds them by meaning")
    parser.add_argument("--models", default=env("DISPATCH_MODELS", os.path.join(DEFAULTS.data, "models")),
                   help="where the embedding model is kept; it's downloaded there on first use unless --models-offline")
    parser.add_argument("--models-offline", action="store_true",
                   default=env("DISPATCH_MODELS_OFFLINE", "0").lower() in ("1", "true", "yes", "on"),
                   help="only use a model already in --models, never download one (the image has it)")
    parser.add_argument("--mcp-token", default=env("DISPATCH_MCP_TOKEN", ""),
                   help="the bearer token for the memory's MCP server at /mcp, for Claude Code; empty turns it off")
    parser.add_argument("--plugins", type=names, default=names(env("DISPATCH_PLUGINS", "")),
                   help="Python modules to load as plugins, comma-separated (see docs/plugins.md)")
    return parser


def run(args: argparse.Namespace, ha: HAAccess) -> None:
    logsetup.setup("dispatcher", ROOT)
    if args.concurrency < 1:
        sys.exit("DISPATCH_CONCURRENCY must be at least 1")
    log.info("dispatcher %s listening on %s:%d", VERSION, args.host, args.port)
    web.run_app(make_app(args, ha), host=args.host, port=args.port, print=None)