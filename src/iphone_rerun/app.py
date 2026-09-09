"""Run the phone-local RRD capture coordinator."""

import asyncio

import tyro

from iphone_rerun.rrd_app import run


def main(grpc_port: int = 9876) -> None:
    """Run capture; grpc_port selects the owned Rerun preview listener."""
    asyncio.run(run(grpc_port=grpc_port))


if __name__ == "__main__":
    tyro.cli(main)
