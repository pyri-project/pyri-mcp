# pyri-mcp

An [MCP](https://modelcontextprotocol.io) server for [PyRI](http://pyri.tech). It lets Claude Code, and other MCP clients, work with
a running PyRI system.

It can:

* list procedures, user modules, globals, bundles, tags, configurations, devices and sandbox functions;
* check out a PyRI (Python) procedure, a user module or the main program to a file, so that Claude edits it with its
  normal file tools;
* write the file back to PyRI, refusing if it changed in PyRI since it was checked out, and report the sandbox's
  diagnostics (a user module that fails to load shows its traceback, with the source, line and column);
* create, copy, rename and delete procedures and user modules;
* run a procedure (stored, or a user module procedure) and return what it printed, its result code, and the
  traceback if it failed;
* run, step, pause and stop the main program (the system's state machine), and follow it with its state and the
  sandbox's output;
* read and set global variables, and change their tags;
* stop everything (`stop_all`).

## Install

```
pip install pyri-mcp
```

pyri-mcp is a Robot Raconteur client of the PyRI services. Install it where Claude Code runs; the PyRI services can run
on another machine.

## Add it to Claude Code

```
claude mcp add pyri -- pyri-mcp
```

Options:

* `--device-manager-url URL`: the PyRI device manager. The default is
  `rr+tcp://localhost:59902?service=device_manager`, the one `pyri-core` starts.
* `--device-manager-identifier ID`: find the device manager by discovery instead of a URL.
* `--checkout-dir DIR`: where procedures are checked out; user modules go to its `user_modules` folder and the main
  program to `programs/main.yaml`. The default is `.pyri/procedures` in the folder Claude Code starts the server in
  (the project folder), so Claude can edit them without extra permissions. Add `.pyri/` to the project's
  `.gitignore`.
* `--read-only`: only the tools that don't change PyRI (lists, reads, checkouts, the program's state, the output) and
  the ones that stop (`stop_all`, `stop_program`, `pause_program`). For reviewing a system.
* `--allow-run`: with `--read-only`, also the tools that run procedures and the main program (`run_procedure`,
  `run_program`, `step_program`).
* `--max-jog-speed`: the highest speed, in percent, at which subtools jog hardware (`robotics.jog_to_joints`,
  `robotics.jog_joint`); default 25. A faster jog is refused.

For example, for a PyRI system on another machine:

```
claude mcp add pyri -- pyri-mcp --device-manager-url "rr+tcp://robot-pc:59902?service=device_manager"
```

## Tools

| Tool | What it does |
| --- | --- |
| `list_procedures(filter?)` | The procedures: name, `uid`, kind (`pyri` or `blockly`), doc, tags, `updated_on`, `parameters`, and the local file if checked out. Without a filter, also the user module procedures (kind `module`, named `module.function`, `read_only`: they are edited as their module). |
| `list_globals(filter?, show_quiet?)` | The global variables and their bundles, as the WebUI lists them: each variable (name, `uid`, datatype, doc, tags, configuration, `updated_on`, and when known `source` and `updated_by`; no values) and each bundle (its members and keys). Quiet variables only with `show_quiet`. |
| `get_global(name, configuration?)` | A global's value as JSON, with its info. With a configuration, that configuration's value of a per-configuration global. |
| `set_global(name, value, configuration?, expected_updated_on?)` | Set a global of a simple type (string, bool, numbers, their arrays and matrices). |
| `list_bundles(device?, category?)`, `get_bundle(name, device?)` | The bundles (such as image captures and sequences) and their members. |
| `list_tags(category?)`, `update_tags(name, add?, remove?, device?)`, `define_tag(category, name, doc, param_type?)` | Tag categories and definitions; change a variable's tags; define a tag in an existing category. |
| `list_configurations()`, `set_current_configuration(name)` | The configurations (such as real and sim); switch the current one, which switches the active devices. Refused while the main program runs. |
| `git_status()`, `get_git_settings()`, `set_git_settings(remote_url?, branch?, author_name?, author_email?, token_username?, lfs?, include_timestamps?)` | Database snapshots in git, kept by the variable storage service on the PyRI computer (the WebUI's Git dialog): whether they can be used, and the remote, branch and author. The access token isn't set through this server: set it in the WebUI or with `pyri-cli db git set-token`. |
| `git_snapshot(message, push?)`, `git_history(count?)` | Commit the whole database and push it; list the snapshots, newest first. |
| `git_import(commit, select?, overwrite?, prune?, dry_run?)` | Restore entries from a snapshot. A dry run unless `dry_run` is false; nothing is stored if an entry has an error, or differs without `overwrite`. |
| `list_devices(show_quiet?)`, `get_device_info(nickname)` | The active devices with their status, and a device's info. |
| `find_devices(services?, show_quiet?, query?)` | The devices discovery finds, as the WebUI's Add Device lists them (with `services`, the raw services too), and the nicknames each is already active as. |
| `check_service_url(url)` | Connect to the service at a URL and describe it, without adding it. |
| `add_device(nickname, device? \| node + service_name? \| url?, associated_devices?, replace?)` | Add a device to the current configuration: a detected device, a detected service, or a URL. Refused while the main program runs. |
| `remove_device(nickname, force?)` | Remove a device from the current configuration. Refused while the main program runs, and for PyRI's own (quiet) services unless `force`. |
| `list_plugin_tools(plugin?, query?, full?)` | The subtools PyRI's plugins and user modules add (such as `robotics.get_robot_state`), with their kind (read, run, write or stop), where they run (`client`: in this server; `sandbox`: in the PyRI sandbox) and argument schema. The flags hide the subtools they don't allow. |
| `plugin_read(tool, arguments?, wait?)` | Run a read subtool and return its result. A sandbox subtool can't move hardware. |
| `plugin_action(tool, arguments?, wait?)` | Run a run, write or stop subtool. Run and write subtools are refused while the main program runs; stop subtools always work. A sandbox subtool still running after `wait` seconds (default 5, at most 30) returns its run number. |
| `get_plugin_action(run_number? or action_id?, wait?)` | Follow a subtool that was still running (a sandbox subtool by its run number, a jog by its action id): its result, or that it still runs. |
| `list_sandbox_functions(query?, full?)` | The functions procedures can call, with their signatures and docs, including the user modules' functions. |
| `read_procedure(name, kind?)` | Check out a procedure: a PyRI one to `<checkout-dir>/<name>.py`, a Blockly one to `<checkout-dir>/<name>.blockly.yaml` (see [Blockly procedures](#blockly-procedures)). A name that doesn't exist yet gives a new procedure of `kind` (`pyri` by default, or `blockly`). |
| `write_procedure(name, force?)` | Save the checked-out file to PyRI. Refused if the procedure changed in PyRI since the checkout, unless `force`. Returns the diagnostics about the procedure. A Blockly procedure is checked with Blockly first: problems refuse the write, warnings are returned. |
| `blockly_python(name, from_checkout?)` | The Python a Blockly procedure compiles to, with any problems. |
| `blockly_block_catalog(query?, category?, full?)` | The Blockly blocks: their type, category, fields (with dropdown values), inputs, and the sandbox function each calls. |
| `release_procedure(name, discard?)` | Delete the local file. Refused if it has changes that weren't written, unless `discard`. |
| `copy_procedure(name, new_name)` | Copy a procedure (PyRI or Blockly), with its function renamed after the copy. |
| `delete_procedure(name, discard?)` | Delete a procedure and its checkout. Warns if the main program runs it. |
| `run_procedure(name, params?, timeout?)` | Run a stored procedure, or a user module procedure (`module.function`), in the sandbox. Returns `status` (`success`, `failed` or `timeout`), `result_code`, `printed`, `run_number` (the sandbox's number for the run) and, on failure, `error` (the traceback). It is stopped after `timeout` seconds (default 60). |
| `list_user_modules(filter?)` | The user modules: name, `uid`, doc, tags, `updated_on`, their `procedures`, their `diagnostics` (why one failed to load), and the local file if checked out. |
| `read_user_module(name)` | Check out a user module to `<checkout-dir>/user_modules/<name>.py`. |
| `create_user_module(name, doc?)` | Create a user module in PyRI from a short template, and check it out. |
| `write_user_module(name, force?)` | Save the checked-out file to PyRI (it must parse). Refused if the module changed in PyRI since the checkout, unless `force`. Returns the sandbox's diagnostics for all the user modules. |
| `release_user_module(name, discard?)` | Delete the local file. Refused if it has changes that weren't written, unless `discard`. |
| `rename_user_module(name, new_name)` | Rename a user module, and its checkout. What imports or calls it isn't changed: see the returned diagnostics. |
| `delete_user_module(name, discard?)` | Delete a user module and its checkout. Refused if the checkout has changes that weren't written, unless `discard`. |
| `read_program()`, `write_program(force?, while_running?)`, `release_program(discard?)` | Check out the main program to `<checkout-dir>/programs/main.yaml`, save it (the program master reloads it; refused while it runs, unless `while_running`), release it. |
| `get_program_state()` | The main program's state: running, stepping, error, the step pointer and the step names. |
| `run_program()`, `step_program()` | Run the main program from its step pointer, or one step. They return at once. |
| `pause_program()`, `stop_program()` | Pause after the current step; stop now. |
| `clear_program_errors()`, `set_step_pointer(step)`, `clear_step_pointer()` | Clear the error state; move the step pointer. |
| `get_output(since_run?, max_entries?)` | What the sandbox printed since the previous call: procedures' output, errors with tracebacks, status lines, with their run numbers. |
| `stop_all()` | Stop every running procedure, whoever started it, and with it the main program. |
| `get_execution_state()` | Where the sandbox is: idle, running, paused or ended, the procedure and run, and its call stack (lines, or Blockly blocks by tree path). |
| `debug_procedure(name, params?, wait?)` | Run a procedure paused before its first line or block (Python 3.12+ sandboxes). |
| `debug_step(kind?, wait?)`, `debug_continue(wait?)`, `debug_pause(wait?)` | Step (over, into, out), continue or pause; each returns where it paused next, or that it ended (with its result). |
| `set_breakpoints(name, lines?, blocks?, source_type?)`, `set_exception_breakpoints(filters)`, `clear_breakpoints()` | Breakpoints at lines of a procedure or user module, or at Blockly blocks by tree path (`body[1]`); pause on uncaught or raised errors. They pause every run, the WebUI's and the main program's too. |
| `get_frame_variables(frame?, path?)` | The variables of a frame of the paused procedure, and the items or attributes of an expandable one. |

Plugins add subtools through the `pyri.plugins.tools` entry point group (see `pyri.plugins.tools` in
pyri-common), and user modules with `@tool` (see pyri-core's `doc/user_modules.md`). The server lists and runs
them through `list_plugin_tools`, `plugin_read` and `plugin_action` instead of adding them to the tool list, so the
client's tool list doesn't grow with each plugin. Their arguments are checked against a schema made from the
function's type hints (`pyri.util.tool_schema`).

- **Client subtools** run in this server. Only these need their plugin installed where pyri-mcp runs.
- **Sandbox subtools** (the user modules' and the plugins' robot motions) run in the PyRI sandbox, as a run of their
  own named `tool:<tool>`, like a procedure: with a run number and output, stopped by `stop_all` and the WebUI's stop.
  The sandbox lists them, so a user module's new subtools appear at once. Read subtools run with physical actions
  refused: a function marked `@physical_action` (such as `robot_movej`) raises.

- **Background actions**: a client subtool that moves hardware for a while, such as a jog, runs in a thread of this
  server and is followed like a sandbox run, with an action id instead of a run number. It is refused while the
  sandbox runs something; while it moves, this server refuses procedures, the main program, sandbox run subtools and
  other moves. `stop_all` stops it, and so does closing the server.

pyri-robotics gives:
- `robotics.get_robot_state` (client, read);
- `robotics.move_joints`, `robotics.move_linear` and `robotics.gripper` (sandbox, run): motions through the motion
  service, as procedures make them;
- `robotics.jog_to_joints` and `robotics.jog_joint` (client, run): jogs through the jog service, as the WebUI's jog
  panel makes them, at most at `--max-jog-speed`;
- `robotics.stop_jog` (client, stop).

pyri-vision gives `vision.view_camera` and `vision.view_image` (client, read: a camera's frame or a stored image, as an
image the client sees, scaled down to `max_size`) and `vision.capture_image` (client, write: a capture saved to a
global, with the system state). A client subtool's result can hold images (`ToolImage`): they are sent as image content
after the JSON, which has `{"image": n}` in their place.

pyri-mcp has no "hold to move" confirmation for jogs: the robot controller should have an enabling switch for jogs,
held by a person who watches the robot, as with any jog. The speed cap and stop don't replace it.

When the client cancels a call that runs or moves something (`run_procedure`, `plugin_action`, `plugin_read`,
`get_plugin_action`), the run or jog is stopped, so the robot stops.

The `pyri://help` resource and the `pyri` prompt explain PyRI to the client: procedures, the main program, globals,
tags, bundles, configurations, devices, units and the safety rules.

## Resources

| Resource | |
| --- | --- |
| `pyri://procedures/<name>.py` | A PyRI procedure's source, as stored. |
| `pyri://procedures/<name>.blockly.yaml` | A Blockly procedure, as the tree a checkout has. |
| `pyri://globals/<name>.json` | A global's value in the current configuration, and its info, as `get_global` returns them. |

A client can subscribe to them: `resources/subscribe` on the protocol versions before 2026-07-28, and
`subscriptions/listen` after. The server follows the variable storage's changes (`getf_variable_changes`) from the
first subscription, and sends an update for each resource that changed. A change of the current configuration, or
changes it missed, update every resource.

`filter` is a MongoDB-style query on each variable, evaluated by the PyRI variable storage, for example
`{"tags": "kind:joint_pose"}`, `{"name": {"$in": ["a", "b"]}}` or `{"source.name": "camera1"}`. See the variable
storage's `query_variables`.

`list_sandbox_functions`, the module procedures, the diagnostics and `run_procedure` come from the PyRI sandbox. When
the sandbox can't be reached, `list_sandbox_functions` lists the functions of the PyRI plugins installed where pyri-mcp
runs (install the same plugins as the PyRI system, for example `pyri-robotics` and `pyri-vision`, to see them), without
the user modules' functions.

## User modules

A user module is a single file of normal, unrestricted Python, stored in the PyRI variable storage (device
`user_module`). Its name is lowercase letters, digits and `_`, starting with a letter and not ending with `_`. It
uses the decorators of `pyri.user_module`:

```python
"""The user module named cell"""

from pyri.robotics.sandbox_functions import robot_movej  # the plugins' functions are imported like any Python
from pyri.user_module import procedure, sandbox_function
from pyri_user_modules import cell_config  # another user module


@sandbox_function
def slot_joints(slot):
    """Procedures call this like a plugin's sandbox function: slot_joints(2)"""
    return cell_config.SLOTS[slot]


@procedure
def goto_slot(slot: int):
    """A procedure named cell.goto_slot: run_procedure("cell.goto_slot", [2]), or cell.goto_slot(2) in a procedure"""
    robot_movej(slot_joints(slot), 100, True)
```

`write_user_module` only checks that the file parses: the sandbox loads the module, and its diagnostics, returned by
the write, say if it failed (with the traceback) or if one of its names conflicts with another function or procedure.

## Workflow

1. `read_procedure("my_proc")` checks it out and returns the file's path.
2. Claude edits the file.
3. `write_procedure("my_proc")` saves it. The source must parse and define `def my_proc(...)`.
4. `run_procedure("my_proc")` runs it, to check it.
5. `release_procedure("my_proc")` deletes the local copy.

User modules are the same, with `read_user_module`, `write_user_module` and `release_user_module` (and
`create_user_module` for a new one).

The variable storage has no locks: a checkout doesn't stop others from editing the procedure in the WebUI. The write
checks that the procedure hasn't changed since the checkout (its `updated_on`), so a newer edit isn't overwritten
silently. The checkout also keeps the procedure's `uid`, which stays the same when it is renamed: if the procedure was
renamed in PyRI since the checkout, the write says its new name, and if it was deleted and created again, the write
says so, instead of treating it as the same procedure.

## Blockly procedures

A Blockly procedure is checked out as a tree in YAML, not as Blockly's JSON:

```yaml
procedure: blink
params: [count]
body:
  - controls_repeat_ext:
      TIMES: {variables_get: {VAR: count}}
      DO:
        - text_print: {TEXT: {text: {TEXT: 'on'}}}
        - time_wait: {SECONDS: {math_number: {NUM: 0.5}}}
  - proc_result_set: {VALUE: {text: {TEXT: DONE}}}
```

A block is `{type: {...}}`: a field is a scalar, a value input is a block, a statement input is a list of blocks, and a
variable field is the variable's name. `controls_if` has `branches: [{if: block, do: [blocks]}]` and `else: [blocks]`;
`lists_create_with` and `text_join` have `items: [blocks]`; `comment:` is a block's comment. The write turns it back
into Blockly JSON, keeping the ids and positions of the blocks that stayed in place, so the WebUI's layout survives,
and checks it with Blockly in the sandbox: an unknown block, field or input, a dropdown value that doesn't exist, or a
block in the wrong kind of input refuses the write, and each problem names its place in the tree (`body[1].DO[0]
.text_print`). `blockly_block_catalog` says what the blocks are, and `blockly_python` shows the Python the procedure
runs as.

## The main program

The main program is the state machine the PyRI program master runs (the WebUI's Program page). `read_program` checks
it out as YAML, with no UUIDs: steps are named, and a jump names its target step.

```yaml
steps:
  - name: pick
    procedure: pick_part
    args: [part1]
    next:
      - {result: DEFAULT, op: next}
      - {result: failed, op: jump, target: retry}
  - name: retry
    procedure: reset_gripper
    next:
      - {result: DEFAULT, op: jump, target: pick}
```

Each step runs a procedure with its args (strings). Its result picks the next rule: `next`, `jump` (with `target`),
`stop` or `error`; a result with no rule takes the `DEFAULT` rule, or goes on to the next step. When the file is
written, a step keeps its identity (its UUID in PyRI) by its name, so the step pointer stays on it. The write checks
that step names are unique and that jump targets exist, and warns about procedures that don't exist.

`run_program` returns at once: the program runs until a step stops it, an error, or `stop_program`. Follow it with
`get_program_state` and `get_output`.

## Safety

`run_procedure`, `run_program` and `step_program` can move the robot. Claude Code asks before each call of a tool
unless it is allowed. You can allow these for a session, or in the project's settings, so that Claude runs and tests
procedures without asking: **this lets Claude move the hardware without asking you**. Do it only with a simulated
robot (a `sim` configuration), never with a real one.

Never allow `set_current_configuration` without asking: it switches the active devices, for example from the
simulator to the real robot. Nor `git_import` (it replaces stored procedures and globals) or `set_git_settings` (the
remote receives the whole database).

`stop_all` is always available (also with `--read-only`): it stops every running procedure, and with them the main
program, and the jogs this server started. A procedure is stopped when it calls a sandbox function: a loop that calls none can't be stopped, so make
loops call one, such as `time_wait`.

For a review of a system without changing it, start the server with `--read-only` (and `--allow-run` if Claude may
run procedures).
