# Plan: the PyRI MCP server

Status: the minimal version (phase 0) is done (pyri-mcp#1). Everything after phase 0 is planned, not built.

## Goal

Claude Code, and any other MCP client, can work with a running PyRI system:

- read and edit procedures (Python and Blockly) and globals;
- run procedures and see their output;
- inspect devices;
- stop everything.

The tools are the operations a PyRI user thinks in, not raw Robot Raconteur calls.

## Decisions

- **Repository:** pyri-mcp has its own repository (pyri-project/pyri-mcp). It is not a primary repository: it isn't in
  `pyri.repos`, and the PyRI CI doesn't check it out. pyri-integration-tests runs `tests/test_mcp.py` when
  `../pyri-mcp` is in the workspace, and skips it otherwise.
- **Procedures are checked out to files.** Claude edits them with its own file tools (Read, Edit), which give exact
  replacements, diagnostics and diffs. The server moves text between the variable storage and the files and checks for
  conflicts. This replaces the `edit_procedure(name, old, new)` and `write_procedure(name, source)` tools of the first
  design. It needs the server and the client on the same machine, which stdio gives.
- **Blockly:** Python procedures first. Blockly comes in phase 2, in the hierarchical form below.
- **Run approval:** `run_procedure` may be allowed for a whole session. The README says how, warns that this lets
  Claude move hardware without asking, and recommends it only with the `sim` configuration.
- **Flags:** `--read-only` and `--allow-run` (phase 1).
- **Targets PyRI 0.5:** nicknames, structured tags, server-side queries, `add_variable3`, bundles, configurations
  (pyri-core `pyri-variable-storage/PLAN_0.5.md`).

## Architecture

- **Package:** `pyri-mcp`, Python, using the official `mcp` SDK (2.x: `MCPServer`, formerly FastMCP). It is a Robot
  Raconteur client of the pyri-core services: variable storage, sandbox, devices states, device manager and program
  master. The robot can be on another machine.
- **Connection:** through the device manager (`--device-manager-url`, default
  `rr+tcp://localhost:59902?service=device_manager`, or `--device-manager-identifier` for discovery), with
  `DeviceManagerClient` from pyri-common. It connects on first use, so the server starts while PyRI is down, and the
  subscriptions reconnect when the services restart. Blocking calls run in a thread.
- **Transport:** stdio, launched by `claude mcp add pyri -- pyri-mcp ...` or a project `.mcp.json`. Streamable HTTP
  could come later (phase 4); it would need another way to edit procedures than local files.
- **stdout:** Robot Raconteur and the PyRI libraries print to stdout, which would corrupt the MCP messages. The server
  keeps a private copy of stdout for MCP and sends everything else to stderr (`__main__._protect_stdout`).
- **Shared parts:**
  - variable storage: `query_variables_info`, `getf_variable`, `getf_variable_changes`, `add_variable3` with
    `new_variable_definition` (pyri-common `pyri.util.variable_storage`);
  - tags: `pyri.util.variable_tags`;
  - bundles: `build_entries` in pyri-webui-browser's `variable_rows.py`. It has no browser dependencies; move it to
    pyri-common before pyri-mcp uses it, and leave a re-export in pyri-webui-browser;
  - the Blockly converters (phase 2), in pyri-common, so that the VS Code extension and the 0.5.x snapshots can use
    them too.

## Checkouts

- A checkout is `<checkout-dir>/<name>.py` plus an entry in `<checkout-dir>/.pyri-mcp.json`: the procedure's
  `updated_on` when it was read or last written, and a hash of that text. The index survives restarts.
- `--checkout-dir` defaults to `.pyri/procedures` in the server's working folder (the project folder, for Claude Code),
  so that Claude edits without extra permissions. Projects add `.pyri/` to `.gitignore`.
- `updated_on` is compared as ISO 8601 text with nanoseconds. The variable storage makes it strictly increase, so any
  change moves it.
- There is no compare-and-set in the variable storage, so a write that races another write in the short window
  between the check and the write can still replace it. A later pyri-core change could add an expected `updated_on` to
  `setf_variable_value`.
- Files are read with universal newlines, so procedures are stored with `\n` even when an editor saves `\r\n`.
- Phase 2 adds Blockly checkouts as `<name>.blockly.yaml`, the same layout as the 0.5.x snapshots.

## Tools

### Phase 0 (done)

| Tool | Behavior |
| --- | --- |
| `list_procedures(filter?)` | `query_variables_info`, AND-ed with `{"device": "procedure", "tags": {"$in": ["procedure:pyri", "procedure:blockly"]}}`. Name, kind, doc, tags, `updated_on`, and the checkout state. |
| `list_globals(filter?)` | `query_variables_info` on `device: globals`. Name, datatype, doc, tags, `per_configuration`, `configuration`, `updated_on`; no values. |
| `list_sandbox_functions(query?, full?)` | `get_all_plugin_sandbox_functions()` with `inspect.signature` and the docstring. Only the plugins installed where pyri-mcp runs. |
| `read_procedure(name, overwrite_local?)` | Check out to a file. A new name starts a new procedure. Refuses Blockly, and refuses to overwrite unwritten local changes. |
| `write_procedure(name, force?)` | `ast.parse` and a top-level `def <name>`, then `add_variable3` (tag `procedure:pyri`, persistence `const`, doc "User defined procedure", as the WebUI does) or `setf_variable_value`. Refused when `updated_on` changed since the checkout, unless `force`. |
| `release_procedure(name, discard?)` | Delete the local file. Refuses unwritten changes, unless `discard`. Doesn't change PyRI. |

### Phase 1: run, globals, devices, help, flags

**Running** (moves hardware; see Safety):

- `run_procedure(name, timeout?)`:
  1. Open `sandbox.getf_output()` before `execute_procedure(name, [])`: the output log only shows entries added after
     the generator opens.
  2. The first `Next()` runs the procedure and returns `{printed, result_code}`. A second thread collects the output
     entries for this procedure.
  3. On error: the exception message, the error-type (4) output entries (the traceback) and the printed output.
  4. On timeout (default 60 s, `--run-timeout`): `stop_all`, and say so. "Sandbox already running a procedure" is
     passed on.
- `stop_all()`: `sandbox.stop_all()`, then `program_master.stop()`, each tried on its own. Always available, and
  documented as the first thing to do when something goes wrong.

**Procedures:** `delete_procedure(name)` and `copy_procedure(name, new_name)` (copies value, tags and doc, and renames
the top-level `def`).

**Globals:**

- `get_global(name, configuration?)`: the value as JSON, with info and `updated_on` (`getf_variable`). With a
  configuration, `getf_variable_value_for_configuration`. `VariableConfigurationValueNotFound` names the
  configurations that have a value.
- `set_global(name, value, configuration?, expected_updated_on?)`: `string`, the numeric types and their arrays (as
  the VS Code bridge's `set_global`). Other types are read-only until field access (phase 4).
- `list_globals(filter?, show_quiet?)`: grouped into bundles with `build_entries`; quiet variables only with
  `show_quiet`.

**Bundles, tags and configurations:**

- `list_bundles(device?, category?)` (`query_tag_values`; `category="image_sequence"` lists image sequences) and
  `get_bundle(name, device?)` (`getf_bundle_variables`: members and keys, sorted).
- `list_tags(category?)`: categories and definitions. `update_tags(device, name, add, remove)`
  (`update_variable_tags`, one change). `define_tag(category, name, doc, param_type)` for an existing category; new
  categories (which need a color) stay in the UI. `VariableTagNotDefined` points to `define_tag` and `list_tags`.
- `list_configurations()` and `set_current_configuration(name)`. The latter switches the active devices (for example
  real to sim), so it is destructive, and it is refused while a program runs.

**Devices:**

- `list_devices()`: `devices_states.PeekInValue()[0]`; nickname, device, status (the first of ready, error, connected,
  else disconnected, as the WebUI) and display flags.
- `get_device_info(nickname)`: `getf_device_info`, `getf_standard_device_info`, `getf_extended_device_info`.

**Help:** a `pyri://help` resource and a `pyri` prompt: what PyRI is, procedures and globals, tags, bundles and quiet
variables, configurations, units (radians and meters), the safety rules, and the workflow (read, edit, write, run).

**Flags:** `--read-only` registers only the read-only tools and `stop_all`; `--allow-run` adds `run_procedure`.

### Phase 2: Blockly

- Checkouts of Blockly procedures as `<name>.blockly.yaml` in the hierarchical form; writes accept YAML or JSON.
- `blockly_python(name)`: the Python the sandbox would run, read-only, so Claude can see what the blocks mean.
- `blockly_block_catalog(query?)`: for each block, its docstring, fields (types, dropdown options), inputs (statement or
  value) and the sandbox function it calls.

### Phase 3: resources

- `pyri://procedures/<name>.py`, `pyri://procedures/<name>.blockly.yaml` and `pyri://globals/<name>.json`.
- Subscriptions backed by `getf_variable_changes` (start the generator, then read with `getf_variable`;
  `complete=false` means reload everything). Configuration changes notify the per-configuration globals.

### Phase 4: extras

- Field access, once the variable storage has it (0.5.x): `get_global_field` / `set_global_field` with subpaths such
  as `pose.position.x`.
- Snapshot tools, once `pyri-variable-snapshots` exists (0.5.x).
- Streamable HTTP served by the pyri-core launcher.
- Optionally a YAML view of Blockly procedures in VS Code.

## Blockly procedures in hierarchical form

- **Structure:** statement chains become lists. Each block is `{block_type: {FIELD: value, INPUT: block,
  STATEMENT_INPUT: [blocks]}}`.
- **Noise removed:** variables are referenced by name, and any block may have a `comment:` key. No ids, positions or
  variable tables.
- **Mutators:** `controls_if` (if, elif and else branches), `lists_create_with` and the procedure definition. Their
  `extraState` comes from the list structure.
- **Converters:** Blockly JSON to the hierarchical form and back, in pyri-common. Blockly JSON stays the stored form,
  so the WebUI is unchanged. Ids are regenerated, and the top block keeps its position.
- **Validation:** the JSON is loaded into a headless Blockly workspace in the sandbox's QuickJS context
  (`BlocklyCompiler` in pyri-sandbox) and compiled to Python. Errors are precise: unknown block or field, bad dropdown
  value, a statement where a value is needed, a literal required in a field. pyri-mcp would depend on pyri-sandbox for
  this, or the sandbox could offer it as a service function.
- **Evidence it fits:** the 43 PyRI blocks are all declarative sandbox-function calls, and the standard toolbox is
  small (no while, no list indexing, no user functions).
- **Later option:** a compact Python-subset syntax on top, only if this turns out too verbose.

## Safety

- **Annotations:** reads are read-only. `write_procedure`, `delete_procedure`, `set_global`, `update_tags`,
  `set_current_configuration` and `run_procedure` are destructive. `stop_all` is not destructive and is idempotent.
- **Approval:** nothing that moves hardware is approved automatically by default. Session approval of `run_procedure`
  is documented, with a warning. `set_current_configuration` is never in a suggested allow list.
- **Read-only review:** `--read-only`, optionally with `--allow-run`.
- **Bounded runs:** the timeout on `run_procedure` calls `stop_all` when it runs out.

## Errors

- Robot Raconteur and sandbox exceptions become MCP tool errors with clear messages: `VariableNotFound`,
  `VariableTagNotDefined` and `VariableConfigurationValueNotFound` by name, the traceback for procedure failures, the
  line for syntax errors, and the line and field for Blockly errors.
- A conflict error when `updated_on` doesn't match. It names both times and says how to merge or force.
- "Not reachable" names the device manager the server tried.

## Testing

- **Unit:** a fake variable storage, and the in-process MCP client (`mcp.Client(server)`). Open the client inside each
  test: an async pytest fixture enters and exits its task group in different tasks.
- **Blockly (phase 2):** round trips over existing procedures and over programs generated from the block grammar.
  Hierarchical form to JSON and back must be identical, and JSON to the hierarchical form and back must give the same
  blocks.
- **Integration** (pyri-integration-tests `tests/test_mcp.py`, podman, `--network none`): an MCP client over stdio
  against the real stack and the mini sim. Today: checkout, create, run in the sandbox, conflict, syntax error, globals
  filter. To add: `run_procedure` output and traceback, `stop_all` during a move, bundles and quiet members,
  per-configuration globals, `list_devices`, the flags, and resource notifications.
- **CI:** pre-commit and the unit tests on Linux and Windows, Python 3.11 to 3.14. pyri-common comes from pyri-core
  until 0.5 is on PyPI.

## Open questions

- Phase 2 validation: depend on pyri-sandbox for `BlocklyCompiler`, or add a sandbox service function that validates
  and compiles a Blockly procedure without running it?
- Streamable HTTP: how would a remote client edit procedures, with no shared files? Probably the `edit` and `source`
  tools of the first design, alongside the checkouts.
- Should `list_sandbox_functions` ask the services which sandbox functions exist (the WebUI server's `/config` lists
  only names), so that it matches the robot rather than the local plugins?
