-- Rex window labels still pass through Lua; view behavior lives in the TUI tests.
local filename = debug.getinfo(1, "S").source:gsub("^@", "")
local base = filename:match("^(.*)/test/rex%-workspace/[^/]+$") or "."
local ui = dofile(base .. "/packages/coding-agent/rex-workspace/lua/ui.lua")
local safe = ui.sanitize("正文\27]52;c;AAAA\7\r\8\194\155‮")
for _, control in ipairs({"\27", "\7", "\r", "\8", "\194\155", "‮"}) do
    assert(not safe:find(control, 1, true))
end
assert(ui.clip("中é文", 3) == "中é")
assert(ui.clip("中", 1) == "")
