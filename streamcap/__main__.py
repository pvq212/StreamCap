"""``python -m streamcap``: wire everything together and run until told to stop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import signal
import sys
from logging.handlers import RotatingFileHandler

from aiohttp import web

from . import __version__
from .accounts import Accounts
from .config import Config
from .events import Events
from .http import Http
from .legacy import import_legacy
from .library import Library
from .monitor import Monitor
from .notify import Notifier
from .postprocess import Postprocessor
from .recorder import Recorder
from .sources import build_sources
from .store import Store, StoreError
from .web import Services, create_app

log = logging.getLogger("streamcap")

DRAIN_ON_EXIT = 15.0  # seconds given to conversions still running at shutdown


def setup_logging(config: Config) -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    file = RotatingFileHandler(config.log_dir / "streamcap.log", maxBytes=2 * 2**20, backupCount=5, encoding="utf-8")
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout), file]
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)


async def serve(config: Config) -> None:
    store = Store(config.config_dir)
    http = Http(lambda: store.settings.proxy)
    sources = build_sources(http)
    if not store.load():
        import_legacy(store, config.config_dir, sources)
        store.save()

    def settings():
        return store.settings

    events = Events()
    notifier = Notifier(http, settings)
    accounts = Accounts(store, sources, events, notifier)
    postprocessor = Postprocessor(config, settings, lambda: events.publish("library"))
    recorder = Recorder(config, settings, postprocessor.submit)
    monitor = Monitor(store, sources, recorder, accounts, events, notifier)
    app = create_app(
        Services(
            config, store, sources, monitor, accounts, events, notifier, Library(config.download_dir), postprocessor
        )
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stop.set)

    await http.start()
    await postprocessor.start()
    accounts.start()
    monitor.start()
    # Open connections (a video being watched, the event stream) get a moment, not the default minute.
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    await runner.setup()
    try:
        await web.TCPSite(runner, config.host, config.port).start()
        log.info(
            "StreamCap %s on http://%s:%d, watching %d channel(s)%s",
            __version__, config.host, config.port, len(store.channels),
            "" if config.password else " (no password set)",
        )  # fmt: skip
        await stop.wait()
    finally:
        log.info("shutting down")
        await monitor.stop()  # stops every ffmpeg and hands over the last segments
        await accounts.stop()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(postprocessor.drain(), DRAIN_ON_EXIT)
        await postprocessor.stop()  # whatever is left is recovered at the next start
        events.close()
        await runner.cleanup()
        await http.close()


def main() -> int:
    config = Config.from_env()
    for directory in (config.config_dir, config.download_dir, config.log_dir):
        directory.mkdir(parents=True, exist_ok=True)
    setup_logging(config)
    for tool in (config.ffmpeg, config.ffprobe):
        if shutil.which(tool) is None:
            log.error("%s not found; install ffmpeg or set STREAMCAP_FFMPEG / STREAMCAP_FFPROBE", tool)
            return 1
    try:
        asyncio.run(serve(config))
    except StoreError as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
