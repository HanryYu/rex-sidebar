-- Observable workspace transitions; no server calls or model requests.
local path = debug.getinfo(1, "S").source:gsub("^@", "")
local base = path:match("^(.*)/tests/[^/]+$") or "."
local Controller = dofile(base .. "/workspace/lua/controller.lua")
-- Canonicalize boundary payloads for the controller's change detection.
local function encode(value)
  if type(value) ~= "table" then return type(value) .. ":" .. string.format("%q", tostring(value)) end
  local fields = {}
  for key, item in pairs(value) do fields[#fields + 1] = encode(key) .. "=" .. encode(item) end
  table.sort(fields)
  return "{" .. table.concat(fields, ",") .. "}"
end
local checks = 0
local function check(value, message)
  assert(value, message)
  checks = checks + 1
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
local function fixture(with_neighbor)
  local serial = 0
  local view = { active_window_id = "work", windows = {
    { window_id = "work", label = "Window 12345678", focused_block_id = "main", layers = {
      { layer_id = "tiled", blocks = { { block_id = "main", owner = "app-owner" } },
        layout = with_neighbor and { split = {
        direction = "horizontal", ratio = 0.5, before = block("main"), after = block("unrelated") } } or block("main") }
    } }
  } }
  local function next_id() serial = serial + 1; return "observer-" .. serial end
  local client = { window_id = "work", switches = 0 }
  local function locate(id)
    for _, w in ipairs(view.windows) do for _, l in ipairs(w.layers) do
      if has(l.layout, id) then return w, l end
    end end
  end
  local api = { json = { encode = encode }, layout = { block = function(args) return { block = args } end },
    log = function() end, block = {} }
  local process_pid = 101
  api.block.call = function() return { foreground = { pid = process_pid } } end
  api.call = function(method, args)
    if method == "session.attach" or method == "session.disown_block" then return {} end
    if method == "session.view" then return clone(view) end
    if method == "session.set_window_label" then
      for _, w in ipairs(view.windows) do
        if w.window_id == args.window_id then w.label = args.label:match("^%s*(.-)%s*$"); return {} end
      end
      error("missing label target")
    end
    if method == "client.inspect" then
      return { client = { info = { kind = args.client_id == "app-owner" and "app" or "cli" } } }
    end
    if method == "client.perform" then
      assert(args.client_id == "app-owner", "only the source pane's app may be switched")
      client.switches = client.switches + 1
      if client.refused then return nil, "Remote Control is disabled" end
      client.window_id = args.args.window_id
      return { performed_by = args.client_id }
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
      local w, l = locate(args.anchor_id); assert(w, "missing anchor")
      local id = next_id(); l.layout = insert(l.layout, args.anchor_id, block(id), args)
      if args.focus then view.active_window_id, w.focused_block_id = w.window_id, id end
      return { block_ids = { id } }
    end
    if method == "session.new_window" then
      local id = next_id()
      local w = { window_id = "window-" .. id, label = args.window_label, focused_block_id = id,
        layers = { { layer_id = "tiled-" .. id, layout = block(id) } } }
      view.windows[#view.windows + 1] = w
      if args.focus then view.active_window_id = w.window_id end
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
      local _, l = locate(args.block_id)
      if l then l.layout = remove(l.layout, args.block_id) end
      return {}
    end
    if method == "session.focus_block" then
      local w = locate(args.block_id); assert(w)
      w.focused_block_id, view.active_window_id = args.block_id, w.window_id
      return {}
    end
    if method == "session.new_layer" then
      local target
      for _, w in ipairs(view.windows) do if w.window_id == args.window_id then target = w end end
      assert(target)
      local id = next_id(); local layer_id = "float-" .. id
      target.layers[#target.layers + 1] = { layer_id = layer_id, layout = block(id) }
      if args.focus then target.focused_block_id, view.active_window_id = id, target.window_id end
      return { block_ids = { id }, layer_id = layer_id }
    end
    if method == "session.close_layer" then
      for _, w in ipairs(view.windows) do for i = #w.layers, 1, -1 do
        if w.layers[i].layer_id == args.layer_id then table.remove(w.layers, i) end
      end end
      return {}
    end
    error("unexpected API " .. method)
  end
  local messages = {}
  local c = Controller.new(api, function(event) messages[#messages + 1] = clone(event) end, "/module", 202)
  local source = { v = 3, pid = 101, session = "session", anchor = "main", sessionId = "chat",
    taskId = "task-1", sessionFile = "/sessions/main.jsonl", ompExecutable = "/bin/omp",
    main = { state = "working", cwd = "/project" }, closed = false,
    display = { action = "show", seq = 1, width = 25 }, agents = {
      { key = "A:1", id = "A", generation = 1, status = "working" },
      { key = "B:1", id = "B", generation = 1, status = "working" } } }
  local function update(saved, auto_show)
    c:event { type = "source", root = "/private/root", source = clone(source), layout = saved, auto_show = auto_show }
  end
  local function request(kind, key, selected_view)
    c:event { type = "request", root = "/private/root", view = selected_view or "panel", request = { type = kind, key = key } }
  end
  return { c = c, source = source, update = update, request = request, view = view, client = client,
    locate = locate, api = api, messages = messages, wrong_pid = function() process_pid = 999 end,
    state = function() return c.roots["/private/root"] end }
end

local f = fixture(false)
f.update()
local s = f.state()
check(s.panel ~= nil and not s.hidden, "show opens the panel")
check(f.view.windows[1].layers[1].layout.split.ratio == 0.75, "conversation keeps its proportional width")
check(f.view.windows[1].focused_block_id == "main", "opening observer preserves focus")
local panel = s.panel
check(f.view.windows[1].label == "project", "a reused terminal tab gets a project label")
f.source.main.title = "Fix workspace selection"
f.update()
check(f.view.windows[1].label == "Fix workspace selection", "native session title replaces the project fallback")
f.view.windows[1].label = "My workspace"
f.source.main.title = "A later native title"
f.update()
check(f.view.windows[1].label == "My workspace", "manual tab names survive later automatic title updates")
f.update()
check(s.panel == panel, "duplicate snapshots do not create another panel")
f.request("select", "A:1")
local detail = s.detail
local native_command = f.c:layout("detail", s, "Detail").block.options.command
check(native_command[1] == s.source.ompExecutable and native_command[2] == "rex-view",
  "details launch the source runtime's native readonly command, not a separate viewer")
f.request("select", "B:1")
check(s.detail == detail and s.selected == "B:1", "switches content in the same detail pane")
f.source.agents[2].status = "parked"
f.update()
check(s.detail == detail, "parking does not destroy a view")
f.source.agents[2].status = "done"
f.update()
check(s.detail == detail, "completion does not destroy a view")
f.source.agents[2] = { key = "B:2", id = "B", generation = 2, status = "working" }
f.update()
check(s.detail == nil and s.selected == nil and not f.locate(detail), "replacement generation removes old selected identity")
f.request("select", "B:1")
check(s.detail == nil, "stale selection does not open a pane")
f.request("select", "B:2", "detail")
check(s.detail == nil, "detail view cannot select or issue project actions")
f.request("select", "B:2")
check(s.detail ~= nil, "current generation remains selectable")
f.api.call("block.close", { block_id = panel })
f.c:block_closed("session", panel)
check(s.hidden and not s.detail, "manual panel close closes only its own detail")
f.update()
check(not s.panel, "ordinary state updates respect manual dismissal")
f.source.display.seq = 2
f.update()
check(s.panel ~= nil and s.panel ~= panel, "new show request can reopen dismissed workspace")
f.request("select", "A:1")
f.source.taskId = "task-2"
f.update()
check(not s.detail and not s.selected, "new task closes the previous selection even if a registry key survives")
f.request("select", "A:1")
f.source.sessionId = "another-chat"
f.source.agents = {}
f.update()
check(not s.detail and not s.selected, "chat cutover drops previous selected history")

local neighbors = fixture(true)
neighbors.update()
local ns = neighbors.state()
local main_window = neighbors.locate("main")
local other_window = neighbors.locate("unrelated")
check(main_window.window_id ~= other_window.window_id, "moves only own conversation into a workspace tab")
check(other_window.window_id == "work", "unrelated pane remains in its original tab")
check(neighbors.view.active_window_id == main_window.window_id and main_window.focused_block_id == "main",
  "the moved conversation, not the observer, has server focus")
check(neighbors.client.window_id == main_window.window_id, "the source app selects the new workspace tab")
neighbors.client.window_id = "another-tab"
neighbors.source.main.title = "Updated session title"
neighbors.update()
check(main_window.label == "Updated session title" and neighbors.client.window_id == "another-tab"
  and neighbors.client.switches == 1, "title and progress updates never pull the client back")
neighbors.c:shutdown()
check(neighbors.locate("unrelated") ~= nil and neighbors.locate("main") ~= nil, "shutdown never closes main or unrelated programs")

local background = fixture(true)
background.view.active_window_id = "another-server-window"
background.update()
check(background.client.window_id == background.state().window,
  "another server-active window cannot leave the source app on the old tab")
background.c:shutdown()

local refused = fixture(true)
refused.client.refused = true
refused.update()
check(refused.state().panel and refused.locate("main") and refused.state().notice_error
  and refused.client.window_id == "work", "denied client control is reported without destroying the workspace")
refused.c:shutdown()

local trimmed = fixture(false)
trimmed.source.main.title = string.rep("abcdefg ", 9)
trimmed.update()
trimmed.source.main.title = "A newer native title"
trimmed.update()
check(trimmed.view.windows[1].label == "A newer native title",
  "server whitespace trimming is not mistaken for a manual rename")
trimmed.c:shutdown()

local manual_restart = fixture(false)
manual_restart.update()
manual_restart.view.windows[1].label = "Pinned workspace"
manual_restart.source.main.title = "First native title"
manual_restart.update()
manual_restart.c:shutdown()
local manual_saved
for _, message in ipairs(manual_restart.messages) do
  if message.type == "publish" and message.name == "workspace.json" then manual_saved = message.data end
end
local manual_recovery = Controller.new(manual_restart.api, function() end, "/module", 505)
manual_restart.source.main.title = "Title after watcher restart"
manual_recovery:event { type = "source", root = "/private/root",
  source = clone(manual_restart.source), layout = manual_saved }
check(manual_restart.view.windows[1].label == "Pinned workspace",
  "an orderly watcher restart retains the user's tab name when recreating its panel")
manual_recovery:shutdown()

local denied = fixture(false)
denied.wrong_pid(); denied.update()
check(not denied.state().panel, "mismatched process identity cannot alter layout")

local restore = fixture(false)
restore.update(); restore.request("select", "A:1")
local before = restore.state()
local saved = { v = 2, controller = "lua", renderer = "ratatui", ompPid = 101, session = "session", anchor = "main",
  sessionId = "chat", panel = before.panel, detail = before.detail, selected = "A:1", requestSeq = 1, hidden = false }
saved.taskId = restore.source.taskId
local recovered = Controller.new(restore.api, function() end, "/module", 303)
recovered:event { type = "source", root = "/private/root", source = clone(restore.source), layout = saved }
local after = recovered.roots["/private/root"]
check(after.panel == saved.panel and after.detail == saved.detail and after.selected == "A:1", "watcher restart adopts exact live pane associations")
restore.c:event { type = "response", root = "/private/root", event = { type = "diff", text = "+one" } }
local preview = before.preview
restore.c:event { type = "response", root = "/private/root", event = { type = "diff", text = "+two" } }
check(before.preview == preview, "subsequent previews reuse one floating pane")
restore.c:event { type = "response", root = "/private/root", event = { type = "diff", title = "aaaaaaa extend tracked", text = "+line" } }
local titled
for _, message in ipairs(restore.messages) do
  if message.type == "publish" and message.name == "preview.json" then titled = message.data end
end
check(titled and titled.title == "aaaaaaa extend tracked", "a commit patch keeps its subject as the diff title")
restore.request("close-preview", nil, "preview")
check(not before.preview and restore.view.windows[1].focused_block_id == before.panel, "closing preview returns focus to its panel")
local orphan = fixture(false)
orphan.update(); orphan.request("select", "A:1")
local osaved = { v = 2, controller = "lua", ompPid = 101, session = "session", anchor = "main",
  sessionId = "chat", panel = orphan.state().panel, detail = orphan.state().detail,
  selected = "A:1", requestSeq = 1, hidden = false }
orphan.api.call("block.close", { block_id = osaved.panel })
local recovery = Controller.new(orphan.api, function() end, "/module", 404)
recovery:event { type = "source", root = "/private/root", source = clone(orphan.source), layout = osaved }
check(not orphan.locate(osaved.detail) and orphan.locate("main"), "restart retires orphaned details without touching the conversation")
local legacy = fixture(false)
legacy.update(); legacy.request("select", "A:1")
local previous = legacy.state()
local previous_panel, previous_detail = previous.panel, previous.detail
local migrated = Controller.new(legacy.api, function() end, "/module", 406)
migrated:event { type = "source", root = "/private/root", source = clone(legacy.source), layout = {
  v = 2, controller = "lua", ompPid = 101, session = "session", anchor = "main",
  sessionId = "chat", panel = previous_panel, detail = previous_detail, requestSeq = 1, hidden = false } }
migrated:tick(10)
local new_panel = migrated.roots["/private/root"].panel
check(new_panel and new_panel ~= previous_panel and not legacy.locate(previous_detail) and legacy.locate("main"),
  "OpenTUI replaces only the validated legacy workspace panes")
local handoff = fixture(false)
handoff.source.display.width = 20
handoff.update()
local handoff_state = handoff.state()
local handoff_layer = handoff.view.windows[1].layers[1]
handoff.c:layout_changed("session")
handoff_layer.blocks[#handoff_layer.blocks + 1] = { block_id = handoff_state.panel, owner = "app-owner" }
handoff.c:layout_changed("session")
-- The GUI restores its cached even split after taking the terminal, later
-- than the initial server-side ratio assignment.
handoff_layer.layout.split.ratio = 0.5
handoff.c:layout_changed("session")
handoff.c:tick(0); handoff.c:tick(1)
check(handoff_layer.layout.split.ratio == 0.8,
  "client mount cannot leave a newly created sidebar at its cached 50/50 width")
handoff_layer.layout.split.ratio = 0.7
handoff.c:layout_changed("session")
handoff.c:tick(2); handoff.c:tick(3)
check(handoff_layer.layout.split.ratio == 0.7,
  "the post-mount correction runs once instead of continuously overriding border dragging")
handoff_layer.layout.split.ratio = 0.499
handoff.c:layout_changed("session")
check(handoff_layer.layout.split.ratio == 0.8,
  "a delayed equal split from the same client is repaired without a new owner handoff")
handoff.request("select", "A:1")
handoff_layer.blocks[#handoff_layer.blocks + 1] = { block_id = handoff_state.detail, owner = "app-owner" }
handoff_layer.layout.split.ratio = 0.5
handoff.c:layout_changed("session")
handoff.c:tick(4); handoff.c:tick(5)
check(handoff_layer.layout.split.ratio == 0.8 and handoff_state.detail ~= nil,
  "mounting an agent detail preserves the outer 80/20 workspace split")
handoff.c:shutdown()

for _, neighbor in ipairs { false, true } do
  local proportional = fixture(neighbor)
  proportional.source.display.width = 20
  proportional.update()
  local window = proportional.locate("main")
  check(window.layers[1].layout.split.ratio == 0.8,
    "the requested 80/20 split applies to both reused and newly created workspace tabs")
  proportional.source.display.width = 35
  proportional.update()
  check(window.layers[1].layout.split.ratio == 0.65,
    "changing configured width resizes an existing workspace without replacing panes")
  proportional.c:shutdown()
end

local width_restart = fixture(false)
width_restart.update()
width_restart.request("select", "A:1")
width_restart.c:event { type = "request", root = "/private/root", view = "panel",
  request = { type = "set-width", width = 20 } }
local width_window = width_restart.locate("main")
check(width_window.layers[1].layout.split.ratio == 0.8,
  "a running conversation can change width without restarting its agents")
local width_saved
for _, message in ipairs(width_restart.messages) do
  if message.type == "publish" and message.name == "workspace.json" then width_saved = clone(message.data) end
end
width_window.layers[1].layout.split.ratio = 0.5
local width_recovered = Controller.new(width_restart.api, function() end, "/module", 606)
width_recovered:event { type = "source", root = "/private/root",
  source = clone(width_restart.source), layout = width_saved }
local width_after = width_recovered.roots["/private/root"]
check(width_window.layers[1].layout.split.ratio == 0.8 and width_after.panel == width_saved.panel
  and width_after.detail == width_saved.detail,
  "restart corrects a restored 50/50 layout while preserving the live panel and agent detail")
width_window.layers[1].layout.split.ratio = 0.7
width_recovered:event { type = "source", root = "/private/root", source = clone(width_restart.source) }
check(width_window.layers[1].layout.split.ratio == 0.7,
  "ordinary status updates do not fight a subsequent manual border drag")
width_recovered:request { root = "/private/root", view = "panel", request = { type = "show" } }
check(width_window.layers[1].layout.split.ratio == 0.8,
  "explicit show reapplies the saved width rather than keeping an old even split")
width_recovered:request { root = "/private/root", view = "panel", request = { type = "set-width", width = 12 } }
check(width_window.layers[1].layout.split.ratio == 0.8 and width_after.notice_error,
  "invalid widths cannot alter the current split")
width_recovered:shutdown()

local terminal = fixture(false)
terminal.update()
terminal.request("open-terminal")
local terminal_id = terminal.state().project_terminal
local terminal_window = terminal.locate(terminal_id)
check(terminal_id and terminal_window == terminal.view.windows[1] and #terminal.view.windows == 1
  and terminal_window.focused_block_id == terminal_id, "project terminal focuses without opening a new tab")
local layout = terminal_window.layers[1].layout.split
local bottom = layout.before.split
check(layout.direction == "horizontal" and layout.after.block_id == terminal.state().panel and
  bottom.direction == "vertical" and bottom.before.block_id == "main" and bottom.after.block_id == terminal_id and
  math.abs(bottom.ratio - 5 / 6) < 0.00001, "terminal takes one sixth below the conversation, not below the sidebar")
local during_mount = terminal.state().terminal_settle_until - 1
bottom.ratio = 0.501
terminal.c:layout_changed("session", during_mount)
check(math.abs(bottom.ratio - 5 / 6) < 0.00001, "repairs the app's equal split during mount")
bottom.ratio = 0.7
terminal.c:layout_changed("session", during_mount)
check(bottom.ratio == 0.7, "respects a manual non-default height even during mount")
bottom.ratio = 0.5
terminal.c:layout_changed("session", during_mount + 2)
check(bottom.ratio == 0.5, "allows a manual equal split after mount")
terminal.request("open-terminal")
check(terminal.state().project_terminal == terminal_id and #terminal.view.windows == 1,
  "opening the project terminal again reuses its pane")
terminal.request("hide")
check(terminal.locate(terminal_id) and terminal.locate("main"), "hiding the observer preserves the project terminal and conversation")
terminal.c:gone("/private/root")
check(terminal.locate(terminal_id), "retiring the conversation does not close its independent terminal")
for _, provider in ipairs({"omp-cli", "codex", "agy", "pi"}) do
  local generic = fixture(true)
  generic.source.provider = provider
  generic.source.ompExecutable, generic.source.sessionFile = nil, nil
  generic.source.agents = {}
  generic.update()
  local state = generic.state()
  check(state.panel and state.window == "work" and #generic.view.windows == 1,
    provider .. " sidebar splits beside its conversation without moving other panes")
  check(generic.view.windows[1].label == "Window 12345678",
    provider .. " sidebar preserves the conversation's tab title")
  generic.request("select", "A:1")
  check(not state.detail and state.notice_error, provider .. " cannot create native detail panes")
  local ok = pcall(generic.c.layout, generic.c, "detail", state, "Detail")
  check(not ok, provider .. " rejects direct native-detail layout creation")
  generic.source.capabilities = {scriptCuration = true}
  generic.update()
  local before = #generic.messages
  generic.request("curate-scripts")
  for index = before + 1, #generic.messages do
    check(generic.messages[index].type ~= "curate-scripts", provider .. " cannot request native curation")
  end
  generic.request("open-terminal")
  check(state.project_terminal ~= nil, provider .. " retains the project terminal")
  generic.request("diff")
  check(generic.messages[#generic.messages].type == "project" and
    generic.messages[#generic.messages].request.type == "diff", provider .. " retains Git Changes")
  generic.request("show-commit")
  check(generic.messages[#generic.messages].type == "project" and
    generic.messages[#generic.messages].request.type == "show-commit", provider .. " retains commit history")
  for _, action in ipairs({"run-script", "open-editor"}) do
    generic.request(action)
    check(generic.messages[#generic.messages].type == "project" and
      generic.messages[#generic.messages].request.type == action, provider .. " retains " .. action)
  end
  generic.request("hide")
  check(generic.locate("main") and generic.locate("unrelated") and generic.locate(state.project_terminal),
    provider .. " hide preserves the conversation and services")
end

local handoff = fixture(false)
handoff.source.provider, handoff.source.agents = "codex", {}
handoff.update()
local input, modes, proc = {canonical = false, echo = false}, {modes = {{number = 2004, set = true}}},
  {foreground = {pid = 101}}
local delivered = {}
handoff.api.block.call = function(_, method)
  if method == "process" then return clone(proc) end
  if method == "input_mode" then return clone(input) end
  if method == "modes" then return clone(modes) end
  error("Unexpected terminal request " .. method)
end
local original_api = handoff.api.call
handoff.api.call = function(method, args)
  if method == "block.event" then
    delivered[#delivered + 1] = clone(args)
    return {}
  end
  return original_api(method, args)
end
handoff.c:request {root = "/private/root", view = "panel",
  request = {type = "draft-scripts", text = "This must not be forwarded\r"}}
local draft = delivered[1]
check(#delivered == 1 and draft.session_id == "session" and draft.block_id == "main"
    and draft.event.type == "paste" and not draft.event.payload.text:find("[%c]")
    and #draft.event.payload.text <= 150 and draft.event.payload.text:find("scripts guide", 1, true)
    and draft.event.payload.text:find("do not run", 1, true)
    and not draft.event.payload.text:find("must not be forwarded", 1, true),
  "one fixed, unsubmitted draft goes only to the current conversation pane")
check(handoff.view.windows[1].focused_block_id == "main" and not handoff.state().notice_error,
  "an accepted draft returns focus to the agent")
handoff.view.active_window_id = "unrelated-tab"
handoff.request("draft-scripts")
check(#delivered == 1 and handoff.state().notice_error, "never paste or switch to a background tab")
handoff.view.active_window_id = "work"
modes.modes[1].set = false
handoff.request("draft-scripts")
check(#delivered == 1 and handoff.state().notice == "Return to the agent prompt and try again",
  "paste mode is required before the draft can be delivered")
modes.modes[1].set = true
input.canonical = true
handoff.request("draft-scripts")
check(#delivered == 1 and handoff.state().notice_error, "no input to a terminal in line mode")
input.canonical = false
proc = {foreground = {pid = 202}, ancestors = {{pid = 101}}}
handoff.request("draft-scripts")
check(#delivered == 1 and handoff.state().notice_error, "agent ancestry does not authorize input to a subprocess")
proc = {foreground = {pid = 101}, last_exit = {exit_code = 0}}
handoff.request("draft-scripts")
check(#delivered == 1 and handoff.state().notice_error, "no input after an agent exits")

local adopted = fixture(true)
adopted.c:event {type = "source", root = "/private/root", source = clone(adopted.source), preserve_window = true}
check(adopted.state().panel and adopted.locate("main") == adopted.locate("unrelated") and #adopted.view.windows == 1,
  "adoption shows the OMP sidebar without moving the owning conversation")
check(adopted.view.windows[1].label == "Window 12345678", "adoption does not rename the existing tab")

local retry_adopted = fixture(true)
local logged = {}
retry_adopted.api.log = function(msg) logged[#logged + 1] = msg end
local fail_calls = 0
local orig_block_call = retry_adopted.api.block.call
retry_adopted.api.block.call = function(...)
  fail_calls = fail_calls + 1
  if fail_calls <= 3 then
    return nil, 'stream response "control-' .. tostring(100 + fail_calls) .. '" failed: block not found'
  end
  return orig_block_call(...)
end
retry_adopted.c:event {type = "source", root = "/private/root", source = clone(retry_adopted.source), preserve_window = true}
retry_adopted.c:tick(1)
retry_adopted.c:tick(10)
check(#logged == 1, "identical control-id errors are deduplicated instead of flooding the watcher log")
retry_adopted.c:tick(40)
check(retry_adopted.state().panel and retry_adopted.locate("main") == retry_adopted.locate("unrelated")
  and #retry_adopted.view.windows == 1, "retried adoption still preserves the original tab")

local extras = fixture(true)
extras.source.provider, extras.source.agents = "agy", {}
extras.view.windows[1].layers[1].blocks[#extras.view.windows[1].layers[1].blocks + 1] = {
  block_id = "unrelated", label = "terminal-browser",
}
extras.update()
check(#(extras.state().companions or {}) == 1 and extras.state().companions[1].kind == "browser"
  and extras.state().companions[1].id == "unrelated",
  "sidebar discovers linked terminal-browser panes in the current tab")
extras.request("focus-companion", nil)
extras.c:request {root = "/private/root", view = "panel", request = {type = "focus-companion", id = "unrelated"}}
check(extras.view.windows[1].focused_block_id == "unrelated", "clicking a companion focuses its pane")
extras.c:request {root = "/private/root", view = "panel", request = {type = "open-settings"}}
check(extras.state().settings_pane ~= nil, "settings action opens the floating settings layer")
extras.c:request {root = "/private/root", view = "panel", request = {type = "open-agent-task", id = "agy-1"}}
local open_cmd = extras.messages[#extras.messages]
check(open_cmd.type == "project" and open_cmd.request.type == "open-agent-task" and open_cmd.request.id == "agy-1"
  and type(open_cmd.request.taskToken) == "number", "clicking an AGY task opens the task preview stream")
extras.c:event {type = "response", root = "/private/root", event = {
  type = "task", taskToken = open_cmd.request.taskToken,
  task = {id = "agy-1", label = "Dev Server", kind = "command", state = "running", stoppable = true, text = "ready"},
}}
check(extras.state().preview ~= nil and extras.state().preview_kind == "task",
  "AGY task preview opens in a floating Rex layer")
extras.c:request {root = "/private/root", view = "preview", request = {type = "stop-task", id = "agy-1"}}
local stop_cmd = extras.messages[#extras.messages]
check(stop_cmd.type == "project" and stop_cmd.request.type == "stop-task" and stop_cmd.request.id == "agy-1",
  "task preview layer can send stop-task for stoppable AGY tasks")
extras.c:request {root = "/private/root", view = "panel", request = {type = "draft-tasks"}}
check(extras.state().notice_error == true, "draft-tasks shortcut is removed")
extras.c:request {root = "/private/root", view = "panel", request = {type = "set-editor", id = "finder"}}
local set_editor_cmd = extras.messages[#extras.messages]
check(set_editor_cmd.type == "project" and set_editor_cmd.request.type == "set-editor" and set_editor_cmd.request.id == "finder",
  "set-editor action routes to the project worker")
extras.c:event {type = "response", root = "/private/root", event = {
  type = "script-terminal",
  spec = {id = "menu", label = "Menu", cwd = "/project", argv = {"/bin/sh", "-c", "echo hi"}, env = {}},
}}
local spane = extras.state().script_panes and extras.state().script_panes["menu"]
check(spane ~= nil and extras.locate(spane.blockId) ~= nil,
  "interactive scripts open in a vertical Rex pane below the sidebar")
extras.c:block_closed("session", spane.blockId)
check(extras.state().script_panes["menu"] == nil, "closing an interactive script pane clears its running entry")
extras.c:block_closed("session", "unrelated")
check(#(extras.state().companions or {}) == 0, "closing a companion removes it from the sidebar")

local startup = fixture(false)
startup.source.display.seq = 0
startup.update(nil, false)
check(startup.state().hidden and not startup.state().panel, "startup can leave an agent sidebar hidden")
startup.update(nil, true)
check(startup.state().hidden, "changing auto-show never reopens an existing conversation")
startup.request("toggle")
check(startup.state().panel and not startup.state().hidden, "manual toggle overrides startup preferences")
startup.request("hide")
startup.source.display.seq = 1
startup.update(nil, false)
check(startup.state().panel and not startup.state().hidden, "later native bridge requests bypass startup preferences")

local toggle = fixture(false)
toggle.update()
toggle.request("open-terminal")
local toggle_state = toggle.state()
local project_terminal, original_panel = toggle_state.project_terminal, toggle_state.panel
check(original_panel and toggle.locate(original_panel), "toggle starts with a visible sidebar")
toggle.request("toggle")
check(not toggle.locate(original_panel) and toggle.locate("main") and toggle.locate(project_terminal),
  "toggle hides only the sidebar")
toggle.request("toggle")
local reopened = toggle_state.panel
check(reopened and reopened ~= original_panel and toggle.locate(reopened) and
  toggle.locate("main") == toggle.locate(project_terminal) and #toggle.view.windows == 1,
  "toggle reopens the native OMP sidebar in the same tab as the conversation and project terminal")
toggle.api.call("block.close", {block_id = reopened}) -- No close event delivered yet.
toggle.request("toggle")
check(toggle_state.panel ~= reopened and toggle.locate(toggle_state.panel),
  "toggle opens when the tracked pane has already disappeared")

local helper = fixture(false)
helper.c.python, helper.c.state_dir = "/custom/python3", "/independent/state"
helper.update()
local argv = helper.c:layout("panel", helper.state(), "Sidebar").block.options.command
local found_python, found_state = false, false
for index, arg in ipairs(argv) do
  if arg == "/custom/python3" then found_python = true end
  if arg == "--state-dir" and argv[index + 1] == "/independent/state" then found_state = true end
end
check(found_python and found_state, "renderer request helper carries the installation Python and state directory")

local native_rex = rex
local actions, started, requested, calls, responses, rpc_calls, rpc_responses = {}, nil, nil, {}, {}, {}, {}
local exec = setmetatable({start = function(command) started = command; return {} end},
  {__call = function(_, command, options)
    requested = command; calls[#calls + 1] = {command = command, options = options}
    local response = table.remove(responses, 1)
    if response then return response.result, response.err end
    return {ok = true}
  end})
rex = {json = {encode = encode}, exec = exec, action = function(action) actions[action.name] = action end,
  call = function(method, args)
    rpc_calls[#rpc_calls + 1] = {method = method, args = clone(args)}
    local response = table.remove(rpc_responses, 1)
    if response then return response.result, response.err end
    return {result = {ok = true}}
  end,
  log = function() end}
local init = dofile(base .. "/workspace/lua/init.lua")
init({module = "/installed/workspace", python = "/custom/python3", rex = "/custom/rex",
  scan_dir = "/installed/sources", state_dir = "/installed/state"})
check(actions.rex_sidebar_toggle.title == "Toggle Sidebar" and
  actions.rex_sidebar_show.title == "Show Sidebar" and
  actions.rex_sidebar_hide.title == "Hide Sidebar" and not actions.rex_sidebar_omp_show,
  "stable palette actions are provider independent")
actions.rex_sidebar_show.run({session_id = "session", block_id = "main"})
local function contains(argv, item)
  for _, arg in ipairs(argv) do if arg == item then return true end end
  return false
end
check(contains(started, "REX_WORKSPACE_STATE_DIR=/installed/state") and
  contains(started, "REX_WORKSPACE_SCAN_DIR=/installed/sources") and
  contains(started, "/custom/python3") and contains(started, "/custom/rex"),
  "bootstrap supplies the installation environment")
check(contains(requested, "/installed/state") and not contains(requested, "--provider") and
  contains(requested, "session") and contains(requested, "main"),
  "palette action routes by the exact session and original owner without provider selection")
local no_workspace = "no unique workspace matches this session/block\n"
responses = {{result = {ok = false, stderr = no_workspace}}}
local before_calls = #calls
actions.rex_sidebar_show.run({session_id = "session", block_id = "main"})
check(#calls == before_calls + 2 and contains(requested, "/installed/workspace/enroll.py") and
  contains(requested, "--scan-dir") and contains(requested, "session") and contains(requested, "main"),
  "show enrolls an unregistered pane only after the specific no-unique-workspace error")
responses = {{result = {ok = false, stderr = no_workspace}}}
before_calls = #calls
actions.rex_sidebar_toggle.run({session_id = "session", block_id = "main"})
check(#calls == before_calls + 2 and calls[before_calls + 1].options.stdin == encode({type = "toggle"})
  and contains(requested, "/installed/workspace/enroll.py"),
  "toggle sends one stateful request and uses show enrollment for an unregistered agent")
responses = {{result = {ok = false, stderr = no_workspace}}}
before_calls = #calls
local ok, message = pcall(actions.rex_sidebar_hide.run, {session_id = "session", block_id = "main"})
check(not ok and message == no_workspace and #calls == before_calls + 1,
  "hide never enrolls or masks an unavailable workspace")
responses = {{result = {ok = false, stderr = "unsafe control socket"}, err = "exit status 1"}}
before_calls = #calls
ok, message = pcall(actions.rex_sidebar_show.run, {session_id = "session", block_id = "main"})
check(not ok and message == "unsafe control socket" and #calls == before_calls + 1,
  "other request failures retain their concrete error without enrollment")
responses = {{result = {ok = false, stderr = no_workspace}},
  {result = {ok = false, stderr = "foreground is not a recognized agent"}}}
ok, message = pcall(actions.rex_sidebar_show.run, {session_id = "session", block_id = "main"})
check(not ok and message == "foreground is not a recognized agent",
  "ordinary terminal enrollment failures are visible")
before_calls = #calls
ok = pcall(actions.rex_sidebar_show.run, {session_id = "session"})
check(not ok and #calls == before_calls, "missing exact anchor never requests another window's workspace")

-- Dead local watcher auto-restarts and retries request before falling back to enroll.py.
responses = {
  {result = {ok = false, stderr = "[Errno 2] No such file or directory: '/installed/state/control.sock'\n"}},
  {result = {ok = true}},
  {result = {ok = true}},
}
before_calls = #calls
actions.rex_sidebar_show.run({session_id = "session", block_id = "main"})
check(#calls == before_calls + 3 and contains(calls[before_calls + 2].command, "start")
  and contains(calls[before_calls + 3].command, "request"),
  "dead control socket triggers worker start and retries request")

-- Remote session actions forward via client.action to the remote server without local exec.
before_calls = #calls
local before_rpc = #rpc_calls
rpc_responses = {{result = {result = {action = "show"}}}}
actions.rex_sidebar_show.run({server = "JobrightMac", session_id = "remote-s", block_id = "remote-b"})
check(#calls == before_calls and #rpc_calls == before_rpc + 1
  and rpc_calls[#rpc_calls].method == "client.action"
  and rpc_calls[#rpc_calls].args.action == "rex_sidebar_show"
  and rpc_calls[#rpc_calls].args.session_id == "remote-s"
  and rpc_calls[#rpc_calls].args.block_id == "remote-b",
  "remote Show Sidebar forwards via client.action without local exec")

-- Remote conflict auto-attaches session and retries client.action.
before_rpc = #rpc_calls
rpc_responses = {
  {result = nil, err = 'stream response "control-1" failed: not attached (status=409 code=conflict)'},
  {result = {}},
  {result = {result = {action = "toggle"}}},
}
actions.rex_sidebar_toggle.run({server = "JobrightMac", session_id = "remote-s", block_id = "remote-b"})
check(#rpc_calls == before_rpc + 3
  and rpc_calls[before_rpc + 2].method == "session.attach"
  and rpc_calls[before_rpc + 3].method == "client.action",
  "remote conflict attaches session and retries client.action")

-- Remote missing install produces a clear diagnostic; Settings also forwards remotely.
rpc_responses = {{result = nil, err = 'stream response "control-2" failed: action rex_sidebar_show not found (status=404 code=not_found)'}}
ok, message = pcall(actions.rex_sidebar_show.run, {server = "LinuxBox", session_id = "remote-s", block_id = "remote-b"})
check(not ok and message:find("not installed on remote host LinuxBox", 1, true) ~= nil,
  "remote missing action surfaces clear host installation hint")
before_rpc = #rpc_calls
rpc_responses = {{result = {result = {layer_id = "layer-1"}}}}
actions.rex_sidebar_settings.run({server = "JobrightMac", session_id = "remote-s", block_id = "remote-b"})
check(#rpc_calls == before_rpc + 1 and rpc_calls[#rpc_calls].args.action == "rex_sidebar_settings",
  "remote Sidebar Settings forwards to remote host")
rex = native_rex

-- Tab focus change emits focus events to worker so active tab refreshes immediately.
local focus_fx = fixture(false)
focus_fx.update()
local before_focus_msgs = #focus_fx.messages
focus_fx.view.active_window_id = "other-tab"
focus_fx.c:layout_changed("session")
check(focus_fx.messages[#focus_fx.messages].type == "focus" and focus_fx.messages[#focus_fx.messages].active == false,
  "switching away from workspace tab emits focus active=false")
focus_fx.view.active_window_id = "work"
focus_fx.c:layout_changed("session")
check(focus_fx.messages[#focus_fx.messages].type == "focus" and focus_fx.messages[#focus_fx.messages].active == true,
  "switching back to workspace tab emits focus active=true")
check(#focus_fx.messages == before_focus_msgs + 2, "duplicate unchanged focus states do not spam focus events")
local pr_fx = fixture(false)
pr_fx.source.provider, pr_fx.source.agents = "codex", {}
local pr_input = {canonical = false, echo = false}
local pr_modes = {modes = {{number = 2004, set = true}}}
local pr_proc = {foreground = {pid = 101}}
local pr_delivered, pr_layers = {}, {}
pr_fx.api.block.call = function(_, method)
  if method == "process" then return clone(pr_proc) end
  if method == "input_mode" then return clone(pr_input) end
  if method == "modes" then return clone(pr_modes) end
  error("Unexpected terminal request " .. method)
end
local pr_original_api = pr_fx.api.call
pr_fx.api.call = function(method, args)
  if method == "block.event" then
    pr_delivered[#pr_delivered + 1] = clone(args)
    return {}
  end
  if method == "session.new_layer" then
    pr_layers[#pr_layers + 1] = clone(args)
  end
  return pr_original_api(method, args)
end
pr_fx.update()

local function last_publish(messages, name)
  for index = #messages, 1, -1 do
    local msg = messages[index]
    if msg.type == "publish" and msg.name == name then return msg.data end
  end
end

for _, action in ipairs({"refresh-pr", "open-pr-url", "draft-pr", "select-pr"}) do
  pr_fx.c:request {root = "/private/root", view = "preview", request = {type = action}}
  check(pr_fx.state().notice_error == true and pr_fx.state().notice == "No pull request preview is open",
    action .. " fails when no PR preview is open")
end

pr_fx.c:request {root = "/private/root", view = "panel", request = {type = "refresh-pr"}}
local panel_refresh_cmd = pr_fx.messages[#pr_fx.messages]
check(panel_refresh_cmd.type == "project" and panel_refresh_cmd.request.type == "refresh-pr",
  "refresh-pr from panel forwards to project worker when sidebar is open")

pr_fx.c:request {root = "/private/root", view = "panel", request = {type = "open-pr"}}
local open_pr_cmd = pr_fx.messages[#pr_fx.messages]
check(open_pr_cmd.type == "project" and open_pr_cmd.request.type == "open-pr" and open_pr_cmd.request.prToken == 1,
  "open-pr from panel emits project request with prToken = 1")
pr_fx.c:event {type = "response", root = "/private/root", event = {
  type = "pr", prToken = 1, pr = {number = 42, title = "Add PR view", state = "OPEN"},
}}
local pr_state = pr_fx.state()
local pr_block = pr_state.preview
local pr_data = last_publish(pr_fx.messages, "pr.json")
local ws_data = last_publish(pr_fx.messages, "workspace.json")
local pr_layer_args = pr_layers[1]
local pr_cmd = pr_layer_args and pr_layer_args.layout.block.options.command or {}
check(pr_block ~= nil and pr_state.preview_kind == "pr" and ws_data and ws_data.previewKind == "pr",
  "pr response opens floating preview and publishes previewKind = pr")
check(pr_data and pr_data.v == 1 and pr_data.pr and pr_data.pr.number == 42,
  "pr response writes pr.json")
check(pr_layer_args and pr_layer_args.layout.block.label == "Pull Request"
    and pr_cmd[1] == "/module/tui-entry" and pr_cmd[2] == "pr",
  "PR floating layer uses label Pull Request and tui-entry pr command")

pr_fx.view.windows[1].focused_block_id = "main"
local layer_count_before = #pr_layers
pr_fx.c:event {type = "response", root = "/private/root", event = {
  type = "pr", prToken = 1, pr = {number = 42, title = "Add PR view", state = "OPEN", checks = "passing"},
}}
local pr_data_updated = last_publish(pr_fx.messages, "pr.json")
check(#pr_layers == layer_count_before and pr_state.preview == pr_block
    and pr_fx.view.windows[1].focused_block_id == "main"
    and pr_data_updated and pr_data_updated.pr and pr_data_updated.pr.checks == "passing",
  "subsequent pr response updates pr.json without creating another layer or stealing focus")

for _, action in ipairs({"refresh-pr", "open-pr-url", "draft-pr"}) do
  pr_fx.c:request {root = "/private/root", view = "preview", request = {type = action, mode = "ci"}}
  local forwarded = pr_fx.messages[#pr_fx.messages]
  check(forwarded.type == "project" and forwarded.request.type == action,
    action .. " forwards to project worker when PR preview is open")
end

local msg_count_before_draft = #pr_fx.messages
pr_fx.c:event {type = "response", root = "/private/root", event = {
  type = "draft-input", text = "Please fix the failing CI check on PR #42", notice = "Drafted PR fix in agent",
}}
local sent_close_pr = false
for index = msg_count_before_draft + 1, #pr_fx.messages do
  local msg = pr_fx.messages[index]
  if msg.type == "project" and msg.request and msg.request.type == "close-pr" and msg.request.prToken == 1 then
    sent_close_pr = true
  end
end
check(#pr_delivered == 1 and pr_delivered[1].block_id == "main"
    and pr_delivered[1].event.type == "paste"
    and pr_delivered[1].event.payload.text == "Please fix the failing CI check on PR #42",
  "draft-input pastes text into the main anchor")
check(pr_state.preview == nil and pr_state.preview_kind == nil and not pr_fx.locate(pr_block)
    and sent_close_pr and pr_fx.view.windows[1].focused_block_id == "main",
  "draft-input closes PR floating layer, sends close-pr, and leaves focus on main anchor")

pr_fx.c:request {root = "/private/root", view = "panel", request = {type = "open-pr"}}
local open_pr_cmd2 = pr_fx.messages[#pr_fx.messages]
check(open_pr_cmd2.request.prToken == 2, "reopening PR increments prToken")
pr_fx.c:event {type = "response", root = "/private/root", event = {
  type = "pr", prToken = 2, pr = {number = 42, title = "Add PR view"},
}}
local pr_block2 = pr_state.preview
check(pr_block2 ~= nil and pr_state.preview_kind == "pr", "second PR preview opens")
local msg_count_before_close = #pr_fx.messages
pr_fx.c:request {root = "/private/root", view = "preview", request = {type = "close-preview"}}
local closed_pr2 = false
for index = msg_count_before_close + 1, #pr_fx.messages do
  local msg = pr_fx.messages[index]
  if msg.type == "project" and msg.request and msg.request.type == "close-pr" and msg.request.prToken == 2 then
    closed_pr2 = true
  end
end
check(pr_state.preview == nil and not pr_fx.locate(pr_block2) and closed_pr2
    and pr_fx.view.windows[1].focused_block_id == pr_state.panel,
  "close-preview sends close-pr and returns focus to the panel")

local stale_pr = fixture(false)
stale_pr.view.windows[1].layers[#stale_pr.view.windows[1].layers + 1] = {
  layer_id = "float-stale-pr",
  blocks = {{block_id = "stale-pr", label = "Pull Request"}},
  layout = block("stale-pr"),
}
stale_pr.api.block.call = function(_, _, args)
  if args.block_id == "stale-pr" then return {foreground = {name = "zsh"}} end
  return {foreground = {pid = 101}}
end
stale_pr.update()
check(stale_pr.locate("stale-pr") == nil and stale_pr.state().panel ~= nil,
  "stale Pull Request idle floating layer is reclaimed on show")

do
  local multi_pr = fixture(false)
  multi_pr.source.provider, multi_pr.source.agents = "codex", {}
  local multi_pr_layers = {}
  local multi_pr_orig_api = multi_pr.api.call
  multi_pr.api.call = function(method, args)
    if method == "session.new_layer" then
      multi_pr_layers[#multi_pr_layers + 1] = clone(args)
    end
    return multi_pr_orig_api(method, args)
  end
  multi_pr.update()
  multi_pr.c:request {root = "/private/root", view = "preview", request = {type = "select-pr", id = "org/b2b_agent#88"}}
  check(multi_pr.state().notice_error == true and multi_pr.state().notice == "No pull request preview is open",
    "select-pr from preview errors when no PR preview is open")
  multi_pr.c:request {root = "/private/root", view = "panel", request = {type = "open-pr", id = "org/b2b_agent#88"}}
  local multi_open_cmd = multi_pr.messages[#multi_pr.messages]
  check(multi_open_cmd.type == "project" and multi_open_cmd.request.type == "open-pr"
      and multi_open_cmd.request.id == "org/b2b_agent#88" and multi_open_cmd.request.prToken == 1,
    "open-pr with id forwards id and prToken to project worker")
  local multi_prs = {
    {key = "org/b2b_agent#88", repo = "b2b_agent", number = 88, title = "Agent PR"},
    {key = "org/tenon#42", repo = "tenon", number = 42, title = "Tenon PR"},
  }
  multi_pr.c:event {type = "response", root = "/private/root", event = {
    type = "pr", prToken = 1,
    pr = {number = 88, title = "Agent PR", state = "OPEN"},
    prs = multi_prs,
    activeKey = "org/b2b_agent#88",
  }}
  local multi_state = multi_pr.state()
  local multi_block = multi_state.preview
  local multi_data = last_publish(multi_pr.messages, "pr.json")
  check(multi_block ~= nil and multi_state.preview_kind == "pr" and #multi_pr_layers == 1,
    "multi-PR response opens a floating PR layer")
  check(multi_data and multi_data.v == 1 and multi_data.pr and multi_data.pr.number == 88
      and type(multi_data.prs) == "table" and #multi_data.prs == 2
      and multi_data.activeKey == "org/b2b_agent#88",
    "multi-PR response writes pr, prs, and activeKey to pr.json")
  multi_pr.view.windows[1].focused_block_id = "main"
  local msg_count_before_switch = #multi_pr.messages
  multi_pr.c:request {root = "/private/root", view = "panel", request = {type = "open-pr", id = "org/tenon#42"}}
  local switch_cmd = multi_pr.messages[#multi_pr.messages]
  local sent_close_on_switch = false
  for index = msg_count_before_switch + 1, #multi_pr.messages do
    local msg = multi_pr.messages[index]
    if msg.type == "project" and msg.request and msg.request.type == "close-pr" then
      sent_close_on_switch = true
    end
  end
  check(switch_cmd.type == "project" and switch_cmd.request.type == "select-pr"
      and switch_cmd.request.id == "org/tenon#42" and not sent_close_on_switch
      and multi_state.preview == multi_block and #multi_pr_layers == 1
      and multi_pr.view.windows[1].focused_block_id == multi_block,
    "clicking another PR while PR preview is open sends select-pr and focuses existing layer without recreating it")
  multi_pr.c:event {type = "response", root = "/private/root", event = {
    type = "pr", prToken = 1,
    pr = {number = 42, title = "Tenon PR", state = "OPEN"},
    prs = multi_prs,
    activeKey = "org/tenon#42",
  }}
  local multi_data_switched = last_publish(multi_pr.messages, "pr.json")
  check(#multi_pr_layers == 1 and multi_state.preview == multi_block
      and multi_data_switched and multi_data_switched.pr and multi_data_switched.pr.number == 42
      and type(multi_data_switched.prs) == "table" and #multi_data_switched.prs == 2
      and multi_data_switched.activeKey == "org/tenon#42",
    "already-open PR fast path updates pr, prs, and activeKey in pr.json")
  multi_pr.c:request {root = "/private/root", view = "preview", request = {type = "select-pr", id = "org/b2b_agent#88"}}
  local preview_select_cmd = multi_pr.messages[#multi_pr.messages]
  check(preview_select_cmd.type == "project" and preview_select_cmd.request.type == "select-pr"
      and preview_select_cmd.request.id == "org/b2b_agent#88",
    "select-pr from preview forwards to project worker when PR preview is open")
end

-- Rex 1.1 pure Lua custom block mode vs Rex 1.0 terminal fallback.
do
  local lua_f = fixture(false)
  local orig_call = lua_f.api.call
  local refreshed = 0
  lua_f.api.call = function(method, args)
    if method == "block_creator.list" then
      return { creators = { { name = "com.hanryyu.rexsidebar", flavors = { { flavor = "com.hanryyu.rexsidebar.panel" } } } } }
    end
    return orig_call(method, args)
  end
  local orig_block_call = lua_f.api.block.call
  lua_f.api.block.call = function(creator, method, args)
    if creator == "com.hanryyu.rexsidebar" and method == "refresh" then
      refreshed = refreshed + 1
      return { ok = true }
    end
    return orig_block_call(creator, method, args)
  end
  lua_f.update()
  local st = lua_f.state()
  local spec = lua_f.c:layout("panel", st, "Sidebar")
  check(spec.block.flavor == "com.hanryyu.rexsidebar.panel" and spec.block.options.root == "/private/root",
    "Rex 1.1 with registered Lua custom block uses com.hanryyu.rexsidebar.panel flavor")
  check(st.panel_kind == "lua", "panel_kind is recorded as lua")
  lua_f.c:sidebar_block_action(st.source.session, st.panel, { type = "diff" })
  local last_msg = lua_f.messages[#lua_f.messages]
  check(last_msg.type == "project" and last_msg.request and last_msg.request.type == "diff",
    "sidebar_block_action forwards Lua custom block events into Controller:request")
  lua_f.c:event {type = "project", root = "/private/root", project = { cwd = "/project", git = true }}
  check(refreshed >= 1, "view.json publish pushes instant refresh to Lua custom block")

  -- Switching uiMode between native and tui live-swaps the open sidebar panel.
  lua_f.c:event {type = "preferences", uiMode = "tui"}
  check(st.panel_kind == "terminal", "switching uiMode to tui replaces open Lua block with Ratatui terminal panel")
  lua_f.c:event {type = "preferences", uiMode = "native"}
  check(st.panel_kind == "lua", "switching uiMode back to native restores Lua custom block")

  -- allowHidden permits Command Palette commit/open-editor/run-script when sidebar is hidden.
  lua_f.c:hide(st)
  local before_hidden_msgs = #lua_f.messages
  lua_f.c:request {root = "/private/root", view = "panel", request = {type = "commit", message = "feat: ok", allowHidden = true}}
  check(lua_f.messages[#lua_f.messages].type == "project"
      and lua_f.messages[#lua_f.messages].request.type == "commit"
      and lua_f.messages[#lua_f.messages].request.message == "feat: ok",
    "Command Palette commit works even when sidebar is hidden if project state exists")
  lua_f.c:request {root = "/private/root", view = "panel", request = {type = "commit", message = "no flag"}}
  check(lua_f.messages[#lua_f.messages].type ~= "project" or lua_f.messages[#lua_f.messages].request.message ~= "no flag",
    "non-palette panel actions remain gated when sidebar is hidden")

  -- Running script pane opens unified task detail popup and supports stop/restart/focus from preview.
  local sp_f = fixture(false)
  sp_f.update()
  sp_f.c:event {type = "response", root = "/private/root", event = {
    type = "script-terminal",
    spec = {id = "dev", label = "Dev", command = "npm run dev", cwd = "/project", argv = {"/bin/sh", "-c", "sleep 10"}},
  }}
  local sp_st = sp_f.state()
  check(sp_st.script_panes and sp_st.script_panes.dev ~= nil, "interactive script pane tracked")
  sp_f.c:request {root = "/private/root", view = "panel", request = {type = "open-script-pane", id = "dev"}}
  check(sp_st.preview ~= nil and sp_st.preview_kind == "task" and sp_st.preview_script_pane == "dev",
    "open-script-pane opens unified task detail overlay")
  local sp_task = last_publish(sp_f.messages, "task.json")
  check(sp_task and sp_task.task and sp_task.task.kind == "script-pane"
      and sp_task.task.stoppable == true and sp_task.task.restartable == true and sp_task.task.focusable == true,
    "script-pane detail snapshot exposes stop/restart/focus capabilities")
  sp_f.c:request {root = "/private/root", view = "preview", request = {type = "stop-task", id = "dev"}}
  check(sp_st.script_panes.dev == nil, "stop-task from preview closes and removes script pane")
  local sp_stopped = last_publish(sp_f.messages, "task.json")
  check(sp_stopped and sp_stopped.task and sp_stopped.task.state == "stopped" and sp_stopped.task.stoppable == false,
    "stopped script-pane updates detail overlay to stopped")
end

-- Native Rex Custom UI (rex.ui.pick / rex.ui.input) settings and quick actions in init.lua.
do
  local saved_rex = rex
  local ui_actions, exec_calls, rpc_calls, pick_queue, input_queue = {}, {}, {}, {}, {}
  local exec_queue = {}
  local function contains_arg(list, needle)
    for _, v in ipairs(list or {}) do if v == needle then return true end end
    return false
  end
  local json_encode = saved_rex.json.encode
  local json_decode = saved_rex.json.decode
  local json_array = saved_rex.json.array
  rex = {
    action = function(spec) ui_actions[spec.name] = spec end,
    call = function(method, args)
      rpc_calls[#rpc_calls + 1] = {method = method, args = args}
      if method == "session.describe_block" then return {block = {window_id = "w1"}} end
      if method == "session.new_layer" then return {layer_id = "l1", block_ids = {"b1"}} end
      if method == "client.action" then return {result = {action = args.action}} end
      return {}
    end,
    layout = {block = function(spec) return {block = spec} end},
    json = {encode = json_encode, decode = json_decode, array = json_array},
    log = function() end,
    ui = {
      pick = function(opts)
        local next_item = table.remove(pick_queue, 1)
        if type(next_item) == "function" then return next_item(opts) end
        if type(next_item) == "table" and next_item.__multi then return next_item.value, next_item.why end
        return next_item
      end,
      input = function(opts)
        local next_item = table.remove(input_queue, 1)
        if type(next_item) == "function" then return next_item(opts) end
        return next_item
      end,
    },
    exec = setmetatable({
      start = function() return {running = function() return true end} end,
    }, {
      __call = function(_, cmd, opts)
        exec_calls[#exec_calls + 1] = {command = cmd, opts = opts}
        local resp = table.remove(exec_queue, 1) or {ok = true, stdout = "{}"}
        return resp
      end,
    }),
  }

  local bootstrap = dofile(base .. "/workspace/lua/init.lua")
  bootstrap({module = "/installed/workspace", python = "/usr/bin/python3", state_dir = "/installed/state", scan_dir = "/installed/sources"})

  -- 1. Native settings: change default editor via rex.ui.pick
  local prefs_json = json_encode({
    preferences = {v = 3, editor = "auto", autoShow = {"claude", "agy"}, entries = {"editor", "pr"}},
    editors = {{id = "cursor", label = "Cursor", category = "editor", available = true}},
    editorLabels = {auto = "Automatic", cursor = "Cursor"},
    agents = {"claude", "codex", "opencode", "pi", "omp", "agy"},
    entries = {"editor", "terminal", "changes", "commit", "pr", "subagents", "scripts", "servers", "tasks"},
  })
  local inspect_json = json_encode({
    found = true, git = true, staged = 2, width = 22, panelOpen = true,
    editor = {id = "cursor", label = "Cursor", available = true},
    editors = {
      {id = "cursor", label = "Cursor", category = "editor", available = true},
      {id = "finder", label = "Finder", category = "files", available = true},
    },
    scripts = {
      {id = "test", label = "Run Tests", command = "pytest", interactive = false},
      {id = "dev", label = "Dev Server", command = "npm run dev", interactive = true},
    },
  })
  exec_queue = {
    {ok = true, stdout = prefs_json},
    {ok = true, stdout = inspect_json},
    {ok = true, stdout = json_encode({preferences = {editor = "cursor"}})},
  }
  pick_queue = {"editor", "cursor"}
  local r_ed = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  check(r_ed.action == "set-editor" and r_ed.id == "cursor", "native settings picker updates default editor")
  local last_exec = exec_calls[#exec_calls]
  check(contains_arg(last_exec.command, "prefs") and contains_arg(last_exec.command, "--set")
      and json_decode(last_exec.opts.stdin).id == "cursor",
    "native settings writes set-editor via worker prefs --set")

  -- 2. Native settings: multi-select autoShow (including empty array)
  exec_queue = {
    {ok = true, stdout = prefs_json},
    {ok = true, stdout = inspect_json},
    {ok = true, stdout = json_encode({preferences = {autoShow = {}}})},
  }
  pick_queue = {"autoShow", {__multi = true, value = {}}}
  local r_auto = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  check(r_auto.action == "set-auto", "native settings supports multi-select autoShow")
  check(exec_calls[#exec_calls].opts.stdin:find('"ids":%[%]') ~= nil,
    "empty multi-select encodes ids as JSON array []")

  -- 3. Native settings: Escape cancels cleanly without opening TUI
  local before_rpc_ui = #rpc_calls
  exec_queue = {{ok = true, stdout = prefs_json}, {ok = true, stdout = inspect_json}}
  pick_queue = {{__multi = true, value = nil, why = "cancelled"}}
  local r_cancel = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  check(r_cancel.cancelled == true and #rpc_calls == before_rpc_ui, "cancelled native picker exits without opening TUI")

  -- 4. Native settings: width picker sends set-width request
  exec_queue = {{ok = true, stdout = prefs_json}, {ok = true, stdout = inspect_json}, {ok = true, stdout = "{}"}}
  pick_queue = {"width", "30%"}
  local r_w = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  check(r_w.action == "set-width" and r_w.width == 30, "native width picker parses percentage and dispatches set-width")
  check(json_decode(exec_calls[#exec_calls].opts.stdin).width == 30, "set-width request sends integer width")

  -- 5. Native settings: history length writes set-history-limit
  exec_queue = {{ok = true, stdout = prefs_json}, {ok = true, stdout = inspect_json}, {ok = true, stdout = "{}"}}
  pick_queue = {"historyLimit", function(opts)
    check(opts.items[2].id == "30" and opts.items[2].detail == "current", "history length defaults to 30")
    return "60"
  end}
  local r_hist = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  local hist_request = json_decode(exec_calls[#exec_calls].opts.stdin)
  check(r_hist.action == "set-history-limit" and hist_request.type == "set-history-limit" and hist_request.id == "60",
    "native settings writes the history length")

  -- 6. Command Palette quick actions: Run Script (interactive & bg), Open in App, Commit Staged
  exec_queue = {{ok = true, stdout = inspect_json}, {ok = true, stdout = "{}"}}
  pick_queue = {"dev"}
  local r_sc = ui_actions.rex_sidebar_run_script.run({session_id = "s1", block_id = "b1"})
  check(r_sc.action == "run-script-terminal" and r_sc.id == "dev", "interactive script dispatches run-script-terminal")

  exec_queue = {{ok = true, stdout = inspect_json}, {ok = true, stdout = "{}"}}
  pick_queue = {"finder"}
  local r_app = ui_actions.rex_sidebar_open_app.run({session_id = "s1", block_id = "b1"})
  check(r_app.action == "open-editor" and r_app.id == "finder", "Open in App dispatches open-editor with selected id")

  exec_queue = {{ok = true, stdout = inspect_json}, {ok = true, stdout = "{}"}}
  input_queue = {"  feat: native ui  "}
  local r_cm = ui_actions.rex_sidebar_commit.run({session_id = "s1", block_id = "b1"})
  check(r_cm.action == "commit" and r_cm.message == "feat: native ui", "Commit Staged trims input and dispatches commit")

  -- 7. Remote forwarding for all new quick actions
  for _, name in ipairs({"rex_sidebar_run_script", "rex_sidebar_open_app", "rex_sidebar_commit"}) do
    local prev = #rpc_calls
    ui_actions[name].run({server = "JobrightMac", session_id = "rs", block_id = "rb"})
    check(#rpc_calls == prev + 1 and rpc_calls[#rpc_calls].method == "client.action"
        and rpc_calls[#rpc_calls].args.action == name,
      "remote " .. name .. " forwards via client.action")
  end

  -- 8. Fallback to classic TUI settings when rex.ui is unavailable (Rex 1.0 compatibility)
  rex.ui = nil
  local prev_rpc = #rpc_calls
  local r_tui = ui_actions.rex_sidebar_settings.run({session_id = "s1", block_id = "b1"})
  check(r_tui.layer_id == "l1" and #rpc_calls == prev_rpc + 2
      and rpc_calls[#rpc_calls].method == "session.new_layer",
    "missing rex.ui falls back seamlessly to classic floating TUI settings")

  rex = saved_rex
end

print("Lua controller behavior checks passed")
