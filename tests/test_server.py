import json

import pytest

from mcp import Client

from pyri.mcp.server import create_server
from pyri.mcp.store import datetime_utc_to_iso


@pytest.fixture
def server(store, tmp_path):
    """The server, for `async with Client(server) as client` in each test (an async fixture would enter and exit
    the client's task group in different tasks)"""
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
            "list_procedures",
            "list_globals",
            "list_sandbox_functions",
            "read_procedure",
            "write_procedure",
            "release_procedure",
        }
        for name in ("list_procedures", "list_globals", "list_sandbox_functions"):
            assert tools[name].annotations.read_only_hint is True
        assert tools["write_procedure"].annotations.destructive_hint is True
        assert tools["read_procedure"].annotations.destructive_hint is False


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


async def test_list_sandbox_functions(server):
    async with Client(server) as client:
        fs = _result(await client.call_tool("list_sandbox_functions", {"query": "global variable add"}))
        names = [f["name"] for f in fs]
        assert "global_variable_add" in names
        f = fs[names.index("global_variable_add")]
        assert f["signature"].startswith("global_variable_add(global_name")
        assert "doc" not in f
        full = _result(await client.call_tool("list_sandbox_functions", {"query": "global_variable_add", "full": True}))
        assert any("persistence" in f["doc"] for f in full)


def test_datetime_utc_to_iso():
    import numpy as np

    dt = np.dtype(
        [("clock_info", [("clock_type", "<i4"), ("clock_id", "u1", 16)]), ("seconds", "<i8"), ("nanoseconds", "<i4")]
    )
    t = np.zeros((1,), dtype=dt)
    t[0]["seconds"] = 1765152000
    t[0]["nanoseconds"] = 5
    assert datetime_utc_to_iso(t) == "2025-12-08T00:00:00.000000005Z"
