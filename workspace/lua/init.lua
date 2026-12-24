-- Loaded by the installer-managed dofile block in the user's Rex init.lua.
-- Events and layout belong to watcher.lua, never to config-load callbacks.
return function(options)
    options = options or {}
    local filename = debug.getinfo(1, "S").source:gsub("^@", "")
    local module = options.module or filename:match("^(.*)/lua/init%.lua$")
    if not module or module:sub(1, 1) ~= "/" then
        error("Rex Sidebar requires an absolute module path", 0)
    end
    local python = options.python or "/usr/bin/python3"
    local rex_binary = options.rex or os.getenv("REX_WORKSPACE_REX") or "rex"
    local prefix = module:match("^(.*)/[^/]+$")
    local scan_dir = options.scan_dir or (prefix .. "/sources")
    local state_dir = options.state_dir or (prefix .. "/state")
    for name, value in pairs({python = python, scan_dir = scan_dir, state_dir = state_dir}) do
        if type(value) ~= "string" or value:sub(1, 1) ~= "/" or value:find("\0", 1, true) then
            error("Rex Sidebar requires an absolute " .. name .. " path", 0)
        end
    end
    local worker = module .. "/worker.py"
    local function command_for(script, ...)
        local argv = {"/usr/bin/env", "REX_WORKSPACE_STATE_DIR=" .. state_dir,
            "REX_WORKSPACE_SCAN_DIR=" .. scan_dir, "REX_WORKSPACE_REX=" .. rex_binary,
            "PYTHONDONTWRITEBYTECODE=1", python, "-B", script}
        for _, arg in ipairs({...}) do argv[#argv + 1] = arg end
        return argv
    end
    local function command(...) return command_for(worker, ...) end

    local function failure(result, err)
        if result and type(result.stderr) == "string" and result.stderr:match("%S") then
            return result.stderr
        end
        return err or "Workspace request failed"
    end

    local function is_dead_watcher_error(message)
        if type(message) ~= "string" then return false end
        return message:find("No such file or directory", 1, true) ~= nil
            or message:find("Connection refused", 1, true) ~= nil
            or message:find("control socket closed", 1, true) ~= nil
    end

    local function clean_remote_error(err, server, action_name)
        local raw = tostring(err or "Remote sidebar request failed")
        if raw:find("code=not_found", 1, true) and raw:find(action_name, 1, true) then
            return "Rex Sidebar is not installed on remote host " .. tostring(server) .. "."
        end
        local cleaned = raw:gsub('^stream response "[^"]+" failed:%s*', "")
        cleaned = cleaned:gsub("%s*%(status=%d+[^)]*%)$", "")
        return cleaned ~= "" and cleaned or raw
    end

    local function forward_remote(ctx, action_name)
        local res, err = rex.call("client.action", {
            action = action_name,
            session_id = ctx.session_id,
            block_id = ctx.block_id,
        })
        if not res and type(err) == "string" and err:find("code=conflict", 1, true) then
            pcall(rex.call, "session.attach", {session_id = ctx.session_id})
            res, err = rex.call("client.action", {
                action = action_name,
                session_id = ctx.session_id,
                block_id = ctx.block_id,
            })
        end
        if not res then
            error(clean_remote_error(err, ctx.server, action_name), 0)
        end
        return type(res) == "table" and res.result or {action = action_name}
    end

    local function has_ui_pick()
        return type(rex.ui) == "table" and type(rex.ui.pick) == "function"
    end

    local function has_ui_input()
        return type(rex.ui) == "table" and type(rex.ui.input) == "function"
    end

    local function json_array(list)
        if type(rex.json) == "table" and type(rex.json.array) == "function" then
            return rex.json.array(list)
        end
        return list
    end

    local function exec_json(argv, opts)
        local result, err = rex.exec(argv, opts or {timeout = 5})
        if not result or not result.ok then
            error(failure(result, err), 0)
        end
        local ok, data = pcall(rex.json.decode, result.stdout or "")
        if not ok or type(data) ~= "table" then
            error("Invalid JSON response from Rex Sidebar worker.", 0)
        end
        return data
    end

    local function send_panel_payload(ctx, payload, allow_enroll)
        local function send_request()
            return rex.exec(command(
                "request", "--module", module, "--state-dir", state_dir,
                "--session", ctx.session_id, "--anchor", ctx.block_id, "--view", "panel"
            ), {stdin = rex.json.encode(payload), timeout = 4})
        end
        local result, err = send_request()
        if not result or not result.ok then
            local message = failure(result, err)
            if payload.type ~= "hide" and is_dead_watcher_error(message) then
                rex.exec(command(
                    "start", "--module", module, "--rex", rex_binary, "--python", python,
                    "--state-dir", state_dir, "--scan-dir", scan_dir
                ), {timeout = 12})
                result, err = send_request()
                if not result or not result.ok then
                    message = failure(result, err)
                end
            end
            if not result or not result.ok then
                if allow_enroll and payload.type ~= "hide" and message:match("^%s*(.-)%s*$") ==
                        "no unique workspace matches this session/block" then
                    result, err = rex.exec(command_for(module .. "/enroll.py",
                        "--module", module, "--rex", rex_binary, "--state-dir", state_dir,
                        "--scan-dir", scan_dir, "--session", ctx.session_id, "--anchor", ctx.block_id
                    ), {timeout = 25})
                    if not result or not result.ok then error(failure(result, err), 0) end
                else
                    error(message, 0)
                end
            end
        end
    end

    local function request(ctx, action)
        if not ctx.session_id or not ctx.block_id then
            error("Focus an agent conversation pane first.", 0)
        end
        if ctx.server ~= nil then
            return forward_remote(ctx, "rex_sidebar_" .. action)
        end
        send_panel_payload(ctx, {type = action}, true)
        return {action = action}
    end

    local function inspect_pane(ctx)
        return exec_json(command(
            "inspect", "--module", module, "--state-dir", state_dir, "--scan-dir", scan_dir,
            "--session", ctx.session_id, "--anchor", ctx.block_id
        ), {timeout = 5})
    end

    local function open_tui_settings(ctx)
        local target, err = rex.call("session.describe_block", {session_id = ctx.session_id, block_id = ctx.block_id})
        if not target then error(err or "Could not find the current pane.", 0) end
        local window = target.block and target.block.window_id
        if not window then error("Focus a pane in a Rex tab first.", 0) end
        local created, failure_message = rex.call("session.new_layer", {
            session_id = ctx.session_id, window_id = window, bounds = {0.19, 0.08, 0.62, 0.84}, focus = true,
            layout = rex.layout.block {flavor = "com.superlogical.terminal.shell", label = "Sidebar Settings",
                options = {shell = "none", exit = {on_completion = true, quick_exit_threshold_ms = 0},
                    command = command("settings", "--module", module, "--state-dir", state_dir)}},
        })
        if not created then error(failure_message or "Could not open Sidebar Settings.", 0) end
        return created
    end

    local AGENT_META = {
        claude = {title = "Claude Code", subtitle = "Anthropic Claude CLI"},
        codex = {title = "Codex", subtitle = "OpenAI Codex CLI"},
        opencode = {title = "OpenCode", subtitle = "OpenCode CLI"},
        pi = {title = "Pi", subtitle = "Pi coding agent"},
        omp = {title = "oh-my-pi", subtitle = "Native OMP agent"},
        agy = {title = "Antigravity", subtitle = "Antigravity CLI (agy)"},
    }

    local ENTRY_META = {
        editor = {title = "Open in Editor", subtitle = "Quick launch button for default editor"},
        terminal = {title = "Terminal", subtitle = "Split project terminal pane"},
        changes = {title = "Git Changes", subtitle = "Changed file count and diff preview"},
        commit = {title = "Commit Staged", subtitle = "Commit staged Git changes"},
        history = {title = "History", subtitle = "Recent commits and their patches"},
        pr = {title = "Pull Requests", subtitle = "GitHub PR status, checks, and comments"},
        subagents = {title = "Subagents", subtitle = "Active and recent subagent runs"},
        scripts = {title = "Project Scripts", subtitle = "Curated project commands"},
        servers = {title = "Servers & Views", subtitle = "Detected local dev servers and companions"},
        tasks = {title = "Running Tasks", subtitle = "Running scripts, panes, and agent tasks"},
    }

    local function to_set(list)
        local set = {}
        if type(list) == "table" then
            for _, v in ipairs(list) do set[v] = true end
        end
        return set
    end

    local function is_ui_cancel(why)
        if why == nil then return true end
        local lower = tostring(why):lower()
        return lower == "cancelled" or lower == "canceled" or lower == "escape" or lower == "dismissed" or lower == "timeout"
    end

    local function run_native_settings(ctx)
        local data = exec_json(command("prefs", "--module", module, "--state-dir", state_dir), {timeout = 5})
        local prefs = type(data.preferences) == "table" and data.preferences or {}
        local editors = type(data.editors) == "table" and data.editors or {}
        local editor_labels = type(data.editorLabels) == "table" and data.editorLabels or {}
        local agents = type(data.agents) == "table" and data.agents or {"claude", "codex", "opencode", "pi", "omp", "agy"}
        local entries = type(data.entries) == "table" and data.entries or {"editor", "terminal", "changes", "commit", "history", "pr", "subagents", "scripts", "servers", "tasks"}
        local current_editor = prefs.editor or "auto"
        local history_limit = prefs.historyLimit or "30"
        local auto_set = to_set(prefs.autoShow)
        local entry_set = to_set(prefs.entries)
        local auto_count, entry_count = 0, 0
        for _, a in ipairs(agents) do if auto_set[a] then auto_count = auto_count + 1 end end
        for _, e in ipairs(entries) do if entry_set[e] then entry_count = entry_count + 1 end end

        local ok_inspect, info = pcall(inspect_pane, ctx)
        if not ok_inspect or type(info) ~= "table" then info = nil end

        local menu = {
            {
                id = "editor",
                title = "Default editor",
                subtitle = editor_labels[current_editor] or current_editor,
            },
            {
                id = "autoShow",
                title = "Auto-show for agents",
                subtitle = string.format("%d of %d enabled", auto_count, #agents),
            },
            {
                id = "entries",
                title = "Visible sections",
                subtitle = string.format("%d of %d visible", entry_count, #entries),
            },
            {
                id = "historyLimit",
                title = "History length",
                subtitle = history_limit .. " commits",
            },
        }
        if info and info.found then
            menu[#menu + 1] = {
                id = "width",
                title = "Sidebar width",
                subtitle = tostring(info.width or 20) .. "% (this pane)",
            }
        end
        menu[#menu + 1] = {
            id = "tui",
            title = "Open classic TUI settings",
            subtitle = "Floating terminal overlay",
        }

        local ok_pick, section, why = pcall(rex.ui.pick, {
            title = "Sidebar Settings",
            items = menu,
        })
        if not ok_pick then
            return open_tui_settings(ctx)
        end
        if not section then
            if is_ui_cancel(why) then return {cancelled = true} end
            return open_tui_settings(ctx)
        end

        if section == "tui" then
            return open_tui_settings(ctx)
        elseif section == "editor" then
            local items = {
                {
                    id = "auto",
                    title = "Automatic",
                    subtitle = "First installed editor",
                    detail = current_editor == "auto" and "current" or nil,
                },
            }
            for _, ed in ipairs(editors) do
                if type(ed) == "table" and type(ed.id) == "string" then
                    items[#items + 1] = {
                        id = ed.id,
                        title = ed.label or ed.id,
                        subtitle = ed.category or "editor",
                        detail = current_editor == ed.id and "current" or nil,
                    }
                end
            end
            local chosen = rex.ui.pick({title = "Default editor", items = items})
            if not chosen then return {cancelled = true} end
            exec_json(command("prefs", "--module", module, "--state-dir", state_dir, "--set"), {
                stdin = rex.json.encode({type = "set-editor", id = chosen}),
                timeout = 5,
            })
            return {action = "set-editor", id = chosen}
        elseif section == "autoShow" then
            local items = {}
            for _, id in ipairs(agents) do
                local meta = AGENT_META[id] or {title = id, subtitle = ""}
                items[#items + 1] = {
                    id = id,
                    title = meta.title,
                    subtitle = meta.subtitle,
                    selected = auto_set[id] == true,
                }
            end
            local chosen = rex.ui.pick({
                title = "Auto-show sidebar for agents",
                multiple = true,
                items = items,
            })
            if type(chosen) ~= "table" then return {cancelled = true} end
            exec_json(command("prefs", "--module", module, "--state-dir", state_dir, "--set"), {
                stdin = rex.json.encode({type = "set-auto", ids = json_array(chosen)}),
                timeout = 5,
            })
            return {action = "set-auto", ids = chosen}
        elseif section == "entries" then
            local items = {}
            for _, id in ipairs(entries) do
                local meta = ENTRY_META[id] or {title = id, subtitle = ""}
                items[#items + 1] = {
                    id = id,
                    title = meta.title,
                    subtitle = meta.subtitle,
                    selected = entry_set[id] == true,
                }
            end
            local chosen = rex.ui.pick({
                title = "Sidebar sections",
                multiple = true,
                items = items,
            })
            if type(chosen) ~= "table" then return {cancelled = true} end
            exec_json(command("prefs", "--module", module, "--state-dir", state_dir, "--set"), {
                stdin = rex.json.encode({type = "set-entries", ids = json_array(chosen)}),
                timeout = 5,
            })
            return {action = "set-entries", ids = chosen}
        elseif section == "historyLimit" then
            local items = {}
            for _, limit in ipairs({"15", "30", "60", "100"}) do
                items[#items + 1] = {
                    id = limit,
                    title = limit .. " commits",
                    detail = history_limit == limit and "current" or nil,
                }
            end
            local chosen = rex.ui.pick({title = "History length", items = items})
            if not chosen then return {cancelled = true} end
            exec_json(command("prefs", "--module", module, "--state-dir", state_dir, "--set"), {
                stdin = rex.json.encode({type = "set-history-limit", id = chosen}),
                timeout = 5,
            })
            return {action = "set-history-limit", id = chosen}
        elseif section == "width" then
            local current_width = info and tonumber(info.width) or 20
            local items = {}
            for _, pct in ipairs({15, 18, 20, 22, 25, 28, 30, 35}) do
                items[#items + 1] = {
                    id = tostring(pct),
                    title = tostring(pct) .. "%",
                    detail = current_width == pct and "current" or nil,
                }
            end
            local chosen = rex.ui.pick({
                title = "Sidebar width (15–35%)",
                items = items,
                other = true,
            })
            if not chosen then return {cancelled = true} end
            local parsed = tonumber(tostring(chosen):match("(%d+)"))
            if not parsed or parsed % 1 ~= 0 or parsed < 15 or parsed > 35 then
                error("Sidebar width must be an integer from 15 to 35.", 0)
            end
            send_panel_payload(ctx, {type = "set-width", width = parsed}, false)
            return {action = "set-width", width = parsed}
        end
        return {cancelled = true}
    end

    for _, action in ipairs({ "toggle", "show", "hide" }) do
        local verb = action:sub(1, 1):upper() .. action:sub(2)
        rex.action({
            name = "rex_sidebar_" .. action,
            title = verb .. " Sidebar",
            category = "Sidebar",
            run = function(ctx) return request(ctx, action) end,
        })
    end

    rex.action({
        name = "rex_sidebar_settings",
        title = "Sidebar Settings",
        category = "Sidebar",
        run = function(ctx)
            if not ctx.session_id or not ctx.block_id then error("Focus a Rex pane first.", 0) end
            if ctx.server ~= nil then
                return forward_remote(ctx, "rex_sidebar_settings")
            end
            if has_ui_pick() then
                return run_native_settings(ctx)
            end
            return open_tui_settings(ctx)
        end,
    })

    rex.action({
        name = "rex_sidebar_run_script",
        title = "Sidebar: Run Script…",
        category = "Sidebar",
        run = function(ctx)
            if not ctx.session_id or not ctx.block_id then
                error("Focus an agent conversation pane first.", 0)
            end
            if ctx.server ~= nil then
                return forward_remote(ctx, "rex_sidebar_run_script")
            end
            if not has_ui_pick() then
                error("Sidebar: Run Script requires Rex UI picker support.", 0)
            end
            local info = inspect_pane(ctx)
            if not info.found then
                error("No active Rex Sidebar workspace for this pane. Run Show Sidebar first.", 0)
            end
            local scripts = type(info.scripts) == "table" and info.scripts or {}
            if #scripts == 0 then
                error("No project scripts configured for this workspace.", 0)
            end
            local by_id, items = {}, {}
            for _, sc in ipairs(scripts) do
                if type(sc) == "table" and type(sc.id) == "string" then
                    by_id[sc.id] = sc
                    local detail = (type(sc.state) == "string" and sc.state ~= "" and sc.state)
                        or (sc.interactive == true and "tty" or "bg")
                    items[#items + 1] = {
                        id = sc.id,
                        title = sc.label or sc.id,
                        subtitle = sc.command or "",
                        detail = detail,
                    }
                end
            end
            if #items == 0 then
                error("No project scripts configured for this workspace.", 0)
            end
            local chosen = rex.ui.pick({title = "Run project script", items = items})
            if not chosen then return {cancelled = true} end
            local sc = by_id[chosen]
            local kind = (sc and sc.interactive == true) and "run-script-terminal" or "run-script"
            send_panel_payload(ctx, {type = kind, id = chosen, allowHidden = true}, false)
            return {action = kind, id = chosen}
        end,
    })

    rex.action({
        name = "rex_sidebar_open_app",
        title = "Sidebar: Open in App…",
        category = "Sidebar",
        run = function(ctx)
            if not ctx.session_id or not ctx.block_id then
                error("Focus an agent conversation pane first.", 0)
            end
            if ctx.server ~= nil then
                return forward_remote(ctx, "rex_sidebar_open_app")
            end
            if not has_ui_pick() then
                error("Sidebar: Open in App requires Rex UI picker support.", 0)
            end
            local info = inspect_pane(ctx)
            if not info.found then
                error("No active Rex Sidebar workspace for this pane. Run Show Sidebar first.", 0)
            end
            local editors = type(info.editors) == "table" and info.editors or {}
            local current_id = type(info.editor) == "table" and info.editor.id or nil
            local items = {}
            for _, ed in ipairs(editors) do
                if type(ed) == "table" and type(ed.id) == "string" and ed.available ~= false then
                    items[#items + 1] = {
                        id = ed.id,
                        title = ed.label or ed.id,
                        subtitle = ed.category or "editor",
                        detail = current_id == ed.id and "default" or nil,
                    }
                end
            end
            if #items == 0 then
                error("No supported editors or apps detected on this host.", 0)
            end
            local chosen = rex.ui.pick({title = "Open workspace in app", items = items})
            if not chosen then return {cancelled = true} end
            send_panel_payload(ctx, {type = "open-editor", id = chosen, allowHidden = true}, false)
            return {action = "open-editor", id = chosen}
        end,
    })

    rex.action({
        name = "rex_sidebar_commit",
        title = "Sidebar: Commit Staged…",
        category = "Sidebar",
        run = function(ctx)
            if not ctx.session_id or not ctx.block_id then
                error("Focus an agent conversation pane first.", 0)
            end
            if ctx.server ~= nil then
                return forward_remote(ctx, "rex_sidebar_commit")
            end
            if not has_ui_input() then
                error("Sidebar: Commit Staged requires Rex UI input support.", 0)
            end
            local info = inspect_pane(ctx)
            if not info.found then
                error("No active Rex Sidebar workspace for this pane. Run Show Sidebar first.", 0)
            end
            if info.git ~= true then
                error("This workspace is not a Git repository.", 0)
            end
            local staged = tonumber(info.staged) or 0
            local title = staged > 0
                and string.format("Commit %d staged %s", staged, staged == 1 and "file" or "files")
                or "Commit staged changes"
            local msg = rex.ui.input({
                title = title,
                placeholder = "feat: summarize your change",
                confirm = "Commit",
            })
            if not msg then return {cancelled = true} end
            local trimmed = tostring(msg):gsub("^%s+", ""):gsub("%s+$", "")
            if trimmed == "" then
                error("Commit message cannot be empty.", 0)
            end
            send_panel_payload(ctx, {type = "commit", message = trimmed, allowHidden = true}, false)
            return {action = "commit", message = trimmed}
        end,
    })

    -- Rex Server 1.1+ pure Lua custom block plugin (gracefully skipped on Rex 1.0.x).
    if type(rex.plugin) == "table" or type(rex.plugin) == "function" then
        rex.plugin({ name = "com.hanryyu.rexsidebar", module = "rex_sidebar_block" })
    end

    -- The worker launches the all-session watcher under its singleton lock.
    -- A detached launcher survives the return from this configuration load.
    local handle, err = rex.exec.start(command(
        "start", "--module", module, "--rex", rex_binary, "--python", python,
        "--state-dir", state_dir, "--scan-dir", scan_dir
    ), {detach = true, stdout = false, stderr = false})
    if not handle then
        rex.log("warn", "Rex Sidebar could not start: " .. tostring(err))
    end
end
