"""The PyRI sandbox, as pyri-mcp uses it: what procedures can call, the user modules' diagnostics, and running
procedures.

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

    def run_procedure(self, name: str, params: Sequence[str], timeout: float) -> dict:
        """Run a procedure. Returns {name, status (success, failed or timeout), result_code, printed, error,
        run_number (the sandbox's number for the run, as in its output; None if it didn't start)}"""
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

    # The time a procedure gets to stop after a timeout
    STOP_TIMEOUT = 10.0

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

    def run_procedure(self, name: str, params: Sequence[str], timeout: float) -> dict:
        c = self._client()
        try:
            self.output.start()
        except StoreError:
            pass
        reader = _OutputReader(c)
        ret = {"name": name, "status": None, "result_code": None, "printed": [], "error": None, "run_number": None}
        stopped = True
        try:
            try:
                gen = call_rr(lambda: c.execute_procedure(name, list(params)))
                # The first status comes at once, before the run starts: the run's number, which its output carries
                ret["run_number"] = call_rr(gen.Next).procedure_run_number
            except StoreError as e:
                gen = None
                ret.update(status="failed", error=str(e))

            if gen is not None:
                done = threading.Event()
                result = {}

                def handler(res, err):
                    result["res"], result["err"] = res, err
                    done.set()

                gen.AsyncNext(None, handler, -1)
                if not done.wait(timeout):
                    ret["status"] = "timeout"
                    try:
                        gen.Abort()
                    except Exception:
                        pass
                    stopped = done.wait(self.STOP_TIMEOUT)
                err = result.get("err")
                res = result.get("res")
                if ret["status"] is None:
                    if err is None and res is not None:
                        ret.update(status="success", result_code=res.result_code, printed=list(res.printed or []))
                        try:
                            gen.Close()
                        except Exception:
                            pass
                    else:
                        ret.update(status="failed", error=_rr_error_text(err))
        finally:
            failed_prefix = f'Execute procedure "{name}" failed'
            if ret["status"] != "success":
                reader.wait_for(lambda o: o.output.startswith(failed_prefix), 2.0)
            outputs = reader.close()

        if ret["status"] != "success":
            if ret["run_number"]:
                mine = [o for o in outputs if o.procedure_run_number == ret["run_number"]]
            else:
                # execute_procedure itself failed: its error has no run
                mine = [o for o in outputs if o.procedure_name == name and not o.procedure_run_number]
            ret["printed"] = [o.output for o in mine if o.output_type == OUTPUT_OUTPUT]
            failed = [o.output for o in mine if o.output_type == OUTPUT_ERROR and o.output.startswith(failed_prefix)]
            if ret["status"] == "timeout":
                if stopped:
                    ret["error"] = f"The procedure didn't finish in {timeout:g} s and was stopped"
                else:
                    ret["error"] = (
                        f"The procedure didn't finish in {timeout:g} s, and it didn't stop when asked to: the sandbox "
                        "may still be running it (the sandbox stops a procedure when it calls a function; a loop "
                        "that calls none can't be stopped). Stop it from the PyRI WebUI, or restart PyRI"
                    )
            elif failed:
                # The traceback, which the exception's message doesn't have
                ret["error"] = failed[-1]
            other_errors = [o.output for o in mine if o.output_type == OUTPUT_ERROR and o.output not in failed]
            if other_errors:
                ret["diagnostics"] = other_errors
        return ret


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
