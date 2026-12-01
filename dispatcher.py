"""Hands heavy questions from the house assistant to Claude, and brings the answers back to the room you're in.

The local assistant stays quick and private; this service takes the slow work off its hands. Each job
is queued, stripped of anything that identifies the home, sent to a worker, and announced when done.
"""

import argparse, logging, os
from datetime import UTC, datetime

from aiohttp import web

import logsetup

VERSION = "0.0.1"

log = logging.getLogger("dispatcher")


def now_iso():
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Dispatcher:
    def __init__(self, args):
        self.args = args
        self.started = now_iso()

    async def health(self, request):
        return web.json_response({"status": "ok", "version": VERSION, "started": self.started})


def main():
    env = os.environ.get
    here = os.path.dirname(os.path.abspath(__file__))

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", default=env("DISPATCH_DATA", os.path.join(here, "data")), help="where jobs and private files live")
    p.add_argument("--host", default=env("DISPATCH_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(env("DISPATCH_PORT", "11437")))
    args = p.parse_args()

    logsetup.setup("dispatcher", here)

    dispatcher = Dispatcher(args)
    app = web.Application()
    app.router.add_get("/health", dispatcher.health)
    log.info("dispatcher %s listening on %s:%d", VERSION, args.host, args.port)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()