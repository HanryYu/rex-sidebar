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

rex = saved_rex
print("Lua sidebar block checks passed: " .. checks)
