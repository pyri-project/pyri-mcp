"""The MCP server and its tools."""

import asyncio
import functools
from typing import Annotated, Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import sandbox_functions
from .procedures import ProcedureError, Procedures
from .store import StoreError, VariableStore

INSTRUCTIONS = """\
PyRI is a robot programming environment. Its programs are made of procedures, stored in the PyRI variable storage:
- PyRI procedures (kind "pyri") are Python source that defines a function with the procedure's name. They run in the
  PyRI sandbox, which allows a restricted set of Python and the sandbox functions (see list_sandbox_functions);
  imports are not allowed.
- Blockly procedures (kind "blockly") are visual programs; this version can list them but not edit them.
Global variables (list_globals) hold data that procedures share, such as joint poses and images.
Everything is in radians and meters.

To edit a PyRI procedure: read_procedure checks it out to a local file and returns its path. Edit that file with your
normal file tools, then call write_procedure to save it to PyRI (it checks the source and refuses if the procedure
changed in PyRI since the checkout, or was renamed: then it says the new name). Call release_procedure when done.
To create a procedure, read_procedure a new name: it starts a new file."""

Filter = Annotated[
    Optional[dict[str, Any]],
    Field(
        description="Optional MongoDB-style query on each variable (name, uid, datatype, doc, tags, created_on, "
        "updated_on, per_configuration, source.name, source.uuid, updated_by.name, ...), for example "
        '{"tags": "kind:joint_pose"}, {"name": {"$in": ["a", "b"]}} or {"source.name": "camera1"}. '
        "$regex is not allowed."
    ),
]
Name = Annotated[str, Field(description="The procedure's name, which is also the name of its Python function")]


def create_server(store: VariableStore, checkout_dir) -> MCPServer:
    procedures = Procedures(store, checkout_dir)
    lock = asyncio.Lock()

    async def run(fn, *args):
        """Run a blocking call in a thread, one at a time, and turn expected failures into tool errors"""
        async with lock:
            try:
                return await asyncio.to_thread(fn, *args)
            except (ProcedureError, StoreError) as e:
                raise ToolError(str(e)) from e

    mcp = MCPServer(name="pyri", title="PyRI", instructions=INSTRUCTIONS)

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @mcp.tool(annotations=read_only)
    async def list_procedures(filter: Filter = None) -> list[dict]:
        """List the PyRI procedures: name, uid, kind ("pyri" or "blockly"), doc, tags and updated_on. The uid stays the
        same when a procedure is renamed. A procedure that is checked out also has "checkout": its local file and
        whether it has changes not yet written to PyRI."""
        return await run(procedures.list_procedures, filter)

    @mcp.tool(annotations=read_only)
    async def list_globals(filter: Filter = None) -> list[dict]:
        """List the PyRI global variables: name, uid, datatype, doc, tags, per_configuration, configuration and
        updated_on, and, when known, source (where the value came from, such as the camera of an image) and
        updated_by (the Robot Raconteur node that last changed it). Values are not included."""
        return await run(procedures.list_globals, filter)

    @mcp.tool(annotations=read_only)
    async def list_sandbox_functions(
        query: Annotated[
            Optional[str],
            Field(description="Words that must all appear in the function's name or doc (case ignored)"),
        ] = None,
        full: Annotated[bool, Field(description="Include each function's whole docstring")] = False,
    ) -> list[dict]:
        """List the sandbox functions that PyRI procedures can call, with their signatures and a summary (the whole
        docstring with full=true). Robot motion, I/O, vision, global variables and more are done through these."""
        return await run(functools.partial(sandbox_functions.list_sandbox_functions, query, full))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def read_procedure(
        name: Name,
        overwrite_local: Annotated[
            bool, Field(description="Replace a checked-out file even if it has changes not written to PyRI")
        ] = False,
    ) -> dict:
        """Check out a PyRI procedure to a local file, and return the file's path. Edit the file with your file tools,
        then call write_procedure. If the procedure doesn't exist, a new one is started in the file. Reading again
        refreshes the file from PyRI. Doesn't change anything in PyRI."""
        return await run(procedures.read_procedure, name, overwrite_local)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def write_procedure(
        name: Name,
        force: Annotated[
            bool,
            Field(description="Write even if the procedure changed in PyRI since the checkout, replacing that change"),
        ] = False,
    ) -> dict:
        """Save a checked-out procedure's file to PyRI, creating the procedure if it is new. The source must parse and
        define a function with the procedure's name. Refused if the procedure changed in PyRI since it was checked out,
        unless force=true. The checkout stays open."""
        return await run(procedures.write_procedure, name, force)

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
        )
    )
    async def release_procedure(
        name: Name,
        discard: Annotated[
            bool, Field(description="Delete the file even if it has changes not written to PyRI")
        ] = False,
    ) -> dict:
        """Release a checked-out procedure: delete its local file. Doesn't change anything in PyRI. Refused if the file
        has changes not written to PyRI, unless discard=true."""
        return await run(procedures.release_procedure, name, discard)

    return mcp
