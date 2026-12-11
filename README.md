# pyri-mcp

An [MCP](https://modelcontextprotocol.io) server for [PyRI](http://pyri.tech). It lets Claude Code, and other MCP clients, work with
the procedures of a running PyRI system.

It can:

* list procedures, user modules, globals and sandbox functions;
* check out a PyRI (Python) procedure or a user module to a file, so that Claude edits it with its normal file tools;
* write the file back to PyRI, refusing if it changed in PyRI since it was checked out, and report the sandbox's
  diagnostics (a user module that fails to load shows its traceback, with the source, line and column);
* release the checkout;
* create, rename and delete user modules;
* run a procedure (stored, or a user module procedure) and return what it printed, its result code, and the
  traceback if it failed.

It doesn't read or edit Blockly procedures yet.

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
* `--checkout-dir DIR`: where procedures are checked out; user modules go to its `user_modules` folder. The default is
  `.pyri/procedures` in the folder Claude Code starts the server in (the project folder), so Claude can edit them
  without extra permissions. Add `.pyri/` to the project's `.gitignore`.

For example, for a PyRI system on another machine:

```
claude mcp add pyri -- pyri-mcp --device-manager-url "rr+tcp://robot-pc:59902?service=device_manager"
```

## Tools

| Tool | What it does |
| --- | --- |
| `list_procedures(filter?)` | The procedures: name, `uid`, kind (`pyri` or `blockly`), doc, tags, `updated_on`, `parameters`, and the local file if checked out. Without a filter, also the user module procedures (kind `module`, named `module.function`, `read_only`: they are edited as their module). |
| `list_globals(filter?)` | The global variables: name, `uid`, datatype, doc, tags, configuration, `updated_on`, and when known `source` and `updated_by`. No values. |
| `list_sandbox_functions(query?, full?)` | The functions procedures can call, with their signatures and docs, including the user modules' functions. |
| `read_procedure(name)` | Check out a PyRI procedure to `<checkout-dir>/<name>.py`. A name that doesn't exist yet gives a new procedure. |
| `write_procedure(name, force?)` | Save the checked-out file to PyRI. Refused if the procedure changed in PyRI since the checkout, unless `force`. Returns the diagnostics about the procedure. |
| `release_procedure(name, discard?)` | Delete the local file. Refused if it has changes that weren't written, unless `discard`. |
| `run_procedure(name, params?, timeout?)` | Run a stored procedure, or a user module procedure (`module.function`), in the sandbox. Returns `status` (`success`, `failed` or `timeout`), `result_code`, `printed`, `run_number` (the sandbox's number for the run) and, on failure, `error` (the traceback). It is stopped after `timeout` seconds (default 60). |
| `list_user_modules(filter?)` | The user modules: name, `uid`, doc, tags, `updated_on`, their `procedures`, their `diagnostics` (why one failed to load), and the local file if checked out. |
| `read_user_module(name)` | Check out a user module to `<checkout-dir>/user_modules/<name>.py`. |
| `create_user_module(name, doc?)` | Create a user module in PyRI from a short template, and check it out. |
| `write_user_module(name, force?)` | Save the checked-out file to PyRI (it must parse). Refused if the module changed in PyRI since the checkout, unless `force`. Returns the sandbox's diagnostics for all the user modules. |
| `release_user_module(name, discard?)` | Delete the local file. Refused if it has changes that weren't written, unless `discard`. |
| `rename_user_module(name, new_name)` | Rename a user module, and its checkout. What imports or calls it isn't changed: see the returned diagnostics. |
| `delete_user_module(name, discard?)` | Delete a user module and its checkout. Refused if the checkout has changes that weren't written, unless `discard`. |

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
