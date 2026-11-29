import asyncio

import pytest

pytest.importorskip("mcp")

from mcp_types import CallToolRequestParams

import mcp_server


def _call_tool(name: str, arguments: dict | None = None):
    params = CallToolRequestParams(name=name, arguments=arguments or {})
    return asyncio.run(mcp_server.SERVER._handle_call_tool(None, params))



def test_helper_failure_uses_mcp_tool_error(monkeypatch):
    monkeypatch.setattr(mcp_server, "ensure_daemon", lambda: None)

    def fail():
        raise RuntimeError("sentinel browser failure")

    monkeypatch.setattr(mcp_server, "page_info", fail)

    result = _call_tool("browser_page_info")

    assert result.is_error is True
    assert result.content[0].text == "Error executing tool browser_page_info: sentinel browser failure"


def test_helper_success_remains_a_normal_tool_result(monkeypatch):
    monkeypatch.setattr(mcp_server, "ensure_daemon", lambda: None)
    monkeypatch.setattr(mcp_server, "page_info", lambda: {"url": "https://example.com"})

    result = _call_tool("browser_page_info")

    assert result.is_error is False
    assert result.content[0].text == '{"url": "https://example.com"}'






def test_each_call_runs_on_its_own_tab_and_leaves_none_behind(monkeypatch):
    from paddock import helpers
    monkeypatch.setattr(mcp_server, "ensure_daemon", lambda: None)
    seen = []
    monkeypatch.setattr(mcp_server, "page_info", lambda: seen.append(helpers._TAB.get()) or {})

    _call_tool("browser_page_info", {"tab": "t3"})
    _call_tool("browser_page_info", {"tab": "t7"})
    _call_tool("browser_page_info")

    assert seen == ["t3", "t7", None]


def test_new_tab_returns_the_handle_other_tools_take(monkeypatch):
    monkeypatch.setattr(mcp_server, "ensure_daemon", lambda: None)
    monkeypatch.setattr(mcp_server, "new_tab", lambda url, **kw: "t4")
    result = _call_tool("browser_new_tab", {"url": "https://example.com"})
    assert result.content[0].text == '{"tab": "t4"}'
    tools = asyncio.run(mcp_server.SERVER.list_tools())
    takes_tab = {t.name for t in tools if "tab" in (t.input_schema or {}).get("properties", {})}
    assert {"browser_snapshot", "browser_click_ref", "browser_js", "browser_goto", "browser_login", "browser_run_workflow"} <= takes_tab


def test_prints_inside_a_tool_go_to_stderr_never_the_protocol(monkeypatch, capsys):
    import io, sys
    real = io.StringIO()
    real.buffer = io.BytesIO()
    proxy = mcp_server._ToolPrintsToStderr(real)
    monkeypatch.setattr(sys, "stdout", proxy)
    monkeypatch.setattr(mcp_server, "ensure_daemon", lambda: None)
    monkeypatch.setattr(mcp_server, "new_tab", lambda url, **kw: print("tab t4") or "t4")
    _call_tool("browser_new_tab", {"url": "https://example.com"})
    print("outside a tool")
    assert real.getvalue() == "outside a tool\n"
    assert "tab t4" in capsys.readouterr().err
    assert proxy.buffer is real.buffer


def test_the_server_tells_agents_when_to_use_it():
    text = mcp_server.INSTRUCTIONS.lower()
    assert "browser harness" in text and "logged-in" in text and "claude in chrome" in text
