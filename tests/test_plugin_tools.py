"""Plugin subtools: list_plugin_tools, plugin_read and plugin_action"""

import json
from typing import List, Optional

import numpy as np
import pytest
from mcp import Client

from pyri.mcp.plugin_tools import PluginTools, Subtool, SubtoolError, json_value
from pyri.mcp.server import create_server
from pyri.plugins.mcp_tools import McpTool, McpToolContext


def _result(r):
    assert not r.is_error, r.content
    return json.loads(r.content[0].text)


def _error(r):
    assert r.is_error, r.content
    return r.content[0].text


class FakeContext(McpToolContext):
    def __init__(self):
        self.devices = {"robot": {"q": np.array([0.1, 0.2])}}
        self.calls = []

    def device(self, nickname, timeout=5):
        if nickname not in self.devices:
            raise RuntimeError(f"no device {nickname}")
        return self.devices[nickname]


def get_state(ctx, robot: str = "robot") -> dict:
    """The robot's joint positions.

    More detail here."""
    return {"robot": robot, "q": ctx.device(robot)["q"], "n": np.float64(2.5)}


def jog_to(ctx, joint_position: List[float], speed: float = 10.0) -> dict:
    """Jog the robot to a joint position"""
    ctx.calls.append(("jog_to", joint_position, speed))
    return {"moved": True}


def save(ctx, name: str) -> None:
    """Save something"""
    ctx.calls.append(("save", name))


def stop(ctx) -> dict:
    """Stop jogging"""
    ctx.calls.append(("stop",))
    return {"stopped": True}


def move(joint_position: List[float], speed: Optional[float] = None) -> None:
    """Move the robot (in the sandbox)"""


TOOLS = {
    "robotics.get_state": McpTool("get_state", get_state, "read", "client"),
    "robotics.jog_to": McpTool("jog_to", jog_to, "run", "client"),
    "robotics.stop": McpTool("stop", stop, "stop", "client"),
    "robotics.move": McpTool("move", move, "run", "sandbox"),
    "vision.save": McpTool("save", save, "write", "client"),
}


def test_subtool_schema_and_bind():
    s = Subtool("robotics.jog_to", TOOLS["robotics.jog_to"])
    assert s.input_schema["required"] == ["joint_position"]
    assert s.input_schema["properties"]["joint_position"] == {"type": "array", "items": {"type": "number"}}
    assert s.input_schema["additionalProperties"] is False
    assert s.bind({"joint_position": [1, 2]}) == {"joint_position": [1.0, 2.0], "speed": 10.0}
    with pytest.raises(SubtoolError, match="joint_position: Field required"):
        s.bind({})
    with pytest.raises(SubtoolError, match="extra: Extra inputs are not permitted"):
        s.bind({"joint_position": [1], "extra": 1})
    with pytest.raises(SubtoolError, match="speed: Input should be a valid number"):
        s.bind({"joint_position": [1], "speed": "fast"})
    # A sandbox subtool has no context argument
    assert list(Subtool("robotics.move", TOOLS["robotics.move"]).input_schema["properties"]) == [
        "joint_position",
        "speed",
    ]


def test_bad_subtools_are_reported():
    def no_context() -> None:
        """x"""

    def var_args(ctx, *args):
        """x"""

    p = PluginTools(
        {
            "a.no_context": McpTool("no_context", no_context, "read", "client"),
            "a.var_args": McpTool("var_args", var_args, "read", "client"),
        },
        FakeContext(),
        {"read"},
    )
    assert p.subtools == {}
    assert "first argument must be the context" in p.errors["a.no_context"]
    with pytest.raises(SubtoolError, match="could not be loaded: .*args and"):
        p.get("a.var_args", ["read"])


def test_json_value():
    assert json_value({"a": np.array([1.0, 2.0]), "b": (np.int32(3), None)}) == {"a": [1.0, 2.0], "b": [3, None]}
    with pytest.raises(TypeError, match="object"):
        json_value(object())


@pytest.fixture
def ctx():
    return FakeContext()


def _server(store, tmp_path, ctx, **kw):
    return create_server(store, tmp_path / "c", plugin_tools=TOOLS, plugin_context=ctx, **kw)


async def test_list_plugin_tools(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        tools = _result(await client.call_tool("list_plugin_tools", {}))["tools"]
        assert [t["name"] for t in tools] == [
            "robotics.get_state",
            "robotics.jog_to",
            "robotics.move",
            "robotics.stop",
            "vision.save",
        ]
        get_state_entry = tools[0]
        assert get_state_entry["kind"] == "read" and get_state_entry["runs_in"] == "client"
        assert get_state_entry["description"].startswith("The robot's joint positions.")
        assert get_state_entry["input_schema"]["properties"] == {"robot": {"default": "robot", "type": "string"}}

        short = _result(await client.call_tool("list_plugin_tools", {"plugin": "vision", "full": False}))["tools"]
        assert short == [{"name": "vision.save", "kind": "write", "runs_in": "client", "summary": "Save something"}]
        found = _result(await client.call_tool("list_plugin_tools", {"query": "jog JOINT"}))["tools"]
        assert [t["name"] for t in found] == ["robotics.jog_to"]


async def test_plugin_read(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        r = _result(await client.call_tool("plugin_read", {"tool": "robotics.get_state"}))
        assert r == {"tool": "robotics.get_state", "result": {"robot": "robot", "q": [0.1, 0.2], "n": 2.5}}
        # The subtool's own error
        e = _error(await client.call_tool("plugin_read", {"tool": "robotics.get_state", "arguments": {"robot": "x"}}))
        assert "robotics.get_state failed: RuntimeError: no device x" in e
        e = _error(await client.call_tool("plugin_read", {"tool": "robotics.jog_to", "arguments": {}}))
        assert "call it with plugin_action" in e
        e = _error(await client.call_tool("plugin_read", {"tool": "robotics.nope"}))
        assert "There is no subtool robotics.nope" in e and "robotics.get_state" in e


async def test_plugin_action(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        r = _result(
            await client.call_tool(
                "plugin_action", {"tool": "robotics.jog_to", "arguments": {"joint_position": [0.5, 0.6]}}
            )
        )
        assert r == {"tool": "robotics.jog_to", "result": {"moved": True}}
        assert ctx.calls == [("jog_to", [0.5, 0.6], 10.0)]
        e = _error(await client.call_tool("plugin_action", {"tool": "robotics.get_state"}))
        assert "call it with plugin_read" in e
        e = _error(await client.call_tool("plugin_action", {"tool": "robotics.jog_to", "arguments": {}}))
        assert "Bad arguments for robotics.jog_to: joint_position: Field required" in e
        # Sandbox subtools come later
        e = _error(
            await client.call_tool("plugin_action", {"tool": "robotics.move", "arguments": {"joint_position": [0]}})
        )
        assert "runs in the sandbox" in e


async def test_plugin_action_refused_while_program_runs(store, system, program_master, tmp_path, ctx):
    program_master.flags = ["ready", "running"]
    server = create_server(
        store, tmp_path / "c", program_master=program_master, system=system, plugin_tools=TOOLS, plugin_context=ctx
    )
    async with Client(server) as client:
        e = _error(
            await client.call_tool("plugin_action", {"tool": "robotics.jog_to", "arguments": {"joint_position": [0]}})
        )
        assert "The main program is running" in e
        # Stop subtools still work
        assert _result(await client.call_tool("plugin_action", {"tool": "robotics.stop"}))["result"] == {
            "stopped": True
        }
    assert ctx.calls == [("stop",)]


async def test_flags_filter_subtools(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx, read_only=True)) as client:
        names = [t["name"] for t in _result(await client.call_tool("list_plugin_tools", {}))["tools"]]
        assert names == ["robotics.get_state", "robotics.stop"]
        e = _error(
            await client.call_tool("plugin_action", {"tool": "robotics.jog_to", "arguments": {"joint_position": [0]}})
        )
        assert "this server's flags don't allow" in e
        assert _result(await client.call_tool("plugin_action", {"tool": "robotics.stop"}))["result"] == {
            "stopped": True
        }
    async with Client(_server(store, tmp_path, ctx, read_only=True, allow_run=True)) as client:
        names = [t["name"] for t in _result(await client.call_tool("list_plugin_tools", {}))["tools"]]
        assert names == ["robotics.get_state", "robotics.jog_to", "robotics.move", "robotics.stop"]


async def test_tool_annotations(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["plugin_read"].annotations.read_only_hint is True
        assert tools["plugin_action"].annotations.destructive_hint is True
        assert tools["list_plugin_tools"].annotations.read_only_hint is True
