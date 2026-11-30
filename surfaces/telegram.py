"""Entry point for this stack's Telegram surface container."""

import asyncio
import logging
import os

from hive_surfaces import configure, run_telegram_bot

from surfaces import claims, version
from surfaces.config import surface_config

SURFACE = "telegram"
log = logging.getLogger("hive-mind-surfaces")


async def _run() -> None:
    # Before the surface starts, never inside it: the shared core's
    # allow-lists default to empty on purpose, so an unconfigured surface
    # refuses every message rather than answering everyone's.
    configure(surface_config(SURFACE))
    # Said once at start, so the log names the code this container runs.
    installed = version.require_expected_at_start()
    log.info("surface %s starting on hive-surfaces %s", SURFACE, installed)
    if not os.environ.get(version.EXPECT_ENV):
        log.warning("%s is not set: the surfaces version was reported, not checked", version.EXPECT_ENV)
    # And the claim before the first long-poll, because adoption is what
    # stops a bot nobody has claimed from refusing its own owner. It retries
    # on the way: nothing orders this container after the gateway.
    claims.install_claim_resolver(SURFACE)
    await claims.adopt_claim(SURFACE)
    await run_telegram_bot()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
