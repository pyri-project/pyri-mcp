"""The MCP server and its tools."""

import asyncio
import base64
import functools
import json
import logging
import threading
from typing import Annotated, Any, Literal, Optional, Union

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field

from pyri.client.database_git import DatabaseGit
from pyri.client.debug import DEFAULT_WAIT, DebugTools
from pyri.client.errors import PyriError
from pyri.client.sandbox import STOP_TIMEOUT, check_procedure_name, params_to_strings, procedure_result
from pyri.client.system import SystemTools
from pyri.client.tools import ClientAction
from pyri.client.variables import VariableStore
from pyri.plugins.tools import BackgroundAction

from . import sandbox_functions
from .help import HELP, prompt_text
from .plugin_tools import DEFAULT_SUBTOOL_WAIT, MAX_SUBTOOL_WAIT, PluginTools, split_images
from .procedures import Procedures
from .program import MAIN_PROGRAM, MainProgram, ProgramCheckouts
from .resources import ResourceWatcher, all_resource_uris, make_watching_bus

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
PyRI is a robot programming environment. Its programs are made of procedures, stored in the PyRI variable storage:
- PyRI procedures (kind "pyri") are Python source that defines a function with the procedure's name. They run in the
  PyRI sandbox, which allows a restricted set of Python and the sandbox functions (see list_sandbox_functions);
  imports are not allowed. A procedure can call other procedures by name.
- Blockly procedures (kind "blockly") are visual programs, stored as Blockly JSON. read_procedure checks them out as
  a YAML tree (<name>.blockly.yaml): a block is {type: {FIELD: value, INPUT: block, STATEMENTS: [blocks]}}, variables
  by name, controls_if with branches [{if, do}] and else, lists_create_with with items. blockly_block_catalog lists
  the blocks with their fields and inputs; write_procedure checks the tree with Blockly before saving it, and
  blockly_python shows the Python it runs as.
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
unknown) and the related sources in the traceback. run_procedure runs a procedure (stored or module.function) and returns what it printed and its result.

The main program is the system's state machine, run by the PyRI program master: a list of steps, each running a
procedure, with next rules that choose the following step from the procedure's result. read_program checks it out to a
YAML file (steps are named; a jump names its target step); edit it, then write_program. get_program_state says whether
it runs and at which step; run_program, step_program, pause_program and stop_program control it. run_program returns
at once: follow the run with get_program_state and get_output (what its procedures print).

To find out why a procedure misbehaves, debug it: debug_procedure runs it paused at its start; debug_step and
debug_continue move on (they return where it paused, with its call stack); get_frame_variables shows its variables;
set_breakpoints pauses at lines or Blockly blocks (by tree path). Breakpoints pause every run: clear them when done.

PyRI's plugins and user modules add subtools, such as robotics.get_robot_state or robotics.move_joints:
list_plugin_tools lists them with their arguments; plugin_read runs read subtools and plugin_action the others. Those
that run in the sandbox (robot motions) run like a procedure: if one is still running after `wait` seconds, the call
returns its run number, and get_plugin_action follows it. Cancelling a call that runs something in the sandbox stops
that run.

If something goes wrong, call stop_all: it stops every running procedure, and with it the main program."""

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

# A get_global value longer than this, as JSON, is left out: an image would fill the conversation
MAX_VALUE_CHARS = 50000

DEFAULT_RUN_TIMEOUT = 60.0
MAX_RUN_TIMEOUT = 3600.0


def create_server(
    store: VariableStore,
    checkout_dir,
    sandbox=None,
    program_master=None,
    system=None,
    read_only: bool = False,
    allow_run: bool = False,
    changes=None,
    debugger=None,
    plugin_tools=None,
    plugin_context=None,
    git=None,
) -> MCPServer:
    """sandbox: a pyri.client.sandbox.Sandbox with start_output and get_output (pyri.mcp.output.OutputSandbox), for
    running procedures, the module procedures, the sandbox functions of the user modules and their diagnostics,
    stop_all and get_output. program_master: a pyri.client.program.ProgramMaster, for the main program. system: a
    pyri.client.system.System, for global values, bundles, tags, configurations and
    devices. Without them, those tools fail. changes: a pyri.mcp.resources.ChangeSource, for the notifications that
    the resources changed (without it, the resources can be read, not subscribed to). debugger: a
    pyri.client.debug.Debugger, for the debugging tools. plugin_tools: the plugins' subtools by full name (default: the
    installed plugins', from pyri.plugins.tools). plugin_context: the ToolContext of client subtools. git: a
    pyri.client.database_git.GitService, for the database snapshots in git.

    read_only: register only the tools that don't change PyRI (listing, reading, checkouts, state, output) and the
    ones that stop (stop_all, stop_program, pause_program). allow_run: with read_only, also the tools that run
    procedures and the main program."""
    procedures = Procedures(store, checkout_dir, sandbox)
    main_program = None
    if program_master is not None:
        main_program = MainProgram(
            ProgramCheckouts(store, procedures.checkout_dir / "programs", procedures.procedures.index, program_master),
            program_master,
            procedures.known_procedure_names,
        )
    system_tools = SystemTools(store, system, program_master.state if program_master is not None else None)
    debug_tools = DebugTools(store, debugger)
    database_git = DatabaseGit(git) if git is not None else None
    if plugin_tools is None:
        from pyri.plugins.tools import get_all_tools

        plugin_tools = get_all_tools()
    allowed_kinds = {"read", "stop"}
    if allow_run or not read_only:
        allowed_kinds.add("run")
    if not read_only:
        allowed_kinds.add("write")
    subtools = PluginTools(
        plugin_tools,
        plugin_context,
        allowed_kinds,
        system_tools.check_program_stopped,
        sandbox.tools if sandbox is not None else None,
    )
    # The sandbox subtool runs still going when their call returned, by run number: get_plugin_action follows them
    subtool_runs = {}
    # The client subtools' background actions (jogs) not yet reported as ended, by action id
    client_actions = {}
    action_counter = [0]

    def running_client_action():
        return next((a for a in client_actions.values() if a.running), None)

    def check_no_client_action(what):
        """Refuse to start something in the sandbox while a client subtool moves hardware"""
        a = running_client_action()
        if a is not None:
            raise ToolError(
                f"{a.name} (action {a.action_id}) is still moving: wait for it (get_plugin_action) or stop it "
                f"(stop_all), then {what}"
            )

    def check_sandbox_idle(name):
        """Refuse a client run subtool while the sandbox runs something (a procedure, a subtool, the main program's
        step). Returns a warning if the sandbox's state can't be read."""
        if debugger is None:
            return None
        try:
            state = debugger.execution_state()
        except PyriError as e:
            return f"The sandbox wasn't reached, so pyri-mcp couldn't check that nothing runs there: {e}"
        if state["run_state"] in ("running", "paused"):
            raise ToolError(
                f'The sandbox is running "{state["procedure_name"]}" (run {state["run_number"]}): {name} moves hardware '
                "outside the sandbox, so wait for the run or stop it (stop_all) first"
            )
        return None

    def stop_client_actions(timeout=STOP_TIMEOUT):
        """Stop every running client action; returns the ids of those stopped"""
        stopped = []
        for a in list(client_actions.values()):
            if a.running:
                a.stop(timeout)
                stopped.append(a.action_id)
        return stopped

    lock = asyncio.Lock()

    def tool(kind, annotations):
        """Register a tool, unless the flags leave it out. kind: read (doesn't change PyRI), stop, run or write"""
        if kind in ("read", "stop") or (kind == "run" and (allow_run or not read_only)) or not read_only:
            return mcp.tool(annotations=annotations)
        return lambda f: f

    def need_sandbox():
        if sandbox is None:
            raise ToolError("pyri-mcp has no connection to the PyRI sandbox")
        return sandbox

    def need_git():
        if database_git is None:
            raise ToolError("pyri-mcp has no connection to the variable storage's git functions")
        return database_git

    def need_program():
        if main_program is None:
            raise ToolError("pyri-mcp has no connection to the PyRI program master")
        return main_program

    async def unlocked(fn, *args):
        """Run a blocking call in a thread, not waiting for the other tools: stopping must work while they run"""
        try:
            return await asyncio.to_thread(fn, *args)
        except PyriError as e:
            raise ToolError(str(e)) from e

    async def run(fn, *args):
        """Run a blocking call in a thread, one at a time, and turn expected failures into tool errors"""
        async with lock:
            try:
                return await asyncio.to_thread(fn, *args)
            except PyriError as e:
                raise ToolError(str(e)) from e

    async def follow_run(sandbox_run, wait):
        """Wait up to wait seconds for a sandbox run to end; returns whether it ended. If the client cancels the call
        meanwhile, the run is aborted, so the robot stops."""
        try:
            return await asyncio.to_thread(sandbox_run.wait, wait)
        except asyncio.CancelledError:
            threading.Thread(target=sandbox_run.abort, args=(STOP_TIMEOUT,), daemon=True).start()
            raise

    watcher = None
    if changes is not None:
        watcher = ResourceWatcher(changes, lambda: all_resource_uris(store))
        mcp = MCPServer(name="pyri", title="PyRI", instructions=INSTRUCTIONS, subscriptions=make_watching_bus(watcher))
    else:
        mcp = MCPServer(name="pyri", title="PyRI", instructions=INSTRUCTIONS)
    mcp.resource_watcher = watcher
    # Called when the server closes: a jog doesn't outlive it
    mcp.stop_client_actions = stop_client_actions

    reads = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    checkout = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    writes = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
    release = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    moves = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
    stops = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    observes = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

    @tool("read", reads)
    async def list_procedures(filter: Filter = None) -> list[dict]:
        """List the PyRI procedures: name, uid, kind ("pyri", "blockly" or "module"), doc, tags, updated_on and, when
        the sandbox is reachable, parameters. The uid stays the same when a procedure is renamed. A procedure that is
        checked out also has "checkout": its local file and whether it has changes not yet written to PyRI. Without a
        filter, the user modules' procedures (kind "module", named module.function, read_only: edit their module) are
        listed too."""
        return await run(procedures.list_procedures, filter)

    @tool("read", reads)
    async def list_globals(
        filter: Filter = None,
        show_quiet: Annotated[
            bool, Field(description="Also list the quiet variables (display:quiet) and quiet bundles")
        ] = False,
    ) -> list[dict]:
        """List the PyRI global variables, as the WebUI's Globals list does. Each entry is a variable (kind
        "variable": name, uid, datatype, doc, tags, per_configuration, configuration, updated_on and, when known,
        source, such as the camera of an image, and updated_by) or a bundle (kind "bundle": name, members with their
        key and datatype, attributes such as image_sequence:seq1). A bundle groups variables tagged bundle:<name>,
        such as an image and its system state. Quiet variables, such as a capture's state, are only listed with
        show_quiet, but are always in their bundle's members. Values are not included: see get_global."""
        return await run(system_tools.list_globals, filter, show_quiet)

    @tool("read", reads)
    async def get_global(
        name: Annotated[str, Field(description="The global variable's name")],
        configuration: Annotated[
            Optional[str],
            Field(
                description="For a per-configuration variable: the configuration whose value to read (default: the current one)"
            ),
        ] = None,
    ) -> dict:
        """Read a global variable: its value as JSON (numbers in radians and meters; structures as objects) with its
        info and updated_on. A value too large to return (such as an image) is left out."""
        return await run(system_tools.get_global, name, configuration, MAX_VALUE_CHARS)

    @tool("write", writes)
    async def set_global(
        name: Annotated[str, Field(description="The global variable's name")],
        value: Annotated[
            Any,
            Field(
                description="The value: a string, a bool, a number, or a list of numbers (a list of lists for a "
                "matrix), as the variable's datatype needs"
            ),
        ],
        configuration: Annotated[
            Optional[str],
            Field(
                description="For a per-configuration variable: the configuration whose value to set (default: the current one)"
            ),
        ] = None,
        expected_updated_on: Annotated[
            Optional[str],
            Field(description="Refuse if the variable's updated_on (from get_global) is not this: it changed since"),
        ] = None,
    ) -> dict:
        """Set a global variable of a simple type: string, bool, the numeric types and their arrays and matrices.
        Other types (poses, images, ...) can't be set here. Procedures and the robot may read it at once."""
        return await run(system_tools.set_global, name, value, configuration, expected_updated_on)

    # --- Bundles, tags and configurations

    Device = Annotated[
        str, Field(description='The variable storage device: "globals" (default), "procedure" or another')
    ]

    @tool("read", reads)
    async def list_bundles(
        device: Device = "globals",
        category: Annotated[
            Optional[str],
            Field(
                description='A bundle attribute category, such as "image_sequence" or "image_capture", to list only those bundles'
            ),
        ] = None,
    ) -> list[dict]:
        """List the bundles of a device (name and number of members). A bundle groups variables tagged
        bundle:<name>; an attribute tag (such as image_sequence:<name>) says what kind it is."""
        return await run(system_tools.list_bundles, device, category)

    @tool("read", reads)
    async def get_bundle(
        name: Annotated[str, Field(description="The bundle's name")], device: Device = "globals"
    ) -> dict:
        """The members of a bundle, sorted by their key (the param of their bundle tag), with their datatype and
        tags."""
        return await run(system_tools.get_bundle, name, device)

    @tool("read", reads)
    async def list_tags(
        category: Annotated[
            Optional[str], Field(description="A category, to list its defined tags; without it, the categories")
        ] = None,
    ) -> dict:
        """The tag categories (doc, cardinality one or many, open_names, bundle_attribute, param_type), or one
        category's defined tags. Tags are category:name or category:name=param, such as kind:joint_pose or
        bundle:seq1=3."""
        return await run(system_tools.list_tags, category)

    @tool("write", writes)
    async def update_tags(
        name: Annotated[str, Field(description="The variable's name")],
        add: Annotated[list[str], Field(description="Tags to add, such as kind:joint_pose")] = [],  # noqa: B006
        remove: Annotated[list[str], Field(description="Tags to remove")] = [],  # noqa: B006
        device: Device = "globals",
    ) -> dict:
        """Add and remove a variable's tags, in one change. A tag of a category whose names are not open must be
        defined first (define_tag)."""
        try:
            return await run(system_tools.update_tags, device, name, add, remove)
        except ToolError as e:
            if "VariableTagNotDefined" in str(e):
                raise ToolError(f"{e}. list_tags lists them; define_tag defines a new tag in a category") from e
            raise

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def define_tag(
        category: Annotated[str, Field(description="An existing category (see list_tags)")],
        name: Annotated[str, Field(description="The tag's name: letters, digits and _")],
        doc: Annotated[str, Field(description="What the tag means")],
        param_type: Annotated[
            str, Field(description="none, string, number, numbers or bool: the type of its =param")
        ] = "none",
    ) -> dict:
        """Define a tag in an existing category, so that variables can have it. New categories are made in the PyRI
        WebUI."""
        return await run(system_tools.define_tag, category, name, doc, param_type)

    @tool("read", reads)
    async def list_configurations() -> list[dict]:
        """The configurations (such as real and sim): name, doc and is_current. A per-configuration global has a value
        for each; the current configuration also chooses the active devices."""
        return await run(system_tools.list_configurations)

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def set_current_configuration(name: Annotated[str, Field(description="The configuration's name")]) -> dict:
        """Switch the current configuration. This switches the active devices (for example from the simulator to the
        real robot) and the per-configuration globals' values: ask the user first. Refused while the main program
        runs."""
        return await run(system_tools.set_current_configuration, name)

    # --- Database snapshots in git (the variable storage service's git: the WebUI's Git dialog)

    @tool("read", reads)
    async def git_status() -> dict:
        """Whether database snapshots in git can be used: enabled (the service has a git folder), git_found,
        configured (a remote is set), lfs_found, and message (why not, or "")."""
        return await run(lambda: need_git().status())

    @tool("read", reads)
    async def get_git_settings() -> dict:
        """The settings of the snapshots in git: remote_url, branch, author_name, author_email, token_username, lfs,
        include_timestamps, and has_token (the token itself can't be read)."""
        return await run(lambda: need_git().settings())

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def set_git_settings(
        remote_url: Annotated[
            Optional[str],
            Field(
                description='The remote: https://github.com/org/repo.git, a folder on the PyRI computer, or "" for none'
            ),
        ] = None,
        branch: Optional[str] = None,
        author_name: Optional[str] = None,
        author_email: Optional[str] = None,
        token_username: Optional[str] = None,
        lfs: Annotated[Optional[bool], Field(description="Store images with git LFS")] = None,
        include_timestamps: Annotated[
            Optional[bool], Field(description="Write when and by whom each variable was last changed")
        ] = None,
    ) -> dict:
        """Change some git settings; the ones not given are kept. Returns the settings. Ask the user first: the remote
        receives the cell's whole database. The access token isn't set here: the user sets it in the WebUI's Git
        dialog or with pyri-cli db git set-token."""
        changes = dict(
            remote_url=remote_url,
            branch=branch,
            author_name=author_name,
            author_email=author_email,
            token_username=token_username,
            lfs=lfs,
            include_timestamps=include_timestamps,
        )
        return await run(lambda: need_git().configure(**changes))

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def git_snapshot(
        message: Annotated[str, Field(description="The commit message: what changed")],
        push: Annotated[bool, Field(description="Push the commit when a remote is set")] = True,
    ) -> dict:
        """Snapshot the whole database (procedures, user modules, globals, images, configurations, tags) as a git
        commit on the PyRI computer, and push it. Returns commit, nothing_to_commit, pushed, and the counts of files
        added, changed and deleted. Can take a while."""
        return await run(lambda: need_git().snapshot(message, push))

    @tool("read", observes)
    async def git_history(
        count: Annotated[int, Field(description="At most this many commits", ge=1, le=200)] = 20,
    ) -> list[dict]:
        """The latest snapshots, newest first, after a fetch: id, message, author, author_email, time, and entries
        (how many database entries the commit changes)."""
        return await run(lambda: need_git().history(count))

    @tool("write", writes)
    async def git_import(
        commit: Annotated[str, Field(description="The commit's id, or its start (git_history shows them)")],
        select: Annotated[
            Optional[list[str]],
            Field(
                description="Only these entries: paths or path prefixes (such as globals/ or procedure/pick), or globs"
            ),
        ] = None,
        overwrite: Annotated[bool, Field(description="Replace the entries that differ from the database")] = False,
        prune: Annotated[bool, Field(description="Delete what the snapshot doesn't have")] = False,
        dry_run: Annotated[bool, Field(description="Only report what would happen (the default)")] = True,
    ) -> dict:
        """Restore entries from a snapshot. By default a dry run: it lists each entry's action (added, changed,
        unchanged, deleted, skipped, error) and stores nothing. Show the user the plan and ask before running it with
        dry_run false. Nothing is stored unless ok: an entry has an error, or differs without overwrite."""
        return await run(lambda: need_git().import_commit(commit, select or (), overwrite, prune, dry_run))

    # --- Devices

    @tool("read", observes)
    async def list_devices(
        show_quiet: Annotated[
            bool, Field(description="Also list the quiet devices (such as PyRI's own services) while they are ready")
        ] = False,
    ) -> list[dict]:
        """The active devices: nickname (the name procedures use), device (its identifier name; empty for a raw
        service added by URL), status (ready, error, connected or disconnected), display_flags and tags."""
        return await run(system_tools.list_devices, show_quiet)

    @tool("read", observes)
    async def get_device_info(nickname: Annotated[str, Field(description="The device's nickname")]) -> dict:
        """A device's info: the device manager's info (its identifiers, service URLs and types), its standard
        DeviceInfo (manufacturer, model, ...) and its extended info."""
        return await run(system_tools.get_device_info, nickname)

    @tool("read", observes)
    async def find_devices(
        services: Annotated[
            bool,
            Field(
                description="Every detected service, not only devices: also the raw services (that don't implement "
                "Device), added by node and service_name"
            ),
        ] = False,
        show_quiet: Annotated[bool, Field(description="Also the quiet ones (such as PyRI's own services)")] = False,
        query: Annotated[
            Optional[str],
            Field(description="Words that must all appear in the device, service, manufacturer, model or description"),
        ] = None,
    ) -> dict:
        """The devices (or services) Robot Raconteur discovery finds, to add with add_device, as the WebUI's Add
        Device lists them: device (its identifier, which add_device takes), node and service_name, manufacturer,
        model, serial_number, user_description, urls, types, tags, and added_as (the nicknames it is already active
        as). A device on another network may not be discovered: add it by url."""
        return await run(system_tools.find_devices, services, show_quiet, query)

    @tool("read", observes)
    async def check_service_url(
        url: Annotated[str, Field(description="A Robot Raconteur URL, such as rr+tcp://host:port?service=name")],
    ) -> dict:
        """Connect to the service at a URL and describe it, without adding it: its info, whether it is a device (it is
        then added as a device), whether discovery finds it, and warnings. Check a URL before add_device(url=...)."""
        return await run(system_tools.check_service_url, url)

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def add_device(
        nickname: Annotated[
            str, Field(description="The name procedures and the WebUI will use for it, such as robot or camera")
        ],
        device: Annotated[
            Optional[str], Field(description="A detected device's identifier (find_devices' device)")
        ] = None,
        node: Annotated[
            Optional[str], Field(description="With service_name: a detected service's node (find_devices(services))")
        ] = None,
        service_name: Annotated[Optional[str], Field(description="With node: the detected service's name")] = None,
        url: Annotated[
            Optional[str], Field(description="A service's Robot Raconteur URL (see check_service_url)")
        ] = None,
        associated_devices: Annotated[
            Optional[list[str]], Field(description="Nicknames of devices this one goes with (rarely needed)")
        ] = None,
        replace: Annotated[bool, Field(description="Replace the device that has this nickname (not with url)")] = False,
    ) -> dict:
        """Add a device to the active devices, as the WebUI's Add Device does: by a detected device's identifier, a
        detected service's node and service_name, or a URL. It is added to the current configuration. Refused while
        the main program runs. It takes a few seconds to connect: list_devices shows its status."""
        ret = await run(system_tools.add_device, nickname, device, node, service_name, url, associated_devices, replace)
        ret["note"] = "It connects in a few seconds: list_devices shows its status"
        return ret

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def remove_device(
        nickname: Annotated[str, Field(description="The device's nickname")],
        force: Annotated[bool, Field(description="Also remove a quiet device (one of PyRI's own services)")] = False,
    ) -> dict:
        """Remove a device from the active devices of the current configuration. The procedures that use it fail
        until it is added again: ask the user first. Refused while the main program runs."""
        return await run(system_tools.remove_device, nickname, force)

    def subtool_result(name, sandbox_run, finished, warning=None):
        """The result of a sandbox subtool's call: its result, or running with its run number. A failure is a tool
        error, with what the subtool printed."""
        r = sandbox_run.result()
        n = sandbox_run.run_number
        if not finished and r["status"] == "running":
            subtool_runs[n] = (name, sandbox_run)
            ret = {
                "tool": name,
                "status": "running",
                "run_number": n,
                "printed": r["printed"],
                "note": "Still running: follow it with get_plugin_action(run_number); stop_all stops it",
            }
        else:
            subtool_runs.pop(n, None)
            if r["status"] != "success":
                what = "was stopped" if r["status"] == "stopped" else "failed"
                msg = f"{name} {what}" + (f" (run {n})" if n else "") + f": {r['error']}"
                if r["printed"]:
                    msg += "\n\nIt printed:\n" + "\n".join(r["printed"])
                raise ToolError(msg)
            try:
                result = json.loads(r["value"]) if r["value"] else None
            except ValueError:
                result = r["value"]
            ret = {"tool": name, "status": "success", "result": result, "run_number": n}
            if r["printed"]:
                ret["printed"] = r["printed"]
        if warning:
            ret["warning"] = warning
        return ret

    def with_images(ret):
        """ret, or, if it holds images (ToolImage), a result with them as image content after the JSON"""
        images = []
        data = split_images(ret, images)
        if not images:
            return ret
        content = [TextContent(type="text", text=json.dumps(data, indent=2))]
        for img in images:
            content.append(
                ImageContent(type="image", data=base64.b64encode(img.data).decode("ascii"), mime_type=img.mime_type)
            )
        return CallToolResult(content=content, structured_content=data)

    def client_action_result(action, finished, warning=None):
        """The result of a client action's call: its result, or running with its action id and progress"""
        r = action.result()
        if not finished and r["status"] == "running":
            ret = {
                "tool": action.name,
                "status": "running",
                "action_id": action.action_id,
                "progress": r.get("progress"),
                "note": "Still moving: follow it with get_plugin_action(action_id=...); stop_all stops it",
            }
        else:
            client_actions.pop(action.action_id, None)
            if r["status"] == "failed":
                raise ToolError(f"{action.name} failed: {r['error']}")
            ret = {"tool": action.name, "status": r["status"], "result": r["result"]}
            if r["error"]:
                ret["error"] = r["error"]
        if warning:
            ret["warning"] = warning
        return with_images(ret)

    async def follow_client_action(action, wait):
        try:
            return await asyncio.to_thread(action.wait, wait)
        except asyncio.CancelledError:
            threading.Thread(target=action.stop, args=(STOP_TIMEOUT,), daemon=True).start()
            raise

    async def run_subtool(name, arguments, kinds, wait):
        """Check and run a subtool, not waiting for the other tools (a read must work while a procedure runs, and stop
        subtools must always work). Client subtools run in a thread here; the others in the sandbox, as a run."""
        try:
            s, args, warning = await asyncio.to_thread(subtools.prepare, name, arguments, kinds)
        except PyriError as e:
            raise ToolError(str(e)) from e
        wait = min(max(float(wait), 0.0), MAX_SUBTOOL_WAIT)
        if s.runs_in != "client":
            sb = need_sandbox()
            if s.kind != "read":
                check_no_client_action(f"run {name}")
            try:
                sandbox_run = await asyncio.to_thread(sb.start_tool, name, args)
            except PyriError as e:
                raise ToolError(str(e)) from e
            finished = await follow_run(sandbox_run, wait)
            return subtool_result(name, sandbox_run, finished, warning)
        if s.kind == "run":
            check_no_client_action(f"run {name}")
            try:
                idle_warning = await asyncio.to_thread(check_sandbox_idle, name)
            except PyriError as e:
                raise ToolError(str(e)) from e
            warning = "; ".join(w for w in (warning, idle_warning) if w) or None
        try:
            result = await asyncio.to_thread(subtools.run_client, s, args)
        except Exception as e:
            message = getattr(e, "message", None) or str(e)
            raise ToolError(f"{name} failed: {type(e).__name__}: {message}") from e
        if isinstance(result, BackgroundAction):
            if s.kind == "run":
                # Checked again: another call may have started one meanwhile
                check_no_client_action(f"run {name}")
            action_counter[0] += 1
            action = ClientAction(name, f"action-{action_counter[0]}", result)
            client_actions[action.action_id] = action
            finished = await follow_client_action(action, wait)
            return client_action_result(action, finished, warning)
        ret = {"tool": name, "result": result}
        if warning:
            ret["warning"] = warning
        return with_images(ret)

    SubtoolWait = Annotated[
        float,
        Field(
            description=f"For a subtool that runs in the sandbox or moves for a while (a jog): seconds to wait for it "
            f"(default {DEFAULT_SUBTOOL_WAIT:g}, at most {MAX_SUBTOOL_WAIT:g}). If it is still running then, the call "
            "returns its run number or action id: follow it with get_plugin_action",
            ge=0,
        ),
    ]

    @tool("read", reads)
    async def list_plugin_tools(
        plugin: Annotated[
            Optional[str],
            Field(description="Only the subtools of this plugin or user module, by the first part of their names"),
        ] = None,
        query: Annotated[
            Optional[str],
            Field(description="Words that must all appear in the subtool's name or description (case ignored)"),
        ] = None,
        full: Annotated[bool, Field(description="Give each subtool's description and argument schema")] = True,
    ) -> dict:
        """List the subtools that PyRI's plugins and user modules add, such as robotics.get_robot_state: their kind
        (read, run, write or stop), where they run (client: in this server; sandbox: in the PyRI sandbox, as a run of
        its own, like a procedure), the user module of a module's subtool, description and argument schema. Run read
        subtools with plugin_read, the others with plugin_action."""
        return await asyncio.to_thread(subtools.list, plugin, query, full)

    @tool("read", observes)
    async def plugin_read(
        tool: Annotated[str, Field(description="The subtool's full name, such as robotics.get_robot_state")],
        arguments: Annotated[
            Optional[dict[str, Any]], Field(description="The subtool's arguments, as its input_schema says")
        ] = None,
        wait: SubtoolWait = DEFAULT_SUBTOOL_WAIT,
    ) -> dict:
        """Run a read subtool (see list_plugin_tools). It doesn't change anything: one that runs in the sandbox can't
        move hardware. Returns its result."""
        return await run_subtool(tool, arguments, ("read",), wait)

    @tool("stop", moves)
    async def plugin_action(
        tool: Annotated[str, Field(description="The subtool's full name, such as robotics.move_joints")],
        arguments: Annotated[
            Optional[dict[str, Any]], Field(description="The subtool's arguments, as its input_schema says")
        ] = None,
        wait: SubtoolWait = DEFAULT_SUBTOOL_WAIT,
    ) -> dict:
        """Run a run, write or stop subtool (see list_plugin_tools). Run subtools can move hardware: ask the user
        first. Run and write subtools are refused while the main program runs; the server's flags may refuse them
        too. Stop subtools always work. Returns the subtool's result, or, for one still running after wait seconds,
        its run number (a sandbox subtool) or action id (a jog): see get_plugin_action. Cancelling the call stops
        it. A jog is refused while the sandbox runs something, and while it moves, procedures and other moves are
        refused."""
        return await run_subtool(tool, arguments, ("run", "write", "stop"), wait)

    @tool("read", observes)
    async def get_plugin_action(
        run_number: Annotated[
            Optional[int], Field(description="The run number plugin_action or plugin_read returned (sandbox subtools)")
        ] = None,
        action_id: Annotated[
            Optional[str], Field(description="The action id plugin_action returned (client subtools, such as jogs)")
        ] = None,
        wait: SubtoolWait = DEFAULT_SUBTOOL_WAIT,
    ) -> dict:
        """Follow a subtool that was still running when plugin_action or plugin_read returned: give its run_number or
        its action_id. Waits up to wait seconds, then returns its result, or that it is still running (with what it
        printed, or its progress, so far). A failure is an error. Cancelling the call stops it; stop_all stops it
        too."""
        wait = min(max(float(wait), 0.0), MAX_SUBTOOL_WAIT)
        if (run_number is None) == (action_id is None):
            raise ToolError("Give run_number or action_id")
        if action_id is not None:
            action = client_actions.get(action_id)
            if action is None:
                raise ToolError(f"No action {action_id} is running from this server: it ended and was reported")
            finished = await follow_client_action(action, wait)
            return client_action_result(action, finished)
        entry = subtool_runs.get(run_number)
        if entry is None:
            raise ToolError(
                f"No subtool run {run_number} is running from this server: it ended and was reported, or this "
                "server didn't start it (get_output shows every run's output)"
            )
        name, sandbox_run = entry
        finished = await follow_run(sandbox_run, wait)
        return subtool_result(name, sandbox_run, finished)

    def _sandbox_functions(query, full):
        functions = None
        if sandbox is not None:
            try:
                functions = sandbox_functions.from_sandbox(sandbox.sandbox_functions())
            except (PyriError, ValueError) as e:
                log.warning("Listing the sandbox functions of the plugins installed here: %s", e)
        return sandbox_functions.list_sandbox_functions(query, full, functions)

    @tool("read", reads)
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
        the PyRI plugins installed with pyri-mcp are listed. physical: true marks a function that moves hardware."""
        return await run(functools.partial(_sandbox_functions, query, full))

    @tool("read", checkout)
    async def read_procedure(
        name: Name,
        overwrite_local: OverwriteLocal = False,
        kind: Annotated[
            Optional[Literal["pyri", "blockly"]],
            Field(description='For a new procedure: "pyri" (Python, the default) or "blockly"'),
        ] = None,
    ) -> dict:
        """Check out a procedure to a local file, and return the file's path: <name>.py for a PyRI procedure, or
        <name>.blockly.yaml (a tree of blocks) for a Blockly one. Edit the file with your file tools, then call
        write_procedure. If the procedure doesn't exist, a new one (of kind, PyRI by default) is started in the file.
        Reading again refreshes the file from PyRI. Doesn't change anything in PyRI."""
        return await run(procedures.read_procedure, name, overwrite_local, kind)

    @tool("write", writes)
    async def write_procedure(name: Name, force: Force = False) -> dict:
        """Save a checked-out procedure's file to PyRI, creating the procedure if it is new. A PyRI procedure must
        parse and define a function with the procedure's name; a Blockly procedure is checked with Blockly (unknown
        blocks, fields, inputs or dropdown values, blocks in the wrong input: each named by its place in the tree),
        and its warnings (such as empty inputs) are returned. Refused if the procedure changed in PyRI since it was
        checked out, unless force=true. The checkout stays open. Returns the sandbox's diagnostics about it."""
        return await run(procedures.write_procedure, name, force)

    @tool("read", release)
    async def release_procedure(name: Name, discard: Discard = False) -> dict:
        """Release a checked-out procedure: delete its local file. Doesn't change anything in PyRI. Refused if the file
        has changes not written to PyRI, unless discard=true."""
        return await run(procedures.release_procedure, name, discard)

    @tool("read", reads)
    async def blockly_python(
        name: Name,
        from_checkout: Annotated[
            bool, Field(description="Compile the checked-out file, not the procedure stored in PyRI")
        ] = False,
    ) -> dict:
        """The Python a Blockly procedure runs as in the sandbox (read-only: edit the blocks), with any problems and
        warnings Blockly finds."""
        return await run(procedures.blockly_python, name, from_checkout)

    @tool("read", reads)
    async def blockly_block_catalog(
        query: Annotated[
            Optional[str], Field(description="Words that must all appear in the block's type, text, doc or category")
        ] = None,
        category: Annotated[Optional[str], Field(description="Only this toolbox category, such as Robotics")] = None,
        full: Annotated[bool, Field(description="Whole docs, field defaults and output checks")] = False,
    ) -> list[dict]:
        """The Blockly blocks a procedure can use, from the sandbox's Blockly: for each, its type, category, kind
        (statement or value), text (how it reads), doc, fields (name, kind, dropdown options), inputs (name, value or
        statement, accepted types) and, for a PyRI block, the sandbox function it calls. In the tree, a field is a
        scalar, a value input a block and a statement input a list of blocks."""
        return await run(procedures.blockly_block_catalog, query, category, full)

    def _delete_procedure(name, discard):
        ret = procedures.delete_procedure(name, discard)
        if program_master is not None:
            try:
                program, _ = program_master.read_program(MAIN_PROGRAM)
            except PyriError:
                program = None
            if program is not None:
                steps = [s["name"] for s in program["steps"] if s["procedure"] == name]
                if steps:
                    ret["warning"] = f"The main program's steps {steps} run {name}: they will fail"
        return ret

    @tool("write", writes)
    async def delete_procedure(
        name: Name,
        discard: Annotated[
            bool, Field(description="Also drop a checked-out file that has changes not written to PyRI")
        ] = False,
    ) -> dict:
        """Delete a procedure (PyRI or Blockly) from PyRI, and its checkout. Refused if the checked-out file has
        changes not written to PyRI, unless discard=true. Warns if the main program runs it."""
        return await run(_delete_procedure, name, discard)

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def copy_procedure(
        name: Name, new_name: Annotated[str, Field(description="The copy's name, which isn't used yet")]
    ) -> dict:
        """Copy a procedure (PyRI or Blockly) to a new name, with its tags and doc, as the WebUI's Copy does: the
        copy's function is renamed after it."""
        return await run(procedures.copy_procedure, name, new_name)

    @tool("run", moves)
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
        WebUI carries) and, when it failed, error (the traceback). The sandbox runs one procedure at a time. Cancelling
        the call stops the procedure."""
        need_sandbox()
        check_no_client_action("run a procedure")
        err = check_procedure_name(name)
        if err is not None:
            raise ToolError(err)
        try:
            str_params = params_to_strings(params)
        except PyriError as e:
            raise ToolError(str(e)) from e
        t = min(float(timeout), MAX_RUN_TIMEOUT)
        # Not under the lock: the other tools keep working while a procedure runs
        try:
            sandbox_run = await asyncio.to_thread(sandbox.start_procedure, name, str_params)
        except PyriError as e:
            raise ToolError(str(e)) from e
        if await follow_run(sandbox_run, t):
            return procedure_result(name, sandbox_run)
        stopped = await asyncio.to_thread(sandbox_run.abort, STOP_TIMEOUT)
        return procedure_result(name, sandbox_run, t, stopped)

    @tool("read", reads)
    async def list_user_modules(filter: Filter = None) -> list[dict]:
        """List the PyRI user modules: name, uid, doc, tags and updated_on, and, when the sandbox is reachable,
        procedures (its module.function procedures) and diagnostics (why it failed to load, if it did). A checked-out
        module also has "checkout": its local file and whether it has changes not yet written to PyRI."""
        return await run(procedures.list_user_modules, filter)

    @tool("read", checkout)
    async def read_user_module(name: ModuleName, overwrite_local: OverwriteLocal = False) -> dict:
        """Check out a user module to a local file, and return the file's path. Edit the file with your file tools,
        then call write_user_module. Reading again refreshes the file from PyRI. Doesn't change anything in PyRI. To
        create a module, call create_user_module."""
        return await run(procedures.read_user_module, name, overwrite_local)

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def create_user_module(
        name: ModuleName,
        doc: Annotated[Optional[str], Field(description="A short description of the module")] = None,
    ) -> dict:
        """Create a user module in PyRI, with a short template, and check it out to a local file. Edit the file, then
        call write_user_module."""
        return await run(procedures.create_user_module, name, doc)

    @tool("write", writes)
    async def write_user_module(name: ModuleName, force: Force = False) -> dict:
        """Save a checked-out user module's file to PyRI. The source must parse. Refused if the module changed in PyRI
        since it was checked out, unless force=true. The checkout stays open. Returns the sandbox's diagnostics, for
        all the user modules: check them, a module that fails to load (or breaks one that imports it) is there."""
        return await run(procedures.write_user_module, name, force)

    @tool("read", release)
    async def release_user_module(name: ModuleName, discard: Discard = False) -> dict:
        """Release a checked-out user module: delete its local file. Doesn't change anything in PyRI. Refused if the
        file has changes not written to PyRI, unless discard=true."""
        return await run(procedures.release_user_module, name, discard)

    @tool("write", writes)
    async def rename_user_module(name: ModuleName, new_name: ModuleName) -> dict:
        """Rename a user module in PyRI (and its checkout, if any). Modules that import it and procedures that call its
        procedures are not changed: the returned diagnostics show what broke."""
        return await run(procedures.rename_user_module, name, new_name)

    @tool("write", writes)
    async def delete_user_module(
        name: ModuleName,
        discard: Annotated[
            bool, Field(description="Also drop a checked-out file that has changes not written to PyRI")
        ] = False,
    ) -> dict:
        """Delete a user module from PyRI, and its checkout. Refused if the checked-out file has changes not written to
        PyRI, unless discard=true. Returns the diagnostics: what used the module now fails."""
        return await run(procedures.delete_user_module, name, discard)

    # --- Stopping and output

    @tool("stop", stops)
    async def stop_all() -> dict:
        """Stop every procedure running in the PyRI sandbox, whoever started it (this server, the WebUI, VS Code), as
        the WebUI's Stop All does. A running main program stops too: its step's procedure fails. The jogs this server
        started stop too. Call this first when something goes wrong. A loop that calls no sandbox function can't be
        stopped this way."""
        stopped_actions = await asyncio.to_thread(stop_client_actions)
        if sandbox is None and stopped_actions:
            return {"stopped": True, "actions_stopped": stopped_actions}
        await unlocked(need_sandbox().stop_all)
        ret = {"stopped": True}
        if stopped_actions:
            ret["actions_stopped"] = stopped_actions
        return ret

    @tool("read", observes)
    async def get_output(
        since_run: Annotated[
            Optional[int],
            Field(
                description="Return the output of this run number and later runs that is still kept, instead of what "
                "came since the last call",
                ge=0,
            ),
        ] = None,
        max_entries: Annotated[int, Field(description="At most this many entries", gt=0, le=2000)] = 200,
    ) -> dict:
        """What the PyRI sandbox printed: the output of procedures (also those of the main program, and those started
        elsewhere), their errors with tracebacks, and status lines. Each entry has type (output, error, status, info,
        debug), time, procedure, run_number, text and call_path. pyri-mcp collects the output from the first time a tool
        needs it: each call returns what came since the previous one ("more": true if max_entries cut it short)."""
        sb = need_sandbox()
        return await unlocked(sb.get_output, since_run, int(max_entries))

    # --- The main program

    @tool("read", checkout)
    async def read_program(overwrite_local: OverwriteLocal = False) -> dict:
        """Check out the main program (the state machine the program master runs) to a local YAML file, and return its
        path. Each step has a name, a procedure, args (strings) and next rules: {result, op} where op is next, stop,
        error or jump (with target: a step's name). A result with no rule takes the DEFAULT rule, or goes on to the
        next step; a failed procedure gives the result ERROR. Edit the file, then call write_program. If there is no
        main program yet, an empty one is started. Doesn't change anything in PyRI."""
        return await run(need_program().read, overwrite_local)

    @tool("write", writes)
    async def write_program(
        force: Force = False,
        while_running: Annotated[
            bool,
            Field(
                description="Write even while the main program runs: the program master takes it up at its next step"
            ),
        ] = False,
    ) -> dict:
        """Save the checked-out main program to PyRI, creating it if it is new, and make the program master reload
        it. The file must be valid: unique step names, jump targets that exist. Steps keep their identity by name, so
        the step pointer stays on its step. Refused if the program changed in PyRI since the checkout (unless force),
        or while it runs (unless while_running). Warns about steps that run procedures that don't exist."""
        return await run(need_program().write, force, while_running)

    @tool("read", release)
    async def release_program(discard: Discard = False) -> dict:
        """Release the checked-out main program: delete its local file. Doesn't change anything in PyRI. Refused if
        the file has changes not written to PyRI, unless discard=true."""
        return await run(need_program().release, discard)

    @tool("read", observes)
    async def get_program_state() -> dict:
        """The program master's state: flags (ready, error, stopped, running, stepping, paused, ...), running,
        stepping, the active program, current_step (the step pointer: the step that runs next, or now) and the
        program's step names. procedure_paused is set when the step's procedure is paused in the debugger."""
        return await unlocked(need_program().state)

    @tool("run", moves)
    async def run_program() -> dict:
        """Run the main program from its step pointer (the first step if it has none), as the WebUI's Run does: it
        can move the robot. Returns at once with the state; the program runs until a step stops it, an error, or
        stop_program. Follow it with get_program_state and get_output. Clear errors first (clear_program_errors)."""
        mp = need_program()
        check_no_client_action("run the main program")
        if sandbox is not None:
            await unlocked(sandbox.start_output)
        return await unlocked(mp.control, "run")

    @tool("run", moves)
    async def step_program() -> dict:
        """Run one step of the main program (the one at the step pointer), then stop on the next one. It can move the
        robot. Returns at once: get_program_state says when the step is done."""
        mp = need_program()
        check_no_client_action("step the main program")
        if sandbox is not None:
            await unlocked(sandbox.start_output)
        return await unlocked(mp.control, "step_one")

    @tool("stop", stops)
    async def pause_program() -> dict:
        """Pause the main program after its current step. run_program goes on from there."""
        return await unlocked(need_program().control, "pause")

    @tool("stop", stops)
    async def stop_program() -> dict:
        """Stop the main program: its running procedure is aborted. The step pointer stays where it was."""
        return await unlocked(need_program().control, "stop")

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def clear_program_errors() -> dict:
        """Clear the main program's error state (it must be stopped or paused), so that it can run again."""
        return await run(need_program().control, "clear_errors")

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def set_step_pointer(
        step: Annotated[str, Field(description="The name of a step of the main program")],
    ) -> dict:
        """Move the main program's step pointer to a step: run_program or step_program start there. Not while it runs;
        clear its errors first."""
        return await run(need_program().control, "setf_step_pointer_by_name", step)

    @tool("write", ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def clear_step_pointer() -> dict:
        """Clear the main program's step pointer: it starts again from its first step. Not while it runs."""
        return await run(need_program().control, "clear_step_pointer")

    # --- Debugging

    Wait = Annotated[
        float,
        Field(
            description=f"Seconds to wait for the procedure to pause or end (default {DEFAULT_WAIT:g}). If it is still "
            "running then, the state says so: follow it with get_execution_state",
            ge=0,
            le=MAX_RUN_TIMEOUT,
        ),
    ]

    @tool("read", observes)
    async def get_execution_state() -> dict:
        """Where the sandbox is: run_state (idle, running, paused, completed, error, stopped), the procedure and its
        run_number, and its call stack (frames, outermost first: each frame's procedure or user module and its line,
        or for a Blockly procedure the block running, by its place in the tree, such as body[1].DO[0].text_print).
        While paused: pause_reason (entry, step, breakpoint, pause or exception). After a debug_procedure run ends,
        result has its result and printed text"""
        return await unlocked(debug_tools.get_execution_state)

    @tool("run", moves)
    async def debug_procedure(
        name: Annotated[str, Field(description="A stored procedure's name, or module.function")],
        params: Annotated[
            Optional[list[Union[str, int, float, bool]]], Field(description="The arguments, as for run_procedure")
        ] = None,
        wait: Wait = DEFAULT_WAIT,
    ) -> dict:
        """Run a procedure under the debugger, paused before its first line or block. It runs as run_procedure's do,
        and can move the robot when continued or stepped. Returns the execution state. Then debug_step,
        debug_continue, get_frame_variables; stop it with stop_all. Python 3.12+ sandboxes only"""
        if (err := check_procedure_name(name)) is not None:
            raise ToolError(err)
        sb = need_sandbox()
        check_no_client_action("debug a procedure")
        try:
            await asyncio.to_thread(sb.start_output)
        except PyriError:
            pass
        return await unlocked(debug_tools.debug_procedure, name, params_to_strings(params or []), wait)

    @tool("run", moves)
    async def debug_continue(wait: Wait = DEFAULT_WAIT) -> dict:
        """Continue the paused procedure until it ends or pauses again (a breakpoint). Returns the execution state"""
        return await unlocked(debug_tools.debug_continue, wait)

    @tool("run", moves)
    async def debug_step(
        kind: Annotated[
            Literal["over", "into", "out"],
            Field(
                description="over: the next line or block in this frame (or its caller); into: also into the "
                "procedures and user module functions it calls; out: to the caller"
            ),
        ] = "over",
        wait: Wait = DEFAULT_WAIT,
    ) -> dict:
        """Step the paused procedure. Returns the execution state, where it paused again"""
        return await unlocked(debug_tools.debug_step, kind, wait)

    @tool("stop", stops)
    async def debug_pause(wait: Wait = DEFAULT_WAIT) -> dict:
        """Pause the running procedure at its next line or block. A motion that is running completes first: pausing
        doesn't hold the robot (stop_all stops it)"""
        return await unlocked(debug_tools.debug_pause, wait)

    @tool("run", ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def set_breakpoints(
        name: Annotated[str, Field(description="The procedure, or the user module with source_type user_module")],
        lines: Annotated[
            Optional[list[int]], Field(description="Lines of a PyRI procedure or user module, from 1")
        ] = None,
        blocks: Annotated[
            Optional[list[str]],
            Field(
                description="Blocks of a Blockly procedure, by their place in its tree, such as body[1] or "
                "body[1].controls_repeat_ext.DO[0]"
            ),
        ] = None,
        source_type: Annotated[Literal["procedure", "user_module"], Field(description="What name is")] = "procedure",
    ) -> dict:
        """Set this server's breakpoints in one procedure or user module, replacing its earlier ones there (none:
        clear them). They pause every run that reaches them, including run_procedure's and the main program's: clear
        them when done (clear_breakpoints)"""
        return await unlocked(debug_tools.set_breakpoints, name, lines, blocks, source_type)

    @tool("run", ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def set_exception_breakpoints(
        filters: Annotated[
            list[Literal["uncaught", "raised"]],
            Field(description="uncaught: pause before a run ends with an error; raised: where any error is raised"),
        ],
    ) -> dict:
        """Pause on errors ([] to stop pausing on them)"""
        return await unlocked(debug_tools.set_exception_breakpoints, filters)

    @tool("stop", stops)
    async def clear_breakpoints() -> dict:
        """Clear all of this server's breakpoints and exception breakpoints"""
        return await unlocked(debug_tools.clear_breakpoints)

    @tool("read", observes)
    async def get_frame_variables(
        frame: Annotated[
            Optional[int],
            Field(description="The frame (from get_execution_state's frames: 0 is the outermost, -1 the innermost)"),
        ] = None,
        path: Annotated[
            str,
            Field(
                description='"locals" (default), "globals" (a user module\'s), "" for the scopes, or an expandable '
                "variable's path for its items or attributes"
            ),
        ] = "locals",
    ) -> dict:
        """The variables of a frame of the paused procedure (the innermost by default): name, type, value (repr,
        truncated), and for the expandable ones a path to expand"""
        return await unlocked(debug_tools.get_frame_variables, frame, path)

    # --- Help

    @mcp.resource("pyri://help", name="pyri-help", title="Working with PyRI", mime_type="text/markdown")
    def pyri_help() -> str:
        """How PyRI works and how to use these tools: procedures, the main program, globals, tags, bundles,
        configurations, devices, units and safety"""
        return HELP

    # --- Resources: procedures and globals, to read and to subscribe to

    async def resource(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except PyriError as e:
            raise ResourceError(str(e)) from e

    def procedure_source(name: str, blockly: bool) -> str:
        from .blockly import find_stored, tree_text

        value, info = find_stored(store, name)
        if info is None:
            raise ResourceError(f"There is no procedure named {name}")
        is_blockly = "procedure:blockly" in info.tags
        if is_blockly != blockly:
            other = f"pyri://procedures/{name}." + ("blockly.yaml" if is_blockly else "py")
            raise ResourceError(f"{name} is a {'Blockly' if is_blockly else 'PyRI'} procedure: read {other}")
        if blockly:
            try:
                import json

                return tree_text(json.loads(value))
            except Exception as e:
                raise ResourceError(f"{name} isn't a Blockly document this server can read: {e}") from e
        return value

    @mcp.resource("pyri://procedures/{name}.py", name="procedure", title="PyRI procedure", mime_type="text/x-python")
    async def procedure_resource(name: str) -> str:
        """A PyRI procedure's source, as it is stored. Edit it with read_procedure and write_procedure"""
        return await resource(procedure_source, name, False)

    @mcp.resource(
        "pyri://procedures/{name}.blockly.yaml",
        name="blockly-procedure",
        title="Blockly procedure",
        mime_type="application/yaml",
    )
    async def blockly_resource(name: str) -> str:
        """A Blockly procedure, as the YAML tree read_procedure checks out"""
        return await resource(procedure_source, name, True)

    @mcp.resource("pyri://globals/{name}.json", name="global", title="Global variable", mime_type="application/json")
    async def global_resource(name: str) -> str:
        """A global variable's value (in the current configuration) and info, as get_global returns them"""
        import json

        return json.dumps(await resource(system_tools.get_global, name, None, MAX_VALUE_CHARS), indent=2)

    if watcher is not None:
        from mcp import types as mcp_types

        async def on_subscribe(ctx, params):
            watcher.subscribe(ctx.session, str(params.uri))
            return mcp_types.EmptyResult()

        async def on_unsubscribe(ctx, params):
            watcher.unsubscribe(ctx.session, str(params.uri))
            return mcp_types.EmptyResult()

        mcp._lowlevel_server.add_request_handler("resources/subscribe", mcp_types.SubscribeRequestParams, on_subscribe)
        mcp._lowlevel_server.add_request_handler(
            "resources/unsubscribe", mcp_types.UnsubscribeRequestParams, on_unsubscribe
        )

    @mcp.prompt(name="pyri", title="Work with PyRI")
    def pyri_prompt(task: Annotated[str, Field(description="What to do in PyRI")] = "") -> str:
        """Start working with the PyRI system: how it works, the safety rules and the workflow"""
        return prompt_text(task)

    return mcp
