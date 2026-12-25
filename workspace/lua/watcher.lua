-- Long-lived Rex event loop. init.lua only bootstraps this process.
local module = rex.args.module or (debug.getinfo(1, "S").source:gsub("^@", ""):match("^(.*)/lua/[^/]+$"))
assert(module, "Missing Rex Agent Workspace module path")
local Controller = dofile(module .. "/lua/controller.lua")
local handle, controller
local pending, discarding = "", false
local stopping = false
local limit = 1024 * 1024

local function log(message)
  rex.log("warn", "rex-agent-workspace: " .. tostring(message))
end

local function send(command)
  if not handle or not handle:running() then return false end
  local data, err = rex.json.encode(command)
  if not data then log(err); return false end
  local ok, write_err = handle:write(data .. "\n")
  if not ok then log(write_err) end
  return ok
end

local function stop()
  if stopping then return end
  stopping = true
  if controller then controller:shutdown() end
  send({ type = "stop" })
end

local function event(data)
  local value, err = rex.json.decode(data)
  if type(value) ~= "table" then log(err or "Invalid worker event"); return end
  if value.type == "ready" then
    if not controller then
      controller = Controller.new(rex, send, module, value.pid, {
        python = rex.args.python, state_dir = rex.args.state_dir, rex = rex.args.rex_binary,
        ui_mode = value.uiMode,
      })
      if type(value.managed) == "table" then
        controller:load_managed(value.managed)
      end
    end
  elseif value.type == "shutdown" then stop()
  elseif controller and not stopping then
    local ok, failure = pcall(controller.event, controller, value)
    if not ok then log(failure) end
  end
end

local function receive(chunk)
  local start = 1
  while start <= #chunk do
    local ending = chunk:find("\n", start, true)
    local piece = chunk:sub(start, ending and ending - 1 or #chunk)
    if not discarding then
      if #pending + #piece > limit then
        pending, discarding = "", true
        log("Skipped worker record larger than 1 MiB")
      else pending = pending .. piece end
    end
    if not ending then break end
    if not discarding and #pending > 0 then event(pending) end
    pending, discarding, start = "", false, ending + 1
  end
end

rex.on("block_closed", function(ctx, ev)
  if controller and not stopping then controller:block_closed(ctx.session_id, ev.block_id) end
end)
rex.on("block_event", function(ctx, ev)
  if not controller or stopping or type(ev) ~= "table" then return end
  if ev.creator_name ~= "com.hanryyu.rexsidebar.panel" and ev.creator_name ~= "com.hanryyu.rexsidebar" then return end
  local kind = ev.name or ev.event or ev.type
  if kind ~= "sidebar_action" then return end
  local raw = type(ev.payload) == "table" and ev.payload.payload or nil
  if type(raw) ~= "string" or raw == "" then return end
  local ok, action = pcall(rex.json.decode, raw)
  if ok and type(action) == "table" then
    local call_ok, err = pcall(controller.sidebar_block_action, controller, ctx.session_id, ev.block_id, action)
    if not call_ok then log(err) end
  end
end)
rex.on("session_view_changed", function(ctx)
  if controller and not stopping then
    local ok, err = pcall(controller.layout_changed, controller, ctx.session_id)
    if not ok then log(err) end
  end
end)
rex.on("session_destroyed", function(_, ev)
  if not controller or stopping then return end
  local roots = {}
  for root, state in pairs(controller.roots) do
    if state.source.session == ev.session_id then roots[#roots + 1] = root end
  end
  for _, root in ipairs(roots) do controller:gone(root) end
  controller:session_destroyed(ev.session_id)
end)

local python = rex.args.python or "/usr/bin/python3"
local state_dir = rex.args.state_dir or (module:match("^(.*)/[^/]+$") .. "/state")
local scan_dir = rex.args.scan_dir or (module:match("^(.*)/[^/]+$") .. "/sources")
assert(python:sub(1, 1) == "/", "python must be absolute")
assert(state_dir:sub(1, 1) == "/", "state_dir must be absolute")
assert(scan_dir:sub(1, 1) == "/", "scan_dir must be absolute")
local candidates = {}
local function is_auto_candidate(owner)
  local name = owner.path:match("([^/]+)$")
  if not name then return false end
  local lower = name:lower()
  local script = owner.script
  if script == nil then
    if name == "agy" or name == "antigravity" or name == "codex"
        or name == "claude" or name == "claude.exe"
        or name == "opencode" or name == "omp" or name == "pi" then
      return true
    end
    if owner.path:find("/.local/share/claude/versions/", 1, true) and name:match("^%d+%.%d+%.%d+$") then
      return true
    end
    if (lower == "node" or lower == "nodejs" or lower == "bun") and owner.argv0 == "pi" then
      return true
    end
    return false
  end
  if type(script) ~= "string" then return false end
  if lower == "bun" and script:match("/packages/coding%-agent/src/cli%.ts$") then return true end
  if (lower == "node" or lower == "nodejs" or lower == "bun")
      and (
        script:find("pi-coding-agent", 1, true)
        or script:find("oh-my-pi", 1, true)
        or script:find("@openai/codex", 1, true)
        or script:match("/codex%.js$")
        or script:match("/codex$")
        or script:match("/omp%.js$")
        or script:match("/omp$")
      ) then
    return true
  end
  if lower:match("^python") and (script:match("/%.gemini/antigravity%-cli/omp%-theme%.py$")
      or script:match("/%.local/bin/agy$")) then
    return true
  end
  return false
end
rex.on("terminal.process_changed", function(ctx, ev)
  local owner, anchor, session = ev.foreground, ctx.block_id, ctx.session_id
  if stopping or not anchor or not session then return end
  if controller then
    local ok, err = pcall(controller.companion_changed, controller, session, anchor)
    if not ok then log(err) end
  end
  if type(owner) ~= "table" or type(owner.path) ~= "string" or type(owner.pid) ~= "number" then
    candidates[anchor] = nil
    return
  end
  if not is_auto_candidate(owner) then
    if candidates[anchor] ~= owner.pid then candidates[anchor] = nil end
    return
  end
  if candidates[anchor] == owner.pid then return end
  local attempt, err = rex.exec.start({python, "-B", module .. "/enroll.py",
    "--module", module, "--state-dir", state_dir, "--scan-dir", scan_dir,
    "--rex", rex.args.rex_binary or "rex", "--session", session, "--anchor", anchor,
    "--auto-pid", tostring(owner.pid)}, {detach = true, stdout = false, stderr = false, timeout = 14})
  if attempt then candidates[anchor] = owner.pid else log(err) end
end)
rex.on("block_closed", function(_, ev) candidates[ev.block_id] = nil end)

local command = { "/usr/bin/env", "REX_WORKSPACE_STATE_DIR=" .. state_dir,
  "REX_WORKSPACE_SCAN_DIR=" .. scan_dir, "REX_WORKSPACE_REX=" .. (rex.args.rex_binary or "rex"),
  "PYTHONDONTWRITEBYTECODE=1", python, "-B", module .. "/worker.py", "watch",
  "--module", module, "--state-dir", state_dir, "--scan-dir", scan_dir }
local worker, err = rex.exec.start(command, {
  detach = true, stdin = true, stdout = receive,
  stderr = function(data) io.stderr:write(data); io.stderr:flush() end,
})
assert(worker, err)
handle = worker

rex.every(0.25, function()
  if not handle:running() then
    local result = handle:wait(1)
    -- A duplicate singleton exits before ready; it owns nothing to clean up.
    if controller and not stopping then
      local ok, failure = pcall(controller.shutdown, controller)
      if not ok then log(failure) end
    end
    rex.stop(result and result.code == 0 and 0 or 1)
  end
  if controller and not stopping then
    local ok, failure = pcall(controller.tick, controller, os.clock(), os.time())
    if not ok then log(failure) end
  end
end)
