"""Run the phone-local RRD capture coordinator."""

import asyncio

import tyro

from iphone_rerun.rrd_app import run


def main(catalog_url: str | None = None, relay_lan: bool = False) -> None:
    """Run capture with an optional catalog that can read the recording directory."""
    asyncio.run(run(catalog_url=catalog_url, relay_lan=relay_lan))


if __name__ == "__main__":
    tyro.cli(main)
