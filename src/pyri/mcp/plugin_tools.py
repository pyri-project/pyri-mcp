"""Subtools: the plugins' and user modules' tools (pyri.client.tools), which the server lists with list_plugin_tools and
runs with plugin_read and plugin_action instead of adding each one to its tool list."""

from typing import Any, List

from pyri.client.tools import Tool, ToolSet
from pyri.plugins.tools import ToolImage

# How long plugin_read, plugin_action and get_plugin_action wait for a sandbox subtool or a background action before
# returning "running"
DEFAULT_SUBTOOL_WAIT = 5.0
MAX_SUBTOOL_WAIT = 30.0


def split_images(value: Any, images: List[ToolImage]) -> Any:
    """value with each ToolImage replaced by {"image": n, "mime_type": ...} (n from 1), appending them to images"""
    if isinstance(value, ToolImage):
        images.append(value)
        return {"image": len(images), "mime_type": value.mime_type}
    if isinstance(value, dict):
        return {k: split_images(v, images) for k, v in value.items()}
    if isinstance(value, list):
        return [split_images(v, images) for v in value]
    return value


class PluginTools(ToolSet):
    """The subtools, as the server's flags allow them"""

    def wrong_kind_message(self, tool: Tool, kinds: frozenset) -> str:
        if kinds == {"read"}:
            return f"{tool.name} is a {tool.kind} subtool: call it with plugin_action, not plugin_read"
        return f"{tool.name} is a read subtool: call it with plugin_read, not plugin_action"

    def not_found_message(self, name: str) -> str:
        return f"There is no subtool {name}. See list_plugin_tools."

    def not_allowed_message(self, tool: Tool) -> str:
        return f"{tool.name} is a {tool.kind} subtool, which this server's flags don't allow"
