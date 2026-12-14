import json

import pytest
from mcp import Client

from pyri.mcp.debug import DebugTools
from pyri.mcp.procedures import ProcedureError
from pyri.mcp.server import create_server

BLOCKLY = {
    "blocks": {
        "languageVersion": 0,
        "blocks": [
            {
                "type": "procedures_defnoreturn",
                "id": "proc",
                "fields": {"NAME": "bly"},
                "inputs": {
                    "STACK": {
                        "block": {
                            "type": "text_print",
                            "id": "p1",
                            "next": {"block": {"type": "text_print", "id": "p2"}},
                        }
                    }
                },
            }
        ],
    }
}


class FakeDebugger:
    """A procedure of lines 2..4 (Python) or the blocks p1, p2 (Blockly): each step or continue moves on; a
    breakpoint line stops continue"""

    def __init__(self):
        self.name, self.blockly, self.pos, self.last = "p", False, 0, 2
        self.state = self._state("idle")
        self.calls = []
        self.breakpoints = {}
        self.results = {}
        self.run = 0
        self.supported = True

    def _state(self, run_state, frames=(), pause_id=0, reason=""):
        return {
            "seqno": 0,
            "run_state": run_state,
            "procedure_name": getattr(self, "name", ""),
            "run_number": getattr(self, "run", 0),
            "frames": list(frames),
            "error_message": "",
            "pause_reason": reason,
            "pause_id": pause_id,
            "debug_supported": getattr(self, "supported", True),
        }

    def _frames(self):
        if self.blockly:
            return [{"source_type": "procedure", "source_name": self.name, "function_name": self.name, "line": 3,
                     "block_ids": ["proc", ["p1", "p2"][self.pos]]}]  # fmt: skip
        return [{"source_type": "procedure", "source_name": self.name, "function_name": self.name,
                 "line": self.pos + 2, "block_ids": []}]  # fmt: skip

    def _pause(self, reason):
        self.state = self._state("paused", self._frames(), self.state["pause_id"] + 1, reason)

    def execution_state(self):
        return dict(self.state)

    def start_stepping(self, name, params):
        self.calls.append(("start", name, list(params)))
        self.name, self.run, self.pos = name, self.run + 1, 0
        self.blockly = name == "bly"
        self.last = 1 if self.blockly else 2
        self._pause("entry")
        return self.run

    def run_result(self, run_number):
        return self.results.get(run_number)

    def _end(self):
        self.state = self._state("completed")
        self.results[self.run] = {"status": "success", "result_code": "SUCCESS", "printed": ["hi"]}

    def resume(self):
        self.calls.append(("resume",))
        bps = self.breakpoints.get(self.name, ([], []))
        while self.pos < self.last:
            self.pos += 1
            if self.pos + 2 in bps[0] or (self.blockly and ["p1", "p2"][self.pos] in bps[1]):
                return self._pause("breakpoint")
        self._end()

    def step(self, kind):
        self.calls.append(("step", kind))
        if self.pos >= self.last:
            return self._end()
        self.pos += 1
        self._pause("step")

    def pause(self):
        self.calls.append(("pause",))
        self._pause("pause")

    def set_breakpoints(self, source_type, source_name, lines, block_ids):
        self.breakpoints[source_name] = (list(lines), list(block_ids))
        return [x for x in lines if 2 <= x <= 4]

    def set_exception_breakpoints(self, filters):
        self.calls.append(("exceptions", list(filters)))

    def clear_breakpoints(self):
        self.breakpoints = {}

    def frame_variables(self, pause_id, frame_index, path):
        assert pause_id == self.state["pause_id"]
        return [{"name": "x", "type": "int", "value": str(self.pos), "expandable": False, "path": f"{path}.x"}]


@pytest.fixture
def debugger():
    return FakeDebugger()


@pytest.fixture
def tools(store, debugger):
    store.put("procedure", "bly", json.dumps(BLOCKLY), ["procedure:blockly"])
    return DebugTools(store, debugger, sleep=lambda s: None)


def test_step_and_continue(tools, debugger):
    s = tools.debug_procedure("hello", [])
    assert s["run_state"] == "paused" and s["pause_reason"] == "entry" and s["frames"][0]["line"] == 2
    s = tools.debug_step("over")
    assert s["frames"][0]["line"] == 3 and s["pause_reason"] == "step"
    v = tools.get_frame_variables()
    assert v["variables"][0]["value"] == "1" and v["where"]["line"] == 3 and v["frame"] == 0
    s = tools.debug_continue()
    assert s["run_state"] == "completed"
    assert s["result"] == {"status": "success", "result_code": "SUCCESS", "printed": ["hi"]}
    with pytest.raises(ProcedureError, match="No procedure is paused"):
        tools.debug_step()
    with pytest.raises(ProcedureError, match="Unknown step kind"):
        tools.debug_step("sideways")


def test_breakpoints_lines(tools, debugger):
    r = tools.set_breakpoints("hello", lines=[4, 9])
    assert r["lines"] == [4] and "Lines [9] have no code" in r["warning"]
    tools.debug_procedure("hello", ["a"])
    assert debugger.calls[0] == ("start", "hello", ["a"])
    s = tools.debug_continue()
    assert s["pause_reason"] == "breakpoint" and s["frames"][0]["line"] == 4
    tools.clear_breakpoints()
    assert debugger.breakpoints == {}


def test_blockly_paths(tools, debugger):
    with pytest.raises(ProcedureError, match=r"No block at body\[7\] in bly. Its blocks: .*body\[1\].text_print"):
        tools.set_breakpoints("bly", blocks=["body[7]"])
    with pytest.raises(ProcedureError, match="isn't a stored Blockly procedure"):
        tools.set_breakpoints("hello", blocks=["body[0]"])
    tools.set_breakpoints("bly", blocks=["body[1]"])
    assert debugger.breakpoints["bly"] == ([], ["p2"])
    tools.set_breakpoints("bly", blocks=["body[1].text_print"])
    assert debugger.breakpoints["bly"] == ([], ["p2"])

    s = tools.debug_procedure("bly", [])
    f = s["frames"][0]
    assert f["block"] == "body[0].text_print" and f["blocks"] == ["procedure", "body[0].text_print"]
    assert "line" not in f and "block_ids" not in f
    s = tools.debug_continue()
    assert s["frames"][0]["block"] == "body[1].text_print"


def test_refusals(tools, debugger):
    debugger.supported = False
    debugger.state = debugger._state("idle")
    with pytest.raises(ProcedureError, match="can't debug"):
        tools.debug_procedure("hello", [])
    debugger.supported = True
    debugger.state = debugger._state("running")
    with pytest.raises(ProcedureError, match="stop it first"):
        tools.debug_procedure("hello", [])
    s = tools.debug_pause()
    assert s["pause_reason"] == "pause"
    debugger.state = debugger._state("idle")
    with pytest.raises(ProcedureError, match="No procedure is running"):
        tools.debug_pause()
    with pytest.raises(ProcedureError, match="Unknown exception filters"):
        tools.set_exception_breakpoints(["sometimes"])
    assert DebugTools(None, None).debugger is None
    with pytest.raises(ProcedureError, match="no connection"):
        DebugTools(None, None).get_execution_state()


def test_still_running(tools, debugger):
    debugger.state = debugger._state("running")
    debugger.pause = lambda: None
    s = tools.debug_pause(wait=0)
    assert s["run_state"] == "running" and "Still running" in s["note"]


async def test_tools(store, sandbox, debugger, tmp_path):
    store.put("procedure", "bly", json.dumps(BLOCKLY), ["procedure:blockly"])
    server = create_server(store, tmp_path / "c", sandbox, debugger=debugger)
    async with Client(server) as client:
        r = await client.call_tool("debug_procedure", {"name": "hello", "params": [1]})
        assert not r.is_error, r.content
        assert debugger.calls[0] == ("start", "hello", ["1"])
        r = await client.call_tool("debug_step", {"kind": "into"})
        assert ("step", "into") in debugger.calls
        r = await client.call_tool("get_frame_variables", {"frame": -1})
        assert not r.is_error, r.content
        r = await client.call_tool("set_exception_breakpoints", {"filters": ["uncaught"]})
        assert ("exceptions", ["uncaught"]) in debugger.calls
        r = await client.call_tool("debug_procedure", {"name": "a b"})
        assert r.is_error
