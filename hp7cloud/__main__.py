"""Run the server: ``python -m hp7cloud data/config.json``."""
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from .server import Config, Server


async def main(path: Path) -> None:
    server = Server(Config(data=path.parent, **json.loads(path.read_text())))
    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    await server.start()
    await stop.wait()
    await server.stop()


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
asyncio.run(main(Path(sys.argv[1] if len(sys.argv) > 1 else "data/config.json")))
