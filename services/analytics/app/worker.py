import asyncio
import logging
import signal

from app.config import settings

logging.basicConfig(level=settings.log_level.upper())
logger = logging.getLogger(__name__)


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Analytics worker started (stub). Waiting for SIGTERM...")
    await stop_event.wait()
    logger.info("Analytics worker stopped gracefully.")


if __name__ == "__main__":
    asyncio.run(main())
