import itertools

import pytest

from pyri.mcp.store import VariableInfo, VariableNotFound, StoreError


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

    def add_procedure(self, name, src, tags, doc):
        self.calls.append(("add", name, tuple(tags), doc))
        if ("procedure", name) in self.vars:
            raise StoreError(f"Variable {name} already exists")
        self.put("procedure", name, src, tags, doc=doc)

    def set_procedure(self, name, src):
        self.calls.append(("set", name))
        value, info = self.get_variable("procedure", name)
        self.put("procedure", name, src, info.tags, doc=info.doc)


@pytest.fixture
def store():
    s = FakeStore()
    s.put("procedure", "hello", "def hello():\n    print('hello')\n", ["procedure:pyri"])
    s.put("procedure", "blocks", '{"blocks": {}}', ["procedure:blockly"])
    s.put("globals", "pose1", [0.0, 1.0], ["kind:joint_pose"], datatype="double[]")
    s.put("globals", "count", [3.0], [], datatype="double")
    return s
