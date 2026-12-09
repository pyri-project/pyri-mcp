"""pyri-mcp: the PyRI MCP server, over stdio."""

import argparse
import io
import os
import sys

DEFAULT_DEVICE_MANAGER_URL = "rr+tcp://localhost:59902?service=device_manager"


def _protect_stdout():
    """The MCP messages use stdout. Robot Raconteur and the PyRI libraries print to stdout (from Python and from C++),
    which would corrupt them. Keep a private copy of stdout for MCP, and send everything else that writes to stdout
    to stderr. Returns the MCP stream."""
    mcp_out = io.TextIOWrapper(os.fdopen(os.dup(sys.stdout.fileno()), "wb"), encoding="utf-8", newline="\n")
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    return mcp_out


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="pyri-mcp", description="PyRI MCP server: lets Claude Code and other MCP clients work with PyRI"
    )
    connect = parser.add_mutually_exclusive_group()
    connect.add_argument(
        "--device-manager-url",
        help=f"URL of the PyRI device manager (default {DEFAULT_DEVICE_MANAGER_URL})",
    )
    connect.add_argument(
        "--device-manager-identifier",
        help="Find the device manager by discovery, with this identifier (such as pyri_device_manager), instead of a URL",
    )
    parser.add_argument(
        "--checkout-dir",
        default=os.path.join(".pyri", "procedures"),
        help="Where procedures are checked out (default .pyri/procedures in the current folder). User modules are "
        "checked out to its user_modules folder",
    )
    args = parser.parse_args(argv)

    url = args.device_manager_url
    if url is None and args.device_manager_identifier is None:
        url = DEFAULT_DEVICE_MANAGER_URL

    mcp_out = _protect_stdout()

    import anyio
    from mcp.server.stdio import stdio_server

    from .sandbox import RRSandbox
    from .server import create_server
    from .store import DeviceManagerConnection, RRVariableStore

    connection = DeviceManagerConnection(
        device_manager_url=url, device_manager_identifier=args.device_manager_identifier
    )
    store = RRVariableStore(connection=connection)
    server = create_server(store, os.path.abspath(args.checkout_dir), RRSandbox(connection))

    async def serve():
        async with stdio_server(stdout=anyio.wrap_file(mcp_out)) as (read_stream, write_stream):
            lowlevel = server._lowlevel_server
            await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())

    anyio.run(serve)


if __name__ == "__main__":
    main()
