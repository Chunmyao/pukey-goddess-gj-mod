-- Minimal pure-Lua JSON encoder/decoder (UTF-8 safe, zero external dependencies).
-- Supports metatables to distinguish empty JSON arrays vs empty JSON objects.

local json = {}

local ARRAY_MT = { __json_type = "array" }
local OBJECT_MT = { __json_type = "object" }

json.null = setmetatable({}, {
    __tostring = function() return "null" end,
})

function json.array(t)
    return setmetatable(t or {}, ARRAY_MT)
end

function json.object(t)
    return setmetatable(t or {}, OBJECT_MT)
end

local escape_map = {
    ['"']  = '\\"',
    ['\\'] = '\\\\',
    ['\b'] = '\\b',
    ['\f'] = '\\f',
    ['\n'] = '\\n',
    ['\r'] = '\\r',
    ['\t'] = '\\t',
}

local function escape_string(s)
    return '"' .. s:gsub('[%z\1-\31\\"]', function(c)
        return escape_map[c] or string.format('\\u%04x', c:byte())
    end) .. '"'
end

local function is_array(t)
    local mt = getmetatable(t)
    if mt == ARRAY_MT then return true end
    if mt == OBJECT_MT then return false end
    local max_idx = 0
    local count = 0
    for k, _ in pairs(t) do
        if type(k) ~= "number" or k <= 0 or math.floor(k) ~= k then
            return false
        end
        if k > max_idx then max_idx = k end
        count = count + 1
    end
    if count == 0 then return false end
    return max_idx == count
end

local function encode_value(v, seen, depth)
    if depth > 32 then
        return "null"
    end
    if v == nil or v == json.null then
        return "null"
    end
    local tv = type(v)
    if tv == "boolean" then
        return v and "true" or "false"
    elseif tv == "number" then
        if v ~= v or v == math.huge or v == -math.huge then
            return "null"
        end
        if math.floor(v) == v and math.abs(v) < 9007199254740992 then
            return string.format("%.0f", v)
        end
        return string.format("%.6g", v)
    elseif tv == "string" then
        return escape_string(v)
    elseif tv == "table" then
        if seen[v] then
            return "null"
        end
        seen[v] = true
        local out
        if is_array(v) then
            local parts = {}
            for i = 1, #v do
                parts[i] = encode_value(v[i], seen, depth + 1)
            end
            out = "[" .. table.concat(parts, ",") .. "]"
        else
            local parts = {}
            for k, val in pairs(v) do
                if type(k) == "string" then
                    parts[#parts + 1] = escape_string(k) .. ":" .. encode_value(val, seen, depth + 1)
                elseif type(k) == "number" then
                    parts[#parts + 1] = escape_string(tostring(k)) .. ":" .. encode_value(val, seen, depth + 1)
                end
            end
            out = "{" .. table.concat(parts, ",") .. "}"
        end
        seen[v] = nil
        return out
    else
        return escape_string(tostring(v))
    end
end

function json.encode(v)
    return encode_value(v, {}, 0)
end

-- Simple recursive-descent JSON decoder for cmd.json payloads.
local function skip_ws(str, i)
    local _, j = str:find("^[ \t\r\n]*", i)
    return (j or (i - 1)) + 1
end

local function utf8_from_codepoint(cp)
    if cp < 0x80 then
        return string.char(cp)
    elseif cp < 0x800 then
        return string.char(0xC0 + math.floor(cp / 0x40), 0x80 + (cp % 0x40))
    elseif cp < 0x10000 then
        return string.char(
            0xE0 + math.floor(cp / 0x1000),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    else
        return string.char(
            0xF0 + math.floor(cp / 0x40000),
            0x80 + (math.floor(cp / 0x1000) % 0x40),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    end
end

local parse_value

local function parse_string(str, i)
    i = i + 1 -- skip opening quote
    local buf = {}
    local len = #str
    while i <= len do
        local ch = str:sub(i, i)
        if ch == '"' then
            return table.concat(buf), i + 1
        elseif ch == '\\' then
            local nxt = str:sub(i + 1, i + 1)
            if nxt == '"' or nxt == '\\' or nxt == '/' then
                buf[#buf + 1] = nxt; i = i + 2
            elseif nxt == 'b' then buf[#buf + 1] = '\b'; i = i + 2
            elseif nxt == 'f' then buf[#buf + 1] = '\f'; i = i + 2
            elseif nxt == 'n' then buf[#buf + 1] = '\n'; i = i + 2
            elseif nxt == 'r' then buf[#buf + 1] = '\r'; i = i + 2
            elseif nxt == 't' then buf[#buf + 1] = '\t'; i = i + 2
            elseif nxt == 'u' then
                local hex = str:sub(i + 2, i + 5)
                local cp = tonumber(hex, 16)
                if not cp then error("invalid unicode escape at " .. i) end
                i = i + 6
                if cp >= 0xD800 and cp <= 0xDBFF and str:sub(i, i + 1) == '\\u' then
                    local low = tonumber(str:sub(i + 2, i + 5), 16)
                    if low and low >= 0xDC00 and low <= 0xDFFF then
                        cp = 0x10000 + (cp - 0xD800) * 0x400 + (low - 0xDC00)
                        i = i + 6
                    end
                end
                buf[#buf + 1] = utf8_from_codepoint(cp)
            else
                error("invalid escape \\" .. nxt .. " at " .. i)
            end
        else
            buf[#buf + 1] = ch
            i = i + 1
        end
    end
    error("unterminated string")
end

local function parse_number(str, i)
    local s, e = str:find("^-?%d+%.?%d*[eE]?[+-]?%d*", i)
    if not s then error("invalid number at " .. i) end
    local n = tonumber(str:sub(s, e))
    if not n then error("bad number at " .. i) end
    return n, e + 1
end

local function parse_array(str, i)
    i = skip_ws(str, i + 1)
    local arr = json.array()
    if str:sub(i, i) == ']' then return arr, i + 1 end
    while true do
        local val
        val, i = parse_value(str, i)
        arr[#arr + 1] = val
        i = skip_ws(str, i)
        local ch = str:sub(i, i)
        if ch == ']' then return arr, i + 1 end
        if ch ~= ',' then error("expected ',' or ']' at " .. i) end
        i = skip_ws(str, i + 1)
    end
end

local function parse_object(str, i)
    i = skip_ws(str, i + 1)
    local obj = json.object()
    if str:sub(i, i) == '}' then return obj, i + 1 end
    while true do
        if str:sub(i, i) ~= '"' then error("expected string key at " .. i) end
        local key
        key, i = parse_string(str, i)
        i = skip_ws(str, i)
        if str:sub(i, i) ~= ':' then error("expected ':' at " .. i) end
        i = skip_ws(str, i + 1)
        local val
        val, i = parse_value(str, i)
        obj[key] = val
        i = skip_ws(str, i)
        local ch = str:sub(i, i)
        if ch == '}' then return obj, i + 1 end
        if ch ~= ',' then error("expected ',' or '}' at " .. i) end
        i = skip_ws(str, i + 1)
    end
end

parse_value = function(str, i)
    i = skip_ws(str, i)
    local ch = str:sub(i, i)
    if ch == '"' then return parse_string(str, i)
    elseif ch == '{' then return parse_object(str, i)
    elseif ch == '[' then return parse_array(str, i)
    elseif ch == 't' and str:sub(i, i + 3) == 'true' then return true, i + 4
    elseif ch == 'f' and str:sub(i, i + 4) == 'false' then return false, i + 5
    elseif ch == 'n' and str:sub(i, i + 3) == 'null' then return json.null, i + 4
    elseif ch == '-' or (ch >= '0' and ch <= '9') then return parse_number(str, i)
    else error("unexpected char '" .. ch .. "' at " .. i)
    end
end

function json.decode(str)
    if type(str) ~= "string" then return nil, "not a string" end
    local ok, val = pcall(function()
        local v, _ = parse_value(str, 1)
        return v
    end)
    if not ok then return nil, val end
    return val, nil
end

return json
