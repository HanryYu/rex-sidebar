-- Pure Lua custom block plugin for Rex Server 1.1+.
-- Loaded via `rex.plugin({ name = "com.hanryyu.rexsidebar", module = "rex_sidebar_block" })`.
-- Rex 1.0.x does not define `rex.plugin` and automatically falls back to the terminal TUI.

local BLOCK_NAME = "com.hanryyu.rexsidebar.panel"

local STYLES = {
  text = rex.tui.style({}),
  muted = rex.tui.style({ fg = 8 }),
  accent = rex.tui.style({ fg = 6 }),
  error = rex.tui.style({ fg = 1 }),
  good = rex.tui.style({ fg = 2 }),
  warn = rex.tui.style({ fg = 3 }),
  merged = rex.tui.style({ fg = 5 }),
  heading = rex.tui.style({ bold = true }),
  project = rex.tui.style({ fg = 6, bold = true }),
  selected = rex.tui.style({ reverse = true }),
}

local function clean(value, single_line)
  if value == nil then return "" end
  local s = tostring(value)
  s = s:gsub("\x1b%[[0-9;?]*[ -/]*[@-~]", "")
  s = s:gsub("\x1b%][^\x07\x1b]*[\x07]", "")
  if single_line then
    s = s:gsub("[%c]+", " "):gsub("%s+", " "):match("^%s*(.-)%s*$") or ""
  else
    s = s:gsub("\r\n", "\n"):gsub("\r", "\n"):gsub("[%z\1-\8\11\12\14-\31\127]", "")
  end
  return s
end

local function text_width(s)
  if type(rex.text) == "table" and type(rex.text.width) == "function" then
    return rex.text.width(s)
  end
  return #s
end

local function text_wrap(s, max_width)
  if type(rex.text) == "table" and type(rex.text.wrap) == "function" then
    return rex.text.wrap(s, max_width)
  end
  local out = {}
  local w = math.max(1, max_width)
  for i = 1, #s, w do
    out[#out + 1] = s:sub(i, i + w - 1)
  end
  return #out > 0 and out or { "" }
end

local function clip(s, max_width)
  if max_width <= 0 then return "" end
  if text_width(s) <= max_width then return s end
  if type(rex.text) == "table" and type(rex.text.truncate) == "function" then
    return rex.text.truncate(s, max_width, "…")
  end
  if max_width == 1 then return "…" end
  return s:sub(1, max_width - 1) .. "…"
end

local function stat_stamp(path)
  if type(rex.fs) == "table" and type(rex.fs.stat) == "function" then
    local ok, info = pcall(rex.fs.stat, path)
    if not ok or type(info) ~= "table" then return nil, false end
    return tostring(info.mtime or "") .. ":" .. tostring(info.size or ""), true
  end
  return nil, false
end

local function read_file(path)
  if type(rex.fs) == "table" and type(rex.fs.read) == "function" then
    local ok, data = pcall(rex.fs.read, path)
    if ok and type(data) == "string" then return data end
  end
  local f = io.open(path, "rb")
  if not f then return nil end
  local data = f:read("*a")
  f:close()
  return data
end

local function project_prs(project)
  if type(project) ~= "table" then return {} end
  local out = {}
  if type(project.prs) == "table" and #project.prs > 0 then
    for _, pr in ipairs(project.prs) do
      if type(pr) == "table" and type(pr.number) == "number" and pr.number > 0 then
        out[#out + 1] = pr
      end
    end
  elseif type(project.pr) == "table" and type(project.pr.number) == "number" and project.pr.number > 0 then
    out[1] = project.pr
  end
  return out
end

local function entry_enabled(project, id)
  if type(project) ~= "table" or type(project.entries) ~= "table" then return true end
  for _, name in ipairs(project.entries) do
    if name == id then return true end
  end
  return false
end

local function build_rows(snap, collapsed, width, open_menu, pending_script)
  local rows = {}
  local function add(row)
    rows[#rows + 1] = row
    return row
  end
  local function plain(text, role, id)
    return add({ text = text, role = role or "text", id = id })
  end
  local function group(id, label, count)
    if #rows > 0 then plain("", "text", "gap:" .. id) end
    local detail = count and tostring(count) or nil
    add({
      text = label,
      role = "heading",
      id = "group:" .. id,
      group = id,
      detail = detail,
      detail_role = "muted",
      action = { type = "toggle", id = id },
    })
    return not collapsed[id]
  end

  if type(pending_script) == "table" then
    plain(clean(pending_script.label or pending_script.id or "Run script", true), "heading", "run:title")
    if pending_script.interactive == true then
      plain("Mode  interactive pane", "accent", "run:mode")
    end
    for _, field in ipairs({
      { key = "cwd", role = "muted" },
      { key = "source", role = "muted" },
      { key = "command", role = "text" },
    }) do
      local val = clean(pending_script[field.key], true)
      if val ~= "" then
        plain("", "text", "run:gap:" .. field.key)
        local wrapped = text_wrap(val, math.max(10, width - 2))
        for i, line in ipairs(wrapped) do
          plain(line, field.role, "run:" .. field.key .. ":" .. tostring(i))
        end
      end
    end
    return rows
  end

  if type(snap) ~= "table" then
    plain("Loading workspace…", "muted", "loading")
    return rows
  end

  local project = type(snap.project) == "table" and snap.project or {}
  local main = type(snap.main) == "table" and snap.main or {}
  local cwd = clean(project.cwd or main.cwd or "", true)
  local title = cwd:match("([^/]+)/?$") or (cwd ~= "" and cwd or "Workspace")
  local subtitle = clean(project.branch, true)
  if subtitle == "" and project.git == true then
    subtitle = clean(project.head, true)
    if subtitle == "" then subtitle = "No commits" end
  end
  if subtitle == "" then
    local host = clean(project.host, true)
    if host ~= "" then subtitle = host end
  end
  add({
    text = "▌ " .. title,
    role = "project",
    id = "header",
    detail = subtitle ~= "" and subtitle or nil,
    detail_role = "muted",
  })

  if entry_enabled(project, "editor") then
    local editor = type(project.editor) == "table" and project.editor or nil
    local editors = {}
    if type(project.editors) == "table" then
      for _, ed in ipairs(project.editors) do
        if type(ed) == "table" and type(ed.id) == "string" and ed.available == true then
          editors[#editors + 1] = ed
        end
      end
    end
    local has_picker = #editors > 1 or ((not editor or editor.available ~= true) and #editors > 0)
    local menu_open = open_menu == true and has_picker
    local chevron = has_picker and (menu_open and "▴" or "▾") or nil
    local label = editor and clean(editor.label, true) or ""
    if editor and editor.available == true and label ~= "" then
      add({
        text = "Open in " .. label,
        role = "accent",
        id = "editor",
        detail = chevron,
        detail_role = "muted",
        action = { type = "open-editor", id = editor.id },
        has_picker = has_picker,
      })
    elseif label ~= "" then
      add({
        text = label .. " unavailable",
        role = "muted",
        id = "editor",
        detail = chevron,
        detail_role = "muted",
        action = has_picker and { type = "toggle-open-menu" } or { type = "open-editor" },
        has_picker = has_picker,
      })
    elseif has_picker then
      add({
        text = "Open with",
        role = "accent",
        id = "editor",
        detail = chevron,
        detail_role = "muted",
        action = { type = "toggle-open-menu" },
        has_picker = true,
      })
    end
    if menu_open then
      local current_id = editor and editor.id or nil
      for _, ed in ipairs(editors) do
        local selected = current_id == ed.id
        local marker = selected and "● " or "  "
        local tag = ed.category == "files" and "files" or (ed.category == "terminal" and "terminal" or (ed.category == "editor" and "IDE" or nil))
        add({
          text = "  " .. marker .. clean(ed.label or ed.id, true),
          role = selected and "accent" or "text",
          id = "open-choice:" .. ed.id,
          detail = tag,
          detail_role = "muted",
          action = { type = "open-editor-choice", id = ed.id },
        })
      end
    end
  end

  if entry_enabled(project, "terminal") then
    add({
      text = "Terminal",
      role = "accent",
      id = "terminal",
      action = { type = "open-terminal" },
    })
  end

  local prs = project_prs(project)
  if entry_enabled(project, "pr") and #prs > 0 then
    local function add_pr(idx, pr)
      local state = clean(pr.state, true):lower()
      local icon, role, state_label = "●", "good", "Open"
      if state == "merged" then icon, role, state_label = "◆", "merged", "Merged"
      elseif state == "draft" then icon, role, state_label = "◌", "warn", "Draft"
      elseif state == "closed" then icon, role, state_label = "○", "muted", "Closed" end
      local repo = clean(pr.repo, true)
      local prefix = ((#prs > 1 or (repo ~= "" and repo ~= title)) and repo ~= "") and repo or "PR"
      local checks = type(pr.checks) == "table" and pr.checks or {}
      local detail, detail_role = nil, "muted"
      if (checks.failed or 0) > 0 then
        detail, detail_role = "✗ " .. tostring(checks.failed) .. " failed", "error"
      elseif (checks.pending or 0) > 0 then
        detail, detail_role = "◐ pending", "warn"
      elseif (checks.total or 0) > 0 then
        detail, detail_role = "✓ " .. tostring(checks.passed or 0) .. "/" .. tostring(checks.total), "good"
      end
      local pr_action = (type(pr.key) == "string" and pr.key ~= "")
        and { type = "open-pr", id = pr.key }
        or { type = "open-pr" }
      add({
        text = string.format("%s %s #%d · %s", icon, prefix, pr.number, state_label),
        role = role,
        id = "pr:" .. tostring(pr.key or idx),
        detail = detail,
        detail_role = detail_role,
        action = pr_action,
        pr = pr,
      })
      local pr_title = clean(pr.title, true)
      if pr_title ~= "" then
        plain("  │ " .. pr_title, "text", "pr-title:" .. tostring(pr.key or idx))
      end
      local status_parts = {}
      local review = clean(pr.reviewDecision, true):upper()
      if review == "APPROVED" then status_parts[#status_parts + 1] = "✓ Approved"
      elseif review == "CHANGES_REQUESTED" then status_parts[#status_parts + 1] = "✗ Changes"
      elseif review == "REVIEW_REQUIRED" then status_parts[#status_parts + 1] = "○ Review" end
      local unresolved = tonumber(pr.unresolvedComments) or 0
      if unresolved > 0 then status_parts[#status_parts + 1] = "💬 " .. tostring(unresolved) end
      if pr.hasConflicts == true then status_parts[#status_parts + 1] = "⚠ conflicts" end
      local pr_add = tonumber(pr.additions) or 0
      local pr_del = tonumber(pr.deletions) or 0
      if pr_add > 0 or pr_del > 0 then
        status_parts[#status_parts + 1] = string.format("+%d -%d", pr_add, pr_del)
      end
      if #status_parts > 0 then
        plain("  └ " .. table.concat(status_parts, " · "), "muted", "pr-status:" .. tostring(pr.key or idx))
      end
    end
    if #prs == 1 then
      if #rows > 0 then plain("", "text", "gap:pr") end
      plain("Pull Request", "heading", "pr:heading")
      add_pr(1, prs[1])
    elseif group("pr", "Pull Requests", #prs) then
      for idx, pr in ipairs(prs) do add_pr(idx, pr) end
    end
  end

  if project.git == true and (entry_enabled(project, "changes") or entry_enabled(project, "commit")) then
    local changes = type(project.changes) == "table" and project.changes or {}
    local files = tonumber(changes.files) or 0
    local added = tonumber(changes.added) or 0
    local removed = tonumber(changes.removed) or 0
    local staged = tonumber(changes.staged) or 0
    local incomplete = changes.incomplete == true
    local empty_tree = changes.headExists == false
    if group("git", "Git", files > 0 and files or nil) then
      if entry_enabled(project, "changes") then
        local label
        if incomplete then
          label = "Changes"
        elseif empty_tree then
          label = "Changes · empty tree"
        elseif files > 0 then
          label = "Changes · " .. tostring(files) .. (files == 1 and " file" or " files")
        else
          label = "Changes"
        end
        local detail = incomplete and "incomplete" or ((added > 0 or removed > 0) and string.format("+%d -%d", added, removed) or "clean")
        add({
          text = label,
          role = "text",
          id = "changes",
          detail = detail,
          detail_role = (not incomplete and (added > 0 or removed > 0)) and "good" or "muted",
          action = { type = "diff" },
        })
      end
      if entry_enabled(project, "commit") then
        add({
          text = "Commit staged",
          role = staged > 0 and "accent" or "muted",
          id = "commit",
          detail = staged > 0 and (tostring(staged) .. " staged") or "0",
          detail_role = staged > 0 and "good" or "muted",
          action = { type = "commit" },
        })
      end
    end
  end

  local history = type(project.history) == "table" and project.history or {}
  if entry_enabled(project, "history") and #history > 0 and group("history", "History", #history) then
    for _, commit in ipairs(history) do
      if type(commit) == "table" and type(commit.id) == "string" and commit.id ~= "" then
        local short = type(commit.short) == "string" and commit.short ~= "" and commit.short or commit.id:sub(1, 7)
        add({
          text = clean(commit.subject or short, true),
          role = "text",
          id = "history:" .. commit.id,
          detail = short,
          detail_role = "muted",
          action = { type = "show-commit", id = commit.id },
          commit = commit,
        })
      end
    end
  end

  local omp_agents = {}
  if type(snap.agents) == "table" then
    for _, a in ipairs(snap.agents) do
      if type(a) == "table" and type(a.key) == "string" then omp_agents[#omp_agents + 1] = a end
    end
  end
  local subagents, seen_sub = {}, {}
  if type(project.subagents) == "table" then
    for _, sub in ipairs(project.subagents) do
      if type(sub) == "table" and type(sub.id) == "string" and not seen_sub[sub.id] then
        seen_sub[sub.id] = true
        subagents[#subagents + 1] = sub
      end
    end
  end
  if type(project.agentTasks) == "table" then
    for _, t in ipairs(project.agentTasks) do
      if type(t) == "table" and t.kind == "subagent" and type(t.id) == "string" and not seen_sub[t.id] then
        seen_sub[t.id] = true
        subagents[#subagents + 1] = t
      end
    end
  end

  local sub_total = #omp_agents + #subagents
  if entry_enabled(project, "subagents") and sub_total > 0 then
    if group("agents", "Subagents", sub_total) then
      for _, agent in ipairs(omp_agents) do
        local st = clean(agent.status, true)
        local detail_role = st == "working" and "warn" or ((st == "done" or st == "idle" or st == "completed") and "good" or (st == "failed" and "error" or "muted"))
        add({
          text = clean(agent.name or agent.id or agent.key, true),
          role = snap.selected == agent.key and "accent" or (st == "failed" and "error" or "text"),
          id = "agent:" .. agent.key,
          detail = st ~= "" and st or "unknown",
          detail_role = detail_role,
          action = { type = "select", key = agent.key },
        })
      end
      for _, sub in ipairs(subagents) do
        local st = clean(sub.state, true):lower()
        local icon, role, detail, detail_role = "○ ", "text", st, "muted"
        if st == "running" or st == "working" then
          icon, detail_role = "● ", "warn"
          local tot = tonumber(sub.stepsTotal) or 0
          local done = tonumber(sub.stepsDone) or 0
          if tot > 0 then
            detail = string.format("%d/%d", done, tot)
          else
            detail = clean(sub.elapsed or sub.detail or "running", true)
          end
        elseif st == "done" or st == "completed" or st == "idle" then
          icon, detail, detail_role = "✓ ", "done", "good"
        elseif st == "failed" or st == "error" then
          icon, role, detail, detail_role = "✗ ", "error", "failed", "error"
        end
        add({
          text = icon .. clean(sub.label or sub.id, true),
          role = role,
          id = "subagent:" .. sub.id,
          detail = detail,
          detail_role = detail_role,
          action = { type = "open-agent-task", id = sub.id },
          subagent = sub,
        })
      end
    end
  end

  local running_scripts, script_panes, agent_tasks = {}, {}, {}
  local running_ids = {}
  if type(project.scripts) == "table" then
    for _, sc in ipairs(project.scripts) do
      if type(sc) == "table" and type(sc.id) == "string" and sc.state == "running" then
        running_scripts[#running_scripts + 1] = sc
        running_ids[sc.id] = true
      end
    end
  end
  if type(snap.scriptPanes) == "table" then
    for _, sp in ipairs(snap.scriptPanes) do
      if type(sp) == "table" and type(sp.id) == "string" and type(sp.blockId) == "string" then
        script_panes[#script_panes + 1] = sp
        running_ids[sp.id] = true
      end
    end
  end
  if type(project.agentTasks) == "table" then
    for _, t in ipairs(project.agentTasks) do
      if type(t) == "table" and type(t.id) == "string" and t.kind ~= "subagent" then
        agent_tasks[#agent_tasks + 1] = t
      end
    end
  end

  local idle_scripts = {}
  if type(project.scripts) == "table" then
    for _, sc in ipairs(project.scripts) do
      if type(sc) == "table" and type(sc.id) == "string" and not running_ids[sc.id] then
        idle_scripts[#idle_scripts + 1] = sc
      end
    end
  end
  if entry_enabled(project, "scripts") then
    if group("scripts", "Scripts", #idle_scripts > 0 and #idle_scripts or nil) then
      for _, sc in ipairs(idle_scripts) do
        local st = clean(sc.state, true)
        local detail = st ~= "" and st or (sc.interactive == true and "tty" or nil)
        add({
          text = "Run " .. clean(sc.label or sc.id, true),
          role = st == "failed" and "error" or "text",
          id = "script:" .. sc.id,
          detail = detail,
          detail_role = st == "failed" and "error" or "muted",
          action = { type = sc.interactive == true and "run-script-terminal" or "run-script", id = sc.id },
          script = sc,
        })
      end
      local caps = type(snap.capabilities) == "table" and snap.capabilities or {}
      add({
        text = "Add script",
        role = "accent",
        id = "add-script",
        action = { type = caps.scriptCuration == true and "curate-scripts" or "draft-scripts" },
      })
    end
  end

  if entry_enabled(project, "servers") and type(project.servers) == "table" and #project.servers > 0 then
    if group("servers", "Servers", #project.servers) then
      for _, srv in ipairs(project.servers) do
        if type(srv) == "table" and type(srv.id) == "string" then
          add({
            text = clean(srv.label or srv.url or srv.id, true),
            role = "accent",
            id = "server:" .. srv.id,
            detail = srv.port and (":" .. tostring(srv.port)) or nil,
            detail_role = "muted",
            action = { type = "open-url", id = srv.id },
            server = srv,
          })
        end
      end
    end
  end

  if entry_enabled(project, "servers") and type(snap.companions) == "table" and #snap.companions > 0 then
    if group("views", "Views", #snap.companions) then
      for _, c in ipairs(snap.companions) do
        if type(c) == "table" and type(c.id) == "string" then
          add({
            text = clean(c.label or c.id, true),
            role = "accent",
            id = "companion:" .. c.id,
            detail = c.detail and clean(c.detail, true) or nil,
            detail_role = "muted",
            action = { type = "focus-companion", id = c.id },
          })
        end
      end
    end
  end

  if entry_enabled(project, "subagents") and type(snap.diagnostics) == "table" and #snap.diagnostics > 0 then
    add({
      text = "Unlinked agents",
      role = "error",
      id = "diagnostics",
      detail = tostring(#snap.diagnostics),
      detail_role = "muted",
      action = { type = "diagnostics" },
    })
  end

  local project_error = clean(project.error, true)
  if project_error ~= "" then
    plain("", "text", "gap:error")
    local wrapped = text_wrap("! " .. project_error, math.max(10, width - 2))
    for i, line in ipairs(wrapped) do
      plain("  " .. line, "error", "error:" .. tostring(i))
    end
  end

  local running_total = #running_scripts + #script_panes + #agent_tasks
  if entry_enabled(project, "tasks") and running_total > 0 then
    plain("", "text", "gap:running")
    plain("Running · " .. tostring(running_total), "heading", "running")
    for _, t in ipairs(running_scripts) do
      add({
        text = "● " .. clean(t.label or t.id, true),
        role = "good",
        id = "task:" .. t.id,
        action = { type = "open-task", id = t.id },
      })
    end
    for _, sp in ipairs(script_panes) do
      add({
        text = "● " .. clean(sp.label or sp.id, true),
        role = "good",
        id = "script-pane:" .. sp.id,
        detail = "pane",
        detail_role = "muted",
        action = { type = "open-script-pane", id = sp.id },
      })
    end
    for _, t in ipairs(agent_tasks) do
      add({
        text = "● " .. clean(t.label or t.id, true),
        role = "warn",
        id = "agent-task:" .. t.id,
        detail = clean(t.detail or t.elapsed or "", true),
        detail_role = "warn",
        action = { type = "open-agent-task", id = t.id },
        subagent = t,
      })
    end
  end

  return rows
end

local function load_snapshot(self, force, is_create)
  local root = self.options and self.options.root
  if type(root) ~= "string" or root == "" then return false end
  local path = root .. "/view.json"
  local stamp, has_stat = stat_stamp(path)
  if has_stat and not force and self.cache.stamp == stamp then return false end
  local raw = read_file(path)
  if type(raw) ~= "string" or raw == "" then return false end
  if not has_stat and not force and self.cache.raw == raw then return false end
  local ok, data = pcall(rex.json.decode, raw)
  if not ok or type(data) ~= "table" then return false end
  self.cache.stamp = stamp
  self.cache.raw = raw
  if data.closed == true then
    -- Never self-close during create() or before observing an open snapshot:
    -- when reopening a previously hidden sidebar, view.json on disk still
    -- carries closed=true until controller:publish() flushes closed=false.
    if not is_create and self.cache.ever_open == true then
      self.cache.snap = data
      self:close()
      return true
    end
    return false
  end
  self.cache.ever_open = true
  self.cache.snap = data
  local project = type(data.project) == "table" and data.project or {}
  if type(project.defaultExpanded) == "table" then
    local expanded_set, sig_parts = {}, {}
    for _, name in ipairs(project.defaultExpanded) do
      if type(name) == "string" and name ~= "" then
        expanded_set[name] = true
        sig_parts[#sig_parts + 1] = name
      end
    end
    table.sort(sig_parts)
    local sig = table.concat(sig_parts, ",")
    if self.state.default_expanded_sig ~= sig then
      for _, g in ipairs({ "pr", "history", "agents", "scripts", "servers", "views" }) do
        self.state.collapsed[g] = (not expanded_set[g]) or nil
      end
      self.state.default_expanded_sig = sig
      self.state.collapsed_defaults_v1 = true
    end
  end
  local main = type(data.main) == "table" and data.main or {}
  local cwd = clean(project.cwd or main.cwd or "", true)
  local name = cwd:match("([^/]+)/?$")
  if name and name ~= "" then
    self:set_title("Sidebar · " .. name)
  end
  if type(data.notice) == "string" then
    if data.notice ~= self.cache.remote_notice or data.noticeError ~= self.cache.remote_error then
      self.cache.notice = clean(data.notice, true)
      self.cache.notice_error = data.noticeError == true
      self.cache.remote_notice = data.notice
      self.cache.remote_error = data.noticeError == true
    end
  end
  self.cache.dirty = true
  return true
end

local function ensure_rows(self, width)
  width = math.max(12, width or self.cache.width or 30)
  if self.cache.dirty or self.cache.width ~= width or not self.cache.rows then
    self.cache.width = width
    self.cache.rows = build_rows(self.cache.snap, self.state.collapsed, width, self.cache.open_menu, self.cache.pending_script)
    self.cache.dirty = false
    local focus_id = self.state.focus_id
    local found = false
    if focus_id then
      for _, row in ipairs(self.cache.rows) do
        if row.action and row.id == focus_id then
          found = true
          break
        end
      end
    end
    if not found then
      for _, row in ipairs(self.cache.rows) do
        if row.action then
          self.state.focus_id = row.id
          break
        end
      end
    end
  end
  return self.cache.rows
end

local function focus_index(self)
  local rows = ensure_rows(self)
  for i, row in ipairs(rows) do
    if row.action and row.id == self.state.focus_id then return i, row end
  end
  return nil, nil
end

local function scroll_to_row(self, row_idx)
  local avail = math.max(1, (self.cache.height or 24) - 1)
  local offset = self.cache.offset or 0
  if row_idx - 1 < offset then
    self.cache.offset = math.max(0, row_idx - 2)
  elseif row_idx > offset + avail then
    self.cache.offset = row_idx - avail
  end
end

local function move_focus(self, delta)
  local rows = ensure_rows(self)
  local indices = {}
  local cur_pos = 1
  for i, row in ipairs(rows) do
    if row.action then
      indices[#indices + 1] = i
      if row.id == self.state.focus_id then cur_pos = #indices end
    end
  end
  if #indices == 0 then return end
  local next_pos = math.max(1, math.min(#indices, cur_pos + delta))
  local row_idx = indices[next_pos]
  self.state.focus_id = rows[row_idx].id
  local avail = math.max(1, (self.cache.height or 24) - 1)
  local offset = self.cache.offset or 0
  if row_idx - 1 < offset then
    self.cache.offset = row_idx - 1
  elseif row_idx > offset + avail then
    self.cache.offset = row_idx - avail
  end
  self:redraw()
end

local function row_section(row)
  local id = row.id or ""
  if id == "editor" or id == "terminal" or id:match("^open%-choice:") then return "top"
  elseif id == "group:pr" or id:match("^pr:") then return "pr"
  elseif id == "group:git" or id == "changes" or id == "commit" then return "git"
  elseif id == "group:history" or id:match("^history:") then return "history"
  elseif id == "group:agents" or id:match("^agent:") or id:match("^subagent:") then return "agents"
  elseif id == "group:scripts" or id:match("^script:") or id == "add-script" then return "scripts"
  elseif id == "group:servers" or id:match("^server:") then return "servers"
  elseif id == "group:views" or id:match("^view:") then return "views"
  elseif id:match("^running:") or id:match("^script%-pane:") or id:match("^agent%-task:") then return "running"
  end
  return nil
end

local function jump_section_step(self, delta)
  local rows = ensure_rows(self)
  local stops, seen = {}, {}
  for i, row in ipairs(rows) do
    if row.action then
      local sec = row_section(row)
      if sec and not seen[sec] then
        seen[sec] = true
        stops[#stops + 1] = i
      end
    end
  end
  if #stops == 0 then return end
  local cur_idx = focus_index(self) or 0
  local target_idx
  if delta > 0 then
    for _, idx in ipairs(stops) do
      if idx > cur_idx then target_idx = idx; break end
    end
    target_idx = target_idx or stops[1]
  else
    for s = #stops, 1, -1 do
      if stops[s] < cur_idx then target_idx = stops[s]; break end
    end
    target_idx = target_idx or stops[#stops]
  end
  self.state.focus_id = rows[target_idx].id
  scroll_to_row(self, target_idx)
  self:redraw()
end

local function jump_to_shortcut(self, key)
  -- Expand collapsed section when jumping directly to it.
  local expand_map = { p = "pr", c = "git", h = "history", a = "agents", s = "scripts", v = "views" }
  local grp = expand_map[key]
  if grp and self.state.collapsed[grp] then
    self.state.collapsed[grp] = nil
    self.cache.dirty = true
  end
  local rows = ensure_rows(self)
  local cur_idx, cur_row = focus_index(self)
  local cur_id = cur_row and cur_row.id or ""

  local function find_first(pred, start_after)
    for i = (start_after or 0) + 1, #rows do
      local row = rows[i]
      if row.action and pred(row) then return i end
    end
    return nil
  end

  local idx
  if key == "e" then
    idx = find_first(function(r) return r.id == "editor" end)
  elseif key == "t" then
    idx = find_first(function(r) return r.id == "terminal" end)
  elseif key == "p" then
    if cur_id:match("^pr:") then
      idx = find_first(function(r) return r.id:match("^pr:") end, cur_idx)
    end
    idx = idx or find_first(function(r) return r.id:match("^pr:") end)
      or find_first(function(r) return r.id == "group:pr" end)
  elseif key == "c" then
    if cur_id == "changes" then
      idx = find_first(function(r) return r.id == "commit" end)
    end
    idx = idx or find_first(function(r) return r.id == "changes" or r.id == "commit" end)
      or find_first(function(r) return r.id == "group:git" end)
  elseif key == "h" then
    idx = find_first(function(r) return r.id:match("^history:") end)
      or find_first(function(r) return r.id == "group:history" end)
  elseif key == "a" then
    idx = find_first(function(r) return r.id:match("^agent:") or r.id:match("^subagent:") end)
      or find_first(function(r) return r.id == "group:agents" end)
  elseif key == "s" then
    if cur_row and row_section(cur_row) == "scripts" then
      if self.state.collapsed.servers then
        self.state.collapsed.servers = nil
        self.cache.dirty = true
        rows = ensure_rows(self)
      end
      idx = find_first(function(r) return r.id:match("^server:") end)
        or find_first(function(r) return r.id == "group:servers" end)
    end
    idx = idx or find_first(function(r) return r.id:match("^script:") or r.id == "add-script" end)
      or find_first(function(r) return r.id == "group:scripts" end)
      or find_first(function(r) return r.id:match("^server:") or r.id == "group:servers" end)
  elseif key == "v" then
    idx = find_first(function(r) return r.id:match("^view:") end)
      or find_first(function(r) return r.id == "group:views" end)
      or find_first(function(r) return r.id:match("^server:") or r.id == "group:servers" end)
  elseif key == "x" then
    idx = find_first(function(r)
      return r.id:match("^running:") or r.id:match("^script%-pane:") or r.id:match("^agent%-task:")
    end)
  end

  if idx then
    self.state.focus_id = rows[idx].id
    scroll_to_row(self, idx)
    self:redraw()
  end
end

local function emit_action(self, action)
  self.cache.notice = ""
  self.cache.notice_error = false
  self:emit("sidebar_action", { payload = rex.json.encode(action) })
end

local function copy_best(self)
  local snap = type(self.cache.snap) == "table" and self.cache.snap or {}
  local project = type(snap.project) == "table" and snap.project or {}
  local main = type(snap.main) == "table" and snap.main or {}
  local text, is_err = nil, false
  if self.cache.notice_error and type(self.cache.notice) == "string" and self.cache.notice ~= "" then
    text, is_err = self.cache.notice, true
  elseif type(project.error) == "string" and project.error ~= "" then
    text, is_err = clean(project.error, false), true
  else
    local _, row = focus_index(self)
    if row then
      if row.pr and type(row.pr.url) == "string" and row.pr.url ~= "" then
        text = row.pr.url
      elseif row.commit and type(row.commit.id) == "string" and row.commit.id ~= "" then
        text = row.commit.id
      elseif row.script and type(row.script.command) == "string" and row.script.command ~= "" then
        text = row.script.command
      elseif row.server and type(row.server.url) == "string" and row.server.url ~= "" then
        text = row.server.url
      elseif row.subagent then
        text = clean(row.subagent.command or row.subagent.activity or row.subagent.label or "", false)
      else
        text = clean(project.cwd or main.cwd or row.text, false)
      end
    end
  end
  if text and text ~= "" then
    local copied = false
    if type(self.copy) == "function" then
      copied = pcall(self.copy, self, text)
    end
    if copied then
      self.cache.notice = is_err and "Copied error to clipboard" or "Copied to clipboard"
      self.cache.notice_error = false
    else
      self.cache.notice = "Clipboard unavailable"
      self.cache.notice_error = true
    end
    self:redraw()
  end
end

rex.block_type({
  name = BLOCK_NAME,
  title = "Rex Sidebar",
  description = "Agent workspace sidebar rendered as a pure Lua custom block.",
  options = { root = "string" },
  events = {
    sidebar_action = { payload = "string" },
  },
  methods = {
    refresh = {
      description = "Reload view.json and redraw the sidebar immediately.",
      run = function(self)
        load_snapshot(self, true)
        self:redraw()
        return { ok = true }
      end,
    },
    state = {
      description = "Return current sidebar state for inspection.",
      run = function(self)
        local rows = ensure_rows(self)
        return {
          root = self.options and self.options.root or "",
          focus = self.state.focus_id or "",
          collapsed = self.state.collapsed or {},
          rowCount = #rows,
        }
      end,
    },
    toggle_group = {
      description = "Fold or unfold a sidebar section.",
      run = function(self, args)
        local id = type(args) == "table" and args.id
        if type(id) ~= "string" or id == "" then return { ok = false } end
        self.state.collapsed[id] = not self.state.collapsed[id] or nil
        self.cache.dirty = true
        self:redraw()
        return { ok = true, collapsed = self.state.collapsed[id] == true }
      end,
    },
  },
  create = function(self)
    if type(self.state.collapsed) ~= "table" then self.state.collapsed = {} end
    if self.state.collapsed_defaults_v1 ~= true then
      self.state.collapsed.history = true
      self.state.collapsed_defaults_v1 = true
    end
    self.cache.offset = 0
    self.cache.dirty = true
    self.cache.notice = ""
    self.cache.notice_error = false
    self.cache.ever_open = false
    load_snapshot(self, true, true)
    self:every(0.5, function()
      if load_snapshot(self, false, false) then
        self:redraw()
      end
    end)
  end,
  key = function(self, ev)
    local k = type(ev) == "table" and tostring(ev.key or "") or ""
    if self.cache.commit_field then
      if k == "escape" or k == "esc" then
        self.cache.commit_field = nil
        self:redraw()
        return
      elseif k == "enter" or k == "return" then
        local msg = clean(self.cache.commit_field.text, true)
        self.cache.commit_field = nil
        if msg ~= "" then
          emit_action(self, { type = "commit", message = msg })
        else
          self.cache.notice = "Enter a commit message"
          self.cache.notice_error = true
        end
        self:redraw()
        return
      else
        self.cache.commit_field:key(ev)
        self:redraw()
        return
      end
    end

    if self.cache.pending_script then
      local pending = self.cache.pending_script
      if k == "escape" or k == "esc" then
        self.cache.pending_script = nil
        self.cache.dirty = true
        self:redraw()
        return
      elseif k == "enter" or k == "return" then
        self.cache.pending_script = nil
        self.cache.dirty = true
        emit_action(self, { type = pending.interactive == true and "run-script-terminal" or "run-script", id = pending.id })
        self:redraw()
        return
      elseif k == "t" then
        self.cache.pending_script = nil
        self.cache.dirty = true
        emit_action(self, { type = "run-script-terminal", id = pending.id })
        self:redraw()
        return
      elseif k == "b" then
        self.cache.pending_script = nil
        self.cache.dirty = true
        emit_action(self, { type = "run-script", id = pending.id })
        self:redraw()
        return
      end
      return
    end

    if self.cache.show_help then
      if k == "?" or k == "escape" or k == "esc" or k == "q" or k == "enter" or k == "return" then
        self.cache.show_help = false
        self:redraw()
      end
      return
    end

    if k == "?" then
      self.cache.show_help = true
      self:redraw()
      return
    elseif k == "q" or k == "ctrl+c" or k == "ctrl+d" then
      emit_action(self, { type = "hide" })
      return
    elseif k == "escape" or k == "esc" then
      if self.cache.open_menu then
        self.cache.open_menu = false
        self.state.focus_id = "editor"
        self.cache.dirty = true
        self:redraw()
      end
      return
    elseif k == "," then
      emit_action(self, { type = "open-settings" })
      return
    elseif k == "o" then
      self.cache.open_menu = not self.cache.open_menu
      self.cache.dirty = true
      if not self.cache.open_menu then self.state.focus_id = "editor" end
      self:redraw()
      return
    elseif k == "d" then
      local _, row = focus_index(self)
      if row and row.action and row.action.type == "open-editor-choice" and row.action.id then
        self.cache.open_menu = false
        self.state.focus_id = "editor"
        self.cache.dirty = true
        emit_action(self, { type = "set-editor", id = row.action.id })
        self:redraw()
      end
      return
    elseif k == "j" or k == "down" then
      move_focus(self, 1)
    elseif k == "k" or k == "up" then
      move_focus(self, -1)
    elseif k == "tab" or k == "]" then
      jump_section_step(self, 1)
    elseif k == "shift+tab" or k == "backtab" or k == "[" then
      jump_section_step(self, -1)
    elseif k == "e" or k == "t" or k == "p" or k == "c" or k == "h" or k == "a" or k == "s" or k == "v" or k == "x" then
      jump_to_shortcut(self, k)
    elseif k == "pageup" then
      move_focus(self, -math.max(1, (self.cache.height or 24) - 2))
    elseif k == "pagedown" then
      move_focus(self, math.max(1, (self.cache.height or 24) - 2))
    elseif k == "home" or k == "g" then
      move_focus(self, -10000)
    elseif k == "end" or k == "G" then
      move_focus(self, 10000)
    elseif k == "y" or k == "Y" then
      copy_best(self)
    elseif k == "r" then
      local _, row = focus_index(self)
      if row and row.action and row.action.type == "open-pr" then
        self.cache.notice = "Refreshing PR…"
        self.cache.notice_error = false
        emit_action(self, { type = "refresh-pr" })
        self:redraw()
      else
        load_snapshot(self, true)
        self:redraw()
      end
    elseif k == "left" or k == "right" then
      local _, row = focus_index(self)
      if row and row.group then
        self.state.collapsed[row.group] = (k == "left") or nil
        self.cache.dirty = true
        self:redraw()
      elseif row and row.id == "editor" and row.has_picker then
        self.cache.open_menu = (k == "right")
        self.cache.dirty = true
        self:redraw()
      end
    elseif k == "enter" or k == "return" or k == " " or k == "space" then
      local _, row = focus_index(self)
      if not row or not row.action then return end
      if row.action.type == "toggle" and row.action.id then
        self.state.collapsed[row.action.id] = not self.state.collapsed[row.action.id] or nil
        self.cache.dirty = true
        self:redraw()
      elseif row.action.type == "toggle-open-menu" then
        self.cache.open_menu = not self.cache.open_menu
        self.cache.dirty = true
        self:redraw()
      elseif row.action.type == "open-editor-choice" and row.action.id then
        self.cache.open_menu = false
        self.state.focus_id = "editor"
        self.cache.dirty = true
        emit_action(self, { type = "open-editor", id = row.action.id })
        self:redraw()
      elseif row.action.type == "diagnostics" then
        self.cache.notice = "Use rex-omp to include eval agents"
        self.cache.notice_error = true
        self:redraw()
      elseif (row.action.type == "run-script" or row.action.type == "run-script-terminal") and row.script then
        self.cache.pending_script = row.script
        self.cache.offset = 0
        self.cache.dirty = true
        self:redraw()
      elseif row.action.type == "commit" then
        if type(rex.tui) == "table" and type(rex.tui.field) == "function" then
          self.cache.commit_field = rex.tui.field({ placeholder = "Commit message…" })
          self:redraw()
        else
          emit_action(self, row.action)
        end
      else
        emit_action(self, row.action)
      end
    end
  end,
  draw = function(self, frame)
    frame:fill()
    local w = math.max(1, frame.width)
    local h = math.max(1, frame.height)
    self.cache.height = h
    if self.cache.show_help then
      local help_lines = {
        { "▌ Keyboard shortcuts", "project" },
        { "", "text" },
        { "Tab / ]     Next section", "text" },
        { "S-Tab / [   Prev section", "text" },
        { "e / t       Editor / Terminal", "text" },
        { "p           Pull requests", "text" },
        { "c           Changes / Commit", "text" },
        { "h           History", "text" },
        { "a           Subagents", "text" },
        { "s           Scripts / Servers", "text" },
        { "v           Views", "text" },
        { "x           Running tasks", "text" },
        { "", "text" },
        { "← / →       Fold / Unfold", "muted" },
        { "r / y / ,   Refresh / Copy / Settings", "muted" },
        { "g / G       Top / Bottom", "muted" },
      }
      local avail_h = math.max(0, h - 1)
      for i = 1, math.min(avail_h, #help_lines) do
        local item = help_lines[i]
        local st = STYLES[item[2]] or STYLES.text
        frame:print(1, i, st(clip(item[1], w)))
      end
      if h >= 1 then
        frame:print(1, h, STYLES.muted(clip("Press ? or Esc to close", w)))
      end
      return
    end
    local has_input = self.cache.commit_field ~= nil
    local footer_rows = h > (has_input and 1 or 0) and 1 or 0
    local avail = math.max(0, h - footer_rows - (has_input and 1 or 0))
    local rows = ensure_rows(self, w)
    local max_offset = math.max(0, #rows - avail)
    local offset = math.min(self.cache.offset or 0, max_offset)
    self.cache.offset = offset

    for i = 1, avail do
      local row = rows[offset + i]
      if not row then break end
      local focused = row.action ~= nil and row.id == self.state.focus_id and not has_input
      local marker = ""
      if row.action then
        if row.group then
          marker = self.state.collapsed[row.group] and "▸ " or "▾ "
        elseif focused then
          marker = "› "
        else
          marker = "  "
        end
      end
      local label = marker .. row.text
      local style = focused and STYLES.selected or (STYLES[row.role] or STYLES.text)
      local detail = row.detail
      if detail and detail ~= "" and w >= 12 then
        local dw = text_width(detail)
        if dw + 4 < w then
          local budget = w - dw - 2
          local left = clip(label, budget)
          local pad_len = math.max(1, w - text_width(left) - dw)
          if focused then
            frame:print(1, i, style(left .. string.rep(" ", pad_len) .. detail))
          else
            local dstyle = STYLES[row.detail_role or "muted"] or STYLES.muted
            frame:print(1, i, style(left), string.rep(" ", pad_len), dstyle(detail))
          end
        else
          frame:print(1, i, style(clip(label, w)))
        end
      else
        local out = clip(label, w)
        if focused then
          local pad_len = math.max(0, w - text_width(out))
          frame:print(1, i, style(out .. string.rep(" ", pad_len)))
        else
          frame:print(1, i, style(out))
        end
      end
    end

    if footer_rows > 0 then
      local fy = avail + 1
      local footer = self.cache.notice or ""
      local fstyle = self.cache.notice_error and STYLES.error or STYLES.muted
      if self.cache.notice_error and footer ~= "" then footer = "! " .. footer end
      if self.cache.pending_script then
        fstyle = STYLES.accent
        if self.cache.pending_script.interactive == true then
          footer = w >= 28 and "↵ Pane   b Background   Esc" or "↵ Pane  b Bg  Esc"
        else
          footer = w >= 30 and "↵ Run   t In pane   Esc Cancel" or "↵ Run  t Pane  Esc"
        end
      elseif footer == "" then
        local _, focused_row = focus_index(self)
        if focused_row and focused_row.action then
          local kind = focused_row.action.type
          if kind == "open-editor-choice" then
            footer = w >= 31 and "↵ Open  d Set default  Esc Close" or "↵ Open  d Default"
          elseif kind == "open-editor" and focused_row.has_picker and not self.cache.open_menu then
            footer = w >= 20 and "↵ Open  → Other apps" or "↵ Open  → Apps"
          elseif kind == "open-pr" and focused_row.pr then
            local pt = clean(focused_row.pr.title, true)
            footer = pt ~= "" and pt or "↵ PR details  r Refresh"
          elseif kind == "open-agent-task" and focused_row.subagent then
            local act = clean(focused_row.subagent.activity, true)
            local mdl = clean(focused_row.subagent.model, true)
            footer = act ~= "" and act or mdl
          elseif (kind == "run-script" or kind == "run-script-terminal") and focused_row.script then
            footer = clean(focused_row.script.command, true)
          end
        end
        if footer == "" then
          footer = w >= 28 and "↑↓ Move  ↵ Open  y Copy  q Hide" or "↑↓ ↵ y q"
        end
      end
      local settings_hint = (not self.cache.pending_script and w >= 24) and ", Settings" or ""
      if settings_hint ~= "" and w > text_width(settings_hint) + 4 then
        local left_budget = w - text_width(settings_hint) - 1
        local left = clip(footer, left_budget)
        local pad_len = math.max(1, w - text_width(left) - text_width(settings_hint))
        frame:print(1, fy, fstyle(left), string.rep(" ", pad_len), STYLES.muted(settings_hint))
      else
        frame:print(1, fy, fstyle(clip(footer, w)))
      end
    end

    if has_input and h >= 2 then
      frame:print(1, h, STYLES.accent("Commit › "))
      frame:field(10, h, math.max(1, w - 9), self.cache.commit_field)
    end
  end,
})
