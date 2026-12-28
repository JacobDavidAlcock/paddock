# Paddock MCP Server

The server's instructions tell agents to use it when the person says paddock, browser harness or "use my browser",
and to prefer it over Claude in Chrome and the DevTools MCP for their logged-in sessions. `paddock setup claude --mcp`
registers it for Claude Code; `paddock setup cursor` for Cursor.

`paddock-mcp` exposes the paddock helpers as MCP tools over stdio. It reuses the helper layer, so it drives the
same daemon and browser connection as the `paddock` CLI (one Chrome Allow per run).

## Tabs

Several agents can share one MCP server (Claude Code sub-agents do). `browser_new_tab` returns a handle (`"t3"`);
pass it as `tab` on every other call. Each call runs on its own tab, so concurrent agents never land on each
other's pages. `browser_list_tabs` shows every tab, and `browser_use_tab` takes one of the person's.

## Tools

- Tabs: `browser_new_tab`, `browser_use_tab`, `browser_list_tabs`, `browser_close_tab`, `browser_mark_tab`,
  `browser_release_tabs`, `browser_name_session`
- Reading: `browser_snapshot` (compact `[r12] button "Save"` lines; `diff=true` for changes only), `browser_read`
  (main content as markdown), `browser_responses` (JSON the page fetched), `browser_page_info`, `browser_screenshot`,
  `browser_js`
- Acting: `browser_click_ref` (returns what changed), `browser_observe`, `browser_fill_ref`, `browser_click`
  (coordinates), `browser_type`, `browser_fill` (CSS selector), `browser_press`, `browser_scroll`, `browser_goto`,
  `browser_upload_file`
- The person: `browser_ask_human` (a login, MFA, a choice only they can make; they answer in a pop-up or `paddock watch`),
  `browser_annotations` (notes they left on page elements with the Chrome extension)
- Waiting: `browser_wait`, `browser_wait_for_load`, `browser_wait_for_element`
- Other: `browser_cdp` (raw CDP on the tab), `browser_http_get` (no browser), `browser_start_recording`,
  `browser_stop_recording`

Every tool returns JSON text; failures use MCP's tool-error channel and the server keeps running.

## Example flow

1. `browser_new_tab(url="https://example.com")` → `{"tab": "t3"}`
2. `browser_snapshot(tab="t3")` → `[r1] link "More information..."`
3. `browser_click_ref(ref="r1", tab="t3")`
4. `browser_snapshot(tab="t3", diff=true)`

## Client configuration

From a checkout of this repository (`/path/to/paddock`):

```bash
claude mcp add paddock -- uv run --directory /path/to/paddock --extra mcp paddock-mcp
```

Cursor and other clients (`.cursor/mcp.json` or the client's equivalent):

```json
{
  "mcpServers": {
    "paddock": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/paddock", "--extra", "mcp", "paddock-mcp"]
    }
  }
}
```

MCP Inspector: `npx @modelcontextprotocol/inspector uv run --directory /path/to/paddock --extra mcp paddock-mcp`.
