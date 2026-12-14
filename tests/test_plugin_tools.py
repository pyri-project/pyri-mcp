"""Plugin subtools: list_plugin_tools, plugin_read and plugin_action"""

import asyncio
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
    s = Subtool.from_plugin("robotics.jog_to", TOOLS["robotics.jog_to"])
    assert s.input_schema["required"] == ["joint_position"]
    assert s.input_schema["properties"]["joint_position"] == {"type": "array", "items": {"type": "number"}}
    assert s.input_schema["additionalProperties"] is False
    assert s.bind({"joint_position": [1, 2]}) == {"joint_position": [1.0, 2.0]}
    with pytest.raises(SubtoolError, match="joint_position: required"):
        s.bind({})
    with pytest.raises(SubtoolError, match="unknown arguments extra"):
        s.bind({"joint_position": [1], "extra": 1})
    with pytest.raises(SubtoolError, match="speed: must be a number, not a string"):
        s.bind({"joint_position": [1], "speed": "fast"})
    # The sandbox checks its subtools' arguments
    s = Subtool.from_sandbox({"name": "cell.count", "kind": "read", "input_schema": {"type": "object"}})
    assert s.runs_in == "sandbox" and s.bind({"x": 1}) == {"x": 1}
    with pytest.raises(SubtoolError, match="must be an object"):
        s.bind([1])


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
    assert "first parameter must be the context" in p.errors["a.no_context"]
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


SANDBOX_SUBTOOLS = [
    {
        "name": "robotics.move_joints",
        "kind": "run",
        "description": "Move the robot",
        "input_schema": {"type": "object", "properties": {"joints": {"type": "array"}}},
        "source": "plugin",
        "module": None,
    },
    {
        "name": "cell.count",
        "kind": "read",
        "description": "Count the parts",
        "input_schema": {"type": "object", "properties": {}},
        "source": "user_module",
        "module": "cell",
    },
    # A client subtool of the same name wins
    {"name": "robotics.get_state", "kind": "run", "description": "", "input_schema": {}, "source": "plugin"},
]


@pytest.fixture
def sb_server(store, sandbox, tmp_path, ctx):
    sandbox.sandbox_subtools = list(SANDBOX_SUBTOOLS)
    return create_server(store, tmp_path / "c", sandbox, plugin_tools=TOOLS, plugin_context=ctx)


async def test_list_plugin_tools(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        tools = _result(await client.call_tool("list_plugin_tools", {}))["tools"]
        # robotics.move runs in the sandbox, which lists the subtools it runs (here, there is no sandbox)
        assert [t["name"] for t in tools] == [
            "robotics.get_state",
            "robotics.jog_to",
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
        assert "There is no subtool robotics.nope" in e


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
        assert "Bad arguments for robotics.jog_to: joint_position: required" in e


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
        assert names == ["robotics.get_state", "robotics.jog_to", "robotics.stop"]


async def test_tool_annotations(store, tmp_path, ctx):
    async with Client(_server(store, tmp_path, ctx)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["plugin_read"].annotations.read_only_hint is True
        assert tools["plugin_action"].annotations.destructive_hint is True
        assert tools["list_plugin_tools"].annotations.read_only_hint is True


async def test_sandbox_subtools_listed(sb_server, sandbox):
    async with Client(sb_server) as client:
        tools = {t["name"]: t for t in _result(await client.call_tool("list_plugin_tools", {}))["tools"]}
        assert tools["robotics.move_joints"]["runs_in"] == "sandbox"
        assert tools["cell.count"]["user_module"] == "cell" and tools["cell.count"]["kind"] == "read"
        assert tools["robotics.get_state"]["runs_in"] == "client"
        r = _result(await client.call_tool("list_plugin_tools", {"plugin": "cell", "full": False}))
        assert r == {
            "tools": [
                {
                    "name": "cell.count",
                    "kind": "read",
                    "runs_in": "sandbox",
                    "user_module": "cell",
                    "summary": "Count the parts",
                }
            ]
        }
        # Without the sandbox, the client subtools are still listed
        sandbox.available = False
        r = _result(await client.call_tool("list_plugin_tools", {}))
        assert "robotics.move_joints" not in [t["name"] for t in r["tools"]]
        assert "can't be listed" in r["sandbox_error"]
        e = _error(await client.call_tool("plugin_read", {"tool": "cell.count"}))
        assert "There is no subtool cell.count" in e and "can't be listed" in e


async def test_sandbox_subtool_runs(sb_server, sandbox):
    sandbox.subtool_results["cell.count"] = {"status": "success", "value": "7", "printed": ["counted"], "error": None}
    sandbox.subtool_results["robotics.move_joints"] = {
        "status": "failed",
        "value": None,
        "printed": ["moving"],
        "error": "Traceback ...\nInverseKinematicsError: no solution",
    }
    async with Client(sb_server) as client:
        r = _result(await client.call_tool("plugin_read", {"tool": "cell.count"}))
        assert r == {"tool": "cell.count", "status": "success", "result": 7, "run_number": 1, "printed": ["counted"]}
        assert sandbox.runs == [("cell.count", {})]
        assert sandbox.last_run.waits == [5.0]
        e = _error(
            await client.call_tool("plugin_action", {"tool": "robotics.move_joints", "arguments": {"joints": [1]}})
        )
        assert "robotics.move_joints failed (run 2): Traceback" in e and "no solution" in e and "moving" in e
        assert sandbox.runs[-1] == ("robotics.move_joints", {"joints": [1]})
        e = _error(await client.call_tool("plugin_action", {"tool": "cell.count"}))
        assert "call it with plugin_read" in e


async def test_sandbox_subtool_still_running(sb_server, sandbox):
    sandbox.block_runs = True
    async with Client(sb_server) as client:
        r = _result(await client.call_tool("plugin_action", {"tool": "robotics.move_joints", "wait": 0.1}))
        assert r["status"] == "running" and r["run_number"] == 1 and r["printed"] == ["partial"]
        run = sandbox.last_run
        r = _result(await client.call_tool("get_plugin_action", {"run_number": 1, "wait": 0.1}))
        assert r["status"] == "running"
        # The wait is capped
        _result(await client.call_tool("get_plugin_action", {"run_number": 1, "wait": 0}))
        run._result = {"status": "success", "value": '{"joint_position_deg": [1]}', "printed": [], "error": None}
        run.release.set()
        r = _result(await client.call_tool("get_plugin_action", {"run_number": 1, "wait": 100}))
        assert r == {
            "tool": "robotics.move_joints",
            "status": "success",
            "result": {"joint_position_deg": [1]},
            "run_number": 1,
        }
        assert run.waits == [0.1, 0.1, 0.0, 30.0]
        # Reported: it is gone
        e = _error(await client.call_tool("get_plugin_action", {"run_number": 1}))
        assert "No subtool run 1" in e


async def test_cancel_aborts_the_run(sb_server, sandbox):
    sandbox.block_runs = True
    async with Client(sb_server) as client:
        call = asyncio.ensure_future(client.call_tool("plugin_action", {"tool": "robotics.move_joints", "wait": 30}))
        for _ in range(100):
            if sandbox.last_run is not None:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        run = sandbox.last_run
        for _ in range(100):
            if run.aborted.is_set():
                break
            await asyncio.sleep(0.02)
        assert run.aborted.is_set()

        # run_procedure too
        sandbox.last_run = None
        call = asyncio.ensure_future(client.call_tool("run_procedure", {"name": "hello"}))
        for _ in range(100):
            if sandbox.last_run is not None:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        run = sandbox.last_run
        for _ in range(100):
            if run.aborted.is_set():
                break
            await asyncio.sleep(0.02)
        assert run.aborted.is_set()


class Jog:
    """A background jog: it moves until released or stopped"""

    def __init__(self):
        import threading

        self.release = threading.Event()
        self.stopped = threading.Event()
        self.started = []

    def tool(self, ctx, target: float, fail: bool = False):
        """Jog somewhere"""
        from pyri.plugins.mcp_tools import McpBackgroundAction

        self.started.append(target)

        def run():
            self.release.wait(30)
            if self.stopped.is_set():
                raise RuntimeError("jog stopped")
            if fail:
                raise RuntimeError("out of reach")
            return {"at": np.float64(target)}

        def stop():
            self.stopped.set()
            self.release.set()

        return McpBackgroundAction(run, stop, lambda: {"moving_to": target})


class FakeDebugger:
    def __init__(self):
        self.run_state = "idle"

    def execution_state(self):
        return {"run_state": self.run_state, "procedure_name": "main", "run_number": 4}


@pytest.fixture
def jog():
    return Jog()


@pytest.fixture
def jog_server(store, sandbox, tmp_path, ctx, jog):
    tools = dict(TOOLS)
    tools["robotics.jog"] = McpTool("jog", jog.tool, "run", "client")
    sandbox.sandbox_subtools = list(SANDBOX_SUBTOOLS)
    debugger = FakeDebugger()
    server = create_server(store, tmp_path / "c", sandbox, plugin_tools=tools, plugin_context=ctx, debugger=debugger)
    server.fake_debugger = debugger
    return server


async def test_client_action_finishes(jog_server, jog):
    jog.release.set()
    async with Client(jog_server) as client:
        r = _result(await client.call_tool("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 2}}))
        assert r == {"tool": "robotics.jog", "status": "success", "result": {"at": 2.0}}
        e = _error(
            await client.call_tool("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 2, "fail": True}})
        )
        assert "robotics.jog failed: RuntimeError: out of reach" in e
        e = _error(await client.call_tool("get_plugin_action", {}))
        assert "Give run_number or action_id" in e


async def test_client_action_running_blocks_sandbox(jog_server, jog, sandbox):
    async with Client(jog_server) as client:
        r = _result(
            await client.call_tool("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 3}, "wait": 0.1})
        )
        assert r["status"] == "running" and r["progress"] == {"moving_to": 3}
        aid = r["action_id"]
        r = _result(await client.call_tool("get_plugin_action", {"action_id": aid, "wait": 0.1}))
        assert r["status"] == "running"
        # Nothing else moves meanwhile
        for tool, args in (
            ("run_procedure", {"name": "hello"}),
            ("plugin_action", {"tool": "robotics.move_joints"}),
            ("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 4}}),
            ("debug_procedure", {"name": "hello"}),
        ):
            e = _error(await client.call_tool(tool, args))
            assert f"robotics.jog (action {aid}) is still moving" in e, (tool, e)
        assert sandbox.runs == [] and jog.started == [3]
        # Reads still work
        assert _result(await client.call_tool("plugin_read", {"tool": "cell.count"}))["status"] == "success"
        r = _result(await client.call_tool("stop_all", {}))
        assert r == {"stopped": True, "actions_stopped": [aid]}
        assert jog.stopped.is_set()
        r = _result(await client.call_tool("get_plugin_action", {"action_id": aid}))
        assert r["status"] == "stopped" and "jog stopped" in r["error"]
        e = _error(await client.call_tool("get_plugin_action", {"action_id": aid}))
        assert f"No action {aid}" in e
        # Free again
        assert _result(await client.call_tool("run_procedure", {"name": "hello"}))["status"] == "success"


async def test_client_action_refused_while_sandbox_runs(jog_server, jog):
    jog_server.fake_debugger.run_state = "running"
    async with Client(jog_server) as client:
        e = _error(await client.call_tool("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 1}}))
        assert 'The sandbox is running "main" (run 4)' in e
        assert jog.started == []
        # Stop subtools still work
        assert _result(await client.call_tool("plugin_action", {"tool": "robotics.stop"}))["result"] == {
            "stopped": True
        }


async def test_cancel_stops_client_action(jog_server, jog):
    async with Client(jog_server) as client:
        call = asyncio.ensure_future(
            client.call_tool("plugin_action", {"tool": "robotics.jog", "arguments": {"target": 5}, "wait": 30})
        )
        for _ in range(100):
            if jog.started:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        for _ in range(100):
            if jog.stopped.is_set():
                break
            await asyncio.sleep(0.02)
        assert jog.stopped.is_set()


def test_stop_client_actions_on_close(store, tmp_path, ctx, jog):
    tools = {"robotics.jog": McpTool("jog", jog.tool, "run", "client")}
    server = create_server(store, tmp_path / "c", plugin_tools=tools, plugin_context=ctx)
    assert server.stop_client_actions() == []


def test_connection_context_max_jog_speed():
    from pyri.mcp.plugin_tools import ConnectionContext

    assert ConnectionContext(None).max_jog_speed == 25.0
    assert ConnectionContext(None, max_jog_speed=40).max_jog_speed == 40.0


def test_client_action_aborted_elsewhere_is_stopped():
    from pyri.mcp.plugin_tools import ClientAction
    from pyri.plugins.mcp_tools import McpBackgroundAction

    class OperationAbortedException(Exception):
        pass

    def run():
        raise OperationAbortedException("Operation interrupted by new jog command")

    a = ClientAction("robotics.jog", "action-1", McpBackgroundAction(run, lambda: None))
    assert a.wait(5)
    r = a.result()
    assert r["status"] == "stopped" and "interrupted" in r["error"]


def snapshot(ctx, n: int = 1) -> dict:
    """Images the model sees"""
    from pyri.plugins.mcp_tools import McpImage

    return {"camera": "camera", "frames": [McpImage(b"\xff\xd8\xff" + bytes([i])) for i in range(n)]}


async def test_images_in_results(store, tmp_path, ctx):
    import base64

    tools = {"vision.snapshot": McpTool("snapshot", snapshot, "read", "client")}
    server = create_server(store, tmp_path / "c", plugin_tools=tools, plugin_context=ctx)
    async with Client(server) as client:
        r = await client.call_tool("plugin_read", {"tool": "vision.snapshot", "arguments": {"n": 2}})
        assert not r.is_error, r.content
        data = json.loads(r.content[0].text)
        assert data == {
            "tool": "vision.snapshot",
            "result": {
                "camera": "camera",
                "frames": [{"image": 1, "mime_type": "image/jpeg"}, {"image": 2, "mime_type": "image/jpeg"}],
            },
        }
        assert [c.type for c in r.content] == ["text", "image", "image"]
        assert base64.b64decode(r.content[2].data) == b"\xff\xd8\xff\x01"
        assert r.content[1].mime_type == "image/jpeg"
        # Without images: plain JSON
        r = _result(await client.call_tool("plugin_read", {"tool": "vision.snapshot", "arguments": {"n": 0}}))
        assert r["result"]["frames"] == []
