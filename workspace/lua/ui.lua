-- Rex layout helpers and safe terminal labels.
local dir = debug.getinfo(1, "S").source:match("^@?(.*/)") or "./"
local unicode = dofile(dir .. "unicode.lua")
local M = {}

-- Select only the app that owns the source pane; never activate the OS app or
-- broadcast to every attached client. A refusal is returned to the caller.
function M.anchor_owner(window, anchor)
    for _, layer in ipairs(window.layers or {}) do
        for _, block in ipairs(layer.blocks or {}) do
            if block.block_id == anchor then return block.owner end
        end
    end
end

local function contains_block(node, id)
    if type(node) ~= "table" then return false end
    local split = node.split
    return node.block_id == id or (split and
        (contains_block(split.before, id) or contains_block(split.after, id)))
end

local function split_between(node, anchor, pane, direction)
    local split = type(node) == "table" and node.split
    if not split then return nil end
    if split.direction == direction and contains_block(split.before, anchor)
            and contains_block(split.after, pane) then return split end
    return split_between(split.before, anchor, pane, direction) or split_between(split.after, anchor, pane, direction)
end

-- The app can restore its default equal split even when pane ownership has
-- not changed. Match only the managed border, not other splits or manual widths.
function M.split_is_equal(view, anchor, pane, direction)
    for _, window in ipairs(view.windows or {}) do
        for _, layer in ipairs(window.layers or {}) do
            local split = split_between(layer.layout, anchor, pane, direction)
            -- A pixel-aligned divider can report slightly less or more than 0.5.
            if split then return type(split.ratio) == "number" and math.abs(split.ratio - 0.5) < 0.01 end
        end
    end
    return false
end

function M.is_right_of(layout, anchor, pane)
    return split_between(layout, anchor, pane, "horizontal") ~= nil
end

function M.is_below(layout, anchor, pane)
    return split_between(layout, anchor, pane, "vertical") ~= nil
end

function M.select_window(api, session, owner, window, block)
    if not owner then return true end
    local client, err = api.call("client.inspect", {client_id = owner})
    if not client then return nil, err or "The source app is unavailable" end
    if not (client.client and client.client.info and client.client.info.kind == "app") then return true end
    local result, switch_err = api.call("client.perform", {client_id = owner, action = "session.select",
        session_id = session, block_id = block, timeout_ms = 1500,
        args = {session_id = session, window_id = window}})
    if switch_err then return nil, switch_err end
    return result or true
end

-- Batch concatenation to stay within Rex's Lua value stack.
function M.concat(parts, first, last)
    first, last = first or 1, last or #parts
    if last - first < 256 then return table.concat(parts, "", first, last) end
    local chunks = {}
    for at = first, last, 256 do
        chunks[#chunks + 1] = table.concat(parts, "", at, math.min(at + 255, last))
    end
    return M.concat(chunks)
end

function M.sanitize(value, single)
    if type(value) ~= "string" then return "" end
    local out, at = {}, 1
    while at <= #value do
        local n, size, char = unicode.next(value, at, true)
        if n == 10 or n == 9 or n == 0x2028 or n == 0x2029 then
            out[#out + 1] = single and " " or n == 9 and "    " or "\n"
        elseif n < 32 or n >= 127 and n <= 159 or n >= 0x202a and n <= 0x202e
            or n >= 0x2060 and n <= 0x206f or n == 0x061c or n == 0x200e or n == 0x200f
            or n == 0xfeff or n == 0x00ad or n == 0x200b then
            out[#out + 1] = string.format(n < 256 and "\\x%02x" or "\\u%04x", n)
        else out[#out + 1] = char end
        at = at + size
    end
    return M.concat(out)
end
function M.clip(text, width)
    local out, used, at = {}, 0, 1
    while at <= #text do
        local n, size, char = unicode.next(text, at, true)
        local cells = unicode.width(n)
        if used + cells > math.max(0, width) then break end
        out[#out + 1], used, at = char, used + cells, at + size
    end
    return M.concat(out)
end
return M
