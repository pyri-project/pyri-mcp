"""The sandbox's output, collected for get_output: pyri-mcp's MCP clients poll it instead of following it."""

import collections
import threading
import time
from typing import Optional

from pyri.client.connection import error_message
from pyri.client.sandbox import RRSandbox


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
                        self._interruptions.append(f"The output stopped ({error_message(e)}); some may be missing")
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


class OutputSandbox(RRSandbox):
    """The sandbox service, with its output collected from the first run (or get_output) on"""

    def __init__(self, connection):
        super().__init__(connection)
        self.output = OutputBuffer(self.open_output)

    def _before_start(self) -> None:
        try:
            self.output.start()
        except Exception:
            pass

    def start_output(self) -> None:
        self.output.start()

    def get_output(self, since_run: Optional[int], max_entries: int) -> dict:
        self.output.start()
        return self.output.read(since_run, max_entries)
