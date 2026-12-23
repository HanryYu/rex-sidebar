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

    local function request(ctx, action)
        if not ctx.session_id or not ctx.block_id then
            error("Focus an agent conversation pane first.", 0)
        end
        if ctx.server ~= nil then
            return forward_remote(ctx, "rex_sidebar_" .. action)
        end
        local function send_request()
            return rex.exec(command(
                "request", "--module", module, "--state-dir", state_dir,
                "--session", ctx.session_id, "--anchor", ctx.block_id, "--view", "panel"
            ), {stdin = rex.json.encode({type = action}), timeout = 4})
        end
        local result, err = send_request()
        if not result or not result.ok then
            local message = failure(result, err)
            if action ~= "hide" and is_dead_watcher_error(message) then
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
                if action ~= "hide" and message:match("^%s*(.-)%s*$") ==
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
        return {action = action}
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
