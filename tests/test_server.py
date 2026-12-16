import json

import pytest

from mcp import Client

from pyri.mcp.server import create_server
from pyri.client.connection import datetime_utc_to_iso


@pytest.fixture
def server(store, sandbox, tmp_path):
    """The server, for `async with Client(server) as client` in each test (an async fixture would enter and exit
    the client's task group in different tasks)"""
    return create_server(store, tmp_path / "checkout", sandbox)


@pytest.fixture
def local_server(store, tmp_path):
    """A server without the sandbox"""
    return create_server(store, tmp_path / "checkout")


def _result(r):
    assert not r.is_error, r.content
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get("result", sc)
    return json.loads(r.content[0].text)


async def test_tools_and_annotations(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {
            "git_status",
            "get_git_settings",
            "set_git_settings",
            "git_snapshot",
            "git_history",
            "git_import",
            "list_procedures",
            "blockly_python",
            "blockly_block_catalog",
            "list_globals",
            "list_sandbox_functions",
            "read_procedure",
            "write_procedure",
            "release_procedure",
            "run_procedure",
            "list_user_modules",
            "read_user_module",
            "create_user_module",
            "write_user_module",
            "release_user_module",
            "rename_user_module",
            "delete_user_module",
            "stop_all",
            "get_output",
            "find_devices",
            "check_service_url",
            "add_device",
            "remove_device",
            "list_plugin_tools",
            "plugin_read",
            "plugin_action",
            "get_plugin_action",
            "get_execution_state",
            "debug_procedure",
            "debug_continue",
            "debug_step",
            "debug_pause",
            "set_breakpoints",
            "set_exception_breakpoints",
            "clear_breakpoints",
            "get_frame_variables",
            "read_program",
            "write_program",
            "release_program",
            "get_program_state",
            "run_program",
            "step_program",
            "pause_program",
            "stop_program",
            "clear_program_errors",
            "set_step_pointer",
            "clear_step_pointer",
            "get_global",
            "set_global",
            "list_bundles",
            "get_bundle",
            "list_tags",
            "update_tags",
            "define_tag",
            "list_configurations",
            "set_current_configuration",
            "list_devices",
            "get_device_info",
            "delete_procedure",
            "copy_procedure",
        }
        for name in ("list_procedures", "list_globals", "list_sandbox_functions", "list_user_modules"):
            assert tools[name].annotations.read_only_hint is True
        for name in ("write_procedure", "write_user_module", "rename_user_module", "delete_user_module"):
            assert tools[name].annotations.destructive_hint is True
        for name in ("read_procedure", "read_user_module"):
            assert tools[name].annotations.destructive_hint is False
        assert tools["run_procedure"].annotations.open_world_hint is True


async def test_round_trip(server, store):
    async with Client(server) as client:
        r = _result(await client.call_tool("read_procedure", {"name": "hello"}))
        with open(r["path"], "w") as f:
            f.write("def hello():\n    print(42)\n")
        assert _result(await client.call_tool("write_procedure", {"name": "hello"}))["result"] == "written"
        assert store.vars[("procedure", "hello")][0] == "def hello():\n    print(42)\n"
        assert _result(await client.call_tool("release_procedure", {"name": "hello"}))["released"]


async def test_errors_are_tool_errors(server):
    async with Client(server) as client:
        r = await client.call_tool("read_procedure", {"name": "blocks"})
        assert r.is_error
        assert "Blockly" in r.content[0].text


async def test_filter(server):
    async with Client(server) as client:
        gs = _result(await client.call_tool("list_globals", {"filter": {"tags": "kind:joint_pose"}}))
        assert [g["name"] for g in gs] == ["pose1"]


async def test_list_sandbox_functions_local(local_server):
    async with Client(local_server) as client:
        fs = _result(await client.call_tool("list_sandbox_functions", {"query": "global variable add"}))
        names = [f["name"] for f in fs]
        assert "global_variable_add" in names
        f = fs[names.index("global_variable_add")]
        assert f["signature"].startswith("global_variable_add(global_name")
        assert "doc" not in f
        full = _result(await client.call_tool("list_sandbox_functions", {"query": "global_variable_add", "full": True}))
        assert any("persistence" in f["doc"] for f in full)


async def test_list_sandbox_functions_from_sandbox(server, sandbox):
    async with Client(server) as client:
        fs = _result(await client.call_tool("list_sandbox_functions", {"query": "helper"}))
        assert fs == [{"name": "um_helper", "signature": "um_helper(x)", "summary": "A user module helper"}]
        fs = _result(await client.call_tool("list_sandbox_functions", {"query": "um_move"}))
        assert fs == [{"name": "um_move", "signature": "um_move()", "summary": "Move it", "physical": True}]
        # Without the sandbox: the local plugins
        sandbox.available = False
        fs = _result(await client.call_tool("list_sandbox_functions", {"query": "helper"}))
        assert "um_helper" not in [f["name"] for f in fs]
        assert "global_variable_add" in [
            f["name"] for f in _result(await client.call_tool("list_sandbox_functions", {}))
        ]


async def test_run_procedure(server, sandbox):
    async with Client(server) as client:
        r = _result(await client.call_tool("run_procedure", {"name": "cell.go", "params": [3, 1.5, True, "x"]}))
        assert r["status"] == "success"
        assert r["printed"] == ["ran"]
        assert sandbox.runs == [("cell.go", ["3", "1.5", "true", "x"])]
        assert sandbox.last_run.waits == [60.0] and r["run_number"] == 1

        _result(await client.call_tool("run_procedure", {"name": "hello", "timeout": 1e6}))
        assert sandbox.runs[-1] == ("hello", []) and sandbox.last_run.waits == [3600.0]

        r = await client.call_tool("run_procedure", {"name": "a.b.c"})
        assert r.is_error and "Invalid procedure name" in r.content[0].text

        sandbox.run_result = {"status": "failed", "value": None, "printed": [], "error": "boom"}
        r = _result(await client.call_tool("run_procedure", {"name": "hello"}))
        assert r["status"] == "failed" and r["error"] == "boom"

        # A timeout stops the run
        sandbox.block_runs = True
        r = _result(await client.call_tool("run_procedure", {"name": "hello", "timeout": 0.1}))
        assert r["status"] == "timeout" and "didn't finish in 0.1 s and was stopped" in r["error"]
        assert sandbox.last_run.aborted.is_set()
        sandbox.block_runs = False

        sandbox.available = False
        r = await client.call_tool("run_procedure", {"name": "hello"})
        assert r.is_error and "sandbox" in r.content[0].text


async def test_run_procedure_without_sandbox(local_server):
    async with Client(local_server) as client:
        r = await client.call_tool("run_procedure", {"name": "hello"})
        assert r.is_error and "no connection to the PyRI sandbox" in r.content[0].text


async def test_user_module_tools(server, store):
    async with Client(server) as client:
        [m] = _result(await client.call_tool("list_user_modules", {}))
        assert m["name"] == "cell" and m["procedures"] == ["cell.go"]
        r = _result(await client.call_tool("read_user_module", {"name": "cell"}))
        with open(r["path"], "w") as f:
            f.write("BROKEN\n")
        w = _result(await client.call_tool("write_user_module", {"name": "cell"}))
        [d] = w["diagnostics"]
        assert d["text"] == 'User module "cell" failed to load:\nBROKEN' and d["line"] == 1
        assert _result(await client.call_tool("release_user_module", {"name": "cell"}))["released"]
        r = _result(await client.call_tool("create_user_module", {"name": "tools", "doc": "Tools"}))
        assert r["path"].endswith("tools.py")
        assert _result(await client.call_tool("rename_user_module", {"name": "tools", "new_name": "tools2"}))["renamed"]
        assert _result(await client.call_tool("delete_user_module", {"name": "tools2"}))["deleted"]
        assert ("user_module", "tools2") not in store.vars
        r = await client.call_tool("read_user_module", {"name": "Bad"})
        assert r.is_error and "Invalid user module name" in r.content[0].text


def test_datetime_utc_to_iso():
    import numpy as np

    dt = np.dtype(
        [("clock_info", [("clock_type", "<i4"), ("clock_id", "u1", 16)]), ("seconds", "<i8"), ("nanoseconds", "<i4")]
    )
    t = np.zeros((1,), dtype=dt)
    t[0]["seconds"] = 1765152000
    t[0]["nanoseconds"] = 5
    assert datetime_utc_to_iso(t) == "2025-12-08T00:00:00.000000005Z"


async def test_help(server):
    async with Client(server) as client:
        resources = (await client.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["pyri://help"]
        r = await client.read_resource("pyri://help")
        assert "stop_all" in r.contents[0].text and "radians" in r.contents[0].text
        p = await client.get_prompt("pyri", {"task": "add a step"})
        assert "The task: add a step" in p.messages[0].content.text
