import inspect
import itertools

import pytest

from pyri.mcp.store import ServiceUnavailable, StoreError, VariableInfo, VariableNotFound


class FakeStore:
    """An in-memory variable storage. Filters support only what the tests use: AND of equality and $in on device and
    tags, and name equality."""

    def __init__(self):
        self.vars = {}
        self._clock = itertools.count(1)
        self._uids = itertools.count(1)
        self.calls = []

    def _now(self):
        return f"2026-12-08T00:00:00.{next(self._clock):09d}Z"

    def put(self, device, name, value, tags, datatype="string", doc="doc", uid=None):
        """Add or overwrite a variable. Overwriting keeps its uid, as the variable storage does"""
        if uid is None:
            prev = self.vars.get((device, name))
            uid = prev[1].uid if prev is not None else f"{next(self._uids):016d}"
        self.vars[(device, name)] = (
            value,
            VariableInfo(
                device=device, name=name, datatype=datatype, tags=list(tags), doc=doc, updated_on=self._now(), uid=uid
            ),
        )

    def rename(self, device, name, new_name):
        """rename_variable: the same variable (uid kept) under a new name"""
        value, info = self.vars.pop((device, name))
        self.put(device, new_name, value, info.tags, info.datatype, info.doc, uid=info.uid)

    def _match(self, info, f):
        for k, v in f.items():
            if k == "$and":
                if not all(self._match(info, x) for x in v):
                    return False
                continue
            actual = getattr(info, k)
            if isinstance(v, dict) and "$in" in v:
                vals = actual if isinstance(actual, list) else [actual]
                if not any(x in v["$in"] for x in vals):
                    return False
            elif isinstance(actual, list):
                if v not in actual:
                    return False
            elif actual != v:
                return False
        return True

    def query_variables_info(self, filter):
        self.calls.append(("query", filter))
        return [info for _, info in self.vars.values() if self._match(info, filter)]

    def get_variable(self, device, name):
        if (device, name) not in self.vars:
            raise VariableNotFound(f"Variable {name} not found")
        return self.vars[(device, name)]

    def get_variable_info_by_uid(self, uid):
        for _, info in self.vars.values():
            if info.uid == uid:
                return info
        raise VariableNotFound(f"No variable has the uid {uid!r}")

    def add_string_variable(self, device, name, src, tags, doc):
        self.calls.append(("add", device, name, tuple(tags), doc))
        if (device, name) in self.vars:
            raise StoreError(f"Variable {name} already exists")
        self.put(device, name, src, tags, doc=doc)

    def set_string_variable(self, device, name, src):
        self.calls.append(("set", device, name))
        value, info = self.get_variable(device, name)
        self.put(device, name, src, info.tags, doc=info.doc)

    def rename_variable(self, device, name, new_name):
        self.calls.append(("rename", device, name, new_name))
        self.get_variable(device, name)
        if (device, new_name) in self.vars:
            raise StoreError(f"Variable {new_name} already exists")
        self.rename(device, name, new_name)

    def delete_variable(self, device, name):
        self.calls.append(("delete", device, name))
        self.get_variable(device, name)
        del self.vars[(device, name)]


class FakeSandbox:
    """The sandbox's lists, from the fake store: a user module "fails to load" if its source contains "BROKEN".
    Runs are recorded and answered from `runs`."""

    def __init__(self, store):
        self.store = store
        self.runs = []
        self.run_result = None
        self.available = True
        from pyri.mcp.sandbox import OutputBuffer

        self.output = OutputBuffer(lambda: None)

    def _check(self):
        if not self.available:
            raise ServiceUnavailable("Could not connect to the PyRI sandbox")

    def _modules(self):
        return {
            info.name: value
            for (device, _), (value, info) in sorted(self.store.vars.items())
            if device == "user_module" and "user_module:python" in info.tags
        }

    def procedures(self):
        self._check()
        ret = []
        for (device, name), (value, info) in sorted(self.store.vars.items()):
            if device == "procedure":
                kind = "blockly" if "procedure:blockly" in info.tags else "pyri"
                ret.append({"name": name, "kind": kind, "module": None, "parameters": [], "doc": ""})
        for m, src in self._modules().items():
            if "BROKEN" in src:
                continue
            for line in src.splitlines():
                if line.startswith("def ") and "@procedure" in src:
                    fn = line[4 : line.index("(")]
                    ret.append(
                        {
                            "name": f"{m}.{fn}",
                            "kind": "module",
                            "module": m,
                            "parameters": [{"name": "n", "type": "int"}],
                            "doc": "",
                        }
                    )
        return ret

    def sandbox_functions(self):
        self._check()
        return [
            {"name": "global_variable_add", "full_signature": "global_variable_add(global_name, ...)", "docstring": ""},
            {"name": "um_helper", "full_signature": "um_helper(x)", "docstring": "A user module helper\n\nMore."},
        ]

    def user_module_diagnostics(self):
        self._check()
        return [
            {
                "message": f'User module "{m}" failed to load: BROKEN',
                "text": f'User module "{m}" failed to load:\nBROKEN',
                "source_type": "user_module",
                "source_name": m,
                "line": next(i + 1 for i, line in enumerate(src.splitlines()) if "BROKEN" in line),
                "column": 0,
                "related": [],
            }
            for m, src in self._modules().items()
            if "BROKEN" in src
        ]

    def run_procedure(self, name, params, timeout):
        self._check()
        self.runs.append((name, list(params), timeout))
        return self.run_result or {
            "name": name,
            "status": "success",
            "result_code": "SUCCESS",
            "printed": ["ran"],
            "error": None,
            "run_number": 1,
        }

    def stop_all(self):
        self._check()
        self.stopped = getattr(self, "stopped", 0) + 1

    def start_output(self):
        self._check()
        self.output_started = True

    def get_output(self, since_run, max_entries):
        self._check()
        self.output_started = True
        return self.output.read(since_run, max_entries)


class FakeProgramMaster:
    """The program master, with the program stored in the fake store. state flags follow the calls"""

    def __init__(self, store):
        self.store = store
        self.calls = []
        self.flags = ["ready", "stopped"]
        self.current_step = None
        self.available = True

    def _check(self):
        if not self.available:
            raise ServiceUnavailable("Could not connect to the PyRI program master")

    def read_program(self, name):
        import copy

        value, info = self.store.get_variable("program", name)
        if info.datatype != "tech.pyri.program_master.PyriProgram":
            raise StoreError("not a program")
        return copy.deepcopy(value), info

    def write_program(self, name, program, create):
        import copy

        self.calls.append(("write", name, create))
        if create:
            if ("program", name) in self.store.vars:
                raise StoreError(f"Variable {name} already exists")
            doc = "Main program"
        else:
            _, info = self.store.get_variable("program", name)
            doc = info.doc
        self.store.put(
            "program", name, copy.deepcopy(program), ["system:program"], "tech.pyri.program_master.PyriProgram", doc
        )

    def state(self):
        from pyri.mcp.program import STATE_FLAGS, state_to_dict

        self._check()
        flags = 0
        for f in self.flags:
            flags |= STATE_FLAGS[f]
        step_id = None
        if self.current_step is not None and ("program", "main") in self.store.vars:
            prog = self.store.vars[("program", "main")][0]
            step_id = next((s["id"] for s in prog["steps"] if s["name"] == self.current_step), None)
        return state_to_dict(flags, "main", "", None, step_id)

    def call(self, op, *args):
        self._check()
        self.calls.append((op, *args))
        if op == "run":
            self.flags = ["ready", "running"]
        elif op == "stop":
            self.flags = ["ready", "stopped"]
        elif op == "setf_step_pointer_by_name":
            self.current_step = args[0]


def pytest_collection_modifyitems(items):
    """Run the async tests with anyio (installed with mcp), whether or not pytest-asyncio is installed"""
    for item in items:
        if inspect.iscoroutinefunction(getattr(item, "function", None)):
            item.add_marker(pytest.mark.anyio)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def store():
    s = FakeStore()
    s.put("procedure", "hello", "def hello():\n    print('hello')\n", ["procedure:pyri"])
    s.put("procedure", "blocks", '{"blocks": {}}', ["procedure:blockly"])
    s.put("globals", "pose1", [0.0, 1.0], ["kind:joint_pose"], datatype="double[]")
    s.put("globals", "count", [3.0], [], datatype="double")
    s.put(
        "user_module",
        "cell",
        '"""Cell"""\nfrom pyri.user_module import procedure\n\n@procedure\ndef go(n: int):\n    pass\n',
        ["user_module:python"],
    )
    return s


@pytest.fixture
def sandbox(store):
    return FakeSandbox(store)


@pytest.fixture
def program_master(store):
    return FakeProgramMaster(store)
