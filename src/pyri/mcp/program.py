"""The main program: the program master's state machine, stored as the variable program/main.

The program is checked out to `<checkout_dir>/programs/main.yaml`, in a form with no UUIDs: steps are named, and a
jump names its target step.

    steps:
      - name: pick
        procedure: pick_part
        args: ["part1"]
        next:
          - {result: DEFAULT, op: next}
          - {result: failed, op: jump, target: retry}

The tools work with a plain form of the stored program: {"name", "steps": [{"name", "id" (the step's UUID, as text),
"procedure", "args", "next": [{"result", "op", "target_id"}], "extended"}], "extended"}. `extended` holds the stored
extended fields as they are, so that they are kept; the file doesn't show them.

`ProgramMaster` is the interface the tools use for the stored program and the program master service. `RRProgramMaster`
implements it as a Robot Raconteur client, found through the device manager. Tests use a fake.
"""

import re
import time
import uuid
from typing import List, Optional, Protocol, Tuple

import yaml

from .procedures import ConflictError, ProcedureError, _Checkouts, _hash
from .store import DeviceManagerConnection, StoreError, VariableInfo, VariableNotFound, call_rr

PROGRAM_DEVICE = "program"
MAIN_PROGRAM = "main"
PROGRAM_DATATYPE = "tech.pyri.program_master.PyriProgram"
PROGRAM_TAG = "system:program"
NEW_PROGRAM_DOC = "Main program"

# tech.pyri.program_master.PyriProgramStepNextOpCode
OP_CODES = {"stop": 1, "next": 2, "jump": 3, "error": 4}
OP_NAMES = {v: k for k, v in OP_CODES.items()}

# tech.pyri.program_master.PyriProgramStateFlags
STATE_FLAGS = {
    "ready": 0x1,
    "error": 0x2,
    "stopped": 0x4,
    "running": 0x8,
    "stepping": 0x10,
    "paused": 0x20,
    "no_program_loaded": 0x40,
    "invalid_step": 0x80,
}

# As the WebUI's program editor checks them
STEP_NAME_RE = re.compile(r"[a-zA-Z](?:\w*[a-zA-Z0-9])?")
RESULT_RE = re.compile(r"\w+")
PROCEDURE_RE = re.compile(r"[a-zA-Z](?:\w*[a-zA-Z0-9])?(?:\.[a-zA-Z](?:\w*[a-zA-Z0-9])?)?")

# The next steps a new step gets in the WebUI
DEFAULT_NEXT = [{"result": "DEFAULT", "op": "next"}, {"result": "ERROR", "op": "error"}]

NEW_PROGRAM_FILE = """\
# The PyRI main program: the state machine the program master runs, one step after another.
# Each step runs a procedure with its args (strings). Its next rules choose what follows from the procedure's result
# ("DEFAULT" when it sets none, "ERROR" when it fails, or what it sets with proc_result_set): op is next, stop, error,
# or jump with a target step. A result with no rule takes the DEFAULT rule, or goes to the next step.
# Example:
#   steps:
#     - name: pick
#       procedure: pick_part
#       args: ["part1"]
#       next:
#         - {result: DEFAULT, op: next}
#         - {result: ERROR, op: error}
#         - {result: failed, op: jump, target: retry}
steps: []
"""


class ProgramError(ProcedureError):
    """The program file is not valid. The message says where and why."""


class ProgramMaster(Protocol):
    def read_program(self, name: str) -> Tuple[dict, VariableInfo]:
        """The stored program (plain form) and its info. Raises VariableNotFound."""
        ...

    def write_program(self, name: str, program: dict, create: bool) -> None:
        """Store the program (plain form), creating the variable if create."""
        ...

    def state(self) -> dict:
        """The program master's state: see state_to_dict"""
        ...

    def call(self, op: str, *args) -> None:
        """A program master function: run, step_one, pause, stop, clear_errors, setf_step_pointer_by_name,
        clear_step_pointer or reload_program"""
        ...


def state_to_dict(
    flags: int,
    active_program: str,
    current_step_name: str,
    extended: Optional[dict] = None,
    current_step_id: Optional[str] = None,
) -> dict:
    """The program master's state, for the tools. current_step_id: the step pointer's UUID as text (None if it has
    none); MainProgram.state names its step"""
    ret = {
        "flags": [n for n, f in STATE_FLAGS.items() if flags & f],
        "active_program": active_program or "",
        "current_step": current_step_name or None,
        "current_step_id": current_step_id,
    }
    ret["running"] = "running" in ret["flags"] and "stopped" not in ret["flags"]
    ret["stepping"] = "stepping" in ret["flags"]
    if extended and extended.get("procedure_paused"):
        ret["procedure_paused"] = True
        ret["procedure_pause_reason"] = extended.get("procedure_pause_reason") or ""
    return ret


# --- The file


class _FlowDict(dict):
    pass


class _FlowList(list):
    pass


class _Dumper(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):
        # Indent the steps list under its key, as the documented examples are
        return super().increase_indent(flow, False)


_Dumper.add_representer(_FlowDict, lambda d, v: d.represent_mapping("tag:yaml.org,2002:map", v, flow_style=True))
_Dumper.add_representer(_FlowList, lambda d, v: d.represent_sequence("tag:yaml.org,2002:seq", v, flow_style=True))


def _quoted_str(dumper, v):
    # Arguments and results are always strings: quote the ones that would read back as another type
    try:
        plain = bool(v) and "\n" not in v and yaml.safe_load(v) == v
    except yaml.YAMLError:
        plain = False
    style = None if plain else '"'
    return dumper.represent_scalar("tag:yaml.org,2002:str", v, style=style)


_Dumper.add_representer(str, _quoted_str)


def program_to_file(program: Optional[dict]) -> str:
    """The checkout file of a stored program (None: a new, empty program)"""
    if program is None or not program.get("steps"):
        return NEW_PROGRAM_FILE
    by_id = {s["id"]: s["name"] for s in program["steps"]}
    steps = []
    for s in program["steps"]:
        d = {"name": s["name"], "procedure": s["procedure"]}
        if s.get("args"):
            d["args"] = _FlowList(s["args"])
        nxt = []
        for n in s.get("next", []):
            nd = _FlowDict(result=n["result"], op=n["op"])
            if n["op"] == "jump":
                nd["target"] = by_id.get(n.get("target_id"), "")
            nxt.append(nd)
        d["next"] = nxt
        steps.append(d)
    return yaml.dump({"steps": steps}, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=120)


def _where(path, step_index=None, step_name=None):
    if step_index is None:
        return path
    if step_name:
        return f"{path}, step {step_index + 1} ({step_name})"
    return f"{path}, step {step_index + 1}"


def _arg_text(v, where):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float, str)):
        return str(v)
    raise ProgramError(f"{where}: args must be strings or numbers, not {v!r}")


def parse_program_file(text: str, path: str = "main.yaml") -> List[dict]:
    """The steps of a checkout file: [{name, procedure, args, next: [{result, op, target}]}]. Checks the structure,
    the names, that step names are unique, and that every jump has a target that exists."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        line = f", line {mark.line + 1}" if mark is not None else ""
        problem = getattr(e, "problem", None) or str(e)
        raise ProgramError(f"{path}{line}: {problem}") from e
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ProgramError(f"{path}: the file must be a mapping with a steps list")
    unknown = set(data) - {"steps"}
    if unknown:
        raise ProgramError(f"{path}: unknown keys {sorted(unknown)}: the file has only steps")
    raw_steps = data.get("steps") or []
    if not isinstance(raw_steps, list):
        raise ProgramError(f"{path}: steps must be a list")

    steps = []
    names = set()
    for i, s in enumerate(raw_steps):
        w = _where(path, i)
        if not isinstance(s, dict):
            raise ProgramError(f"{w}: a step must be a mapping with name, procedure, args and next")
        unknown = set(s) - {"name", "procedure", "args", "next"}
        name = s.get("name")
        if not isinstance(name, str) or not STEP_NAME_RE.fullmatch(name):
            raise ProgramError(
                f"{w}: invalid step name {name!r}: letters, digits and _, starting with a letter and not ending with _"
            )
        w = _where(path, i, name)
        if unknown:
            raise ProgramError(f"{w}: unknown keys {sorted(unknown)}: a step has name, procedure, args and next")
        if name in names:
            raise ProgramError(f"{w}: there is already a step named {name}: step names must be unique")
        names.add(name)
        procedure = s.get("procedure")
        if not isinstance(procedure, str) or not PROCEDURE_RE.fullmatch(procedure):
            raise ProgramError(
                f"{w}: invalid procedure name {procedure!r}: a stored procedure's name, or module.procedure for a "
                "user module procedure"
            )
        args = s.get("args") or []
        if not isinstance(args, list):
            raise ProgramError(f"{w}: args must be a list")
        args = [_arg_text(a, w) for a in args]
        if any(a.strip() == "" for a in args):
            raise ProgramError(f"{w}: args can't be empty strings")
        raw_next = s.get("next")
        if raw_next is None:
            raw_next = []
        if not isinstance(raw_next, list):
            raise ProgramError(f"{w}: next must be a list of {{result, op, target}}")
        nxt = []
        results = set()
        for n in raw_next:
            if not isinstance(n, dict) or set(n) - {"result", "op", "target"}:
                raise ProgramError(f"{w}: each next rule is {{result, op}}, with target when op is jump, not {n!r}")
            result = n.get("result")
            if not isinstance(result, str) or not RESULT_RE.fullmatch(result):
                raise ProgramError(f"{w}: invalid result {result!r}: letters, digits and _, such as DEFAULT")
            if result.lower() in results:
                raise ProgramError(f"{w}: two next rules for the result {result} (results ignore case)")
            results.add(result.lower())
            op = n.get("op")
            if op not in OP_CODES:
                raise ProgramError(f"{w}: invalid op {op!r}: next, jump, stop or error")
            target = n.get("target")
            if op == "jump":
                if not isinstance(target, str) or not target:
                    raise ProgramError(f"{w}: the jump for {result} needs a target step")
            elif target is not None:
                raise ProgramError(f"{w}: target is only for op jump (result {result}, op {op})")
            nxt.append({"result": result, "op": op, "target": target})
        steps.append({"name": name, "procedure": procedure, "args": args, "next": nxt})

    for i, s in enumerate(steps):
        for n in s["next"]:
            if n["op"] == "jump" and n["target"] not in names:
                raise ProgramError(f"{_where(path, i, s['name'])}: the jump target {n['target']} is not a step")
    return steps


def file_to_program(text: str, stored: Optional[dict], path: str = "main.yaml", name: str = MAIN_PROGRAM) -> dict:
    """The plain program a checkout file gives. A step keeps the UUID (and extended fields) of the stored step with its
    name, so that the program master's step pointer stays on it; new steps get new UUIDs."""
    steps = parse_program_file(text, path)
    old = {s["name"]: s for s in (stored or {}).get("steps", [])}
    ids = {}
    for s in steps:
        o = old.get(s["name"])
        ids[s["name"]] = o["id"] if o is not None else str(uuid.uuid4())
    ret_steps = []
    for s in steps:
        o = old.get(s["name"]) or {}
        old_next = {n["result"].lower(): n for n in o.get("next", [])}
        nxt = []
        for n in s["next"]:
            nd = {
                "result": n["result"],
                "op": n["op"],
                "target_id": ids[n["target"]] if n["op"] == "jump" else None,
            }
            on = old_next.get(n["result"].lower())
            if on is not None and on.get("extended"):
                nd["extended"] = on["extended"]
            nxt.append(nd)
        sd = {"name": s["name"], "id": ids[s["name"]], "procedure": s["procedure"], "args": s["args"], "next": nxt}
        if o.get("extended"):
            sd["extended"] = o["extended"]
        ret_steps.append(sd)
    ret = {"name": (stored or {}).get("name") or name, "steps": ret_steps}
    if stored and stored.get("extended"):
        ret["extended"] = stored["extended"]
    return ret


def _comparable(program: Optional[dict]):
    """What the file shows of a program (no ids, other than through jumps)"""
    if program is None:
        return None
    by_id = {s["id"]: s["name"] for s in program.get("steps", [])}
    return [
        (
            s["name"],
            s["procedure"],
            tuple(s.get("args", [])),
            tuple(
                (n["result"], n["op"], by_id.get(n.get("target_id")) if n["op"] == "jump" else None)
                for n in s.get("next", [])
            ),
        )
        for s in program.get("steps", [])
    ]


def same_program(stored: Optional[dict], text: str) -> bool:
    """True if the stored program is what the file says"""
    try:
        return _comparable(stored) == _comparable(file_to_program(text, stored))
    except ProgramError:
        return False


def procedure_names(program: dict) -> List[str]:
    return sorted({s["procedure"] for s in program.get("steps", [])})


# --- The Robot Raconteur client


class RRProgramMaster:
    """The program master service and the stored program, through the PyRI device manager"""

    # How long the controls wait for the program master to publish its new state
    STATE_SETTLE = 0.3

    def __init__(self, connection: DeviceManagerConnection):
        self.connection = connection

    def _client(self):
        return self.connection.client("program_master", "the PyRI program master")

    def _storage(self):
        return self.connection.client("variable_storage", "the PyRI variable storage")

    @staticmethod
    def _uuid_text(u) -> str:
        import numpy as np

        b = np.asarray(u["uuid_bytes"]).tobytes()
        return str(uuid.UUID(bytes=b))

    def read_program(self, name: str):
        from .store import RRVariableStore

        c = self._storage()
        v = call_rr(lambda: c.getf_variable(PROGRAM_DEVICE, name))
        info = RRVariableStore._info(v.info)
        if info.datatype != PROGRAM_DATATYPE:
            raise StoreError(f"program/{name} is a {info.datatype}, not a program ({PROGRAM_DATATYPE})")
        p = v.value.data
        steps = []
        for s in p.steps or []:
            steps.append(
                {
                    "name": s.step_name,
                    "id": self._uuid_text(s.step_id),
                    "procedure": s.procedure_name,
                    "args": list(s.procedure_args or []),
                    "next": [
                        {
                            "result": n.result,
                            "op": OP_NAMES.get(int(n.op_code), "error"),
                            "target_id": self._uuid_text(n.jump_target) if int(n.op_code) == OP_CODES["jump"] else None,
                            "extended": n.extended or None,
                        }
                        for n in (s.next or [])
                    ],
                    "extended": s.extended or None,
                }
            )
        return {"name": p.name, "steps": steps, "extended": p.extended or None}, info

    def write_program(self, name: str, program: dict, create: bool) -> None:
        import RobotRaconteur as RR
        from RobotRaconteur.Client import RRN
        from RobotRaconteurCompanion.Util.UuidUtil import UuidUtil
        from pyri.util.variable_storage import new_variable_definition

        pm = self._client()
        uuid_util = UuidUtil(client_obj=pm)

        def new(t):
            return RRN.NewStructure(f"tech.pyri.program_master.{t}", pm)

        def rr_uuid(text):
            return uuid_util.UuidFromPyUuid(uuid.UUID(text) if text else uuid.UUID(int=0))

        p = new("PyriProgram")
        p.name = program.get("name") or name
        p.extended = program.get("extended") or {}
        p.steps = []
        for s in program["steps"]:
            st = new("PyriProgramStep")
            st.step_name = s["name"]
            st.step_id = rr_uuid(s["id"])
            st.procedure_name = s["procedure"]
            st.procedure_args = list(s.get("args", []))
            st.extended = s.get("extended") or {}
            st.next = []
            for n in s.get("next", []):
                nx = new("PyriProgramStepNext")
                nx.result = n["result"]
                nx.op_code = OP_CODES[n["op"]]
                nx.jump_target = rr_uuid(n.get("target_id"))
                nx.extended = n.get("extended") or {}
                st.next.append(nx)
            p.steps.append(st)

        c = self._storage()
        value = RR.VarValue(p, PROGRAM_DATATYPE)
        if create:
            d = new_variable_definition(
                RRN, c, PROGRAM_DEVICE, name, PROGRAM_DATATYPE, value, [PROGRAM_TAG], persistence="const",
                doc=NEW_PROGRAM_DOC,
            )  # fmt: skip
            call_rr(lambda: c.add_variable3(d, False))
        else:
            call_rr(lambda: c.setf_variable_value(PROGRAM_DEVICE, name, value))

    def state(self) -> dict:
        c = self._client()
        s, _ = call_rr(c.program_state.PeekInValue)
        extended = {}
        for k, v in (s.extended or {}).items():
            d = getattr(v, "data", v)
            if k == "procedure_paused":
                try:
                    d = bool(d[0])
                except (TypeError, IndexError):
                    d = bool(d)
            extended[k] = d
        step_id = self._uuid_text(s.current_step)
        if step_id == str(uuid.UUID(int=0)):
            step_id = None
        return state_to_dict(int(s.program_state_flags), s.active_program, s.current_step_name, extended, step_id)

    def call(self, op: str, *args) -> None:
        c = self._client()
        call_rr(lambda: getattr(c, op)(*args))
        time.sleep(self.STATE_SETTLE)


# --- The checkout


class ProgramCheckouts(_Checkouts):
    """The checkout of the main program, with the same index and conflict checks as procedures"""

    noun = "program"
    device = PROGRAM_DEVICE
    tag = PROGRAM_TAG
    section = "programs"
    new_doc = NEW_PROGRAM_DOC
    suffix = ".yaml"
    read_tool, write_tool, release_tool = "read_program", "write_program", "release_program"

    def __init__(self, store, checkout_dir, index, program_master: ProgramMaster):
        super().__init__(store, checkout_dir, index)
        self.program_master = program_master

    def check_name(self, name):
        if name != MAIN_PROGRAM:
            raise ProgramError("Only the main program can be edited")

    def check_source(self, name, src, path):
        parse_program_file(src, path)

    def check_editable(self, name, value, info):
        if info.datatype != PROGRAM_DATATYPE:
            raise ConflictError(f"program/{name} in PyRI is a {info.datatype}, not a program")

    def get_value(self, name):
        return self.program_master.read_program(name)

    def same_value(self, value, src):
        return same_program(value, src)

    def add_value(self, name, src):
        self.program_master.write_program(name, file_to_program(src, None, name=name), True)

    def set_value(self, name, src, current):
        self.program_master.write_program(name, file_to_program(src, current, name=name), False)

    def read(self, name: str, overwrite_local: bool = False) -> dict:
        self.check_name(name)
        index = self.index.load(self.section)
        self.refuse_local_changes(name, index, overwrite_local)
        try:
            program, info = self.get_value(name)
        except VariableNotFound:
            src = program_to_file(None)
            self.write_file(name, src)
            index[name] = {"new": True, "updated_on": None, "sha256": _hash(src)}
            self.index.save(self.section, index)
            return {
                "name": name,
                "path": str(self.path(name)),
                "new": True,
                "message": "There is no main program yet. An empty one was started in the file. Add steps, then "
                "call write_program to create it in PyRI.",
            }
        self.check_editable(name, program, info)
        ret = self.check_out(name, program_to_file(program), info, index)
        ret["steps"] = len(program["steps"])
        return ret


class MainProgram:
    """The main program tools' logic. known_procedures() returns the names of the procedures steps can run (stored and
    user module ones), or None if they can't be listed."""

    def __init__(self, checkouts: ProgramCheckouts, program_master: ProgramMaster, known_procedures=None):
        self.checkouts = checkouts
        self.program_master = program_master
        self.known_procedures = known_procedures

    def read(self, overwrite_local: bool = False) -> dict:
        return self.checkouts.read(MAIN_PROGRAM, overwrite_local)

    def release(self, discard: bool = False) -> dict:
        return self.checkouts.release(MAIN_PROGRAM, discard)

    def _state_or_error(self):
        try:
            return self.program_master.state(), None
        except StoreError as e:
            return None, str(e)

    def write(self, force: bool = False, while_running: bool = False) -> dict:
        state, state_error = self._state_or_error()
        busy = state is not None and state["active_program"] == MAIN_PROGRAM and (state["running"] or state["stepping"])
        if busy and not while_running:
            raise ProcedureError(
                "The main program is running: the program master would take up the change at its next step. Call "
                "stop_program (or pause_program) first, or write_program with while_running=true"
            )
        ret = self.checkouts.write(MAIN_PROGRAM, force)
        if ret["result"] != "unchanged":
            if state is None:
                ret["reloaded"] = False
                ret["reload_error"] = (
                    f"The program master wasn't reached, so it didn't reload the program: {state_error}"
                )
            elif busy:
                ret["reloaded"] = False
                ret["message"] = "The program is running: the program master reads it at each step"
            elif state["active_program"] == MAIN_PROGRAM:
                try:
                    self.program_master.call("reload_program")
                    ret["reloaded"] = True
                except StoreError as e:
                    ret["reloaded"] = False
                    ret["reload_error"] = str(e)
        warnings = self._unknown_procedures()
        if warnings:
            ret["warnings"] = warnings
        return ret

    def _unknown_procedures(self) -> List[str]:
        if self.known_procedures is None:
            return []
        try:
            program, _ = self.program_master.read_program(MAIN_PROGRAM)
            known = self.known_procedures()
        except (StoreError, ProcedureError):
            return []
        if known is None:
            return []
        return [
            f"Step {s['name']} runs {s['procedure']}, which doesn't exist (yet)"
            for s in program["steps"]
            if s["procedure"] not in known
        ]

    def state(self) -> dict:
        ret = self.program_master.state()
        step_id = ret.pop("current_step_id", None)
        try:
            program, _ = self.program_master.read_program(MAIN_PROGRAM)
            ret["steps"] = [s["name"] for s in program["steps"]]
            if step_id is not None and ret["active_program"] == MAIN_PROGRAM:
                # The program master's current_step_name isn't set: the step pointer's UUID names the step
                ret["current_step"] = next((s["name"] for s in program["steps"] if s["id"] == step_id), None)
        except VariableNotFound:
            ret["steps"] = None
            ret["message"] = "There is no main program yet: create it with read_program and write_program"
        except StoreError:
            pass
        return ret

    def control(self, op: str, *args) -> dict:
        self.program_master.call(op, *args)
        return self.state()
