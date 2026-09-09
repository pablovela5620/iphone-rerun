"""Run the phone-local RRD capture coordinator."""

import asyncio

from iphone_rerun.rrd_app import run


if __name__ == "__main__":
    asyncio.run(run())
