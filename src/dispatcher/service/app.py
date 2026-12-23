"""Dispatcher: makes the service's parts and wires them together, and starts and stops them."""

import argparse, asyncio, logging, os

from dispatcher.claude.client import Claude
from dispatcher.claude.prompt import Route
from dispatcher.homeassistant import HAAccess
from dispatcher.house.house import House
from dispatcher.jobs.kinds import echo
from dispatcher.jobs.store import Jobs, now_iso
from dispatcher.notes.embeddings import EmbeddingError, FastEmbedder
from dispatcher.notes.index import Index
from dispatcher.notes.repo import Notes
from dispatcher.plugins.context import Context
from dispatcher.plugins.loader import Plugins
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.service.kinds import Asker, redacting
from dispatcher.service.learning import Learner
from dispatcher.service.local import LocalLog
from dispatcher.service.mcp import MemoryServer
from dispatcher.service.projects import Projects
from dispatcher.tools.monitoring import Monitoring
from dispatcher.tools.talking import talking
from dispatcher.tools.toolbox import Toolbox
from dispatcher.voice.commands import Voice
from dispatcher.voice.status import Status

log = logging.getLogger("dispatcher")


def has_credentials() -> bool:
    """Whether the Claude API has a key or token to use."""
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


class Dispatcher:
    """Make it inside the event loop; `args` are the options cli/serve.py takes."""

    def __init__(self, args: argparse.Namespace, ha: HAAccess):
        self.args = args
        self.ha = ha
        self.started = now_iso()
        os.makedirs(args.data, exist_ok=True)
        log.info("data in %s", args.data)
        self.private = os.path.join(args.data, "private")  # the gateway's private files
        self.gateway: PrivacyGateway | None = None
        self.gateway_error: str | None = None
        try:
            self.ready_gateway()
        except PrivacyGatewayError:
            pass  # logged; the service still runs, and workers that send will refuse to

        self.claude = Claude(args.mode, os.path.join(args.data, "captures"))
        routes = [Route("quick", args.quick_model, args.quick_effort, 16000, args.search_uses, False),
                  Route("think", args.think_model, args.think_effort, 64000, args.search_uses, args.fallbacks)]
        if args.mode == "capture":
            log.warning("capture mode: Claude requests are saved to data/captures, not sent")
        elif not has_credentials():
            log.warning("ANTHROPIC_API_KEY isn't set, so quick and think jobs will fail")
        for route in routes:
            log.info("%s: %s at %s effort, %s", route.name, route.model, route.effort,
                     f"up to {route.search_uses} web search(es)" if route.search_uses > 0 else "no web search")

        self.notes = Notes(args.notes)
        self.embedder = FastEmbedder(args.models, offline=args.models_offline) if args.embeddings else None
        if self.embedder is None:
            log.info("searching the notes by words only: DISPATCH_EMBEDDINGS is off")
        self.index = Index(self.notes, os.path.join(args.data, "notes.db"), self.embedder)
        self.embedding: asyncio.Task[None] | None = None
        # The kinds and the finished jobs' announcer need the store, so they're given to it once made
        self.jobs = Jobs(os.path.join(args.data, "jobs.db"), {}, args.concurrency)
        self.house = House(args, ha, self.jobs, self.notes.projects)
        self.jobs.on_finish = self.house.answers.finished
        asker = Asker(args, self.ready_gateway, self.claude, self.jobs, self.notes, self.index, self.house.answers.follow_up)
        self.jobs.kinds.update({"echo": echo(args.echo_seconds), "redact": redacting(self.ready_gateway),
                                **{route.name: asker.kind(route) for route in routes}})
        self.projects = Projects(self.notes, self.house.selects, self.ready_gateway, self.jobs)
        self.monitoring = Monitoring(args.prometheus_url, args.loki_url)
        self.toolbox = Toolbox(self.jobs, self.notes, self.index, self.house.selects, routes, self.ready_gateway,
                               self.house, [*self.monitoring.tools(), *talking(self.house.switch_talk)])
        self.status = Status(self.jobs, args.primer_url, self.monitoring)
        self.voice = Voice(self.house, self.jobs, self.notes.projects, self.projects.project_for, self.projects.create,
                           self.toolbox, self.status)
        self.local = LocalLog(self.notes, self.ready_gateway, self.projects.project_for,
                              self.house.selects.project_choice, self.toolbox.names, lambda: self.house.local_only,
                              args.conversations)
        self.memory_server = MemoryServer(args.mcp_token, self.toolbox, self.notes, self.index) if args.mcp_token else None
        log.info("the memory's MCP server is %s", "at /mcp" if self.memory_server else "off: DISPATCH_MCP_TOKEN isn't set")
        self.plugins = Plugins()
        self.plugins.load(args.plugins, self.context, self.jobs.kinds, self.voice.actions, self.toolbox.extra,
                          self.voice.claims)
        self.learner = Learner(ha.url, ha.token, os.path.join(self.private, "learned.json"), args.learn_hours)
        self.learning: asyncio.Task[None] | None = None

    def context(self, name: str) -> Context:
        """What the plugin `name` is given, with its own folder in data/plugins."""
        data = os.path.join(self.args.data, "plugins", name)
        os.makedirs(data, exist_ok=True)
        return Context(name, self.args, data, logging.getLogger(f"dispatcher.plugins.{name}"), self.jobs, self.notes,
                       self.index, self.house.speaker, self.house.answers, self.projects, self.ready_gateway,
                       frozenset(self.jobs.kinds), frozenset(self.voice.actions), self.toolbox.names(),
                       local_only=lambda: self.house.local_only, start_talking=self.house.start_talking,
                       keep_talking=self.house.keep_talking, confirm=self.house.confirm,
                       switched_on=self.house.switched_on)

    def ready_gateway(self) -> PrivacyGateway:
        """The gateway with its term list up to date. Raises PrivacyGatewayError when it can't run, so nothing
        may be sent. A change between working and not is logged once, not on every call."""
        try:
            if self.gateway is None:
                self.gateway = PrivacyGateway(self.private)
            self.gateway.load()
        except PrivacyGatewayError as err:
            if str(err) != self.gateway_error:
                log.error("the redaction gateway can't run, so nothing can be sent to Claude: %s", err,
                          extra={"event": "gateway_error", "reason": str(err)})
            self.gateway_error = str(err)
            raise
        if self.gateway_error is not None:
            log.info("the redaction gateway works again", extra={"event": "gateway_ok"})
            self.gateway_error = None
        return self.gateway

    async def start(self) -> None:
        """Start the workers and the plugins, and follow Home Assistant and learn its names, if HA_URL and
        HA_TOKEN are set."""
        self.jobs.start()
        if self.embedder is not None:
            self.embedding = asyncio.create_task(self.load_embedder(self.embedder), name="embedder")
        await self.plugins.start()
        if not self.ha:
            log.info("not learning names from Home Assistant or announcing: HA_URL and HA_TOKEN aren't both set")
            return
        if self.args.learn_hours <= 0:
            log.info("not learning names from Home Assistant: DISPATCH_LEARN_HOURS is 0")
        else:
            self.learning = asyncio.create_task(self.learner.run(), name="learner")
        self.house.start()

    async def load_embedder(self, embedder: FastEmbedder) -> None:
        """Load the embedding model in a thread, so the first search doesn't wait for it, and build the
        index with it. If it can't load, the notes are searched by words alone."""
        try:
            await asyncio.to_thread(embedder.load)
            await asyncio.to_thread(self.index.connect().close)
        except EmbeddingError as err:
            self.index.embedding_broke(err)
        except Exception as err:  # a broken note is reported when it's searched
            log.info("didn't build the notes index at start: %s", err, extra={"event": "notes_error", "reason": str(err)})

    async def stop(self) -> None:
        if self.embedding:
            self.embedding.cancel()
            await asyncio.gather(self.embedding, return_exceptions=True)
        if self.learning:
            self.learning.cancel()
            await asyncio.gather(self.learning, return_exceptions=True)
        await self.house.stop_watching()
        await self.jobs.stop()
        await self.plugins.stop()
        await self.house.stop()
        await self.claude.close()
        await self.monitoring.close()
        await self.status.close()