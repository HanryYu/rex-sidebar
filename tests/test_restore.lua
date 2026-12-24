-- Rex restart and sidebar recovery behavior checks.
local path = debug.getinfo(1, "S").source:gsub("^@", "")
local base = path:match("^(.*)/tests/[^/]+$") or "."
local Controller = dofile(base .. "/workspace/lua/controller.lua")

local function encode(value)
  if type(value) ~= "table" then return type(value) .. ":" .. string.format("%q", tostring(value)) end
  local fields = {}
  for key, item in pairs(value) do fields[#fields + 1] = encode(key) .. "=" .. encode(item) end
  table.sort(fields)
  return "{" .. table.concat(fields, ",") .. "}"
end

local checks = { count = 0 }
local function check(value, message)
  assert(value, message)
  checks.count = checks.count + 1
end

local function block(id) return { block_id = id } end
local function clone(value)
  if type(value) ~= "table" then return value end
  local out = {}; for k, v in pairs(value) do out[k] = clone(v) end; return out
end

local function has(node, id)
  return node and ((node.block_id == id) or
    (node.split and (has(node.split.before, id) or has(node.split.after, id))))
end

local function remove(node, id)
  if not node then return nil end
  if node.block_id then return node.block_id ~= id and node or nil end
  local s = node.split
  s.before, s.after = remove(s.before, id), remove(s.after, id)
  if not s.before then return s.after end
  if not s.after then return s.before end
  return node
end

local function insert(node, id, fresh, args)
  if node.block_id then
    if node.block_id ~= id then return node end
    return { split = { direction = args.direction, ratio = args.ratio,
      before = args.side == "before" and fresh or node,
      after = args.side == "before" and node or fresh } }
  end
  node.split.before = insert(node.split.before, id, fresh, args)
  node.split.after = insert(node.split.after, id, fresh, args)
  return node
end

local function idle_zsh()
  return {
    last_exit = nil,
    child = { pid = 9001, name = "login", path = "/usr/bin/login" },
    foreground = { pid = 9002, name = "zsh", path = "/bin/zsh", argv0 = "-zsh" },
    ancestors = { { pid = 9001, name = "login", path = "/usr/bin/login" } },
  }
end

local function active_panel_proc()
  return {
    last_exit = nil,
    child = { pid = 9100, name = "login", path = "/usr/bin/login" },
    foreground = { pid = 9100, name = "login", path = "/usr/bin/login" },
  }
end

local function make_env(view, processes, id_prefix)
  local serial = 0
  processes = processes or {}
  id_prefix = id_prefix or "observer-"
  local closed_blocks, closed_layers = {}, {}
  local close_error = nil

  local function next_id() serial = serial + 1; return id_prefix .. serial end
  local function locate(id)
    for _, w in ipairs(view.windows) do
      for _, l in ipairs(w.layers) do
        if has(l.layout, id) then return w, l end
      end
    end
  end

  local api = {
    json = { encode = encode },
    layout = { block = function(args) return { block = args } end },
    log = function() end,
    block = {},
  }
  api.block.call = function(_, method, args)
    if method == "process" then
      local p = processes[args.block_id]
      if p then return clone(p) end
      return { foreground = { pid = 101 } }
    end
    error("unexpected block call " .. tostring(method))
  end
  api.call = function(method, args)
    if method == "session.attach" or method == "session.disown_block" then return {} end
    if method == "session.view" then return clone(view) end
    if method == "session.set_window_label" then
      for _, w in ipairs(view.windows) do
        if w.window_id == args.window_id then w.label = args.label; return {} end
      end
      return nil, "not_found"
    end
    if method == "session.resize_pane" then
      local w, layer = locate(args.before_block_id)
      local other, other_layer = locate(args.after_block_id)
      assert(w and w == other and layer == other_layer, "resize cannot cross windows or layers")
      local function resize(node)
        local split = node and node.split
        if not split then return false end
        if split.direction == args.direction and has(split.before, args.before_block_id) and has(split.after, args.after_block_id) then
          split.ratio = args.ratio
          return true
        end
        return resize(split.before) or resize(split.after)
      end
      assert(resize(layer.layout), "missing border")
      return {}
    end
    if method == "session.new_split" then
      local w, l = locate(args.anchor_id); assert(w, "missing anchor " .. tostring(args.anchor_id))
      local id = next_id()
      l.layout = insert(l.layout, args.anchor_id, block(id), args)
      l.blocks = l.blocks or {}
      l.blocks[#l.blocks + 1] = { block_id = id, label = args.layout.block.label }
      if args.layout.block.label == "Workspace" then
        processes[id] = active_panel_proc()
      end
      if args.focus then view.active_window_id, w.focused_block_id = w.window_id, id end
      return { block_ids = { id } }
    end
    if method == "session.new_window" then
      local id = next_id()
      local w = { window_id = "window-" .. id, label = args.window_label, focused_block_id = id,
        layers = { { layer_id = "tiled-" .. id, blocks = { { block_id = id, label = args.layout.block.label } },
          layout = block(id) } } }
      view.windows[#view.windows + 1] = w
      processes[id] = active_panel_proc()
      return { window_id = w.window_id, block_ids = { id } }
    end
    if method == "session.move_block" then
      local _, previous = locate(args.block_id); assert(previous)
      previous.layout = remove(previous.layout, args.block_id)
      local _, target = locate(args.anchor_block_id); assert(target)
      target.layout = insert(target.layout, args.anchor_block_id, block(args.block_id), args)
      return {}
    end
    if method == "block.close" then
      if close_error then return nil, close_error end
      local _, l = locate(args.block_id)
      if l then
        l.layout = remove(l.layout, args.block_id)
        for i = #(l.blocks or {}), 1, -1 do
          if l.blocks[i].block_id == args.block_id then table.remove(l.blocks, i) end
        end
      end
      closed_blocks[#closed_blocks + 1] = args.block_id
      return {}
    end
    if method == "session.close_layer" then
      if close_error then return nil, close_error end
      for _, w in ipairs(view.windows) do
        for i = #w.layers, 1, -1 do
          if w.layers[i].layer_id == args.layer_id then table.remove(w.layers, i) end
        end
      end
      closed_layers[#closed_layers + 1] = args.layer_id
      return {}
    end
    if method == "session.focus_block" then
      local w = locate(args.block_id); assert(w)
      w.focused_block_id, view.active_window_id = args.block_id, w.window_id
      return {}
    end
    error("unexpected API " .. tostring(method))
  end

  local messages = {}
  local c = Controller.new(api, function(event) messages[#messages + 1] = clone(event) end, "/module", 202)
  return {
    c = c, view = view, processes = processes, messages = messages, locate = locate,
    closed_blocks = closed_blocks, closed_layers = closed_layers,
    set_close_error = function(err) close_error = err end,
    last_managed = function()
      local latest
      for _, m in ipairs(messages) do
        if m.type == "managed" then latest = m.entries end
      end
      return latest
    end,
  }
end

local function make_source(opts)
  opts = opts or {}
  return {
    v = 3,
    provider = opts.provider or "agy",
    pid = opts.pid or 101,
    session = opts.session or "session",
    anchor = opts.anchor or "main",
    sessionId = opts.sessionId or "chat-1",
    taskId = opts.taskId or "task-1",
    ompExecutable = opts.provider == "omp" and "/bin/omp" or nil,
    main = { state = "working", cwd = "/project" },
    closed = false,
    display = { action = "show", seq = opts.seq or 0, width = opts.width or 20 },
    agents = {},
  }
end

-- 1. Persisted managed ledger + in-place replacement preserves V(main, terminal) | panel layout and width override.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled", blocks = { { block_id = "main", label = "shell", owner = "app" } },
        layout = block("main") }
    } }
  } }
  local env = make_env(view, { main = { foreground = { pid = 101 } } })
  env.c:event { type = "source", root = "/private/root-1", source = make_source({ pid = 101 }) }
  env.c:event { type = "request", root = "/private/root-1", view = "panel", request = { type = "set-width", width = 25 } }
  env.c:event { type = "request", root = "/private/root-1", view = "panel", request = { type = "open-terminal" } }
  local s1 = env.c.roots["/private/root-1"]
  local old_panel, project_term = s1.panel, s1.project_terminal
  local persisted = env.last_managed()
  check(persisted and #persisted == 1 and persisted[1].panel == old_panel and persisted[1].terminal == project_term
    and persisted[1].widthOverride == 25, "managed ledger persists active panel, terminal, and widthOverride")

  -- Simulate Rex restart: old panel becomes an idle zsh shell, agent respawns with pid 202 and new source root.
  env.processes[old_panel] = idle_zsh()
  env.processes.main = { foreground = { pid = 202 } }
  local env2 = make_env(view, env.processes, "restored-")
  env2.c:load_managed(persisted, 1000)
  env2.c:event { type = "source", root = "/private/root-2", source = make_source({ pid = 202, sessionId = "chat-2" }) }
  local s2 = env2.c.roots["/private/root-2"]
  check(s2.panel and s2.panel ~= old_panel, "recovered agent opens a fresh sidebar panel")
  check(not env2.locate(old_panel), "restored idle shell from previous sidebar is closed")
  check(env2.locate(project_term) ~= nil and s2.project_terminal == project_term,
    "project terminal survives restart and stays linked")
  local root_split = view.windows[1].layers[1].layout.split
  check(root_split.direction == "horizontal" and root_split.after.block_id == s2.panel
    and root_split.before.split and root_split.before.split.direction == "vertical"
    and root_split.before.split.before.block_id == "main"
    and root_split.before.split.after.block_id == project_term,
    "in-place replacement preserves V(main, terminal) | panel layout tree")
  check(math.abs(root_split.ratio - 0.75) < 0.001, "saved widthOverride is restored after Rex restart")
end

-- 2. Heuristic fallback replaces unrecorded idle Workspace shell (e.g. restart happened before upgrade).
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "main", label = "shell", owner = "app" },
          { block_id = "stale-ws", label = "Workspace", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.8,
          before = block("main"), after = block("stale-ws") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 301 } },
    ["stale-ws"] = idle_zsh(),
  })
  env.c:event { type = "source", root = "/private/root-h", source = make_source({ pid = 301 }) }
  local s = env.c.roots["/private/root-h"]
  check(s.panel and s.panel ~= "stale-ws", "creates new sidebar panel")
  check(not env.locate("stale-ws"), "heuristic fallback closes unrecorded idle Workspace shell")
  local root_split = view.windows[1].layers[1].layout.split
  check(root_split.before.block_id == "main" and root_split.after.block_id == s.panel,
    "tab ends up with exactly [main | new_panel] and no extra terminal")
end

-- 3. Safety: never close a repurposed Workspace pane running a user program or nested subshell.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "main", label = "shell", owner = "app" },
          { block_id = "repurposed", label = "Workspace", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.8,
          before = block("main"), after = block("repurposed") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 401 } },
    repurposed = {
      child = { pid = 9001, name = "login", path = "/usr/bin/login" },
      foreground = { pid = 9050, name = "zsh", path = "/bin/zsh" },
      ancestors = {
        { pid = 9040, name = "vim", path = "/usr/bin/vim" },
        { pid = 9002, name = "zsh", path = "/bin/zsh" },
        { pid = 9001, name = "login", path = "/usr/bin/login" },
      },
    },
  })
  env.c:load_managed({ { session = "session", anchor = "main", pid = 101, panel = "repurposed" } }, 1000)
  env.c:event { type = "source", root = "/private/root-safe", source = make_source({ pid = 401 }) }
  check(env.locate("repurposed") ~= nil, "never closes a pane where the user opened a subshell inside vim")
end

-- 4. Safety: never close an ordinary user shell pane right of the agent.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "main", label = "shell", owner = "app" },
          { block_id = "user-shell", label = "shell", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.5,
          before = block("main"), after = block("user-shell") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 402 } },
    ["user-shell"] = idle_zsh(),
  })
  env.c:event { type = "source", root = "/private/root-user", source = make_source({ pid = 402 }) }
  check(env.locate("user-shell") ~= nil, "never closes an ordinary user shell split")
end

-- 5. Multi-agent tab isolation: agent1 recovery never touches agent2's Workspace pane.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "agent1", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "agent1", label = "shell", owner = "app" },
          { block_id = "ws1", label = "Workspace", owner = "app" },
          { block_id = "agent2", label = "shell", owner = "app" },
          { block_id = "ws2", label = "Workspace", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.5,
          before = { split = { direction = "horizontal", ratio = 0.8,
            before = block("agent1"), after = block("ws1") } },
          after = { split = { direction = "horizontal", ratio = 0.8,
            before = block("agent2"), after = block("ws2") } } } } }
    } }
  } }
  local env = make_env(view, {
    agent1 = { foreground = { pid = 501 } },
    ws1 = idle_zsh(),
    agent2 = idle_zsh(),
    ws2 = idle_zsh(),
  })
  env.c:event { type = "source", root = "/private/root-a1", source = make_source({ pid = 501, anchor = "agent1" }) }
  check(not env.locate("ws1"), "agent1 replaces its own stale Workspace pane")
  check(env.locate("ws2") ~= nil and env.locate("agent2") ~= nil,
    "agent1 recovery never crosses agent2 to close agent2's pane")
end

-- 6. Native OMP does not move to a new tab when the only neighbor is a stale Workspace/Subagent pair.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "My OMP", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "main", label = "shell", owner = "app" },
          { block_id = "old-omp-ws", label = "Workspace", owner = "app" },
          { block_id = "old-omp-sub", label = "Subagent", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.8,
          before = block("main"),
          after = { split = { direction = "vertical", ratio = 0.55,
            before = block("old-omp-ws"), after = block("old-omp-sub") } } } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 601 } },
    ["old-omp-ws"] = idle_zsh(),
    ["old-omp-sub"] = idle_zsh(),
  })
  env.c:event { type = "source", root = "/private/root-omp", source = make_source({ provider = "omp", pid = 601 }) }
  check(#view.windows == 1, "native OMP stays in its original tab instead of creating a duplicate tab")
  check(not env.locate("old-omp-ws") and not env.locate("old-omp-sub"),
    "stale Workspace and Subagent shells are both cleaned up")
  check(env.c.roots["/private/root-omp"].panel ~= nil, "native OMP opens its fresh sidebar")
end

-- 7. Multiple accumulated stale Workspace panes + floating stale preview/settings layers are all cleaned up.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = {
          { block_id = "main", label = "shell", owner = "app" },
          { block_id = "ws-old-1", label = "Workspace", owner = "app" },
          { block_id = "ws-old-2", label = "Workspace", owner = "app" },
        },
        layout = { split = { direction = "horizontal", ratio = 0.6,
          before = block("main"),
          after = { split = { direction = "horizontal", ratio = 0.5,
            before = block("ws-old-1"), after = block("ws-old-2") } } } } },
      { layer_id = "float-prev",
        blocks = { { block_id = "prev-old", label = "Changes" } },
        layout = block("prev-old") },
      { layer_id = "float-set",
        blocks = { { block_id = "set-old", label = "Sidebar Settings" } },
        layout = block("set-old") },
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 701 } },
    ["ws-old-1"] = idle_zsh(),
    ["ws-old-2"] = idle_zsh(),
    ["prev-old"] = idle_zsh(),
    ["set-old"] = idle_zsh(),
  })
  env.c:event { type = "source", root = "/private/root-multi", source = make_source({ pid = 701 }) }
  check(not env.locate("ws-old-1") and not env.locate("ws-old-2"), "all duplicate stale Workspace panes are removed")
  check(not env.locate("prev-old") and not env.locate("set-old"), "stale floating observer layers are closed")
  check(#view.windows[1].layers == 1, "only the tiled layer remains")
end

-- 8. Failed block.close during shutdown preserves panel ID in managed ledger for next startup.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled", blocks = { { block_id = "main", label = "shell", owner = "app" } },
        layout = block("main") }
    } }
  } }
  local env = make_env(view, { main = { foreground = { pid = 801 } } })
  env.c:event { type = "source", root = "/private/root-sd", source = make_source({ pid = 801 }) }
  local panel = env.c.roots["/private/root-sd"].panel
  env.set_close_error("connection reset by peer")
  env.c:shutdown()
  local saved = env.last_managed()
  check(saved and #saved == 1 and saved[1].panel == panel,
    "failed close during server disconnect retains panel in managed ledger")
end

-- 9. Delayed sweep closes unrecovered orphaned idle Workspace panes while preserving user-repurposed ones.
do
  local view = { active_window_id = "w-a", windows = {
    { window_id = "w-a", label = "A", focused_block_id = "a-main", layers = {
      { layer_id = "tiled-a",
        blocks = { { block_id = "a-main", label = "shell" }, { block_id = "a-ws", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("a-main"), after = block("a-ws") } } }
    } },
    { window_id = "w-b", label = "B", focused_block_id = "b-main", layers = {
      { layer_id = "tiled-b",
        blocks = { { block_id = "b-main", label = "shell" }, { block_id = "b-ws", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("b-main"), after = block("b-ws") } } }
    } },
    { window_id = "w-c", label = "C", focused_block_id = "c-main", layers = {
      { layer_id = "tiled-c",
        blocks = { { block_id = "c-main", label = "shell" }, { block_id = "c-ws", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("c-main"), after = block("c-ws") } } }
    } },
  } }
  local env = make_env(view, {
    ["a-main"] = { foreground = { pid = 901 } },
    ["a-ws"] = idle_zsh(),
    ["b-main"] = idle_zsh(),
    ["b-ws"] = idle_zsh(),
    ["c-main"] = idle_zsh(),
    ["c-ws"] = { foreground = { pid = 9999, name = "vim", path = "/usr/bin/vim" } },
  })
  env.c:load_managed({
    { session = "session", anchor = "a-main", pid = 101, panel = "a-ws" },
    { session = "session", anchor = "b-main", pid = 102, panel = "b-ws" },
    { session = "session", anchor = "c-main", pid = 103, panel = "c-ws" },
  }, 1000)
  -- Tab A recovers within grace period.
  env.c:event { type = "source", root = "/private/root-a", source = make_source({ pid = 901, anchor = "a-main" }) }
  check(not env.locate("a-ws") and env.c.roots["/private/root-a"].panel ~= nil, "Tab A replaces its panel immediately")
  -- Before grace period expires, Tab B's idle panel is untouched.
  env.c:tick(1, 1004)
  check(env.locate("b-ws") ~= nil, "sweep waits for grace period before closing unrecovered panels")
  -- After grace period expires, Tab B's idle panel is swept; Tab C's vim pane is preserved.
  env.c:tick(2, 1007)
  check(not env.locate("b-ws"), "sweep closes unrecovered idle Workspace shell after grace period")
  check(env.locate("c-ws") ~= nil, "sweep preserves a Workspace pane where the user started vim")
  local after_sweep = env.last_managed()
  check(after_sweep and #after_sweep == 1 and after_sweep[1].anchor == "a-main",
    "sweep flushes managed ledger after releasing B and C")
end

-- 10. adopt() replaces a saved panel that has degraded into an idle shell instead of adopting the shell.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = { { block_id = "main", label = "shell" }, { block_id = "dead-panel", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("main"), after = block("dead-panel") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 101 } },
    ["dead-panel"] = idle_zsh(),
  })
  local saved = {
    v = 2, controller = "lua", renderer = "ratatui", ompPid = 101, session = "session",
    anchor = "main", sessionId = "chat-1", panel = "dead-panel", requestSeq = 0, hidden = false,
  }
  env.c:event { type = "source", root = "/private/root-adopt", source = make_source({ pid = 101 }), layout = saved }
  local s = env.c.roots["/private/root-adopt"]
  check(s.panel and s.panel ~= "dead-panel" and not env.locate("dead-panel"),
    "adopt replaces a saved panel that degraded into an idle shell")
end

-- 11. adopt() replaces an unrecorded degraded Workspace shell when saved.panel is missing after crash/restart.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = { { block_id = "main", label = "shell" }, { block_id = "orphan-ws", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("main"), after = block("orphan-ws") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 101 } },
    ["orphan-ws"] = idle_zsh(),
  })
  local saved = {
    v = 2, controller = "lua", renderer = "ratatui", ompPid = 101, session = "session",
    anchor = "main", sessionId = "chat-1", panel = "gone-panel", requestSeq = 0, hidden = false,
  }
  env.c:event { type = "source", root = "/private/root-adopt-stale", source = make_source({ pid = 101 }), layout = saved }
  local s = env.c.roots["/private/root-adopt-stale"]
  check(s.panel and s.panel ~= "orphan-ws" and not s.hidden and not env.locate("orphan-ws"),
    "adopt reclaims an unrecorded degraded Workspace shell instead of stranding hidden=true")
end

-- 12. Orphaned frozen rex-workspace-panel from a dead agent is reclaimed in place instead of duplicating.
do
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Work", focused_block_id = "main", layers = {
      { layer_id = "tiled",
        blocks = { { block_id = "main", label = "shell" }, { block_id = "zombie-tui", label = "Workspace" } },
        layout = { split = { direction = "horizontal", ratio = 0.8, before = block("main"), after = block("zombie-tui") } } }
    } }
  } }
  local env = make_env(view, {
    main = { foreground = { pid = 999 } },
    ["zombie-tui"] = {
      child = { pid = 9200, name = "login", path = "/usr/bin/login" },
      foreground = { pid = 9205, name = "rex-workspace-panel", path = "/Users/henry/.local/share/rex-sidebar/workspace/rex-workspace-panel" },
      ancestors = { { pid = 9200, name = "login", path = "/usr/bin/login" } },
    },
  })
  env.c:event { type = "source", root = "/private/root-zombie", source = make_source({ pid = 999 }) }
  local s = env.c.roots["/private/root-zombie"]
  check(s.panel and s.panel ~= "zombie-tui" and not env.locate("zombie-tui"),
    "reclaims orphaned rex-workspace-panel beside anchor instead of leaving a frozen duplicate")
end

print("Rex restore recovery checks passed: " .. tostring(checks.count))
