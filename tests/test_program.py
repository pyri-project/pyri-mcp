import json
from pathlib import Path

import pytest
from mcp import Client

from pyri.client.program import (
    ProgramError,
    file_to_program,
    parse_program_file,
    program_to_file,
    same_program,
)
from pyri.mcp.output import OutputBuffer
from pyri.mcp.server import create_server

PROGRAM_FILE = """\
steps:
  - name: pick
    procedure: pick_part
    args: ["part1", "1"]
    next:
      - {result: DEFAULT, op: next}
      - {result: failed, op: jump, target: retry}
  - name: retry
    procedure: cell.reset
    next:
      - {result: DEFAULT, op: jump, target: pick}
      - {result: ERROR, op: error}
  - name: done
    procedure: hello
"""


def _result(r):
    assert not r.is_error, r.content
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get("result", sc)
    return json.loads(r.content[0].text)


def _error(r):
    assert r.is_error, r.content
    return r.content[0].text


# --- The file


def test_parse_and_round_trip():
    p = file_to_program(PROGRAM_FILE, None)
    assert [s["name"] for s in p["steps"]] == ["pick", "retry", "done"]
    assert p["steps"][0]["args"] == ["part1", "1"]
    pick, retry, done = p["steps"]
    assert pick["next"][1] == {"result": "failed", "op": "jump", "target_id": retry["id"]}
    assert retry["next"][0]["target_id"] == pick["id"]
    assert done["next"] == []

    text = program_to_file(p)
    # "1" stays a string
    assert "'1'" in text or '"1"' in text
    assert "{result: failed, op: jump, target: retry}" in text
    assert same_program(p, text)
    assert same_program(p, PROGRAM_FILE)
    assert not same_program(p, PROGRAM_FILE.replace("pick_part", "place_part"))


def test_ids_kept_by_name():
    stored = file_to_program(PROGRAM_FILE, None)
    ids = {s["name"]: s["id"] for s in stored["steps"]}
    stored["steps"][0]["extended"] = {"x": 1}
    edited = PROGRAM_FILE.replace("  - name: done\n", "  - name: new_step\n    procedure: hello\n  - name: done\n")
    p = file_to_program(edited, stored)
    by_name = {s["name"]: s for s in p["steps"]}
    for n in ("pick", "retry", "done"):
        assert by_name[n]["id"] == ids[n]
    assert by_name["new_step"]["id"] not in ids.values()
    assert by_name["pick"]["extended"] == {"x": 1}


def test_args_numbers_become_strings():
    p = file_to_program("steps:\n  - name: a\n    procedure: hello\n    args: [1, 2.5, true]\n", None)
    assert p["steps"][0]["args"] == ["1", "2.5", "true"]


def test_empty_program():
    assert parse_program_file(program_to_file(None)) == []
    assert same_program({"name": "main", "steps": []}, program_to_file(None))


@pytest.mark.parametrize(
    "text, message",
    [
        ("steps:\n  - name: a\n    procedure: hello\n  - name: a\n    procedure: hello\n", "already a step named a"),
        (
            "steps:\n  - name: a\n    procedure: hello\n    next: [{result: DEFAULT, op: jump, target: b}]\n",
            "not a step",
        ),
        ("steps:\n  - name: a\n    procedure: hello\n    next: [{result: DEFAULT, op: goto}]\n", "invalid op"),
        ("steps:\n  - name: a\n    procedure: hello\n    next: [{result: X, op: next, target: a}]\n", "only for op"),
        ("steps:\n  - name: a\n    procedure: hello\n    next: [{result: DEFAULT, op: jump}]\n", "needs a target"),
        ("steps:\n  - name: 1a\n    procedure: hello\n", "invalid step name"),
        ("steps:\n  - name: a\n    procedure: 'bad name'\n", "invalid procedure name"),
        ("steps:\n  - name: a\n    procedure: hello\n    color: red\n", "unknown keys"),
        (
            "steps:\n  - name: a\n    procedure: hello\n    next: [{result: D, op: next}, {result: d, op: stop}]\n",
            "two",
        ),
        ("steps:\n  - name: a\n  procedure: [\n", "line"),
        ("program: []\n", "unknown keys"),
    ],
)
def test_invalid_files(text, message):
    with pytest.raises(ProgramError, match=message):
        parse_program_file(text)


# --- The tools


@pytest.fixture
def server(store, sandbox, program_master, tmp_path):
    return create_server(store, tmp_path / "checkout", sandbox, program_master)


async def test_create_edit_and_reload(server, store, program_master):
    async with Client(server) as client:
        r = _result(await client.call_tool("read_program", {}))
        assert r["new"] and Path(r["path"]).as_posix().endswith("programs/main.yaml")
        with open(r["path"], "w") as f:
            f.write(PROGRAM_FILE)
        w = _result(await client.call_tool("write_program", {}))
        assert w["result"] == "created"
        assert w["reloaded"] is True
        # pick_part doesn't exist; cell.reset is a module procedure only if the module has it
        assert any("pick_part" in x for x in w["warnings"])
        value, info = store.vars[("program", "main")]
        assert info.tags == ["system:program"]
        ids = {s["name"]: s["id"] for s in value["steps"]}

        with open(r["path"]) as f:
            text = f.read()
        with open(r["path"], "w") as f:
            f.write(text.replace("pick_part", "hello"))
        w = _result(await client.call_tool("write_program", {}))
        assert w["result"] == "written" and "warnings" not in w or all("pick_part" not in x for x in w["warnings"])
        value, _ = store.vars[("program", "main")]
        assert {s["name"]: s["id"] for s in value["steps"]} == ids
        assert ("reload_program",) in program_master.calls

        assert _result(await client.call_tool("write_program", {}))["result"] == "unchanged"
        assert _result(await client.call_tool("release_program", {}))["released"]


async def test_conflict(server, store, program_master):
    program_master.write_program("main", file_to_program(PROGRAM_FILE, None), True)
    async with Client(server) as client:
        r = _result(await client.call_tool("read_program", {}))
        assert r["steps"] == 3
        # Someone saves the program in the WebUI
        value, _ = store.vars[("program", "main")]
        value["steps"].pop()
        program_master.write_program("main", value, False)
        with open(r["path"], "a") as f:
            f.write("  - name: extra\n    procedure: hello\n")
        assert "changed in PyRI" in _error(await client.call_tool("write_program", {}))
        assert _result(await client.call_tool("write_program", {"force": True}))["result"] == "written"


async def test_write_while_running(server, store, program_master):
    program_master.write_program("main", file_to_program(PROGRAM_FILE, None), True)
    async with Client(server) as client:
        r = _result(await client.call_tool("read_program", {}))
        with open(r["path"], "a") as f:
            f.write("  - name: extra\n    procedure: hello\n")
        program_master.flags = ["ready", "running"]
        assert "running" in _error(await client.call_tool("write_program", {}))
        w = _result(await client.call_tool("write_program", {"while_running": True}))
        assert w["result"] == "written" and w["reloaded"] is False
        assert ("reload_program",) not in program_master.calls


async def test_invalid_file_is_refused(server, store):
    async with Client(server) as client:
        r = _result(await client.call_tool("read_program", {}))
        with open(r["path"], "w") as f:
            f.write("steps:\n  - name: a\n    procedure: hello\n    next: [{result: DEFAULT, op: jump, target: b}]\n")
        assert "jump target b" in _error(await client.call_tool("write_program", {}))
        assert ("program", "main") not in store.vars


async def test_controls(server, store, program_master, sandbox):
    program_master.write_program("main", file_to_program(PROGRAM_FILE, None), True)
    async with Client(server) as client:
        s = _result(await client.call_tool("get_program_state", {}))
        assert s["steps"] == ["pick", "retry", "done"] and not s["running"]
        s = _result(await client.call_tool("set_step_pointer", {"step": "retry"}))
        assert s["current_step"] == "retry"
        s = _result(await client.call_tool("run_program", {}))
        assert s["running"]
        assert getattr(sandbox, "output_started", False)
        s = _result(await client.call_tool("stop_program", {}))
        assert not s["running"]
        _result(await client.call_tool("pause_program", {}))
        _result(await client.call_tool("step_program", {}))
        _result(await client.call_tool("clear_program_errors", {}))
        _result(await client.call_tool("clear_step_pointer", {}))
        assert [c[0] for c in program_master.calls if c[0] != "write"] == [
            "setf_step_pointer_by_name",
            "run",
            "stop",
            "pause",
            "step_one",
            "clear_errors",
            "clear_step_pointer",
        ]


async def test_state_without_program(server):
    async with Client(server) as client:
        s = _result(await client.call_tool("get_program_state", {}))
        assert s["steps"] is None and "no main program" in s["message"]


async def test_program_master_unreachable(server, program_master):
    program_master.available = False
    async with Client(server) as client:
        assert "program master" in _error(await client.call_tool("get_program_state", {}))
        r = _result(await client.call_tool("read_program", {}))
        with open(r["path"], "w") as f:
            f.write("steps:\n  - name: a\n    procedure: hello\n")
        w = _result(await client.call_tool("write_program", {}))
        assert w["result"] == "created" and w["reloaded"] is False and "program master" in w["reload_error"]


# --- Stop all, output and the flags


async def test_stop_all(server, sandbox):
    async with Client(server) as client:
        assert _result(await client.call_tool("stop_all", {}))["stopped"]
        assert sandbox.stopped == 1


def _entry(n, run, text, type="output"):
    return {
        "output_number": n,
        "type": type,
        "time": "",
        "procedure": "p",
        "run_number": run,
        "text": text,
        "call_path": [],
    }


async def test_get_output(server, sandbox):
    sandbox.output.add([_entry(1, 1, "a"), _entry(2, 2, "b"), _entry(3, 0, "status"), _entry(4, 2, "c")])
    async with Client(server) as client:
        r = _result(await client.call_tool("get_output", {"max_entries": 3}))
        assert [e["text"] for e in r["entries"]] == ["a", "b", "status"] and r["more"]
        r = _result(await client.call_tool("get_output", {}))
        assert [e["text"] for e in r["entries"]] == ["c"] and not r["more"]
        assert _result(await client.call_tool("get_output", {}))["entries"] == []
        r = _result(await client.call_tool("get_output", {"since_run": 2}))
        assert [e["text"] for e in r["entries"]] == ["b", "status", "c"]


def test_output_buffer_drops_old_entries():
    b = OutputBuffer(lambda: None)
    b.MAX_ENTRIES = 3
    b.add([_entry(i, 1, str(i)) for i in range(5)])
    r = b.read()
    assert r["dropped"] == 2 and [e["text"] for e in r["entries"]] == ["2", "3", "4"]


ALWAYS = {
    "git_status",
    "get_git_settings",
    "git_history",
    "list_procedures",
    "blockly_python",
    "blockly_block_catalog",
    "list_globals",
    "list_sandbox_functions",
    "list_user_modules",
    "read_procedure",
    "release_procedure",
    "read_user_module",
    "release_user_module",
    "read_program",
    "release_program",
    "get_program_state",
    "get_output",
    "stop_all",
    "stop_program",
    "pause_program",
    "get_global",
    "list_bundles",
    "get_bundle",
    "list_tags",
    "list_configurations",
    "list_devices",
    "get_device_info",
    "find_devices",
    "check_service_url",
    "get_execution_state",
    "get_frame_variables",
    "debug_pause",
    "clear_breakpoints",
    "list_plugin_tools",
    "plugin_read",
    "plugin_action",
    "get_plugin_action",
}
RUN = {
    "run_procedure",
    "run_program",
    "step_program",
    "debug_procedure",
    "debug_continue",
    "debug_step",
    "set_breakpoints",
    "set_exception_breakpoints",
}


async def test_read_only(store, sandbox, program_master, tmp_path):
    server = create_server(store, tmp_path / "c", sandbox, program_master, read_only=True)
    async with Client(server) as client:
        assert {t.name for t in (await client.list_tools()).tools} == ALWAYS
    server = create_server(store, tmp_path / "c", sandbox, program_master, read_only=True, allow_run=True)
    async with Client(server) as client:
        assert {t.name for t in (await client.list_tools()).tools} == ALWAYS | RUN


async def test_all_tools(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert ALWAYS | RUN < set(tools)
        assert "write_program" in tools and "set_step_pointer" in tools
        for name in RUN - {"set_breakpoints", "set_exception_breakpoints"} | {"write_program"}:
            assert tools[name].annotations.destructive_hint is True
        for name in ("stop_all", "stop_program", "pause_program"):
            assert tools[name].annotations.destructive_hint is False
            assert tools[name].annotations.idempotent_hint is True
        for name in ("get_program_state", "get_output"):
            assert tools[name].annotations.read_only_hint is True
