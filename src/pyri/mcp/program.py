"""The main program, checked out to `<checkout_dir>/programs/main.yaml`: its file form (pyri.client.program) with no
UUIDs, where steps are named and a jump names its target step."""

from pyri.client.errors import Conflict, VariableNotFound
from pyri.client.program import (
    MAIN_PROGRAM,
    NEW_PROGRAM_DOC,
    PROGRAM_DATATYPE,
    PROGRAM_DEVICE,
    PROGRAM_TAG,
    MainProgram as ClientMainProgram,
    ProgramError,
    ProgramMaster,
    file_to_program,
    parse_program_file,
    program_to_file,
    same_program,
)

from .procedures import ConflictError, _Checkouts, _hash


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
    """The main program tools' logic: the checkout, and pyri.client's MainProgram for the rest. known_procedures()
    returns the names of the procedures steps can run (stored and user module ones), or None if they can't be
    listed."""

    def __init__(self, checkouts: ProgramCheckouts, program_master: ProgramMaster, known_procedures=None):
        self.checkouts = checkouts
        self.program_master = program_master
        self.program = ClientMainProgram(program_master, known_procedures)

    def read(self, overwrite_local: bool = False) -> dict:
        return self.checkouts.read(MAIN_PROGRAM, overwrite_local)

    def release(self, discard: bool = False) -> dict:
        return self.checkouts.release(MAIN_PROGRAM, discard)

    def write(self, force: bool = False, while_running: bool = False) -> dict:
        try:
            check = self.program.check_write(while_running)
        except Conflict:
            raise ConflictError(
                "The main program is running: the program master would take up the change at its next step. Call "
                "stop_program (or pause_program) first, or write_program with while_running=true"
            ) from None
        ret = self.checkouts.write(MAIN_PROGRAM, force)
        if ret["result"] != "unchanged":
            ret.update(self.program.after_write(check))
        warnings = self.program.unknown_procedures()
        if warnings:
            ret["warnings"] = warnings
        return ret

    def state(self) -> dict:
        ret = self.program.state()
        if ret.get("steps") is None and "message" in ret:
            ret["message"] = "There is no main program yet: create it with read_program and write_program"
        return ret

    def control(self, op: str, *args) -> dict:
        self.program_master.call(op, *args)
        return self.state()
