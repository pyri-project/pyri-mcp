"""Subtools: listing them, checking their arguments and running them.

Plugins such as pyri-robotics give subtools (the pyri.plugins.mcp_tools plugin type), named "<prefix>.<name>", and user
modules give subtools named "<module>.<name>" (@mcp_tool). The server lists them with list_plugin_tools and runs them
with plugin_read and plugin_action, instead of adding each one to its tool list. Client subtools run in this process;
the others run in the sandbox, which lists them."""

import inspect
import logging
import threading
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from pyri.plugins.mcp_tools import McpBackgroundAction, McpImage, McpTool, McpToolContext
from pyri.util import mcp_schema
from pyri.util.mcp_schema import json_value  # noqa: F401  (re-exported)

log = logging.getLogger(__name__)

# How long plugin_read, plugin_action and get_plugin_action wait for a sandbox subtool or a background action before
# returning "running"
DEFAULT_SUBTOOL_WAIT = 5.0
MAX_SUBTOOL_WAIT = 30.0


class SubtoolError(Exception):
    """A subtool that doesn't exist, isn't allowed, or was given bad arguments"""


def result_value(value: Any) -> Any:
    """A client subtool's result as JSON data, keeping its McpImage values (see split_images)"""
    if isinstance(value, McpImage):
        return value
    if isinstance(value, dict):
        return {str(k): result_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [result_value(v) for v in value]
    return json_value(value)


def split_images(value: Any, images: List[McpImage]) -> Any:
    """value with each McpImage replaced by {"image": n, "mime_type": ...} (n from 1), appending them to images"""
    if isinstance(value, McpImage):
        images.append(value)
        return {"image": len(images), "mime_type": value.mime_type}
    if isinstance(value, dict):
        return {k: split_images(v, images) for k, v in value.items()}
    if isinstance(value, list):
        return [split_images(v, images) for v in value]
    return value


def _summary(doc: str) -> str:
    return doc.split("\n\n", 1)[0].replace("\n", " ").strip()


class Subtool:
    """A subtool: a client subtool of a plugin installed here (function set), or a subtool the sandbox runs (a
    plugin's or a user module's, from its getf_mcp_tools)"""

    def __init__(
        self,
        name: str,
        kind: str,
        runs_in: str,
        description: str,
        input_schema: dict,
        function: Optional[Callable] = None,
        source: str = "plugin",
        module: Optional[str] = None,
    ):
        self.name = name
        self.kind = kind
        self.runs_in = runs_in
        self.description = description
        self.input_schema = input_schema
        self.function = function
        self.source = source
        self.module = module

    @classmethod
    def from_plugin(cls, name: str, tool: McpTool) -> "Subtool":
        """A client subtool of a plugin installed with pyri-mcp. Its first argument is the McpToolContext. It returns
        JSON data, or an McpBackgroundAction."""
        mcp_schema.function_parameters(tool.function, skip_first=True)
        return cls(
            name,
            tool.kind,
            "client",
            inspect.getdoc(tool.function) or "",
            mcp_schema.function_schema(tool.function, skip_first=True),
            function=tool.function,
        )

    @classmethod
    def from_sandbox(cls, entry: dict) -> "Subtool":
        return cls(
            entry["name"],
            entry["kind"],
            "sandbox",
            entry.get("description") or "",
            entry.get("input_schema") or {"type": "object"},
            source=entry.get("source") or "plugin",
            module=entry.get("module"),
        )

    @property
    def plugin(self) -> str:
        """The first part of the name: the plugin's prefix or the user module"""
        return self.name.split(".", 1)[0]

    def bind(self, arguments: Optional[dict]) -> Dict[str, Any]:
        """The arguments, checked and converted to the function's types. Raises SubtoolError. The sandbox checks its
        subtools' arguments itself."""
        if self.function is None:
            if arguments is not None and not isinstance(arguments, dict):
                raise SubtoolError(f"Bad arguments for {self.name}: they must be an object")
            return dict(arguments or {})
        try:
            return mcp_schema.bind_arguments(self.function, arguments, skip_first=True)
        except mcp_schema.ArgumentError as e:
            raise SubtoolError(f"Bad arguments for {self.name}: {e}") from e

    def entry(self, full: bool = True) -> dict:
        ret = {"name": self.name, "kind": self.kind, "runs_in": self.runs_in}
        if self.source == "user_module":
            ret["user_module"] = self.module
        if full:
            ret["description"] = self.description
            ret["input_schema"] = self.input_schema
        else:
            ret["summary"] = _summary(self.description)
        return ret


class PluginTools:
    """The subtools, as the server's flags allow them: the client subtools of the plugins installed here, and the
    subtools the sandbox runs, which it lists (asked each time, so a user module's new subtools appear at once).

    tools: the installed plugins' subtools by full name, from get_all_mcp_tools(); only the client ones are used.
    context: the McpToolContext given to client subtools. allowed_kinds: the kinds the server's flags allow.
    check_program_stopped(what): raises if the main program is running, else returns an optional warning (for run and
    write subtools). sandbox_tools(): the sandbox's getf_mcp_tools() entries; it raises if the sandbox can't be
    reached."""

    def __init__(
        self,
        tools: Dict[str, McpTool],
        context: Optional[McpToolContext],
        allowed_kinds: Iterable[str],
        check_program_stopped: Optional[Callable[[str], Optional[str]]] = None,
        sandbox_tools: Optional[Callable[[], List[dict]]] = None,
    ):
        self._context = context
        self._allowed = frozenset(allowed_kinds)
        self._check_program_stopped = check_program_stopped
        self._sandbox_tools = sandbox_tools
        self.subtools: Dict[str, Subtool] = {}
        # Subtools that couldn't be loaded, by name: why
        self.errors: Dict[str, str] = {}
        for name, tool in sorted(tools.items()):
            if tool.runs_in != "client":
                # The sandbox lists the subtools it runs, its plugins' and the user modules'
                continue
            try:
                self.subtools[name] = Subtool.from_plugin(name, tool)
            except Exception as e:
                self.errors[name] = str(e)

    def _all(self) -> Tuple[Dict[str, Subtool], Optional[str]]:
        """The client subtools and the sandbox's, and why the sandbox's couldn't be listed (or None)"""
        ret = dict(self.subtools)
        if self._sandbox_tools is None:
            return ret, None
        try:
            entries = self._sandbox_tools()
        except Exception as e:
            return ret, f"The sandbox's subtools can't be listed: {getattr(e, 'message', None) or e}"
        for e in entries:
            name = e.get("name")
            if name and name not in ret:
                try:
                    ret[name] = Subtool.from_sandbox(e)
                except Exception as ex:
                    self.errors[name] = str(ex)
        return ret, None

    def list(self, plugin: Optional[str] = None, query: Optional[str] = None, full: bool = True) -> dict:
        """{tools: the allowed subtools, of one plugin or user module (the first part of their names) or all, whose
        name or description has every word of query; sandbox_error: why the sandbox's subtools are missing}"""
        words = (query or "").lower().split()
        subtools, error = self._all()
        ret = []
        for s in sorted(subtools.values(), key=lambda s: s.name):
            if s.kind not in self._allowed:
                continue
            if plugin and s.plugin != plugin:
                continue
            text = f"{s.name} {s.description}".lower()
            if not all(w in text for w in words):
                continue
            ret.append(s.entry(full))
        out = {"tools": ret}
        if error:
            out["sandbox_error"] = error
        return out

    def get(self, name: str, kinds: Iterable[str]) -> Subtool:
        s = self.subtools.get(name)
        error = None
        if s is None:
            subtools, error = self._all()
            s = subtools.get(name)
        if s is None:
            if name in self.errors:
                raise SubtoolError(f"Subtool {name} could not be loaded: {self.errors[name]}")
            msg = f"There is no subtool {name}. See list_plugin_tools."
            if error:
                msg += f" {error}."
            raise SubtoolError(msg)
        kinds = frozenset(kinds)
        if s.kind not in kinds:
            if kinds == {"read"}:
                raise SubtoolError(f"{name} is a {s.kind} subtool: call it with plugin_action, not plugin_read")
            raise SubtoolError(f"{name} is a read subtool: call it with plugin_read, not plugin_action")
        if s.kind not in self._allowed:
            raise SubtoolError(f"{name} is a {s.kind} subtool, which this server's flags don't allow")
        return s

    def run_client(self, s: Subtool, arguments: Dict[str, Any]) -> Any:
        """Run a client subtool (in this thread) and return its result as JSON data, or the McpBackgroundAction it
        returned"""
        if self._context is None:
            raise SubtoolError("pyri-mcp has no connection to PyRI for plugin subtools")
        result = s.function(self._context, **arguments)
        if isinstance(result, McpBackgroundAction):
            return result
        try:
            return result_value(result)
        except TypeError as e:
            raise TypeError(f"The subtool returned a value that can't be written as JSON: {e}") from None

    def prepare(self, name: str, arguments: Optional[dict], kinds: Iterable[str]):
        """The subtool, its checked arguments, and a warning (or None), before running it. Raises SubtoolError, or the
        main program's error for run and write subtools."""
        s = self.get(name, kinds)
        args = s.bind(arguments)
        warning = None
        if s.kind in ("run", "write") and self._check_program_stopped is not None:
            warning = self._check_program_stopped(f"{name} is a {s.kind} subtool")
        return s, args, warning


class ClientAction:
    """A client subtool's McpBackgroundAction, running in a thread of its own. Thread-safe."""

    def __init__(self, name: str, action_id: str, action: McpBackgroundAction):
        self.name = name
        self.action_id = action_id
        self._action = action
        self._finished = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._result = None
        self._error = None
        threading.Thread(target=self._run, daemon=True, name=f"pyri-mcp {action_id}").start()

    def _run(self):
        try:
            self._result = result_value(self._action.run())
        except BaseException as e:  # noqa: B036
            self._error = e
        finally:
            self._finished.set()

    @property
    def running(self) -> bool:
        return not self._finished.is_set()

    def wait(self, timeout: float) -> bool:
        return self._finished.wait(max(float(timeout), 0.0))

    def stop(self, timeout: float = 10.0) -> bool:
        """Stop the action (once), and wait up to timeout seconds for it to end. Returns whether it ended."""
        with self._stop_lock:
            if self._finished.is_set() or self._stopped:
                return self._finished.wait(timeout)
            self._stopped = True
        try:
            self._action.stop()
        except Exception:
            log.exception("Stopping %s failed", self.name)
        return self._finished.wait(timeout)

    def result(self) -> dict:
        """{status: running, success, failed or stopped; result; progress (while running); error}"""
        if not self._finished.is_set():
            ret = {"status": "running", "result": None, "error": None}
            if self._action.progress is not None:
                try:
                    ret["progress"] = json_value(self._action.progress())
                except Exception as e:
                    ret["progress"] = None
                    ret["progress_error"] = getattr(e, "message", None) or str(e)
            return ret
        if self._error is not None:
            e = self._error
            message = getattr(e, "message", None) or str(e)
            # Stopped from elsewhere too (robotics.stop_jog, the WebUI): the action was aborted
            aborted = "OperationAborted" in ((getattr(e, "errorname", "") or "") + type(e).__name__)
            return {
                "status": "stopped" if self._stopped or aborted else "failed",
                "result": None,
                "error": f"{type(e).__name__}: {message}",
            }
        return {"status": "stopped" if self._stopped else "success", "result": self._result, "error": None}


class ConnectionContext(McpToolContext):
    """The McpToolContext of client subtools: the devices through pyri-mcp's device manager connection"""

    def __init__(self, connection, max_jog_speed: float = 25.0):
        self._connection = connection
        self._max_jog_speed = float(max_jog_speed)

    @property
    def max_jog_speed(self) -> float:
        return self._max_jog_speed

    @property
    def node(self):
        from RobotRaconteur.Client import RRN

        return RRN

    def device(self, nickname: str, timeout: float = 5) -> Any:
        return self._connection.client(nickname, f'the device "{nickname}"')

    def variable_storage(self) -> Any:
        return self._connection.client("variable_storage", "the PyRI variable storage")
