-- Rex owns the workspace: the agent bridge never creates or manipulates panes.
local Controller = {}
Controller.__index = Controller
local terminal = "com.superlogical.terminal"
local lua_panel_creator = "com.hanryyu.rexsidebar"
local lua_panel_block = "com.hanryyu.rexsidebar.panel"
local terminal_ratio = 5 / 6
local restore_sweep_delay = 6
local idle_shells = {
  sh = true, zsh = true, bash = true, fish = true, dash = true,
  ksh = true, tcsh = true, csh = true, nu = true, elvish = true, pwsh = true,
}
local floating_observer_labels = {
  Changes = true,
  Task = true,
  Subagent = true,
  ["Pull Request"] = true,
  ["Sidebar Settings"] = true,
}
local dir = debug.getinfo(1, "S").source:match("^@?(.*/)") or "./"
local ui = dofile(dir .. "ui.lua")

local function managed_key(session, anchor)
  return tostring(session) .. "\0" .. tostring(anchor)
end

local function is_not_found_error(err)
  if type(err) ~= "string" then return false end
  local lower = err:lower()
  return lower:find("not_found", 1, true) ~= nil
    or lower:find("not found", 1, true) ~= nil
    or lower:find("session_not_found", 1, true) ~= nil
end

local function proc_name(item)
  if type(item) ~= "table" then return nil end
  local raw = type(item.name) == "string" and item.name ~= "" and item.name
    or (type(item.path) == "string" and item.path:match("([^/]+)$"))
  if type(raw) ~= "string" or raw == "" then return nil end
  return raw:gsub("^%-+", ""):lower()
end

local function is_idle_shell_process(process)
  if type(process) ~= "table" then return false end
  if process.last_exit ~= nil then return true end
  if process.foreground == nil then return true end
  local fg = proc_name(process.foreground)
  if not fg or not idle_shells[fg] then return false end
  for _, item in ipairs(process.ancestors or {}) do
    local ancestor = proc_name(item)
    if ancestor and ancestor ~= "login" then return false end
  end
  return true
end

local function has_managed_fields(entry)
  if type(entry) ~= "table" then return false end
  return entry.panel ~= nil or entry.detail ~= nil or entry.preview ~= nil
    or entry.settingsPane ~= nil or entry.terminal ~= nil
    or entry.widthOverride ~= nil or entry.customLabel == true
end

local function has_managed_observers(entry)
  if type(entry) ~= "table" then return false end
  return entry.panel ~= nil or entry.detail ~= nil or entry.preview ~= nil or entry.settingsPane ~= nil
end

local function blocks(node, out)
  out = out or {}
  if type(node) ~= "table" then return out end
  if node.block_id then out[#out + 1] = node.block_id end
  if node.split then blocks(node.split.before, out); blocks(node.split.after, out) end
  return out
end

local function window_of(view, id)
  for _, window in ipairs(view.windows or {}) do
    for _, layer in ipairs(window.layers or {}) do
      for _, block in ipairs(blocks(layer.layout)) do
        if block == id then return window end
      end
    end
  end
end

local function agent_of(state, key)
  if not key then return nil end
  for _, agent in ipairs(state.source.agents or {}) do
    if agent.key == key then return agent end
  end
end

local function effective_cwd(state)
  local project = type(state.project) == "table" and state.project or nil
  if project and project.cwdMissing == true then
    local home = os.getenv("HOME")
    return (type(home) == "string" and home ~= "") and home or "/"
  end
  if project and type(project.cwd) == "string" and project.cwd ~= "" then
    return project.cwd
  end
  return state.source.main.cwd
end

local function window_label(state)
  local main = state.source.main
  local label = type(main.title) == "string" and main.title:match("^%s*(.-)%s*$") or ""
  if label == "" then label = main.cwd:match("([^/]+)/?$") or "OMP" end
  label = ui.clip(ui.sanitize(label:sub(1, 128), true), 64):match("^%s*(.-)%s*$")
  return label ~= "" and label or "OMP"
end


function Controller.new(api, send, module, worker_pid, options)
  options = options or {}
  return setmetatable({ api = api, send = send, module = module, worker_pid = worker_pid,
    python = options.python or "/usr/bin/python3",
    state_dir = options.state_dir or os.getenv("REX_WORKSPACE_STATE_DIR") or (module:match("^(.*)/[^/]+$") .. "/state"),
    ui_mode = (options.ui_mode == "tui") and "tui" or "native",
    roots = {}, managed = {}, managed_encoded = nil, sweep_pending = false, sweep_after = nil,
    stopping = false, rex_binary = options.rex or os.getenv("REX_WORKSPACE_REX") or "rex" }, Controller)
end

function Controller:managed_list()
  local list = {}
  for key, entry in pairs(self.managed) do
    if has_managed_fields(entry) then
      list[#list + 1] = entry
    else
      self.managed[key] = nil
    end
  end
  table.sort(list, function(a, b)
    if a.session ~= b.session then return tostring(a.session) < tostring(b.session) end
    return tostring(a.anchor) < tostring(b.anchor)
  end)
  return list
end

function Controller:load_managed(entries, wall_now)
  self.managed = {}
  local has_observers = false
  if type(entries) == "table" then
    for _, item in ipairs(entries) do
      if type(item) == "table" and type(item.session) == "string" and item.session ~= ""
          and type(item.anchor) == "string" and item.anchor ~= "" then
        local record = {
          session = item.session,
          anchor = item.anchor,
          pid = type(item.pid) == "number" and item.pid > 0 and item.pid or nil,
          panel = type(item.panel) == "string" and item.panel ~= "" and item.panel or nil,
          detail = type(item.detail) == "string" and item.detail ~= "" and item.detail or nil,
          preview = type(item.preview) == "string" and item.preview ~= "" and item.preview or nil,
          previewLayer = type(item.previewLayer) == "string" and item.previewLayer ~= "" and item.previewLayer or nil,
          settingsPane = type(item.settingsPane) == "string" and item.settingsPane ~= "" and item.settingsPane or nil,
          settingsLayer = type(item.settingsLayer) == "string" and item.settingsLayer ~= "" and item.settingsLayer or nil,
          terminal = type(item.terminal) == "string" and item.terminal ~= "" and item.terminal or nil,
          widthOverride = type(item.widthOverride) == "number" and item.widthOverride % 1 == 0
            and item.widthOverride >= 15 and item.widthOverride <= 35 and item.widthOverride or nil,
          windowLabel = type(item.windowLabel) == "string" and item.windowLabel ~= "" and item.windowLabel or nil,
          customLabel = item.customLabel == true and true or nil,
        }
        if has_managed_fields(record) then
          self.managed[managed_key(record.session, record.anchor)] = record
          if has_managed_observers(record) then has_observers = true end
        end
      end
    end
  end
  self.managed_encoded = self.api.json.encode(self:managed_list())
  if has_observers then
    self.sweep_pending = true
    self.sweep_after = (wall_now or os.time()) + restore_sweep_delay
  else
    self.sweep_pending = false
    self.sweep_after = nil
  end
end

function Controller:flush_managed()
  local list = self:managed_list()
  local encoded = self.api.json.encode(list)
  if encoded == self.managed_encoded then return end
  self.managed_encoded = encoded
  self.send({ type = "managed", entries = list })
end

function Controller:sync_managed(state)
  local key = managed_key(state.source.session, state.source.anchor)
  local unclosed = state.unclosed or {}
  local record = {
    session = state.source.session,
    anchor = state.source.anchor,
    pid = state.source.pid,
    panel = state.panel or unclosed.panel,
    detail = state.detail or unclosed.detail,
    preview = state.preview or unclosed.preview,
    previewLayer = state.preview_layer or unclosed.preview_layer,
    settingsPane = state.settings_pane or unclosed.settings_pane,
    settingsLayer = state.settings_layer or unclosed.settings_layer,
    terminal = state.project_terminal,
    widthOverride = state.width_override,
    windowLabel = state.window_label,
    customLabel = state.custom_label == true and true or nil,
  }
  if has_managed_fields(record) then
    self.managed[key] = record
  else
    self.managed[key] = nil
  end
  self:flush_managed()
end

function Controller:session_destroyed(session)
  local changed = false
  for key, entry in pairs(self.managed) do
    if entry.session == session then
      self.managed[key] = nil
      changed = true
    end
  end
  if changed then self:flush_managed() end
end

function Controller:call(method, args)
  local value, err = self.api.call(method, args)
  if not value then error(tostring(err or method .. " returned no result"), 0) end
  return value
end

function Controller:view(state)
  local result = self:call("session.view", { session_id = state.source.session })
  return result.view or result
end

function Controller:sync_label(state)
  if (state.source.provider or "omp") ~= "omp" then return end
  if not state.window or state.custom_label then return end
  local label = window_label(state)
  if label == state.window_label then return end
  local window = window_of(self:view(state), state.source.anchor)
  if not window or window.window_id ~= state.window then return end
  if state.window_label and window.label ~= state.window_label then
    state.custom_label = true
    return
  end
  self:call("session.set_window_label", { session_id = state.source.session,
    window_id = state.window, label = label })
  state.window_label = label
end

function Controller:foreground(state, owner, window, block)
  window, block = window or state.window, block or state.source.anchor
  self:call("session.focus_block", { session_id = state.source.session, block_id = block })
  local _, err = ui.select_window(self.api, state.source.session, owner, window, block)
  if err then self:notice(state, "Cannot switch to workspace: " .. tostring(err), true) end
end

function Controller:open_terminal(state)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  local view, anchor = self:valid_anchor(state)
  if not state.project_terminal or window_of(view, state.project_terminal) ~= anchor then
    local created = self:call("session.new_split", { session_id = state.source.session,
      anchor_id = state.source.anchor, direction = "vertical", side = "after", ratio = terminal_ratio, focus = false,
      layout = self.api.layout.block { flavor = terminal .. ".shell", label = "Terminal",
        options = { cwd = effective_cwd(state) } } })
    state.project_terminal = created.block_ids[1]
    -- The GUI may mount the terminal with its equal-split default.
    state.terminal_settle_until = os.time() + 3
    self:disown(state, state.project_terminal)
  end
  self:foreground(state, ui.anchor_owner(anchor, state.source.anchor), anchor.window_id, state.project_terminal)
  self:publish(state)
end

function Controller:log(message)
  if self.api.log then self.api.log("warn", "rex-agent-workspace: " .. tostring(message)) end
end

function Controller:emit(state, kind, extra)
  local command = extra or {}
  command.type, command.root = kind, state.root
  self.send(command)
end

function Controller:write(state, name, data)
  local encoded = self.api.json.encode(data)
  state.serialized = state.serialized or {}
  if state.serialized[name] == encoded then return end
  state.serialized[name] = encoded
  self:emit(state, "publish", { name = name, data = data })
  if name == "view.json" and state.panel and state.panel_kind == "lua" and self.api.block and self.api.block.call then
    pcall(self.api.block.call, lua_panel_creator, "refresh", {
      session_id = state.source.session, block_id = state.panel })
  end
end

local function companion_kind(label, process)
  local function match_value(value)
    if type(value) ~= "string" or value == "" then return nil end
    local lower = value:lower()
    local base = lower:match("([^/]+)$") or lower
    if base == "terminal-browser" or lower:find("terminal-browser", 1, true) then return "browser" end
    if base == "terminal-phone" or lower:find("terminal-phone", 1, true) then return "phone" end
  end
  if type(process) == "table" then
    for _, key in ipairs({ "foreground", "child" }) do
      local item = process[key]
      if type(item) == "table" then
        for _, field in ipairs({ "path", "name", "argv0", "script" }) do
          local kind = match_value(item[field])
          if kind then return kind end
        end
      end
    end
  end
  return match_value(label)
end

local function script_pane_list(state)
  local list = {}
  for _, item in pairs(state.script_panes or {}) do
    list[#list + 1] = { id = item.id, blockId = item.blockId, label = item.label }
  end
  table.sort(list, function(a, b)
    if a.label ~= b.label then return tostring(a.label) < tostring(b.label) end
    return tostring(a.id) < tostring(b.id)
  end)
  return list
end

function Controller:refresh_companions(state, view)
  if state.hidden or not state.panel then
    state.companions = {}
    return false
  end
  if not view then
    local ok, loaded = pcall(self.view, self, state)
    if not ok then return false end
    view = loaded
  end
  local window = window_of(view, state.source.anchor)
  if not window then return false end
  local managed = {
    [state.source.anchor] = true,
    [state.panel] = true,
  }
  if state.detail then managed[state.detail] = true end
  if state.preview then managed[state.preview] = true end
  if state.project_terminal then managed[state.project_terminal] = true end
  if state.settings_pane then managed[state.settings_pane] = true end
  local changed = false
  if state.script_panes then
    for sid, pane in pairs(state.script_panes) do
      if window_of(view, pane.blockId) == window then
        managed[pane.blockId] = true
      else
        state.script_panes[sid] = nil
        changed = true
      end
    end
  end
  local labels = {}
  local ordered = {}
  local seen = {}
  for _, layer in ipairs(window.layers or {}) do
    for _, meta in ipairs(layer.blocks or {}) do
      if meta.block_id then labels[meta.block_id] = meta.label end
    end
    for _, id in ipairs(blocks(layer.layout)) do
      if not managed[id] and not seen[id] then
        seen[id] = true
        ordered[#ordered + 1] = id
      end
    end
  end
  local companions = {}
  for _, id in ipairs(ordered) do
    local label = labels[id]
    local ok, process = pcall(self.api.block.call, terminal, "process", {
      session_id = state.source.session, block_id = id })
    if not ok then process = nil end
    local kind = companion_kind(label, process)
    if kind then
      local title = kind == "browser" and "Browser" or "Phone"
      local extra = type(label) == "string" and ui.sanitize(label, true):match("^%s*(.-)%s*$") or ""
      local lower_extra = extra:lower()
      if extra ~= "" and lower_extra ~= "shell" and lower_extra ~= "terminal"
          and lower_extra ~= "terminal-browser" and lower_extra ~= "terminal-phone" then
        title = title .. " · " .. ui.clip(extra, 32)
      end
      companions[#companions + 1] = {
        id = id, kind = kind, label = title, detail = kind, blockId = id,
      }
    end
  end
  local prev = self.api.json.encode(state.companions or {})
  local next_encoded = self.api.json.encode(companions)
  state.companions = companions
  return changed or prev ~= next_encoded
end

function Controller:companion_changed(session, block_id)
  local view
  for _, state in pairs(self.roots) do
    if state.source.session == session and state.panel and not state.hidden and block_id ~= state.panel then
      if not view then
        local ok, loaded = pcall(self.view, self, state)
        if not ok then return end
        view = loaded
      end
      if self:refresh_companions(state, view) then
        self:publish(state)
      end
    end
  end
end

function Controller:focus_companion(state, id)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  if type(id) ~= "string" or id == "" then error("Invalid view ID", 0) end
  local view, window = self:valid_anchor(state)
  self:refresh_companions(state, view)
  local matched = false
  for _, item in ipairs(state.companions or {}) do
    if item.id == id then matched = true; break end
  end
  if not matched or window_of(view, id) ~= window then
    self:publish(state)
    error("The linked view is no longer open in this tab", 0)
  end
  self:foreground(state, ui.anchor_owner(window, state.source.anchor), window.window_id, id)
end

function Controller:open_settings(state)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  local view, window = self:valid_anchor(state)
  if state.settings_pane and window_of(view, state.settings_pane) == window then
    self:foreground(state, ui.anchor_owner(window, state.source.anchor), window.window_id, state.settings_pane)
    return
  end
  local command = {
    "/usr/bin/env",
    "REX_WORKSPACE_STATE_DIR=" .. self.state_dir,
    "REX_WORKSPACE_REX=" .. self.rex_binary,
    "PYTHONDONTWRITEBYTECODE=1",
    self.python, "-B", self.module .. "/worker.py", "settings",
    "--module", self.module, "--state-dir", self.state_dir,
  }
  local created = self:call("session.new_layer", {
    session_id = state.source.session,
    window_id = window.window_id,
    bounds = { 0.30, 0.08, 0.40, 0.84 },
    focus = true,
    layout = self.api.layout.block {
      flavor = terminal .. ".shell",
      label = "Sidebar Settings",
      options = {
        shell = "none",
        exit = { on_completion = true, quick_exit_threshold_ms = 0 },
        command = command,
      },
    },
  })
  state.settings_pane, state.settings_layer = created.block_ids[1], created.layer_id
  if state.unclosed then state.unclosed.settings_pane, state.unclosed.settings_layer = nil, nil end
  self:disown(state, state.settings_pane)
  self:sync_managed(state)
end

function Controller:open_script_terminal(state, spec)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  if type(spec) ~= "table" or type(spec.id) ~= "string" or type(spec.argv) ~= "table" or #spec.argv == 0
      or type(spec.cwd) ~= "string" or spec.cwd == "" then
    error("Invalid script launch specification", 0)
  end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window then
    error("The workspace panel is no longer in its source window", 0)
  end
  state.script_panes = state.script_panes or {}
  local existing = state.script_panes[spec.id]
  if existing and window_of(view, existing.blockId) == window then
    local ok, process = pcall(self.api.block.call, terminal, "process", {
      session_id = state.source.session, block_id = existing.blockId })
    if ok and type(process) == "table" and process.last_exit == nil then
      self:foreground(state, ui.anchor_owner(window, state.source.anchor), window.window_id, existing.blockId)
      return
    end
    self:close_block(state, existing.blockId)
    state.script_panes[spec.id] = nil
  end
  local options = {
    shell = "none",
    cwd = spec.cwd,
    command = spec.argv,
    exit = { on_completion = false },
  }
  if type(spec.env) == "table" and next(spec.env) ~= nil then
    options.env = spec.env
  end
  local label = ui.clip(ui.sanitize(tostring(spec.label or "Script"), true), 48)
  if label == "" then label = "Script" end
  local created = self:call("session.new_split", {
    session_id = state.source.session,
    anchor_id = state.panel,
    direction = "vertical",
    side = "after",
    ratio = 0.52,
    focus = true,
    layout = self.api.layout.block {
      flavor = terminal .. ".shell",
      label = label,
      options = options,
    },
  })
  local block_id = created.block_ids[1]
  state.script_panes[spec.id] = {
    id = spec.id,
    blockId = block_id,
    label = label,
    command = type(spec.command) == "string" and spec.command or "",
    cwd = spec.cwd,
  }
  self:disown(state, block_id)
  self:notice(state, "Running " .. label .. " in pane")
  self:publish(state)
end

function Controller:script_pane_snapshot(state, pane, stopped)
  local running = false
  local pid, exit_code = nil, nil
  if not stopped and pane.blockId then
    local ok, process = pcall(self.api.block.call, terminal, "process", {
      session_id = state.source.session, block_id = pane.blockId })
    if ok and type(process) == "table" then
      local proc = process.foreground or process.child
      if type(proc) == "table" and type(proc.pid) == "number" then pid = proc.pid end
      if type(process.last_exit) == "table" then
        exit_code = process.last_exit.exit_code
        running = false
      else
        running = true
      end
    end
  end
  local task_state = stopped and "stopped" or (running and "running" or (exit_code == 0 and "done" or "failed"))
  local lines = {
    "Interactive terminal pane (" .. tostring(pane.blockId or "closed") .. ")",
    "",
    running and "Status: running in interactive Rex pane." or (stopped and "Status: stopped and pane closed." or "Status: process exited."),
    "Shortcuts: f Focus pane · x Stop · X Force kill · r Restart · Esc Close",
  }
  return {
    id = pane.id,
    label = pane.label,
    kind = "script-pane",
    command = pane.command or "",
    cwd = pane.cwd or "",
    pid = pid,
    state = task_state,
    exitCode = exit_code,
    stoppable = running,
    restartable = true,
    focusable = not stopped,
    text = table.concat(lines, "\n"),
  }
end

function Controller:open_script_pane(state, id)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  if type(id) ~= "string" or id == "" then error("Invalid script pane ID", 0) end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window or state.window ~= window.window_id then
    error("The workspace panel is no longer in its source window", 0)
  end
  local pane = state.script_panes and state.script_panes[id]
  if not pane or window_of(view, pane.blockId) ~= window then
    if state.script_panes then state.script_panes[id] = nil end
    self:publish(state)
    error("The script pane is closed", 0)
  end
  self:close_preview(state, false)
  state.task_seq = (state.task_seq or 0) + 1
  state.task_token = state.task_seq
  state.preview_script_pane = id
  local snapshot = self:script_pane_snapshot(state, pane, false)
  self:preview(state, { type = "task", taskToken = state.task_token, task = snapshot })
end

function Controller:stop_script_pane(state, id)
  local pane = state.script_panes and state.script_panes[id]
  if not pane then error("The script pane is already closed", 0) end
  self:close_block(state, pane.blockId)
  state.script_panes[id] = nil
  local snapshot = self:script_pane_snapshot(state, pane, true)
  if state.preview and state.preview_kind == "task" and state.preview_script_pane == id then
    self:write(state, "task.json", { v = 1, task = snapshot })
  end
  self:notice(state, "Stopped " .. tostring(pane.label or id))
  self:publish(state)
end

function Controller:focus_script_pane(state, id)
  if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
  if type(id) ~= "string" or id == "" then error("Invalid script pane ID", 0) end
  local view, window = self:valid_anchor(state)
  local pane = state.script_panes and state.script_panes[id]
  if not pane or window_of(view, pane.blockId) ~= window then
    if state.script_panes then state.script_panes[id] = nil end
    self:publish(state)
    error("The script pane is closed", 0)
  end
  self:foreground(state, ui.anchor_owner(window, state.source.anchor), window.window_id, pane.blockId)
end

function Controller:publish(state)
  local source = state.source
  self:write(state, "workspace.json", { v = 2, controller = "lua", pid = self.worker_pid,
    renderer = "ratatui",
    ompPid = source.pid, session = source.session, anchor = source.anchor,
    sessionId = source.sessionId, panel = state.panel, panelKind = state.panel_kind, detail = state.detail,
    taskId = source.taskId,
    preview = state.preview, previewLayer = state.preview_layer, window = state.window,
    previewKind = state.preview_kind,
    windowLabel = state.window_label, customLabel = state.custom_label,
    terminal = state.project_terminal,
    widthOverride = state.width_override,
    selected = state.selected, requestSeq = state.request_seq, hidden = state.hidden,
    sidebarPercent = state.width })
  self:write(state, "view.json", { v = 1, root = state.root, main = source.main,
    sessionFile = source.sessionFile, ompExecutable = source.ompExecutable, taskId = source.taskId,
    agentDir = source.agentDir,
    provider = source.provider, capabilities = source.capabilities or {}, scriptCuration = source.scriptCuration,
    diagnostics = source.diagnostics or {},
    companions = state.companions or {},
    scriptPanes = script_pane_list(state),
    project = state.project or {}, agents = source.agents or {}, selected = state.selected,
    notice = state.notice, noticeError = state.notice_error, closed = state.hidden or self.stopping })
  self:sync_managed(state)
end

function Controller:notice(state, text, is_error)
  state.notice, state.notice_error = tostring(text or ""), is_error == true
  self:publish(state)
end

function Controller:valid_anchor(state)
  self:call("session.attach", { session_id = state.source.session })
  local process, err = self.api.block.call(terminal, "process", {
    session_id = state.source.session, block_id = state.source.anchor })
  if not process then error(tostring(err or "The conversation pane is unavailable"), 0) end
  local candidates = { process.child or {}, process.foreground or {} }
  for _, item in ipairs(process.ancestors or {}) do candidates[#candidates + 1] = item end
  for _, item in ipairs(candidates) do
    if item.pid == state.source.pid then
      local view = self:view(state)
      local window = window_of(view, state.source.anchor)
      if not window then error("The conversation pane is not placed in a window", 0) end
      return view, window
    end
  end
  error("The anchor pane does not belong to this conversation; no layout was changed", 0)
end

function Controller:supports_lua_panel()
  local mode = (os.getenv("REX_SIDEBAR_BLOCK_MODE") or "auto"):lower()
  if mode == "terminal" then return false end
  if mode ~= "lua" and self.ui_mode == "tui" then return false end
  if self.lua_creator_available ~= nil then return self.lua_creator_available end
  local ok, result = pcall(self.api.call, "block_creator.list", {})
  if not ok or type(result) ~= "table" then
    self.lua_creator_available = false
    return false
  end
  for _, creator in ipairs(result.creators or {}) do
    if type(creator) == "table" then
      if creator.name == lua_panel_block then
        self.lua_creator_available = true
        return true
      end
      for _, flavor in ipairs(creator.flavors or {}) do
        if type(flavor) == "table" and (flavor.flavor == lua_panel_block or flavor.name == lua_panel_block) then
          self.lua_creator_available = true
          return true
        end
      end
    end
  end
  self.lua_creator_available = false
  return false
end

function Controller:set_ui_mode(mode)
  local normalized = (mode == "tui") and "tui" or "native"
  if self.ui_mode == normalized then return end
  self.ui_mode = normalized
  local desired = self:supports_lua_panel() and "lua" or "terminal"
  for _, state in pairs(self.roots) do
    if state.panel and not state.hidden and state.panel_kind ~= desired then
      local old_panel = state.panel
      state.panel = nil
      self:close_block(state, old_panel)
      local ok, err = pcall(self.show, self, state, true)
      if not ok then self:log(err) end
    end
  end
end

function Controller:layout(program, state, label)
  if program == "detail" then
    if (state.source.provider or "omp") ~= "omp" then error("Native details require native OMP", 0) end
    return self.api.layout.block { flavor = terminal .. ".shell", label = label,
      options = { shell = "none", cwd = effective_cwd(state),
        command = { state.source.ompExecutable, "rex-view", "--root", state.root, "--module", self.module } } }
  end
  if program == "panel" and self:supports_lua_panel() then
    state.panel_kind = "lua"
    return self.api.layout.block { flavor = lua_panel_block, label = label,
      options = { root = state.root } }
  end
  if program == "panel" then state.panel_kind = "terminal" end
  return self.api.layout.block { flavor = terminal .. ".shell", label = label,
    options = { shell = "none", cwd = effective_cwd(state),
      command = { self.module .. "/tui-entry", program, state.root, "request",
        self.python, "-B", self.module .. "/worker.py", "request", "--root", state.root,
        "--module", self.module, "--state-dir", self.state_dir,
        "--view", program == "panel" and "panel" or "preview" } } }
end

function Controller:disown(state, id)
  -- Release only the new observer pane, never every block in the session.
  local _, err = self.api.call("session.disown_block", {
    session_id = state.source.session, block_ids = { id } })
  if err then self:log(err) end
end

function Controller:close_block_in_session(session, id)
  if not id then return true end
  local value, err = self.api.call("block.close", {
    session_id = session, block_id = id })
  if value then return true end
  if is_not_found_error(err) then return true end
  if err then self:log(err) end
  return false
end

function Controller:close_layer_in_session(session, layer_id, block_id)
  if layer_id then
    local value, err = self.api.call("session.close_layer", {
      session_id = session, layer_id = layer_id })
    if value or is_not_found_error(err) then return true end
    if err then self:log(err) end
    return false
  end
  return self:close_block_in_session(session, block_id)
end

function Controller:close_block(state, id)
  return self:close_block_in_session(state.source.session, id)
end

function Controller:close_detail(state)
  local id = state.detail
  state.detail, state.selected = nil, nil
  state.unclosed = state.unclosed or {}
  if id and not self:close_block(state, id) then
    state.unclosed.detail = id
  else
    state.unclosed.detail = nil
  end
end

function Controller:stop_task(state)
  local token = state.task_token
  state.task_token = nil
  if token then self:emit(state, "project", { request = { type = "close-task", taskToken = token } }) end
end

function Controller:stop_pr(state)
  local token = state.pr_token
  state.pr_token = nil
  if token then self:emit(state, "project", { request = { type = "close-pr", prToken = token } }) end
end

function Controller:close_preview(state, restore_focus)
  local id, layer = state.preview, state.preview_layer
  state.preview, state.preview_layer, state.preview_kind, state.preview_script_pane = nil, nil, nil, nil
  self:stop_task(state)
  self:stop_pr(state)
  local active = false
  if restore_focus and id then
    local ok, view = pcall(self.view, self, state)
    active = ok and view.active_window_id == state.window
  end
  state.unclosed = state.unclosed or {}
  if id or layer then
    if not self:close_layer_in_session(state.source.session, layer, id) then
      state.unclosed.preview, state.unclosed.preview_layer = id, layer
    else
      state.unclosed.preview, state.unclosed.preview_layer = nil, nil
    end
  end
  if active and state.panel then
    self.api.call("session.focus_block", { session_id = state.source.session, block_id = state.panel })
  end
end

function Controller:hide(state)
  state.hidden = true
  self:close_preview(state, false)
  self:close_detail(state)
  if state.observed then
    self:emit(state, "suspend")
    state.observed = false
  end
  local id = state.panel
  state.panel, state.window = nil, nil
  state.unclosed = state.unclosed or {}
  if id and not self:close_block(state, id) then
    state.unclosed.panel = id
  else
    state.unclosed.panel = nil
  end
  self:publish(state)
end

function Controller:live_blocks()
  local live = {}
  for _, state in pairs(self.roots) do
    if state.source and state.source.anchor then live[state.source.anchor] = true end
    if state.panel then live[state.panel] = true end
    if state.detail then live[state.detail] = true end
    if state.preview then live[state.preview] = true end
    if state.project_terminal then live[state.project_terminal] = true end
    if state.settings_pane then live[state.settings_pane] = true end
    if state.script_panes then
      for _, pane in pairs(state.script_panes) do
        if pane.blockId then live[pane.blockId] = true end
      end
    end
  end
  return live
end

function Controller:tracked_other_anchor_blocks(session, anchor)
  local reserved = {}
  for _, entry in pairs(self.managed) do
    if entry.session == session and entry.anchor ~= anchor then
      for _, field in ipairs({ "anchor", "panel", "detail", "preview", "settingsPane", "terminal" }) do
        if entry[field] then reserved[entry[field]] = true end
      end
    end
  end
  return reserved
end

function Controller:is_reclaimable_observer(session, block_id, opts)
  opts = opts or {}
  local ok, process = pcall(self.api.block.call, terminal, "process", {
    session_id = session, block_id = block_id })
  if not ok or type(process) ~= "table" then
    if opts.allow_stale_panel then
      local lua_ok, lua_state = pcall(self.api.block.call, lua_panel_creator, "state", {
        session_id = session, block_id = block_id })
      if lua_ok and type(lua_state) == "table" then return true end
    end
    return false
  end
  if is_idle_shell_process(process) then return true end
  local fg = proc_name(process.foreground)
  if opts.allow_stale_panel and (fg == "rex-workspace-panel" or fg == "tui-entry") then
    return true
  end
  if opts.tracked and opts.allow_stale_login then
    if fg == "login" and #(process.ancestors or {}) == 0 then
      return true
    end
  end
  return false
end

function Controller:collect_stale_observers(state, view, window)
  local session, anchor = state.source.session, state.source.anchor
  local live = self:live_blocks()
  local reserved = self:tracked_other_anchor_blocks(session, anchor)
  local stale_panels, stale_extras, seen = {}, {}, {}

  local function add_panel(id)
    if id and not seen[id] then
      seen[id] = true
      stale_panels[#stale_panels + 1] = id
    end
  end

  local function add_extra(id, layer_id)
    if (id or layer_id) and not (id and seen[id]) then
      if id then seen[id] = true end
      stale_extras[#stale_extras + 1] = { id = id, layer_id = layer_id }
    end
  end

  local entry = self.managed[managed_key(session, anchor)]
  if entry then
    if state.width_override == nil and type(entry.widthOverride) == "number"
        and entry.widthOverride % 1 == 0 and entry.widthOverride >= 15 and entry.widthOverride <= 35 then
      state.width_override = entry.widthOverride
      state.width = state.width_override
    end
    if state.project_terminal == nil and entry.terminal and entry.terminal ~= anchor
        and window_of(view, entry.terminal) == window then
      state.project_terminal = entry.terminal
    end
    if (state.source.provider or "omp") == "omp" and not state.window_label and entry.customLabel == true then
      state.custom_label = true
      state.window_label = entry.windowLabel
    end
    local allow_stale_login = entry.pid ~= nil and entry.pid ~= state.source.pid
    if entry.panel and not live[entry.panel] and window_of(view, entry.panel) == window then
      if self:is_reclaimable_observer(session, entry.panel, { tracked = true, allow_stale_login = allow_stale_login, allow_stale_panel = true }) then
        add_panel(entry.panel)
      end
    end
    if entry.detail and not live[entry.detail] and window_of(view, entry.detail) == window then
      if self:is_reclaimable_observer(session, entry.detail, { tracked = true, allow_stale_login = allow_stale_login, allow_stale_panel = true }) then
        add_extra(entry.detail, nil)
      end
    end
    if entry.preview and not live[entry.preview] and window_of(view, entry.preview) == window then
      if self:is_reclaimable_observer(session, entry.preview, { tracked = true, allow_stale_login = allow_stale_login, allow_stale_panel = true }) then
        add_extra(entry.preview, entry.previewLayer)
      end
    end
    if entry.settingsPane and not live[entry.settingsPane] and window_of(view, entry.settingsPane) == window then
      if self:is_reclaimable_observer(session, entry.settingsPane, { tracked = true, allow_stale_login = allow_stale_login, allow_stale_panel = true }) then
        add_extra(entry.settingsPane, entry.settingsLayer)
      end
    end
  end

  local labels, anchor_layer = {}, nil
  for _, layer in ipairs(window.layers or {}) do
    for _, meta in ipairs(layer.blocks or {}) do
      if meta.block_id then labels[meta.block_id] = meta.label end
    end
    for _, id in ipairs(blocks(layer.layout)) do
      if id == anchor then anchor_layer = layer end
    end
  end

  if anchor_layer then
    for _, id in ipairs(blocks(anchor_layer.layout)) do
      if id ~= anchor and ui.is_right_of(anchor_layer.layout, anchor, id) then
        if not seen[id] then
          local label = labels[id]
          if label == "Workspace" then
            if not live[id] and not reserved[id]
                and self:is_reclaimable_observer(session, id, { tracked = false, allow_stale_panel = true }) then
              add_panel(id)
            else
              break
            end
          elseif label == "Subagent" then
            if not live[id] and not reserved[id]
                and self:is_reclaimable_observer(session, id, { tracked = false, allow_stale_panel = true }) then
              add_extra(id, nil)
            else
              break
            end
          else
            local ok_proc, proc = pcall(self.api.block.call, terminal, "process", {
              session_id = session, block_id = id })
            local kind = companion_kind(label, ok_proc and proc or nil)
            if not kind then break end
          end
        end
      end
    end
  end

  for _, layer in ipairs(window.layers or {}) do
    if layer ~= anchor_layer then
      local layer_blocks = blocks(layer.layout)
      if #layer_blocks == 1 then
        local id = layer_blocks[1]
        local label = labels[id]
        if floating_observer_labels[label] and not seen[id] and not live[id] and not reserved[id]
            and self:is_reclaimable_observer(session, id, { tracked = false, allow_stale_panel = true }) then
          add_extra(id, layer.layer_id)
        end
      end
    end
  end

  return stale_panels, stale_extras
end

function Controller:sweep_orphaned_managed()
  local active_anchors = {}
  for _, state in pairs(self.roots) do
    active_anchors[managed_key(state.source.session, state.source.anchor)] = true
  end
  local live = self:live_blocks()
  local views, missing_sessions = {}, {}
  local changed = false

  for key, entry in pairs(self.managed) do
    if not active_anchors[key] and has_managed_observers(entry) then
      local session = entry.session
      if not missing_sessions[session] and views[session] == nil then
        local ok, result = pcall(self.call, self, "session.view", { session_id = session })
        if ok then
          views[session] = result.view or result
        elseif is_not_found_error(result) then
          missing_sessions[session] = true
        else
          views[session] = false
        end
      end
      if missing_sessions[session] then
        self.managed[key] = nil
        changed = true
      elseif type(views[session]) == "table" then
        local view = views[session]
        local anchor_window = window_of(view, entry.anchor)
        local function sweep_field(block_field, layer_field)
          local id = entry[block_field]
          if not id then return false end
          if live[id] then return false end
          if not window_of(view, id) then
            entry[block_field] = nil
            if layer_field then entry[layer_field] = nil end
            return true
          end
          if self:is_reclaimable_observer(session, id, { tracked = true, allow_stale_panel = true }) then
            if self:close_layer_in_session(session, layer_field and entry[layer_field] or nil, id) then
              entry[block_field] = nil
              if layer_field then entry[layer_field] = nil end
              return true
            end
            return false
          else
            -- User repurposed this pane; release ownership without closing it.
            entry[block_field] = nil
            if layer_field then entry[layer_field] = nil end
            return true
          end
        end
        if sweep_field("preview", "previewLayer") then changed = true end
        if sweep_field("settingsPane", "settingsLayer") then changed = true end
        if sweep_field("detail", nil) then changed = true end
        if sweep_field("panel", nil) then changed = true end
        if entry.terminal and not window_of(view, entry.terminal) then
          entry.terminal = nil
          changed = true
        end
        if not anchor_window and not has_managed_observers(entry) then
          self.managed[key] = nil
          changed = true
        elseif not has_managed_fields(entry) then
          self.managed[key] = nil
          changed = true
        end
      end
    end
  end

  if changed then self:flush_managed() end
end

function Controller:observe(state, refresh)
  if refresh or not state.observed then
    state.observed = true
    self:emit(state, "observe")
  end
end

function Controller:adopt(state, saved)
  if type(saved) ~= "table" or saved.v ~= 2 or saved.controller ~= "lua" or
      saved.ompPid ~= state.source.pid or saved.anchor ~= state.source.anchor or
      saved.session ~= state.source.session or saved.sessionId ~= state.source.sessionId then return false end
  local view, owner = self:valid_anchor(state)
  state.validated = true
  state.request_seq = tonumber(saved.requestSeq) or -1
  state.window_label, state.custom_label = saved.windowLabel, saved.customLabel == true
  state.project_terminal = saved.terminal and window_of(view, saved.terminal) == owner and saved.terminal or nil
  local width = tonumber(saved.widthOverride)
  if width and width % 1 == 0 and width >= 15 and width <= 35 then state.width_override = width end
  state.hidden = saved.hidden == true
  if saved.panel and saved.renderer ~= "ratatui" and window_of(view, saved.panel) == owner then
    for _, id in ipairs({ saved.panel, saved.detail or false, saved.preview or false }) do
      if id and window_of(view, id) == owner then self:close_block(state, id) end
    end
    state.hidden = false
    return true
  end
  if saved.panel and window_of(view, saved.panel) == owner then
    if self:is_reclaimable_observer(state.source.session, saved.panel, { tracked = true }) then
      -- Rex restored the old panel as an idle shell; let show() replace it cleanly.
      local key = managed_key(state.source.session, state.source.anchor)
      self.managed[key] = {
        session = state.source.session, anchor = state.source.anchor, pid = state.source.pid,
        panel = saved.panel,
        detail = saved.detail and window_of(view, saved.detail) == owner and saved.detail or nil,
        preview = saved.preview and window_of(view, saved.preview) == owner and saved.preview or nil,
        previewLayer = saved.previewLayer,
        terminal = state.project_terminal,
        widthOverride = state.width_override,
        windowLabel = state.window_label,
        customLabel = state.custom_label == true and true or nil,
      }
      state.hidden = false
      state.request_seq = -1
      return true
    end
    state.panel, state.window = saved.panel, owner.window_id
    state.panel_kind = saved.panelKind
    state.window_active = view.active_window_id == owner.window_id
    state.hidden = false
    if saved.detail and window_of(view, saved.detail) == owner then
      state.detail = saved.detail
      if saved.taskId == state.source.taskId and agent_of(state, saved.selected) then state.selected = saved.selected
      else self:close_detail(state) end
    end
    if saved.preview and window_of(view, saved.preview) == owner then
      if saved.previewKind == nil or saved.previewKind == "diff" then
        state.preview, state.preview_layer, state.preview_kind = saved.preview, saved.previewLayer, "diff"
      else
        -- Transient previews cannot recover their worker state after a restart.
        self:close_block(state, saved.preview)
      end
    end
    self:observe(state)
  else
    -- The panel may have been closed while the watcher was down. Retire only
    -- the orphaned observer IDs tied to this validated conversation.
    if saved.detail and window_of(view, saved.detail) == owner then
      self:close_block(state, saved.detail)
    end
    if saved.preview and window_of(view, saved.preview) == owner then
      self:close_block(state, saved.preview)
    end
    local stale_panels = saved.hidden ~= true and self:collect_stale_observers(state, view, owner) or {}
    if #stale_panels > 0 then
      -- A degraded idle Workspace shell beside the anchor means the panel was
      -- lost to a crash/restart rather than manually closed; recreate it in place.
      state.hidden = false
      state.request_seq = -1
    else
      -- A saved identity is not enough to recreate a manually closed panel.
      state.hidden = true
    end
  end
  return true
end

function Controller:apply_width(state)
  local view, window = self:valid_anchor(state)
  if not state.panel or window_of(view, state.panel) ~= window then
    error("The workspace panel is not beside its conversation", 0)
  end
  self:call("session.resize_pane", { session_id = state.source.session,
    direction = "horizontal", before_block_id = state.source.anchor,
    after_block_id = state.panel, ratio = 1 - state.width / 100 })
  state.width_applied = state.width
end

function Controller:layout_changed(session, now)
  now = now or os.time()
  local view
  for _, state in pairs(self.roots) do
    local panel = state.panel and not state.hidden and state.panel
    local bottom = now < (state.terminal_settle_until or 0) and state.project_terminal
    if state.source.session == session and (panel or bottom) then
      view = view or self:view(state)
      if panel and ui.split_is_equal(view, state.source.anchor, panel, "horizontal") then
        self:apply_width(state)
      end
      if bottom and ui.split_is_equal(view, state.source.anchor, bottom, "vertical") then
        self:call("session.resize_pane", { session_id = session, direction = "vertical",
          before_block_id = state.source.anchor, after_block_id = bottom, ratio = terminal_ratio })
      end
      if panel then
        local is_active = view.active_window_id == state.window
        if state.window_active ~= is_active then
          local had_prev = state.window_active ~= nil
          state.window_active = is_active
          if had_prev then
            self:emit(state, "focus", { active = is_active })
          end
        end
        if self:refresh_companions(state, view) then
          self:publish(state)
        end
      end
    end
  end
end

function Controller:show(state, keep_window)
  local view, window = self:valid_anchor(state)
  state.validated = true
  if state.panel and window_of(view, state.panel) then
    if not self:is_reclaimable_observer(state.source.session, state.panel, { tracked = true }) then
      state.hidden = false
      self:apply_width(state)
      self:observe(state, true)
      self:publish(state)
      return
    end
    -- The previously tracked panel degraded into an idle shell (e.g. after a Rex restart).
    local key = managed_key(state.source.session, state.source.anchor)
    local existing = self.managed[key] or { session = state.source.session, anchor = state.source.anchor }
    existing.panel = state.panel
    self.managed[key] = existing
    state.panel, state.window = nil, nil
  end
  local stale_panels, stale_extras = self:collect_stale_observers(state, view, window)
  local ratio = 1 - state.width / 100
  local ignored = { [state.source.anchor] = true }
  for _, id in ipairs(stale_panels) do ignored[id] = true end
  for _, extra in ipairs(stale_extras) do
    if extra.id then ignored[extra.id] = true end
  end
  for _, extra in ipairs(stale_extras) do
    self:close_layer_in_session(state.source.session, extra.layer_id, extra.id)
  end
  local replace_panel = stale_panels[1]
  for index = 2, #stale_panels do
    self:close_block(state, stale_panels[index])
  end
  local has_neighbor = false
  if not keep_window then
    for _, layer in ipairs(window.layers or {}) do
      for _, id in ipairs(blocks(layer.layout)) do
        if not ignored[id] then has_neighbor = true; break end
      end
      if has_neighbor then break end
    end
  end
  local source = state.source
  local moved, owner = false, ui.anchor_owner(window, source.anchor)
  if keep_window and (source.provider or "omp") == "omp" and not state.window_label then
    state.custom_label = true
  end
  if has_neighbor and (source.provider or "omp") == "omp" then
    if replace_panel then self:close_block(state, replace_panel) end
    local label = window_label(state)
    local created = self:call("session.new_window", { session_id = source.session,
      window_label = label, focus = false, layout = self:layout("panel", state, "Workspace") })
    state.panel, state.window = created.block_ids[1], created.window_id
    state.window_label, state.custom_label = label, false
    local ok, err = pcall(self.call, self, "session.move_block", { session_id = source.session,
      block_id = source.anchor, anchor_block_id = state.panel,
      direction = "horizontal", side = "before", ratio = ratio })
    if not ok then
      local panel = state.panel
      state.panel, state.window = nil, nil
      self:close_block(state, panel)
      error(err, 0)
    end
    moved = true
  else
    local created
    if replace_panel then
      local in_place = false
      for _, layer in ipairs(window.layers or {}) do
        if ui.is_right_of(layer.layout, source.anchor, replace_panel) then
          in_place = true
          break
        end
      end
      if in_place then
        local ok_replace, result = pcall(self.call, self, "session.new_split", {
          session_id = source.session, anchor_id = replace_panel,
          direction = "horizontal", side = "after", ratio = 0.5,
          focus = false, layout = self:layout("panel", state, "Workspace") })
        if ok_replace and result and result.block_ids and result.block_ids[1] then
          created = result
        end
      end
      self:close_block(state, replace_panel)
    end
    if not created then
      created = self:call("session.new_split", { session_id = source.session,
        anchor_id = source.anchor, direction = "horizontal", side = "after", ratio = ratio,
        focus = false, layout = self:layout("panel", state, "Workspace") })
    end
    state.panel, state.window = created.block_ids[1], window.window_id
  end
  if state.unclosed then state.unclosed.panel = nil end
  state.hidden = false
  state.window_active = view.active_window_id == state.window
  self:disown(state, state.panel)
  self:apply_width(state)
  self:observe(state)
  self:sync_label(state)
  self:refresh_companions(state)
  if moved then self:foreground(state, owner) end
  self:publish(state)
end

function Controller:select(state, key)
  if (state.source.provider or "omp") ~= "omp" then error("Subagents require native OMP", 0) end
  if type(key) ~= "string" or not agent_of(state, key) then error("The subagent was removed", 0) end
  if not state.panel or state.hidden then error("The workspace panel is closed", 0) end
  local view = self:view(state)
  if not window_of(view, state.panel) then error("The workspace panel is closed", 0) end
  if state.detail and not window_of(view, state.detail) then state.detail = nil end
  if not state.detail then
    local created = self:call("session.new_split", { session_id = state.source.session,
      anchor_id = state.panel, direction = "vertical", side = "after", ratio = 0.55,
      focus = false, layout = self:layout("detail", state, "Subagent") })
    state.detail = created.block_ids[1]
    self:disown(state, state.detail)
  end
  state.selected, state.notice, state.notice_error = key, nil, nil
  self:publish(state)
end

function Controller:open_task(state, id, request_type)
  if type(id) ~= "string" then error("Invalid task ID", 0) end
  if not state.panel or state.hidden then error("The workspace panel is closed", 0) end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window or state.window ~= window.window_id then
    error("The workspace panel is no longer in its source window", 0)
  end
  self:close_preview(state, false)
  state.task_seq = (state.task_seq or 0) + 1
  state.task_token = state.task_seq
  self:emit(state, "project", { request = { type = request_type or "open-task", id = id, taskToken = state.task_token } })
end

function Controller:open_agent_task(state, id)
  self:open_task(state, id, "open-agent-task")
end

function Controller:open_pr(state, id)
  if not state.panel or state.hidden then error("The workspace panel is closed", 0) end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window or state.window ~= window.window_id then
    error("The workspace panel is no longer in its source window", 0)
  end
  if state.preview and state.preview_kind == "pr" and state.pr_token
      and type(id) == "string" and id ~= "" and window_of(view, state.preview) == window then
    self:emit(state, "project", { request = { type = "select-pr", id = id } })
    self:call("session.focus_block", { session_id = state.source.session, block_id = state.preview })
    return
  end
  self:close_preview(state, false)
  state.pr_seq = (state.pr_seq or 0) + 1
  state.pr_token = state.pr_seq
  local req = { type = "open-pr", prToken = state.pr_token }
  if type(id) == "string" and id ~= "" then req.id = id end
  self:emit(state, "project", { request = req })
end

-- OpenCode folds pastes longer than 150 characters into an opaque placeholder.
local SCRIPT_REQUEST = "Please configure project scripts for this Rex sidebar. " ..
  "Read `rex-sidebar scripts guide` for instructions. Preserve saved scripts and do not run them."

function Controller:draft_input(state, text, notice_text, inactive_error)
  if not state.panel or state.hidden then error("The sidebar is closed", 0) end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window or view.active_window_id ~= window.window_id then
    error(inactive_error or "Open this agent's tab to add scripts", 0)
  end
  local target = {session_id = state.source.session, block_id = state.source.anchor}
  local function terminal_call(method)
    local value, err = self.api.block.call(terminal, method, target)
    if not value then error(tostring(err or "The agent terminal is unavailable"), 0) end
    return value
  end
  local input = terminal_call("input_mode")
  local modes = terminal_call("modes")
  local paste_ready = false
  for _, mode in ipairs(modes.modes or {}) do
    if mode.number == 2004 and not mode.ansi and mode.set == true then paste_ready = true; break end
  end
  local process = terminal_call("process")
  -- Layout can use an ancestor, but never send input to a foreground shell,
  -- subprocess or replacement session. Text only: no Return or control bytes.
  if not process.foreground or process.foreground.pid ~= state.source.pid
      or (type(process.last_exit) == "table" and process.last_exit.exit_code ~= nil)
      or input.canonical ~= false or input.echo ~= false or not paste_ready then
    error("Return to the agent prompt and try again", 0)
  end
  self:call("block.event", {session_id = target.session_id, block_id = target.block_id,
    event = {type = "paste", payload = {text = text}}})
  self:notice(state, notice_text)
  if self:view(state).active_window_id == window.window_id then
    self:call("session.focus_block", target)
  end
end

function Controller:draft_scripts(state)
  self:draft_input(state, SCRIPT_REQUEST, "Review in agent, then press Enter")
end

local function pr_payload(event)
  local payload = { v = 1, pr = event.pr }
  if type(event.prs) == "table" then payload.prs = event.prs end
  if type(event.activeKey) == "string" and event.activeKey ~= "" then payload.activeKey = event.activeKey end
  return payload
end

function Controller:preview(state, event)
  local task = event.type == "task"
  local pr = event.type == "pr"
  if task and (not state.task_token or event.taskToken ~= state.task_token) then return end
  if pr and (not state.pr_token or event.prToken ~= state.pr_token) then return end
  if not state.panel or state.hidden then return end
  if task and state.preview and state.preview_kind == "task" then
    self:write(state, "task.json", { v = 1, task = event.task })
    return
  end
  if pr and state.preview and state.preview_kind == "pr" then
    self:write(state, "pr.json", pr_payload(event))
    return
  end
  local view, window = self:valid_anchor(state)
  if window_of(view, state.panel) ~= window or state.window ~= window.window_id then return end
  if not task and not pr and (state.task_token or state.pr_token) then
    self:close_preview(state, false)
    self:notice(state, "")
  end
  if state.preview and not window_of(view, state.preview) then
    state.preview, state.preview_layer, state.preview_kind = nil, nil, nil
  end
  local program, label, kind = "diff", "Changes", "diff"
  if pr then
    program, label, kind = "pr", "Pull Request", "pr"
  elseif task then
    program, kind = "task", "task"
    label = (type(event.task) == "table" and event.task.kind == "subagent") and "Subagent" or "Task"
  elseif type(event.title) == "string" and event.title ~= "" then
    label = event.title
  end
  if state.preview and state.preview_kind ~= kind then
    local keep_task, keep_pr = task and state.task_token or nil, pr and state.pr_token or nil
    if keep_task then state.task_token = nil end
    if keep_pr then state.pr_token = nil end
    self:close_preview(state, false)
    if keep_task then state.task_token = keep_task end
    if keep_pr then state.pr_token = keep_pr end
  end
  if pr then
    self:write(state, "pr.json", pr_payload(event))
  elseif task then
    self:write(state, "task.json", { v = 1, task = event.task })
  else
    self:write(state, "preview.json", { v = 1, title = label, text = event.text or "", diff = true })
  end
  if state.preview then
    -- Live output must not repeatedly steal focus from the user's current pane.
    if not task and not pr then self:call("session.focus_block", { session_id = state.source.session, block_id = state.preview }) end
    return
  end
  local created = self:call("session.new_layer", { session_id = state.source.session,
    window_id = window.window_id, bounds = { 0.08, 0.07, 0.84, 0.86 },
    focus = true,
    layout = self:layout(program, state, label) })
  state.preview, state.preview_layer, state.preview_kind = created.block_ids[1], created.layer_id, kind
  self:disown(state, state.preview)
  self:publish(state)
end

local function normalize_error(err)
  return (tostring(err):gsub('stream response "control%-%d+"', 'stream response "control"'))
end

function Controller:source(event)
  local source = event.source
  if type(source) ~= "table" or source.v ~= 3 then return end
  local state = self.roots[event.root]
  if not state then
    state = { root = event.root, source = source, hidden = true, request_seq = -1,
      width = 20, project = {}, retry_at = 0, retry_delay = 2, preserve_window = event.preserve_window == true }
    self.roots[event.root] = state
    if event.layout then
      local ok, err = pcall(self.adopt, self, state, event.layout)
      if not ok then self:log(err) end
    end
  else
    local previous = state.source
    if source.pid ~= previous.pid or source.anchor ~= previous.anchor or source.session ~= previous.session then
      self:hide(state)
      self:emit(state, "forget")
      self.roots[event.root] = nil
      return self:source(event)
    end
    if source.sessionId ~= previous.sessionId or source.main.cwd ~= previous.main.cwd or
        source.configHome ~= previous.configHome or source.commandPath ~= previous.commandPath or
        source.agentDir ~= previous.agentDir or source.ompExecutable ~= previous.ompExecutable or
        (source.provider or "omp") ~= (previous.provider or "omp") then
      self:close_preview(state, false)
      self:close_detail(state)
      state.observed, state.project = false, {}
    end
    if source.taskId ~= previous.taskId then self:close_detail(state) end
    state.source = source
    if event.preserve_window ~= nil then state.preserve_window = event.preserve_window == true end
  end
  local display = source.display or {}
  local width = tonumber(display.width)
  if not width or width % 1 ~= 0 or width < 15 or width > 35 then
    if state.panel then self:hide(state) end
    self:notice(state, "Sidebar width must be an integer from 15 to 35", true)
    return
  end
  state.width = state.width_override or width
  if source.closed then self:gone(event.root); return end
  if state.selected and not agent_of(state, state.selected) then self:close_detail(state) end
  local sequence = tonumber(display.seq) or 0
  if sequence ~= state.request_seq then
    state.request_seq = sequence
    -- Bridge launches request show at sequence zero. Later bridge requests and
    -- restored layouts have their own intent; do not apply a startup setting.
    local suppress_startup = sequence == 0 and not state.validated and event.auto_show == false
    if display.action == "show" and not suppress_startup then
      state.hidden, state.retry_at, state.retry_delay = false, 0, 2
      local ok, err = pcall(self.show, self, state, state.preserve_window)
      if not ok then state.last_error = normalize_error(err); self:log(err) end
    else self:hide(state) end
  elseif not state.hidden and not state.observed then
    self:observe(state)
  end
  if state.panel and not state.hidden then
    if state.width_applied ~= state.width then
      local ok, err = pcall(self.apply_width, self, state)
      if not ok then self:notice(state, err, true) end
    end
    local ok, err = pcall(self.sync_label, self, state)
    if not ok then self:notice(state, err, true) end
  end
  self:publish(state)
end

function Controller:request(event)
  local state = self.roots[event.root]
  if not state then return end
  local request, view = event.request or {}, event.view
  local kind = request.type
  local ok, err = pcall(function()
    if view == "detail" and kind == "close-detail" then
      self:close_detail(state); self:publish(state)
    elseif view == "preview" and kind == "close-preview" then
      self:close_preview(state, true); self:publish(state)
    elseif view == "preview" and kind == "stop-task" then
      if state.hidden or not state.panel or state.preview_kind ~= "task" then
        error("No task preview is open", 0)
      end
      if state.preview_script_pane and request.id == state.preview_script_pane then
        self:stop_script_pane(state, request.id)
      else
        self:emit(state, "project", { request = request })
      end
    elseif view == "preview" and kind == "restart-task" then
      if state.hidden or not state.panel or state.preview_kind ~= "task" then
        error("No task preview is open", 0)
      end
      if state.preview_script_pane and request.id == state.preview_script_pane then
        local pane = state.script_panes and state.script_panes[request.id]
        if pane then
          self:close_block(state, pane.blockId)
          state.script_panes[request.id] = nil
        end
        self:close_preview(state, false)
        self:emit(state, "project", { request = { type = "run-script-terminal", id = request.id } })
      else
        self:emit(state, "project", { request = { type = "restart-task", id = request.id, taskToken = state.task_token } })
      end
    elseif view == "preview" and kind == "focus-script-pane" then
      if state.hidden or not state.panel or state.preview_kind ~= "task" then
        error("No task preview is open", 0)
      end
      self:close_preview(state, false)
      self:focus_script_pane(state, request.id)
    elseif view == "preview" and (kind == "refresh-pr" or kind == "open-pr-url" or kind == "draft-pr" or kind == "select-pr") then
      if state.hidden or not state.panel or state.preview_kind ~= "pr" then
        error("No pull request preview is open", 0)
      end
      self:emit(state, "project", { request = request })
    elseif view ~= "panel" then error("This view is read-only", 0)
    elseif kind == "show" then self:show(state, request.keepWindow == true)
    elseif kind == "hide" then self:hide(state)
    elseif kind == "toggle" then
      if state.panel and window_of(self:view(state), state.panel) then
        self:hide(state)
      else
        self:show(state, true)
      end
    elseif kind == "set-width" then
      local width = request.width
      if type(width) ~= "number" or width % 1 ~= 0 or width < 15 or width > 35 then
        error("Sidebar width must be an integer from 15 to 35", 0)
      end
      state.width_override, state.width = width, width
      if state.panel and not state.hidden then self:apply_width(state) end
      self:publish(state)
    elseif kind == "select" then self:select(state, request.key)
    elseif kind == "open-task" then self:open_task(state, request.id)
    elseif kind == "open-agent-task" then self:open_agent_task(state, request.id)
    elseif kind == "open-pr" then self:open_pr(state, request.id)
    elseif kind == "open-settings" then self:open_settings(state)
    elseif kind == "focus-companion" then self:focus_companion(state, request.id)
    elseif kind == "open-script-pane" then self:open_script_pane(state, request.id)
    elseif kind == "focus-script-pane" then self:focus_script_pane(state, request.id)
    elseif kind == "draft-scripts" then self:draft_scripts(state)
    elseif kind == "curate-scripts" then
      if state.hidden or not state.panel then error("The workspace panel is closed", 0) end
      if (state.source.provider or "omp") ~= "omp" or not state.source.capabilities or not state.source.capabilities.scriptCuration then
        error("Script curation requires a native OMP conversation", 0)
      end
      self:emit(state, "curate-scripts")
    elseif kind == "open-terminal" then self:open_terminal(state)
    elseif kind == "diff" or kind == "show-commit" or kind == "commit" or kind == "run-script" or kind == "run-script-terminal" or
        kind == "stop-task" or kind == "open-editor" or kind == "set-editor" or kind == "open-url" or
        kind == "refresh-pr" then
      local allow_hidden = request.allowHidden == true
        and (kind == "commit" or kind == "open-editor" or kind == "run-script")
        and type(state.project) == "table" and next(state.project) ~= nil
      if (state.hidden or not state.panel) and not allow_hidden then error("The workspace panel is closed", 0) end
      self:emit(state, "project", { request = request })
    else error("Unknown workspace action", 0) end
  end)
  if not ok then self:notice(state, err, true) end
end

function Controller:sidebar_block_action(session_id, block_id, action)
  if type(action) ~= "table" or type(action.type) ~= "string" then return end
  for _, state in pairs(self.roots) do
    if state.source and state.source.session == session_id and state.panel == block_id then
      self:request({ root = state.root, view = "panel", request = action })
      return
    end
  end
end

function Controller:gone(root)
  local state = self.roots[root]
  if not state then return end
  self:hide(state)
  self.roots[root] = nil
  self:emit(state, "forget")
end

function Controller:event(event)
  if self.stopping then return end
  if event.type == "source" then self:source(event)
  elseif event.type == "gone" then self:gone(event.root)
  elseif event.type == "request" then self:request(event)
  elseif event.type == "preferences" then
    if type(event.uiMode) == "string" then self:set_ui_mode(event.uiMode) end
  elseif event.type == "project" then
    local state = self.roots[event.root]
    if state then state.project = event.project; self:publish(state) end
  elseif event.type == "response" then
    local state = self.roots[event.root]
    if not state then return end
    local response = event.event or {}
    if response.type == "diff" or response.type == "task" or response.type == "pr" then self:preview(state, response)
    elseif response.type == "draft-input" then
      local ok, err = pcall(self.draft_input, self, state, response.text or "",
        response.notice or "Review in agent, then press Enter", "Open this agent's tab first")
      if ok then
        if state.preview_kind == "pr" then
          self:close_preview(state, false)
          local view = self:view(state)
          if view.active_window_id == state.window then
            self:call("session.focus_block", { session_id = state.source.session, block_id = state.source.anchor })
          end
          self:publish(state)
        end
      else
        self:notice(state, err, true)
      end
    elseif response.type == "script-terminal" then
      local ok, err = pcall(self.open_script_terminal, self, state, response.spec)
      if not ok then self:notice(state, err, true) end
    elseif response.type == "notice" then self:notice(state, response.text, response.error) end
  end
end

function Controller:block_closed(session, id)
  for root, state in pairs(self.roots) do
    if state.source.session == session then
      if id == state.source.anchor then self:gone(root)
      elseif id == state.panel then
        -- Keep hidden until a newer explicit bridge show request arrives.
        state.panel = nil; self:hide(state)
      elseif id == state.detail then state.detail, state.selected = nil, nil; self:publish(state)
      elseif id == state.project_terminal then state.project_terminal = nil; self:publish(state)
      elseif id == state.settings_pane then
        state.settings_pane, state.settings_layer = nil, nil
        self:sync_managed(state)
      elseif id == state.preview then
        state.preview, state.preview_layer, state.preview_kind = nil, nil, nil
        self:stop_task(state)
        self:stop_pr(state)
        self:publish(state)
      else
        local updated = false
        if state.script_panes then
          for sid, pane in pairs(state.script_panes) do
            if pane.blockId == id then state.script_panes[sid] = nil; updated = true end
          end
        end
        if state.companions then
          for index = #state.companions, 1, -1 do
            if state.companions[index].id == id then
              table.remove(state.companions, index)
              updated = true
            end
          end
        end
        if updated then self:publish(state) end
      end
    end
  end
  local managed_changed = false
  for key, entry in pairs(self.managed) do
    if entry.session == session then
      if entry.anchor == id then
        if not has_managed_observers(entry) then
          self.managed[key] = nil
          managed_changed = true
        end
      else
        if entry.panel == id then entry.panel = nil; managed_changed = true end
        if entry.detail == id then entry.detail = nil; managed_changed = true end
        if entry.preview == id then entry.preview, entry.previewLayer = nil, nil; managed_changed = true end
        if entry.settingsPane == id then entry.settingsPane, entry.settingsLayer = nil, nil; managed_changed = true end
        if entry.terminal == id then entry.terminal = nil; managed_changed = true end
        if not has_managed_fields(entry) then self.managed[key] = nil; managed_changed = true end
      end
    end
  end
  if managed_changed then self:flush_managed() end
end

function Controller:tick(now, wall_now)
  if self.sweep_pending and self.sweep_after and (wall_now or os.time()) >= self.sweep_after then
    self.sweep_pending = false
    local ok, err = pcall(self.sweep_orphaned_managed, self)
    if not ok then self:log(err) end
  end
  for _, state in pairs(self.roots) do
    if not state.hidden and not state.panel and now >= state.retry_at then
      local delay = state.retry_delay or 2
      state.retry_at = now + delay
      local ok, err = pcall(self.show, self, state, state.preserve_window)
      if ok then
        state.retry_delay, state.last_error = 2, nil
      else
        state.retry_delay = math.min(delay * 2, 30)
        local normalized = normalize_error(err)
        if normalized ~= state.last_error then state.last_error = normalized; self:log(err) end
      end
    end
  end
end

function Controller:shutdown()
  self.stopping = true
  for _, state in pairs(self.roots) do
    local hidden, sequence = state.hidden, state.request_seq
    self:hide(state)
    -- An observer restart is not a user's dismissal. Reopen visible workspaces
    -- on the next watcher, but continue honoring manually hidden ones.
    state.hidden, state.request_seq = hidden, hidden and sequence or -1
    self:publish(state)
  end
  self.roots = {}
end

return Controller
