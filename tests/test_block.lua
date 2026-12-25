local source = debug.getinfo(1, "S").source:gsub("^@", "")
local base = source:match("^(.*)/tests/[^/]+$") or "."
local checks = 0
local function check(value, message)
  checks = checks + 1
  if not value then error(message, 2) end
end

local saved_rex = rex
local spec
local snapshot
rex = {
  tui = { style = function() return function(text) return text end end },
  fs = {
    stat = function() return { mtime = 1, size = 1 } end,
    read = function() return "{}" end,
  },
  json = { decode = function() return snapshot end, encode = function(value) return value end },
  block_type = function(value) spec = value end,
}
dofile(base .. "/workspace/lua/block.lua")

local sha = string.rep("a", 40)
local function sidebar(entries, history)
  snapshot = { closed = false, main = {}, project = { cwd = "/repo", git = true, entries = entries, history = history } }
  local block = { state = {}, cache = {}, options = { root = "/root" }, emitted = {}, copied = {} }
  function block:every() end
  function block:redraw() end
  function block:set_title() end
  function block:copy(text) self.copied[#self.copied + 1] = text end
  function block:emit(_, event) self.emitted[#self.emitted + 1] = event.payload end
  function block:screen()
    local lines, out = {}, {}
    spec.draw(self, { width = 40, height = 20, fill = function() end,
      print = function(_, _, y, ...) lines[y] = table.concat({...}) end })
    for y = 1, 20 do out[y] = lines[y] or "" end
    return table.concat(out, "\n")
  end
  spec.create(block)
  return block
end

local commits = { { id = sha, short = "aaaaaaa", subject = "extend tracked" } }
local block = sidebar({ "history" }, commits)
local collapsed_screen = block:screen()
check(collapsed_screen:find("History", 1, true) and not collapsed_screen:find("extend tracked", 1, true),
  "History starts collapsed by default")

block.state.focus_id = "group:history"
spec.key(block, { key = "enter" })
local screen = block:screen()
check(screen:find("History", 1, true) and screen:find("extend tracked", 1, true) and screen:find("aaaaaaa", 1, true),
  "History lists each commit with its short hash when expanded")

block.state.focus_id = "history:" .. sha
spec.key(block, { key = "y" })
check(block.copied[1] == sha, "y copies the focused commit hash")
spec.key(block, { key = "enter" })
check(block.emitted[1].type == "show-commit" and block.emitted[1].id == sha, "Enter opens the selected commit")

block.state.focus_id = "group:history"
spec.key(block, { key = "enter" })
check(not block:screen():find("extend tracked", 1, true), "History folds")

check(not sidebar({ "changes" }, commits):screen():find("History", 1, true), "History respects its visibility setting")
check(not sidebar({ "history" }, {}):screen():find("History", 1, true), "History is hidden without commits")

-- Configurable defaultExpanded expands History automatically when included.
snapshot = { closed = false, main = {}, project = {
  cwd = "/repo", git = true, entries = { "history" }, history = commits,
  defaultExpanded = { "history", "pr" },
} }
local exp_block = { state = {}, cache = {}, options = { root = "/root" }, emitted = {}, copied = {} }
function exp_block:every() end
function exp_block:redraw() end
function exp_block:set_title() end
function exp_block:screen()
  local lines, out = {}, {}
  spec.draw(self, { width = 40, height = 20, fill = function() end,
    print = function(_, _, y, ...) lines[y] = table.concat({...}) end })
  for y = 1, 20 do out[y] = lines[y] or "" end
  return table.concat(out, "\n")
end
spec.create(exp_block)
check(exp_block:screen():find("extend tracked", 1, true) ~= nil, "defaultExpanded expands History on initial render")

-- Quick section jumps (Tab, mnemonic letters, and ? help overlay) without cluttering UI.
snapshot = { closed = false, main = {}, project = {
  cwd = "/repo", git = true,
  entries = { "editor", "terminal", "pr", "changes", "commit", "history" },
  editors = { { id = "zed", label = "Zed", available = true } },
  editor = { id = "zed", label = "Zed", available = true },
  prs = { { number = 42, key = "org/repo#42", title = "Add jumps", state = "open" } },
  changes = { files = 2, added = 10, removed = 2, staged = 1 },
  history = commits,
} }
local nav_block = { state = {}, cache = {}, options = { root = "/root" }, emitted = {}, copied = {} }
function nav_block:every() end
function nav_block:redraw() end
function nav_block:set_title() end
function nav_block:screen()
  local lines, out = {}, {}
  spec.draw(self, { width = 44, height = 24, fill = function() end,
    print = function(_, _, y, ...) lines[y] = table.concat({...}) end })
  for y = 1, 24 do out[y] = lines[y] or "" end
  return table.concat(out, "\n")
end
spec.create(nav_block)
spec.key(nav_block, { key = "p" })
check(nav_block.state.focus_id == "pr:org/repo#42", "p jumps directly to Pull Request")
spec.key(nav_block, { key = "c" })
check(nav_block.state.focus_id == "changes", "c jumps directly to Changes")
spec.key(nav_block, { key = "c" })
check(nav_block.state.focus_id == "commit", "second c jumps to Commit staged")
spec.key(nav_block, { key = "h" })
check(nav_block.state.focus_id == "history:" .. sha, "h auto-expands History and jumps to latest commit")
spec.key(nav_block, { key = "e" })
check(nav_block.state.focus_id == "editor", "e jumps back to Editor")
spec.key(nav_block, { key = "tab" })
check(nav_block.state.focus_id == "pr:org/repo#42", "Tab jumps to next section (PR)")
spec.key(nav_block, { key = "?" })
check(nav_block:screen():find("Keyboard shortcuts", 1, true) ~= nil, "? toggles keyboard shortcuts overlay")
spec.key(nav_block, { key = "esc" })
check(nav_block:screen():find("Keyboard shortcuts", 1, true) == nil, "Esc closes keyboard shortcuts overlay")

rex = saved_rex
print("Lua sidebar block checks passed: " .. checks)
