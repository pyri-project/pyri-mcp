"""The database snapshots in git tools (the variable storage service's git), against pyri.client.testing's fake"""

import json

import pytest
from mcp import Client

from pyri.client.testing import FakeGitService
from pyri.mcp.server import create_server


def _result(r):
    assert not r.is_error, r.content
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get("result", sc)
    return json.loads(r.content[0].text)


def _error(r):
    assert r.is_error, r.content
    return r.content[0].text


@pytest.fixture
def git():
    return FakeGitService()


async def test_git_tools(store, git, tmp_path):
    server = create_server(store, tmp_path / "checkout", git=git)
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        for name in ("git_status", "get_git_settings"):
            assert tools[name].annotations.read_only_hint is True
        assert tools["git_import"].annotations.destructive_hint is True
        assert tools["git_snapshot"].annotations.destructive_hint is False
        assert "token" not in " ".join(tools)

        assert _result(await client.call_tool("git_status", {}))["enabled"]
        s = _result(
            await client.call_tool("set_git_settings", {"remote_url": "https://example.com/c.git", "lfs": True})
        )
        assert s["remote_url"] == "https://example.com/c.git" and s["lfs"] and s["branch"] == "main"
        assert "user name or token" in _error(
            await client.call_tool("set_git_settings", {"remote_url": "https://u:p@example.com/c.git"})
        )
        assert not _result(await client.call_tool("get_git_settings", {}))["has_token"]

        first = _result(await client.call_tool("git_snapshot", {"message": "first"}))
        assert first["pushed"] and not first["nothing_to_commit"]
        git.tree["globals/count"] = "5"
        _result(await client.call_tool("git_snapshot", {"message": "second", "push": False}))
        history = _result(await client.call_tool("git_history", {"count": 5}))
        assert [c["message"] for c in history] == ["second", "first"]

        # A dry run by default
        plan = _result(await client.call_tool("git_import", {"commit": first["commit"][:8]}))
        assert plan["dry_run"] and not plan["applied"] and not plan["ok"]
        assert git.tree["globals/count"] == "5"
        r = _result(
            await client.call_tool(
                "git_import",
                {"commit": first["commit"], "select": ["globals/"], "overwrite": True, "dry_run": False},
            )
        )
        assert r["applied"] and git.tree["globals/count"] == "3"
        assert "No such commit" in _error(await client.call_tool("git_import", {"commit": "nope"}))

        git.enabled = False
        assert "no git folder" in _error(await client.call_tool("git_history", {}))


async def test_git_read_only(store, git, tmp_path):
    server = create_server(store, tmp_path / "checkout", git=git, read_only=True)
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert {"git_status", "get_git_settings", "git_history"} <= names
    assert not {"set_git_settings", "git_snapshot", "git_import"} & names


async def test_git_without_connection(store, tmp_path):
    async with Client(create_server(store, tmp_path / "checkout")) as client:
        assert "no connection" in _error(await client.call_tool("git_status", {}))
