"""Hands heavy questions from the house assistant to Claude, and brings the answers back to the room you're in.

The local assistant stays quick and private; this service takes the slow work off its hands. Each job
is queued, stripped of anything that identifies the home, sent to a worker, and announced when done.
"""

import argparse, json, logging, os, sys

from aiohttp import web

import gateway, jobs, logsetup

VERSION = "0.0.3"

log = logging.getLogger("dispatcher")


def reject(reason):
    """Refuse a job. The reason is logged, but never the request text, which isn't redacted yet."""
    log.info("rejected a job: %s", reason, extra={"event": "rejected", "reason": reason})
    return web.json_response({"error": reason}, status=400)


class Dispatcher:
    def __init__(self, args):
        self.args = args
        self.started = jobs.now_iso()
        self.jobs: jobs.Jobs | None = None
        self.gateway: gateway.Gateway | None = None
        self.gateway_error: str | None = None

    def ready_gateway(self):
        """The gateway with its term list up to date. Raises GatewayError when it can't run, so nothing
        may be sent. A change between working and not is logged once, not on every call."""
        try:
            if self.gateway is None:
                self.gateway = gateway.Gateway(os.path.join(self.args.data, "private"))
            self.gateway.load()
        except gateway.GatewayError as err:
            if str(err) != self.gateway_error:
                log.error("the redaction gateway can't run, so nothing can be sent to Claude: %s", err,
                          extra={"event": "gateway_error", "reason": str(err)})
            self.gateway_error = str(err)
            raise
        if self.gateway_error is not None:
            log.info("the redaction gateway works again", extra={"event": "gateway_ok"})
            self.gateway_error = None
        return self.gateway

    async def health(self, request):
        return web.json_response({"status": "ok", "version": VERSION, "started": self.started})

    async def metrics(self, request):
        """The queue's current state for Prometheus. What happened over time (jobs done, failed, how
        long they took) is in the logs, for Loki."""
        assert self.jobs is not None
        counts, oldest = self.jobs.snapshot()
        try:
            terms = self.ready_gateway().terms
            ready = 1
        except gateway.GatewayError:
            terms, ready = None, 0
        lines = [
            "# HELP dispatcher_info The running version.",
            "# TYPE dispatcher_info gauge",
            f'dispatcher_info{{version="{VERSION}"}} 1',
            "# HELP dispatcher_workers Jobs that can run at once (DISPATCH_CONCURRENCY).",
            "# TYPE dispatcher_workers gauge",
            f"dispatcher_workers {self.args.concurrency}",
            "# HELP dispatcher_jobs Jobs in the database, by status.",
            "# TYPE dispatcher_jobs gauge",
            *(f'dispatcher_jobs{{status="{s}"}} {n}' for s, n in counts.items()),
            "# HELP dispatcher_oldest_job_seconds How long the oldest queued job has waited, and the oldest running job has run.",
            "# TYPE dispatcher_oldest_job_seconds gauge",
            *(f'dispatcher_oldest_job_seconds{{status="{s}"}} {age:.3f}' for s, age in oldest.items()),
            "# HELP dispatcher_gateway_ready 1 if the redaction gateway can run; at 0 nothing can be sent to Claude.",
            "# TYPE dispatcher_gateway_ready gauge",
            f"dispatcher_gateway_ready {ready}"
        ]
        if terms is not None:
            lines += [
                "# HELP dispatcher_terms Entries in terms.yaml, by section.",
                "# TYPE dispatcher_terms gauge",
                f'dispatcher_terms{{section="identifiers"}} {sum(len(names) for names in terms.identifiers.values())}',
                f'dispatcher_terms{{section="architecture"}} {len(terms.architecture)}',
                f'dispatcher_terms{{section="ignore"}} {len(terms.ignore)}'
            ]
        return web.Response(text="\n".join(lines) + "\n", content_type="text/plain", charset="utf-8")

    async def add_job(self, request):
        """Queue a job and answer at once with its id; the result is fetched later."""
        try:
            body = json.loads(await request.read())
        except ValueError:
            return reject("the request body isn't JSON")
        if not isinstance(body, dict):
            return reject("the request body must be a JSON object")
        kind, text, thread = body.get("kind"), body.get("request"), body.get("thread")
        if not isinstance(kind, str) or not isinstance(text, str) or not text.strip():
            return reject("'kind' and 'request' must be non-empty strings")
        if thread is not None and (not isinstance(thread, int) or isinstance(thread, bool)):
            return reject("'thread' must be a job id")
        assert self.jobs is not None
        try:
            job_id = self.jobs.add(kind, text, thread)
        except ValueError as err:
            return reject(str(err))
        return web.json_response({"id": job_id, "status": "queued"}, status=202,
                                 headers={"Location": f"/jobs/{job_id}"})

    async def get_job(self, request):
        assert self.jobs is not None
        job = self.jobs.get(int(request.match_info["id"]))
        if job is None:
            return web.json_response({"error": "no such job"}, status=404)
        return web.json_response(job)

    async def latest_job(self, request):
        """The newest job, or with ?status=done the newest finished one ("what did claude say")."""
        status = request.query.get("status")
        if status is not None and status not in jobs.STATUSES:
            return web.json_response({"error": f"status must be one of {', '.join(jobs.STATUSES)}"}, status=400)
        assert self.jobs is not None
        job = self.jobs.latest(status)
        if job is None:
            return web.json_response({"error": "no jobs yet"}, status=404)
        return web.json_response(job)

    async def start(self, app):
        os.makedirs(self.args.data, exist_ok=True)
        log.info("data in %s", self.args.data)
        try:
            self.ready_gateway()
        except gateway.GatewayError:
            pass  # logged; the service still runs, and workers that send will refuse to
        kinds = {"echo": jobs.echo(self.args.echo_seconds)}
        self.jobs = jobs.Jobs(os.path.join(self.args.data, "jobs.db"), kinds, self.args.concurrency)
        self.jobs.start()

    async def stop(self, app):
        if self.jobs:
            await self.jobs.stop()


def redact(args):
    """Show exactly what would be sent to Claude for some text, without sending or saving anything."""
    text = " ".join(args.text) if args.text else sys.stdin.read()
    try:
        out = gateway.Gateway(os.path.join(args.data, "private")).redact(text, save=False)
    except gateway.GatewayError as err:
        sys.exit(f"nothing would be sent: {err}")
    print("Would send:\n")
    print(out.text.rstrip("\n"))
    if out.replaced:
        print("\nReplaced:")
        width = max(map(len, out.replaced))
        for placeholder, original in out.replaced.items():
            print(f"  {placeholder.ljust(width)}  {original}")
    if out.architecture:
        print(f"\nHeld until approved, for mentioning: {', '.join(out.architecture)}")


def main():
    env = os.environ.get
    # The project folder, above src/: data/ and a local logging.json live there
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data = env("DISPATCH_DATA", os.path.join(root, "data"))

    if sys.argv[1:2] == ["redact"]:
        p = argparse.ArgumentParser(prog="dispatcher.py redact", description=redact.__doc__)
        p.add_argument("text", nargs="*", help="the text to check (default: read from stdin)")
        p.add_argument("--data", default=data, help="where jobs and private files live")
        return redact(p.parse_args(sys.argv[2:]))

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog="'dispatcher.py redact TEXT' shows what would be sent")
    p.add_argument("--data", default=data, help="where jobs and private files live")
    p.add_argument("--host", default=env("DISPATCH_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(env("DISPATCH_PORT", "11437")))
    p.add_argument("--concurrency", type=int, default=int(env("DISPATCH_CONCURRENCY", "2")), help="jobs run at once")
    p.add_argument("--echo-seconds", type=float, default=float(env("DISPATCH_ECHO_SECONDS", "5")),
                   help="how long the test 'echo' kind waits")
    args = p.parse_args()

    logsetup.setup("dispatcher", root)
    if args.concurrency < 1:
        sys.exit("DISPATCH_CONCURRENCY must be at least 1")

    dispatcher = Dispatcher(args)
    app = web.Application()
    app.router.add_get("/health", dispatcher.health)
    app.router.add_get("/metrics", dispatcher.metrics)
    app.router.add_post("/jobs", dispatcher.add_job)
    app.router.add_get("/jobs/latest", dispatcher.latest_job)
    app.router.add_get(r"/jobs/{id:\d+}", dispatcher.get_job)
    app.on_startup.append(dispatcher.start)
    app.on_cleanup.append(dispatcher.stop)
    log.info("dispatcher %s listening on %s:%d", VERSION, args.host, args.port)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()