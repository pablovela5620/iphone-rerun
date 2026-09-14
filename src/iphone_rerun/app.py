"""Run the phone-local RRD capture coordinator."""

import asyncio

import tyro

from iphone_rerun.rrd_app import run


def main(grpc_port: int = 9876, catalog_url: str = "rerun+http://127.0.0.1:9988") -> None:
    """Run capture; grpc_port selects the owned Rerun preview listener."""
    asyncio.run(run(grpc_port=grpc_port, catalog_url=catalog_url))


if __name__ == "__main__":
    tyro.cli(main)
