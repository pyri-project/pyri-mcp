"""pyri-mcp: the PyRI MCP server, over stdio."""

import argparse
import io
import os
import sys

from pyri.client.connection import DEFAULT_DEVICE_MANAGER_URL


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
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Only the tools that don't change PyRI (lists, reading, checkouts, state, output) and the ones that stop "
        "(stop_all, stop_program, pause_program)",
    )
    parser.add_argument(
        "--allow-run",
        action="store_true",
        help="With --read-only, also the tools that run procedures and the main program (run_procedure, run_program, "
        "step_program)",
    )
    parser.add_argument(
        "--max-jog-speed",
        type=float,
        default=25.0,
        help="The highest speed, in percent of the maximum, at which subtools may jog hardware (robotics.jog_to_joints "
        "and robotics.jog_joint; default 25)",
    )
    args = parser.parse_args(argv)
    if args.allow_run and not args.read_only:
        parser.error("--allow-run only goes with --read-only: without it, every tool is available")
    if not 1 <= args.max_jog_speed <= 100:
        parser.error("--max-jog-speed must be between 1 and 100")

    url = args.device_manager_url
    if url is None and args.device_manager_identifier is None:
        url = DEFAULT_DEVICE_MANAGER_URL

    mcp_out = _protect_stdout()

    import anyio
    from mcp.server.stdio import stdio_server

    from pyri.client.connection import DeviceManagerConnection
    from pyri.client.database_git import RRGitService
    from pyri.client.debug import RRDebugger
    from pyri.client.program import RRProgramMaster
    from pyri.client.system import RRSystem
    from pyri.client.tools import ConnectionContext
    from pyri.client.variables import RRVariableStore

    from .output import OutputSandbox
    from .resources import RRChangeSource
    from .server import create_server

    connection = DeviceManagerConnection(
        device_manager_url=url, device_manager_identifier=args.device_manager_identifier
    )
    store = RRVariableStore(connection)
    server = create_server(
        store,
        os.path.abspath(args.checkout_dir),
        OutputSandbox(connection),
        RRProgramMaster(connection),
        RRSystem(connection),
        read_only=args.read_only,
        allow_run=args.allow_run,
        changes=RRChangeSource(connection),
        debugger=RRDebugger(connection, "pyri-mcp"),
        plugin_context=ConnectionContext(connection, max_jog_speed=args.max_jog_speed),
        git=RRGitService(connection),
    )

    async def serve():
        async with stdio_server(stdout=anyio.wrap_file(mcp_out)) as (read_stream, write_stream):
            lowlevel = server._lowlevel_server
            await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())

    try:
        anyio.run(serve)
    finally:
        server.stop_client_actions()


if __name__ == "__main__":
    main()
