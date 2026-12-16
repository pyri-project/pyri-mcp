"""MCP resources for the procedures and the globals, with change notifications from the variable storage.

- `pyri://procedures/<name>.py`: a PyRI procedure's source
- `pyri://procedures/<name>.blockly.yaml`: a Blockly procedure, as the tree a checkout has
- `pyri://globals/<name>.json`: a global variable's value and info, as get_global returns them

A ResourceWatcher follows the variable storage's getf_variable_changes generator in a thread of its own, and tells the
clients which resources changed: on the subscription bus (`subscriptions/listen`, 2026-07-28 and after), and to the
sessions that subscribed with `resources/subscribe` (the earlier protocol versions). It starts with the first
subscription. A reset, a change of the current configuration, or changes the generator missed update every resource.
"""

import json
import logging
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Tuple

from pyri.client.variables import VariableStore

logger = logging.getLogger(__name__)

PROCEDURE_URI = "pyri://procedures/{name}.py"
BLOCKLY_URI = "pyri://procedures/{name}.blockly.yaml"
GLOBAL_URI = "pyri://globals/{name}.json"

WATCHED_DEVICES = ("procedure", "globals")
# The changes that may change any variable
GLOBAL_CHANGES = ("reset", "configuration")
# How long to wait before following the changes again when the variable storage is unreachable
RETRY_SECONDS = 2.0


def variable_uris(device: str, name: str) -> List[str]:
    if device == "procedure":
        return [PROCEDURE_URI.format(name=name), BLOCKLY_URI.format(name=name)]
    if device == "globals":
        return [GLOBAL_URI.format(name=name)]
    return []


class ChangeStream(Protocol):
    def next(self) -> Tuple[bool, List[dict]]:
        """Wait for changes (a few seconds at most). Returns complete (false if changes were missed) and the
        changes: dicts with change_type (by name), device, name and old_name"""
        ...

    def close(self) -> None: ...


class ChangeSource(Protocol):
    def open(self, filter: dict) -> ChangeStream: ...


class RRChangeStream:
    def __init__(self, gen, change_types: Dict[int, str]):
        self._gen = gen
        self._types = change_types

    def next(self):
        res = self._gen.Next()
        changes = [
            {
                "change_type": self._types.get(int(c.change_type), str(c.change_type)),
                "device": c.device,
                "name": c.name,
                "old_name": c.old_name or "",
            }
            for c in (res.changes or [])
        ]
        return bool(res.complete), changes

    def close(self):
        try:
            self._gen.Close()
        except Exception:
            pass


class RRChangeSource:
    """getf_variable_changes of the variable storage, through the device manager"""

    def __init__(self, connection):
        self.connection = connection

    def open(self, filter: dict) -> RRChangeStream:
        from RobotRaconteur.Client import RRN

        c = self.connection.client("variable_storage", "the PyRI variable storage")
        types = RRN.GetConstants("tech.pyri.variable_storage", c)["VariableChangeType"]
        return RRChangeStream(c.getf_variable_changes(json.dumps(filter)), {int(v): k for k, v in types.items()})


class ResourceWatcher:
    def __init__(self, source: ChangeSource, all_uris: Callable[[], Iterable[str]]):
        """all_uris: the URIs of every procedure and global, for the changes that may change any of them"""
        self.source = source
        self.all_uris = all_uris
        self.bus = None
        self._lock = threading.Lock()
        # uri: {connection: session}. Each request has a session of its own, on its client's connection
        self._sessions: Dict[str, Dict[object, object]] = {}
        self._token = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        # Set when the thread has opened the generator: the changes after it are seen (for the tests)
        self.following = threading.Event()

    # --- In the event loop

    def start(self):
        """Start following the changes, if it hasn't started. Called in the server's event loop"""
        import anyio.lowlevel

        with self._lock:
            if self._thread is not None or self._closed:
                return
            self._token = anyio.lowlevel.current_token()
            self._thread = threading.Thread(target=self._run, name="pyri-mcp-resource-watcher", daemon=True)
            self._thread.start()

    @staticmethod
    def _key(session):
        return getattr(session, "_connection", session)

    def subscribe(self, session, uri: str):
        with self._lock:
            self._sessions.setdefault(uri, {})[self._key(session)] = session
        self.start()

    def unsubscribe(self, session, uri: str):
        with self._lock:
            s = self._sessions.get(uri)
            if s is not None:
                s.pop(self._key(session), None)
                if not s:
                    del self._sessions[uri]

    def subscribed_uris(self) -> List[str]:
        with self._lock:
            return list(self._sessions)

    async def deliver(self, uris: Iterable[str]):
        from mcp.server.subscriptions import ResourceUpdated

        for uri in uris:
            if self.bus is not None:
                await self.bus.publish(ResourceUpdated(uri=uri))
            with self._lock:
                sessions = list(self._sessions.get(uri, {}).items())
            for key, session in sessions:
                try:
                    await session.send_resource_updated(uri)
                except Exception:
                    # The client is gone: forget its subscriptions
                    with self._lock:
                        for s in self._sessions.values():
                            s.pop(key, None)
                        for u in [u for u, s in self._sessions.items() if not s]:
                            del self._sessions[u]

    def close(self):
        self._closed = True

    # --- In the watcher's thread

    def uris_for(self, complete: bool, changes: List[dict]) -> List[str]:
        """The URIs that the changes may have changed, in order, without duplicates"""
        out: Dict[str, None] = {}
        if not complete or any(c["change_type"] in GLOBAL_CHANGES for c in changes):
            try:
                for uri in self.all_uris():
                    out[uri] = None
            except Exception:
                logger.debug("Could not list the resources", exc_info=True)
            for uri in self.subscribed_uris():
                out[uri] = None
        for c in changes:
            for name in (c.get("old_name"), c.get("name")):
                if name:
                    for uri in variable_uris(c.get("device", ""), name):
                        out[uri] = None
        return list(out)

    def _run(self):
        import anyio.from_thread

        filter = {"device": {"$in": list(WATCHED_DEVICES)}}
        while not self._closed:
            stream = None
            try:
                stream = self.source.open(filter)
                self.following.set()
                while not self._closed:
                    complete, changes = stream.next()
                    if complete and not changes:
                        continue
                    uris = self.uris_for(complete, changes)
                    if not uris:
                        continue
                    try:
                        anyio.from_thread.run(self.deliver, uris, token=self._token)
                    except Exception:
                        # The server's event loop is gone
                        logger.debug("Could not deliver resource changes: stopping", exc_info=True)
                        self._closed = True
            except Exception:
                logger.debug("Following the variable changes failed", exc_info=True)
                self.following.clear()
                if not self._closed:
                    time.sleep(RETRY_SECONDS)
            finally:
                if stream is not None:
                    stream.close()


def all_resource_uris(store: VariableStore) -> List[str]:
    out = []
    for info in store.query_variables_info({"device": {"$in": list(WATCHED_DEVICES)}}):
        if info.device == "procedure":
            uri = BLOCKLY_URI if "procedure:blockly" in info.tags else PROCEDURE_URI
            out.append(uri.format(name=info.name))
        else:
            out.extend(variable_uris(info.device, info.name))
    return out


def make_watching_bus(watcher: ResourceWatcher):
    """The server's subscription bus: the first `subscriptions/listen` stream starts the watcher"""
    from mcp.server.subscriptions import InMemorySubscriptionBus

    class WatchingBus(InMemorySubscriptionBus):
        def subscribe(self, listener):
            unsubscribe = super().subscribe(listener)
            watcher.start()
            return unsubscribe

    bus = WatchingBus()
    watcher.bus = bus
    return bus
