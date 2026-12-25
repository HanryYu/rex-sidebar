local base = arg[0]:match("^(.*)/tests/") or "."
local checks = 0
local function check(value, message)
  checks = checks + 1
  if not value then error(message, 2) end
end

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
  local block = { state = {}, cache = {}, options = { root = "/root" }, emitted = {} }
  function block:every() end
  function block:redraw() end
  function block:set_title() end
  function block:emit(_, event) self.emitted[#self.emitted + 1] = event.payload end
  function block:screen()
    local lines = {}
    spec.draw(self, { width = 40, height = 20, fill = function() end,
      print = function(_, _, y, ...) lines[y] = table.concat({...}) end })
    return table.concat(lines, "\n")
  end
  spec.create(block)
  return block
end

local commits = { { id = sha, short = "aaaaaaa", subject = "extend tracked" } }
local block = sidebar({ "history" }, commits)
local screen = block:screen()
check(screen:find("History", 1, true) and screen:find("extend tracked", 1, true) and screen:find("aaaaaaa", 1, true),
  "History lists each commit with its short hash")

block.state.focus_id = "history:" .. sha
spec.key(block, { key = "enter" })
check(block.emitted[1].type == "show-commit" and block.emitted[1].id == sha, "Enter opens the selected commit")

block.state.focus_id = "group:history"
spec.key(block, { key = "enter" })
check(not block:screen():find("extend tracked", 1, true), "History folds")

check(not sidebar({ "changes" }, commits):screen():find("History", 1, true), "History respects its visibility setting")
check(not sidebar({ "history" }, {}):screen():find("History", 1, true), "History is hidden without commits")

print("Lua sidebar block checks passed: " .. checks)
