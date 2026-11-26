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
    local function command(...)
        local argv = {"/usr/bin/env", "REX_WORKSPACE_STATE_DIR=" .. state_dir,
            "REX_WORKSPACE_SCAN_DIR=" .. scan_dir, "REX_WORKSPACE_REX=" .. rex_binary,
            "PYTHONDONTWRITEBYTECODE=1", python, "-B", worker}
        for _, arg in ipairs({...}) do argv[#argv + 1] = arg end
        return argv
    end

    local function request(ctx, action, provider, name)
        if not ctx.session_id or not ctx.block_id then
            error("Focus a " .. name .. " workspace pane first.", 0)
        end
        local result, err = rex.exec(command(
            "request", "--module", module, "--state-dir", state_dir,
            "--session", ctx.session_id, "--anchor", ctx.block_id, "--view", "panel", "--provider", provider
        ), {stdin = rex.json.encode({type = action}), timeout = 3})
        if not result or not result.ok then
            error(err or (result and result.stderr) or "Workspace request failed", 0)
        end
        return {action = action}
    end

    for _, agent in ipairs({ { "omp", "OMP" }, { "codex", "Codex" }, { "agy", "AGY" } }) do
        local provider, name = agent[1], agent[2]
        for _, action in ipairs({ "show", "hide" }) do
            local verb = action == "show" and "Show" or "Hide"
            rex.action({
                name = "rex_sidebar_" .. provider .. "_" .. action,
                title = verb .. " " .. name .. " Sidebar",
                category = name,
                run = function(ctx) return request(ctx, action, provider, name) end,
            })
        end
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
