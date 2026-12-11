"""The MCP server and its tools."""

import asyncio
import functools
import logging
from typing import Annotated, Any, Optional, Union

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import sandbox_functions
from .procedures import ProcedureError, Procedures
from .sandbox import check_procedure_name, params_to_strings
from .store import StoreError, VariableStore

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
PyRI is a robot programming environment. Its programs are made of procedures, stored in the PyRI variable storage:
- PyRI procedures (kind "pyri") are Python source that defines a function with the procedure's name. They run in the
  PyRI sandbox, which allows a restricted set of Python and the sandbox functions (see list_sandbox_functions);
  imports are not allowed. A procedure can call other procedures by name.
- Blockly procedures (kind "blockly") are visual programs; this version can list them but not edit them.
- User modules (list_user_modules) are single files of normal, unrestricted Python. They use
  `from pyri.user_module import sandbox_function, procedure` and import each other with
  `from pyri_user_modules import other`. A @sandbox_function function is called by procedures like the plugins'
  sandbox functions, by its name. A @procedure function (parameters annotated str, int, float or bool) is a procedure
  named module.function (kind "module"): procedures call it as module.function(...).
Global variables (list_globals) hold data that procedures share, such as joint poses and images.
Everything is in radians and meters.

To edit a PyRI procedure: read_procedure checks it out to a local file and returns its path. Edit that file with your
normal file tools, then call write_procedure to save it to PyRI (it checks the source and refuses if the procedure
changed in PyRI since the checkout, or was renamed: then it says the new name). Call release_procedure when done.
To create a procedure, read_procedure a new name: it starts a new file.
User modules work the same with read_user_module, write_user_module and release_user_module; create_user_module
creates one. write_user_module returns the sandbox's diagnostics: records with a one-line message, the full text
(a module that fails to load shows its traceback), the source_type and source_name, the line and column (from 1; 0 if
unknown) and the related sources in the traceback. run_procedure runs a procedure (stored or module.function) and returns what it printed and its result."""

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
ModuleName = Annotated[
    str,
    Field(
        description="The user module's name: lowercase letters, digits and _, starting with a letter and not ending "
        "with _. Other modules import it as pyri_user_modules.<name>"
    ),
]
OverwriteLocal = Annotated[
    bool, Field(description="Replace a checked-out file even if it has changes not written to PyRI")
]
Force = Annotated[
    bool,
    Field(description="Write even if it changed in PyRI since the checkout, replacing that change"),
]
Discard = Annotated[bool, Field(description="Delete the file even if it has changes not written to PyRI")]

DEFAULT_RUN_TIMEOUT = 60.0
MAX_RUN_TIMEOUT = 3600.0


def create_server(store: VariableStore, checkout_dir, sandbox=None) -> MCPServer:
    """sandbox: a pyri.mcp.sandbox.Sandbox, for running procedures, the module procedures, the sandbox functions of
    the user modules and their diagnostics. Without it, those aren't available."""
    procedures = Procedures(store, checkout_dir, sandbox)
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
    checkout = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    writes = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
    release = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    @mcp.tool(annotations=read_only)
    async def list_procedures(filter: Filter = None) -> list[dict]:
        """List the PyRI procedures: name, uid, kind ("pyri", "blockly" or "module"), doc, tags, updated_on and, when
        the sandbox is reachable, parameters. The uid stays the same when a procedure is renamed. A procedure that is
        checked out also has "checkout": its local file and whether it has changes not yet written to PyRI. Without a
        filter, the user modules' procedures (kind "module", named module.function, read_only: edit their module) are
        listed too."""
        return await run(procedures.list_procedures, filter)

    @mcp.tool(annotations=read_only)
    async def list_globals(filter: Filter = None) -> list[dict]:
        """List the PyRI global variables: name, uid, datatype, doc, tags, per_configuration, configuration and
        updated_on, and, when known, source (where the value came from, such as the camera of an image) and
        updated_by (the Robot Raconteur node that last changed it). Values are not included."""
        return await run(procedures.list_globals, filter)

    def _sandbox_functions(query, full):
        functions = None
        if sandbox is not None:
            try:
                functions = sandbox_functions.from_sandbox(sandbox.sandbox_functions())
            except (StoreError, ValueError) as e:
                log.warning("Listing the sandbox functions of the plugins installed here: %s", e)
        return sandbox_functions.list_sandbox_functions(query, full, functions)

    @mcp.tool(annotations=read_only)
    async def list_sandbox_functions(
        query: Annotated[
            Optional[str],
            Field(description="Words that must all appear in the function's name or doc (case ignored)"),
        ] = None,
        full: Annotated[bool, Field(description="Include each function's whole docstring")] = False,
    ) -> list[dict]:
        """List the sandbox functions that PyRI procedures can call, with their signatures and a summary (the whole
        docstring with full=true). Robot motion, I/O, vision, global variables and more are done through these. They
        come from the PyRI sandbox, with the user modules' functions; if PyRI can't be reached, only the functions of
        the PyRI plugins installed with pyri-mcp are listed."""
        return await run(functools.partial(_sandbox_functions, query, full))

    @mcp.tool(annotations=checkout)
    async def read_procedure(name: Name, overwrite_local: OverwriteLocal = False) -> dict:
        """Check out a PyRI procedure to a local file, and return the file's path. Edit the file with your file tools,
        then call write_procedure. If the procedure doesn't exist, a new one is started in the file. Reading again
        refreshes the file from PyRI. Doesn't change anything in PyRI."""
        return await run(procedures.read_procedure, name, overwrite_local)

    @mcp.tool(annotations=writes)
    async def write_procedure(name: Name, force: Force = False) -> dict:
        """Save a checked-out procedure's file to PyRI, creating the procedure if it is new. The source must parse and
        define a function with the procedure's name. Refused if the procedure changed in PyRI since it was checked out,
        unless force=true. The checkout stays open. Returns the sandbox's diagnostics about this procedure."""
        return await run(procedures.write_procedure, name, force)

    @mcp.tool(annotations=release)
    async def release_procedure(name: Name, discard: Discard = False) -> dict:
        """Release a checked-out procedure: delete its local file. Doesn't change anything in PyRI. Refused if the file
        has changes not written to PyRI, unless discard=true."""
        return await run(procedures.release_procedure, name, discard)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def run_procedure(
        name: Annotated[
            str,
            Field(description="A stored procedure's name, or module.function for a user module procedure"),
        ],
        params: Annotated[
            Optional[list[Union[str, int, float, bool]]],
            Field(
                description="The procedure's arguments. They are passed as strings: a module procedure converts them "
                "to its parameters' types (str, int, float or bool); a stored procedure gets the strings"
            ),
        ] = None,
        timeout: Annotated[
            float,
            Field(
                description=f"Seconds to wait for the procedure (default {DEFAULT_RUN_TIMEOUT:g}, at most "
                f"{MAX_RUN_TIMEOUT:g}). It is stopped if it takes longer",
                gt=0,
            ),
        ] = DEFAULT_RUN_TIMEOUT,
    ) -> dict:
        """Run a procedure in the PyRI sandbox, as the WebUI's Run does: it can move the robot. Waits for it to finish
        and returns status ("success", "failed" or "timeout"), result_code (the procedure's result, "SUCCESS" unless it
        set one), printed (what it printed), run_number (the sandbox's number for the run, which its output in the PyRI
        WebUI carries) and, when it failed, error (the traceback). The sandbox runs one procedure at a time."""
        if sandbox is None:
            raise ToolError("pyri-mcp has no connection to the PyRI sandbox")
        err = check_procedure_name(name)
        if err is not None:
            raise ToolError(err)
        try:
            str_params = params_to_strings(params)
        except StoreError as e:
            raise ToolError(str(e)) from e
        t = min(float(timeout), MAX_RUN_TIMEOUT)
        # Not under the lock: the other tools keep working while a procedure runs
        try:
            return await asyncio.to_thread(sandbox.run_procedure, name, str_params, t)
        except StoreError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=read_only)
    async def list_user_modules(filter: Filter = None) -> list[dict]:
        """List the PyRI user modules: name, uid, doc, tags and updated_on, and, when the sandbox is reachable,
        procedures (its module.function procedures) and diagnostics (why it failed to load, if it did). A checked-out
        module also has "checkout": its local file and whether it has changes not yet written to PyRI."""
        return await run(procedures.list_user_modules, filter)

    @mcp.tool(annotations=checkout)
    async def read_user_module(name: ModuleName, overwrite_local: OverwriteLocal = False) -> dict:
        """Check out a user module to a local file, and return the file's path. Edit the file with your file tools,
        then call write_user_module. Reading again refreshes the file from PyRI. Doesn't change anything in PyRI. To
        create a module, call create_user_module."""
        return await run(procedures.read_user_module, name, overwrite_local)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def create_user_module(
        name: ModuleName,
        doc: Annotated[Optional[str], Field(description="A short description of the module")] = None,
    ) -> dict:
        """Create a user module in PyRI, with a short template, and check it out to a local file. Edit the file, then
        call write_user_module."""
        return await run(procedures.create_user_module, name, doc)

    @mcp.tool(annotations=writes)
    async def write_user_module(name: ModuleName, force: Force = False) -> dict:
        """Save a checked-out user module's file to PyRI. The source must parse. Refused if the module changed in PyRI
        since it was checked out, unless force=true. The checkout stays open. Returns the sandbox's diagnostics, for
        all the user modules: check them, a module that fails to load (or breaks one that imports it) is there."""
        return await run(procedures.write_user_module, name, force)

    @mcp.tool(annotations=release)
    async def release_user_module(name: ModuleName, discard: Discard = False) -> dict:
        """Release a checked-out user module: delete its local file. Doesn't change anything in PyRI. Refused if the
        file has changes not written to PyRI, unless discard=true."""
        return await run(procedures.release_user_module, name, discard)

    @mcp.tool(annotations=writes)
    async def rename_user_module(name: ModuleName, new_name: ModuleName) -> dict:
        """Rename a user module in PyRI (and its checkout, if any). Modules that import it and procedures that call its
        procedures are not changed: the returned diagnostics show what broke."""
        return await run(procedures.rename_user_module, name, new_name)

    @mcp.tool(annotations=writes)
    async def delete_user_module(
        name: ModuleName,
        discard: Annotated[
            bool, Field(description="Also drop a checked-out file that has changes not written to PyRI")
        ] = False,
    ) -> dict:
        """Delete a user module from PyRI, and its checkout. Refused if the checked-out file has changes not written to
        PyRI, unless discard=true. Returns the diagnostics: what used the module now fails."""
        return await run(procedures.delete_user_module, name, discard)

    return mcp
