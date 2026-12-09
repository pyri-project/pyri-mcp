# pyri-mcp

An [MCP](https://modelcontextprotocol.io) server for [PyRI](http://pyri.tech). It lets Claude Code, and other MCP clients, work with
the procedures of a running PyRI system.

This is the first, minimal version. It can:

* list procedures, globals and sandbox functions;
* check out a PyRI (Python) procedure to a file, so that Claude edits it with its normal file tools;
* write the file back to PyRI, refusing if the procedure changed in PyRI since it was checked out;
* release the checkout.

It doesn't run procedures, and it doesn't read or edit Blockly procedures yet.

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
* `--checkout-dir DIR`: where procedures are checked out. The default is `.pyri/procedures` in the folder Claude Code
  starts the server in (the project folder), so Claude can edit them without extra permissions. Add `.pyri/` to the
  project's `.gitignore`.

For example, for a PyRI system on another machine:

```
claude mcp add pyri -- pyri-mcp --device-manager-url "rr+tcp://robot-pc:59902?service=device_manager"
```

## Tools

| Tool | What it does |
| --- | --- |
| `list_procedures(filter?)` | The procedures: name, `uid`, kind (`pyri` or `blockly`), doc, tags, `updated_on`, and the local file if checked out. |
| `list_globals(filter?)` | The global variables: name, `uid`, datatype, doc, tags, configuration, `updated_on`, and when known `source` and `updated_by`. No values. |
| `list_sandbox_functions(query?, full?)` | The functions procedures can call, with their signatures and docs. |
| `read_procedure(name)` | Check out a PyRI procedure to `<checkout-dir>/<name>.py`. A name that doesn't exist yet gives a new procedure. |
| `write_procedure(name, force?)` | Save the checked-out file to PyRI. Refused if the procedure changed in PyRI since the checkout, unless `force`. |
| `release_procedure(name, discard?)` | Delete the local file. Refused if it has changes that weren't written, unless `discard`. |

`filter` is a MongoDB-style query on each variable, evaluated by the PyRI variable storage, for example
`{"tags": "kind:joint_pose"}`, `{"name": {"$in": ["a", "b"]}}` or `{"source.name": "camera1"}`. See the variable
storage's `query_variables`.

The functions listed by `list_sandbox_functions` are the ones of the PyRI plugins installed where pyri-mcp runs. Install
the same plugins as the PyRI system (for example `pyri-robotics` and `pyri-vision`) to see all of them.

## Workflow

1. `read_procedure("my_proc")` checks it out and returns the file's path.
2. Claude edits the file.
3. `write_procedure("my_proc")` saves it. The source must parse and define `def my_proc(...)`.
4. `release_procedure("my_proc")` deletes the local copy.

The variable storage has no locks: a checkout doesn't stop others from editing the procedure in the WebUI. The write
checks that the procedure hasn't changed since the checkout (its `updated_on`), so a newer edit isn't overwritten
silently. The checkout also keeps the procedure's `uid`, which stays the same when it is renamed: if the procedure was
renamed in PyRI since the checkout, the write says its new name, and if it was deleted and created again, the write
says so, instead of treating it as the same procedure.
