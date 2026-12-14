"""The PyRI sandbox, as pyri-mcp uses it: what procedures can call, the user modules' diagnostics, and running
procedures and MCP subtools.

`Sandbox` is the interface the tools use. `RRSandbox` implements it as a Robot Raconteur client of the sandbox service,
found through the device manager. The methods are blocking and thread-safe. Tests use a fake with the same methods.
"""

import collections
import json
import re
import threading
import time
from typing import List, Optional, Protocol, Sequence

from .store import DeviceManagerConnection, StoreError, _error_message, call_rr, datetime_utc_to_iso

PROCEDURE_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)?")

# The time a run gets to stop when it is aborted (a timeout, a cancelled call)
STOP_TIMEOUT = 10.0

# tech.pyri.sandbox.ProcedureOutputTypeCode
OUTPUT_OUTPUT = 1
OUTPUT_ERROR = 4
OUTPUT_TYPE_NAMES = {0: "generic", 1: "output", 2: "status", 3: "info", 4: "error", 5: "debug"}


class Sandbox(Protocol):
    def procedures(self) -> List[dict]:
        """[{name, kind (pyri, blockly or module), module, parameters: [{name, type}], doc}]"""
        ...

    def sandbox_functions(self) -> List[dict]:
        """[{name, full_signature, docstring}]: the plugin and user module sandbox functions"""
        ...

    def user_module_diagnostics(self) -> List[dict]:
        """[{message (one line), text (the full text, with any traceback), source_type ("user_module", "procedure" or
        None), source_name, line and column (from 1; 0 if unknown), related (other sources in the traceback:
        [{source_type, source_name, line}])}]"""
        ...

    def start_procedure(self, name: str, params: Sequence[str]) -> "SandboxRun":
        """Start a procedure. A run that couldn't start is returned failed, with no run number."""
        ...

    def mcp_tools(self) -> List[dict]:
        """The MCP subtools that run in the sandbox: [{name, kind, description, input_schema, source, module}]"""
        ...

    def start_mcp_tool(self, name: str, arguments: dict) -> "SandboxRun":
        """Start an MCP subtool in the sandbox. A run that couldn't start is returned failed, with no run number."""
        ...

    def stop_all(self) -> None:
        """Stop every procedure the sandbox runs, whoever started it"""
        ...

    def compile_blockly(self, blockly_json: str) -> dict:
        """Check a Blockly procedure and compile it: {python, problems, warnings, saved}"""
        ...

    def blockly_block_catalog(self) -> List[dict]:
        """The blocks' fields and inputs: see the sandbox's getf_blockly_block_catalog"""
        ...

    def start_output(self) -> None:
        """Start collecting the sandbox's output for get_output, if it isn't collected yet"""
        ...

    def get_output(self, since_run: Optional[int], max_entries: int) -> dict:
        """The collected output: see OutputBuffer.read"""
        ...


def output_entry(o) -> dict:
    """A tech.pyri.sandbox.ProcedureOutput as a dict"""
    return {
        "output_number": int(o.output_number),
        "type": OUTPUT_TYPE_NAMES.get(int(o.output_type), str(o.output_type)),
        "time": datetime_utc_to_iso(o.time),
        "procedure": o.procedure_name or "",
        "run_number": int(o.procedure_run_number or 0),
        "text": o.output or "",
        "call_path": list(o.call_path or []),
    }


class OutputBuffer:
    """The sandbox's output (getf_output), collected in a thread from the first time it is needed, so that get_output
    can return what running procedures and the main program printed. It keeps the last MAX_ENTRIES entries, and a
    cursor: each read without since_run returns the entries collected since the previous one.

    open_generator returns a new getf_output generator; Next() of it returns a list of output entries (as dicts, from
    output_entry). If the generator fails (the sandbox restarted), the next start() opens a new one."""

    MAX_ENTRIES = 2000

    def __init__(self, open_generator):
        self._open_generator = open_generator
        self._lock = threading.Lock()
        self._entries = collections.deque()
        # The sequence number of the next entry, and of the first one not read yet with the cursor
        self._next_seq = 0
        self._cursor = 0
        self._gen = None
        self._started_on = None
        self._interruptions = []

    def start(self) -> None:
        with self._lock:
            if self._gen is not None:
                return
        gen = self._open_generator()
        with self._lock:
            if self._gen is not None:
                try:
                    gen.Close()
                except Exception:
                    pass
                return
            self._gen = gen
            if self._started_on is None:
                self._started_on = time.time()
        threading.Thread(target=self._run, args=(gen,), daemon=True).start()

    def _run(self, gen):
        while True:
            try:
                lst = gen.Next()
            except Exception as e:
                with self._lock:
                    if self._gen is gen:
                        self._gen = None
                        self._interruptions.append(f"The output stopped ({_error_message(e)}); some may be missing")
                return
            self.add(lst)

    def add(self, entries) -> None:
        with self._lock:
            self._add_locked(entries)

    def _add_locked(self, entries) -> None:
        for e in entries:
            self._entries.append((self._next_seq, e))
            self._next_seq += 1
        while len(self._entries) > self.MAX_ENTRIES:
            self._entries.popleft()

    def read(self, since_run: Optional[int] = None, max_entries: int = 200) -> dict:
        """Without since_run: the entries collected since the previous read (the first max_entries of them; "more"
        says whether there are others). With since_run: the entries of that run and later ones (and of no run, such
        as status lines, after the first of them) still in the buffer; the cursor doesn't move."""
        with self._lock:
            ret = {}
            if since_run is None:
                first_seq = self._entries[0][0] if self._entries else self._next_seq
                if self._cursor < first_seq:
                    ret["dropped"] = first_seq - self._cursor
                    self._cursor = first_seq
                new = [(q, e) for q, e in self._entries if q >= self._cursor]
                out = new[:max_entries]
                if out:
                    self._cursor = out[-1][0] + 1
                ret["more"] = len(new) > len(out)
                ret["entries"] = [e for _, e in out]
            else:
                sel = []
                started = False
                for _, e in self._entries:
                    if e["run_number"] >= since_run:
                        started = True
                    if started and (e["run_number"] >= since_run or e["run_number"] == 0):
                        sel.append(e)
                ret["more"] = len(sel) > max_entries
                ret["entries"] = sel[:max_entries]
            if self._interruptions:
                ret["interruptions"] = list(self._interruptions)
                self._interruptions.clear()
            if self._started_on is not None:
                ret["collecting_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._started_on))
            return ret


class SandboxRun(Protocol):
    """A run this server started in the sandbox: a procedure or an MCP subtool. Thread-safe."""

    # The sandbox's number for the run, as in its output; None if it didn't start
    run_number: Optional[int]

    def wait(self, timeout: float) -> bool:
        """Wait up to timeout seconds for the run to end. Returns whether it has ended."""
        ...

    def abort(self, timeout: float) -> bool:
        """Stop the run, and wait up to timeout seconds for it to end. Returns whether it has ended."""
        ...

    def result(self) -> dict:
        """{status: running, success, failed or stopped; value: the procedure's result code or the subtool's
        result_json, once it succeeded; printed: what it printed (so far); error: the traceback of a failure;
        diagnostics (optional): its other error output}"""
        ...


class _OutputReader:
    """Reads the sandbox output (getf_output) in a thread while a procedure runs, so that a failed run still gives what
    it printed and its traceback. The output is shared by every run: run_procedure keeps the outputs with its run's
    number."""

    def __init__(self, sandbox_client):
        self.items = []
        self._gen = sandbox_client.getf_output()
        self._lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._closed:
            try:
                lst = self._gen.Next()
            except Exception:
                return
            with self._lock:
                self.items.extend(lst.output_list or [])

    def items_of(self, run_number):
        with self._lock:
            return [o for o in self.items if o.procedure_run_number == run_number]

    def wait_for(self, pred, timeout):
        t_end = time.monotonic() + timeout
        while time.monotonic() < t_end:
            with self._lock:
                if any(pred(o) for o in self.items):
                    return
            time.sleep(0.05)

    def close(self):
        self._closed = True
        try:
            self._gen.Close()
        except Exception:
            pass
        with self._lock:
            return list(self.items)


class RRSandboxRun:
    """A run of the sandbox service (execute_procedure or execute_mcp_tool), with its output read while it runs.
    gen: the run's generator, after the first Next (which gave the run number). value_field: the field of the final
    status that has the result. failed_prefix: the start of the error output the sandbox writes when the run fails,
    which has the traceback."""

    def __init__(self, name, failed_prefix, value_field, run_number=None, gen=None, reader=None, start_error=None):
        self.name = name
        self.run_number = run_number
        self._failed_prefix = failed_prefix
        self._value_field = value_field
        self._gen = gen
        self._reader = reader
        self._finished = threading.Event()
        self._aborted = False
        self._final = None
        if start_error is not None:
            self._final = {"status": "failed", "value": None, "printed": [], "error": start_error}
            self._finished.set()
        else:
            gen.AsyncNext(None, self._handler, -1)

    def _handler(self, res, err):
        # Not in Robot Raconteur's thread: waiting for the output and closing generators block
        threading.Thread(target=self._finish, args=(res, err), daemon=True).start()

    def _finish(self, res, err):
        try:
            ok = err is None and res is not None
            if not ok:
                self._reader.wait_for(
                    lambda o: o.procedure_run_number == self.run_number and o.output.startswith(self._failed_prefix),
                    2.0,
                )
            self._reader.close()
            mine = self._reader.items_of(self.run_number)
            if ok:
                ret = {
                    "status": "success",
                    "value": getattr(res, self._value_field),
                    "printed": list(res.printed or []),
                    "error": None,
                }
                try:
                    self._gen.Close()
                except Exception:
                    pass
            else:
                failed = [
                    o.output for o in mine if o.output_type == OUTPUT_ERROR and o.output.startswith(self._failed_prefix)
                ]
                aborted = self._aborted or "OperationAborted" in (getattr(err, "errorname", "") or "")
                ret = {
                    "status": "stopped" if aborted else "failed",
                    "value": None,
                    "printed": [o.output for o in mine if o.output_type == OUTPUT_OUTPUT],
                    # The traceback, which the exception's message doesn't have
                    "error": failed[-1] if failed else _rr_error_text(err),
                }
                other_errors = [o.output for o in mine if o.output_type == OUTPUT_ERROR and o.output not in failed]
                if other_errors:
                    ret["diagnostics"] = other_errors
        except Exception as e:
            ret = {"status": "failed", "value": None, "printed": [], "error": f"Reading the run's result: {e}"}
        self._final = ret
        self._finished.set()

    def wait(self, timeout: float) -> bool:
        return self._finished.wait(max(float(timeout), 0.0))

    def abort(self, timeout: float) -> bool:
        if self._finished.is_set():
            return True
        self._aborted = True
        try:
            self._gen.Abort()
        except Exception:
            pass
        return self._finished.wait(timeout)

    def result(self) -> dict:
        if self._finished.is_set():
            return dict(self._final)
        printed = [o.output for o in self._reader.items_of(self.run_number) if o.output_type == OUTPUT_OUTPUT]
        return {"status": "running", "value": None, "printed": printed, "error": None}


def procedure_result(name: str, run: SandboxRun, timeout: Optional[float] = None, stopped: bool = True) -> dict:
    """run_procedure's result: {name, status (success, failed or timeout), result_code, printed, error, run_number,
    diagnostics (optional)}. timeout: the run didn't end in timeout seconds and was aborted; stopped: it then ended."""
    r = run.result()
    ret = {
        "name": name,
        "status": r["status"],
        "result_code": r["value"],
        "printed": r["printed"],
        "error": r["error"],
        "run_number": run.run_number,
    }
    if r.get("diagnostics"):
        ret["diagnostics"] = r["diagnostics"]
    if timeout is not None:
        ret["status"] = "timeout"
        ret["result_code"] = None
        if stopped:
            ret["error"] = f"The procedure didn't finish in {timeout:g} s and was stopped"
        else:
            ret["error"] = (
                f"The procedure didn't finish in {timeout:g} s, and it didn't stop when asked to: the sandbox "
                "may still be running it (the sandbox stops a procedure when it calls a function; a loop "
                "that calls none can't be stopped). Stop it from the PyRI WebUI, or restart PyRI"
            )
    elif ret["status"] == "stopped":
        # Stopped by someone else (stop_all, the WebUI)
        ret["status"] = "failed"
    return ret


def params_to_strings(params) -> List[str]:
    """execute_procedure takes strings: module procedures convert them to their parameters' annotated types"""
    ret = []
    for p in params or []:
        if isinstance(p, bool):
            ret.append("true" if p else "false")
        elif isinstance(p, (int, float, str)):
            ret.append(str(p))
        else:
            raise StoreError(f"Procedure parameters must be strings, numbers or booleans, not {p!r}")
    return ret


class RRSandbox:
    """The sandbox service, through the PyRI device manager"""

    def __init__(self, connection: DeviceManagerConnection):
        self.connection = connection
        self.output = OutputBuffer(self._open_output)

    def _client(self):
        return self.connection.client("sandbox", "the PyRI sandbox")

    def _open_output(self):
        c = self._client()
        gen = call_rr(c.getf_output)

        class _Entries:
            def Next(self):
                return [output_entry(o) for o in (gen.Next().output_list or [])]

            def Close(self):
                gen.Close()

        return _Entries()

    def stop_all(self) -> None:
        c = self._client()
        call_rr(c.stop_all)

    def compile_blockly(self, blockly_json: str) -> dict:
        c = self._client()
        return json.loads(call_rr(lambda: c.compile_blockly_procedure(blockly_json)))

    def blockly_block_catalog(self) -> List[dict]:
        return self._json("getf_blockly_block_catalog")

    def start_output(self) -> None:
        self.output.start()

    def get_output(self, since_run: Optional[int], max_entries: int) -> dict:
        self.output.start()
        return self.output.read(since_run, max_entries)

    def _json(self, fn_name):
        c = self._client()
        try:
            text = call_rr(lambda: getattr(c, fn_name)())
        except AttributeError as e:
            raise StoreError(
                f"The PyRI sandbox has no {fn_name}(): it is older than pyri-mcp, update PyRI (pyri-core)"
            ) from e
        return json.loads(text)

    def procedures(self) -> List[dict]:
        return self._json("getf_procedures")

    def sandbox_functions(self) -> List[dict]:
        return self._json("getf_sandbox_functions").get("all_functions", [])

    def user_module_diagnostics(self) -> List[dict]:
        return self._json("getf_user_module_diagnostics")

    def _start(self, name, failed_prefix, value_field, execute):
        c = self._client()
        try:
            self.output.start()
        except StoreError:
            pass
        reader = _OutputReader(c)
        try:
            gen = call_rr(lambda: execute(c))
            # The first status comes at once, before the run starts: the run's number, which its output carries
            run_number = call_rr(gen.Next).procedure_run_number
        except StoreError as e:
            reader.close()
            return RRSandboxRun(name, failed_prefix, value_field, start_error=str(e))
        return RRSandboxRun(name, failed_prefix, value_field, run_number, gen, reader)

    def start_procedure(self, name: str, params: Sequence[str]) -> SandboxRun:
        return self._start(
            name,
            f'Execute procedure "{name}" failed',
            "result_code",
            lambda c: c.execute_procedure(name, list(params)),
        )

    def mcp_tools(self) -> List[dict]:
        return self._json("getf_mcp_tools")

    def start_mcp_tool(self, name: str, arguments: dict) -> SandboxRun:
        arguments_json = json.dumps(arguments or {})
        return self._start(
            name,
            f'MCP subtool "{name}" failed',
            "result_json",
            lambda c: c.execute_mcp_tool(name, arguments_json),
        )


def _rr_error_text(err) -> str:
    if err is None:
        return "The procedure failed"
    errorname = getattr(err, "errorname", "") or ""
    msg = _error_message(err)
    return f"{errorname}: {msg}" if errorname else msg


def check_procedure_name(name: str) -> Optional[str]:
    """An error message if name can't be a procedure's name (name or module.name)"""
    if not isinstance(name, str) or not PROCEDURE_NAME_RE.fullmatch(name):
        return (
            f"Invalid procedure name {name!r}: a stored procedure's name, or module.procedure for a user module "
            "procedure"
        )
    return None
