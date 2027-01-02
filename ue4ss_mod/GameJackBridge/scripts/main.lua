-- GameJackBridge: Original RE-UE4SS Lua bridge for PUKEY GODDESS SHOT TRICK (UE 5.8).
-- Uses atomic file IPC under <mod_root>/ipc/ so an external Python GameJack v1.0 server
-- can expose standard WebSocket / MCP interfaces without touching the game binary.

local function normalize_dir(path)
    return (path or ""):gsub("\\", "/")
end

local function get_scripts_dir()
    local src = (debug.getinfo(1, "S").source or ""):gsub("^@", "")
    src = normalize_dir(src)
    return src:match("^(.*/)") or "./"
end

local SCRIPTS_DIR = get_scripts_dir()
local MOD_ROOT = SCRIPTS_DIR:gsub("[Ss][Cc][Rr][Ii][Pp][Tt][Ss]/$", "")
local IPC_DIR = MOD_ROOT .. "ipc/"
local STATE_TMP = IPC_DIR .. "state.tmp"
local STATE_PATH = IPC_DIR .. "state.json"
local CMD_PATH = IPC_DIR .. "cmd.json"
local CLAIMED_PATH = IPC_DIR .. "cmd.claimed"
local ACK_TMP = IPC_DIR .. "ack.tmp"
local ACK_PATH = IPC_DIR .. "ack.json"
local OMNI_FLAG_PATH = IPC_DIR .. "enable_omniscient"

local function file_exists(path)
    local f = io.open(path, "r")
    if f ~= nil then
        f:close()
        return true
    end
    return false
end

local json = dofile(SCRIPTS_DIR .. "json.lua")

-- Ensure ipc/ directory exists (Windows mkdir fails harmlessly if already present).
pcall(function()
    os.execute('mkdir "' .. IPC_DIR:gsub("/", "\\"):gsub("\\$", "") .. '" 2>nul')
end)

local function log(msg)
    print("[GameJackBridge] " .. tostring(msg) .. "\n")
end

-- Internal state tracked strictly from live UE5 objects & hooks.
local bridge = {
    state_seq = 0,
    initial_seq = 0,
    is_shuffled = false,
    opened_after_shuffle = {}, -- set of glass full_name explicitly re-opened via OpenToPlayer after Shuffle
    pre_shuffle_drinks = nil, -- sorted array of {id, name, alcohol} captured before shuffle
    hooks_installed = {},
    last_cmd_id = nil,
    last_state_write_ok = true,
    active_nav_buttons = {}, -- array of { widget = UObject, kind = string, label = string }
    active_help_targets = {}, -- map topic -> { widget = UObject, kind_id = int, is_open_btn = bool }
    active_ui_widget = nil,
    active_ui_kind = nil,
    cached_subsystems = {},
}

-- Safe helpers (UObjects can be invalidated/GC'd between frames).
local function is_valid(obj)
    if obj == nil then return false end
    local ok, res = pcall(function()
        return obj.IsValid ~= nil and obj:IsValid() == true
    end)
    return ok and res == true
end

local function safe_get(obj, prop)
    if not is_valid(obj) then return nil end
    local ok, val = pcall(function()
        return obj[prop]
    end)
    if ok then return val end
    return nil
end

-- In RE-UE4SS, reflected UFunctions are callable userdata, so check `fn ~= nil`.
local function safe_call(obj, method, ...)
    if not is_valid(obj) then return nil, false end
    local args = { ... }
    local argc = select("#", ...)
    local ok, res = pcall(function()
        local fn = obj[method]
        if fn == nil then
            error("missing method " .. tostring(method))
        end
        return fn(obj, table.unpack(args, 1, argc))
    end)
    if ok then return res, true end
    return nil, false
end

local function safe_text(val)
    if val == nil then return "" end
    local ok, s = pcall(function()
        local v = val
        if type(v) ~= "string" and type(v) ~= "number" and type(v) ~= "boolean" and v.get ~= nil then
            local ok_u, inner = pcall(function() return v:get() end)
            if ok_u and inner ~= nil then v = inner end
        end
        if type(v) == "string" then return v end
        if v.ToString ~= nil then return v:ToString() end
        return tostring(v)
    end)
    if not ok or type(s) ~= "string" then return "" end
    if s == "None" then return "" end
    if s:find("^RemoteUnrealParam:") or s:find("^FText:") or s:find("^FNameUserdata:")
        or s:find("^userdata:") or s:find("^sol%.")
    then
        return ""
    end
    return s
end

local function safe_class_short(obj)
    if not is_valid(obj) then return "" end
    local ok, name = pcall(function()
        local cls = obj:GetClass()
        if cls and cls.GetFName ~= nil then
            return cls:GetFName():ToString()
        end
        return ""
    end)
    return (ok and type(name) == "string") and name or ""
end

local function safe_full_name(obj)
    if not is_valid(obj) then return "" end
    local ok, name = pcall(function()
        return obj:GetFullName()
    end)
    return (ok and type(name) == "string") and name or ""
end

local function safe_addr(obj)
    if not is_valid(obj) then return nil end
    local ok, a = pcall(function()
        return obj:GetAddress()
    end)
    return ok and a or nil
end

local function same_obj(a, b)
    local aa, ab = safe_addr(a), safe_addr(b)
    return aa ~= nil and ab ~= nil and aa == ab
end

local function foreach_tarray(arr, fn)
    if arr == nil then return false end
    local ok = pcall(function()
        if arr.ForEach ~= nil then
            arr:ForEach(function(idx, elem)
                local v = elem
                pcall(function() v = elem:get() end)
                fn(idx, v)
            end)
        elseif type(arr) == "table" then
            for i = 1, #arr do
                fn(i, arr[i])
            end
        else
            error("not iterable")
        end
    end)
    return ok
end

local function find_subsystem(short_name)
    local cached = bridge.cached_subsystems[short_name]
    if is_valid(cached) and not safe_full_name(cached):find("Default__", 1, true) then
        return cached
    end
    local ok_all, list = pcall(FindAllOf, short_name)
    if ok_all and type(list) == "table" then
        for i = #list, 1, -1 do
            local obj = list[i]
            if is_valid(obj) and not safe_full_name(obj):find("Default__", 1, true) then
                bridge.cached_subsystems[short_name] = obj
                return obj
            end
        end
    end
    local ok, obj = pcall(FindFirstOf, short_name)
    if ok and is_valid(obj) and not safe_full_name(obj):find("Default__", 1, true) then
        bridge.cached_subsystems[short_name] = obj
        return obj
    end
    return nil
end

local function write_atomic_json(tmp_path, dst_path, tbl)
    local encoded = json.encode(tbl)
    local f, err = io.open(tmp_path, "wb")
    if not f then
        return false, err
    end
    local written, write_err = f:write(encoded)
    local closed, close_err = f:close()
    if not written or not closed then
        os.remove(tmp_path)
        return false, write_err or close_err
    end
    local ok_mv, mv_err = os.rename(tmp_path, dst_path)
    if ok_mv then return true end

    -- Windows CRT rename cannot replace an existing file. Keep a complete
    -- fallback for readers during the swap. Never truncate the live JSON.
    -- A reader polling without FILE_SHARE_DELETE makes the rename-aside
    -- fail with Permission denied; retry briefly instead of dropping the
    -- whole snapshot (stale frames, coin/dialogue residue).
    local previous = dst_path .. ".previous"
    if not file_exists(dst_path) then return false, mv_err end
    local save_err
    for _ = 1, 25 do
        os.remove(previous)
        local saved
        saved, save_err = os.rename(dst_path, previous)
        if saved then
            ok_mv, mv_err = os.rename(tmp_path, dst_path)
            if ok_mv then
                os.remove(previous)
                return true
            end
            os.rename(previous, dst_path)
            save_err = mv_err
        end
        local until_clock = os.clock() + 0.002
        while os.clock() < until_clock do end
    end
    return false, save_err
end

local function read_file_all(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local content = f:read("*a")
    f:close()
    return content
end

local function widget_is_visible(w)
    if not is_valid(w) then return false end
    local in_vp, ok_vp = safe_call(w, "IsInViewport")
    if ok_vp and in_vp == false then
        -- Child widgets inside a panel return false for IsInViewport; check visibility instead.
        local vis, ok_v = safe_call(w, "IsVisible")
        return ok_v and vis == true
    end
    local vis, ok_v = safe_call(w, "IsVisible")
    if ok_v then return vis == true end
    return true
end

local function widget_chain_visible(w)
    if not widget_is_visible(w) then return false end
    local vis_enum, ok_ve = safe_call(w, "GetVisibility")
    if ok_ve and type(vis_enum) == "number" and (vis_enum == 1 or vis_enum == 2) then
        return false
    end
    local cur = w
    for _ = 1, 16 do
        local p, ok_p = safe_call(cur, "GetParent")
        if not ok_p or not is_valid(p) then break end
        local pvis, ok_pv = safe_call(p, "IsVisible")
        if ok_pv and pvis == false then return false end
        local pve, ok_pve = safe_call(p, "GetVisibility")
        if ok_pve and type(pve) == "number" and (pve == 1 or pve == 2) then return false end
        cur = p
    end
    return true
end

local function is_top_viewport_widget_visible(w)
    if not is_valid(w) then return false end
    local nm = safe_full_name(w)
    if nm:find("Default__", 1, true) then return false end
    local in_vp, ok_vp = safe_call(w, "IsInViewport")
    if ok_vp and in_vp ~= true then return false end
    local vis, ok_v = safe_call(w, "IsVisible")
    if ok_v and vis ~= true then return false end
    local vis_enum, ok_ve = safe_call(w, "GetVisibility")
    if ok_ve and type(vis_enum) == "number" and (vis_enum == 1 or vis_enum == 2) then
        return false
    end
    return true
end

local function read_nav_label(btn)
    if not is_valid(btn) then return "" end
    for _, field_name in ipairs({ "NavText", "LabelText" }) do
        local txt_obj = safe_get(btn, field_name)
        if is_valid(txt_obj) then
            local s = safe_text(safe_get(txt_obj, "Text"))
            if s ~= "" then return s end
        end
    end
    -- Try common text properties on custom button widgets.
    for _, pname in ipairs({ "Text", "Label", "DisplayText", "ButtonText", "Title" }) do
        local v = safe_get(btn, pname)
        if v ~= nil then
            local s = safe_text(v)
            if s ~= "" then return s end
        end
    end
    -- Inspect WidgetTree children for the first non-empty TextBlock.
    local tree = safe_get(btn, "WidgetTree")
    local found_txt = ""
    if is_valid(tree) then
        foreach_tarray(safe_get(tree, "AllWidgets"), function(_, child)
            if found_txt ~= "" or not is_valid(child) then return end
            local cname = safe_class_short(child)
            if cname:find("TextBlock", 1, true) then
                local s = safe_text(safe_get(child, "Text"))
                if s ~= "" then found_txt = s end
            end
        end)
    end
    return found_txt
end

local function collect_nav_buttons_from_widget(w, kind)
    local buttons = {}
    local seen_addr = {}

    local function is_btn_enabled(btn, allow_fading)
        local en, ok_e = safe_call(btn, "GetIsEnabled")
        if ok_e and en == false then return false end
        local can_nav, ok_n = safe_call(btn, "CanBeNavigated")
        if ok_n and can_nav == false then return false end
        local vis_enum, ok_ve = safe_call(btn, "GetVisibility")
        if ok_ve and type(vis_enum) == "number" and (vis_enum == 1 or vis_enum == 2 or vis_enum == 3) then
            return false
        end
        if not allow_fading then
            local op, ok_op = safe_call(btn, "GetRenderOpacity")
            if ok_op and type(op) == "number" and op < 0.55 then return false end
        end
        local inner_nav = safe_get(btn, "NavButton")
        if is_valid(inner_nav) then
            local ien, ok_ie = safe_call(inner_nav, "GetIsEnabled")
            if ok_ie and ien == false then return false end
            if not allow_fading then
                local iop, ok_iop = safe_call(inner_nav, "GetRenderOpacity")
                if ok_iop and type(iop) == "number" and iop < 0.55 then return false end
            end
        end
        return true
    end

    local function push_btn(btn, fallback_label, click_method, extra)
        if not is_valid(btn) then return end
        local addr = safe_addr(btn)
        if not addr or seen_addr[addr] then return end
        local vis, ok_v = safe_call(btn, "IsVisible")
        if ok_v and vis == false then return end
        local allow_fading = (type(extra) == "table" and extra.allow_fading == true)
        if not is_btn_enabled(btn, allow_fading) then return end
        local label = (type(extra) == "table" and extra.force_label and extra.force_label ~= "") and extra.force_label or read_nav_label(btn)
        if label == "" then label = fallback_label or safe_class_short(btn) end
        seen_addr[addr] = true
        local entry = {
            widget = btn,
            kind = kind,
            label = label,
            class_name = safe_class_short(btn),
            click_method = click_method or "OnButtonClicked",
        }
        if type(extra) == "table" then
            for k, v in pairs(extra) do entry[k] = v end
        end
        buttons[#buttons + 1] = entry
    end

    -- Known explicit fields on Bacchus widgets (complete modal/menu/dialog coverage).
    if kind == "boot_notice" then
        local sb = safe_get(w, "SkipButton")
        if is_valid(sb) then
            push_btn(sb, "跳过", "HandleButtonClicked")
        end
        if #buttons == 0 then
            local ok_s, slist = pcall(FindAllOf, "BCS_SkipButton")
            if ok_s and type(slist) == "table" then
                for _, s in ipairs(slist) do
                    if is_valid(s) and not safe_full_name(s):find("Default__", 1, true) then
                        push_btn(s, "跳过", "HandleButtonClicked")
                    end
                end
            end
        end
    elseif kind == "language_select" then
        foreach_tarray(safe_get(w, "LanguageButtons"), function(i, b)
            push_btn(b, "Language_" .. tostring(i))
        end)
        push_btn(safe_get(w, "DecideButton"), "确定")
    elseif kind == "difficulty_select" then
        push_btn(safe_get(w, "Card_Normal"), "普通难度")
        push_btn(safe_get(w, "Card_Hard"), "困难难度")
        push_btn(safe_get(w, "YesButton"), "确认", "OnButtonClicked", { submit_answer = true })
        push_btn(safe_get(w, "NoButton"), "取消", "OnButtonClicked", { submit_answer = false })
    elseif kind == "credits_dialog" then
        push_btn(safe_get(w, "BackButton"), "返回", "HandleBackClicked")
    elseif kind == "settings_menu" then
        local vm = safe_get(w, "ViewModel")
        local cur_tab, ok_ct = safe_call(w, "GetCurrentTab")
        local cur_tab_idx = (ok_ct and type(cur_tab) == "number") and math.floor(cur_tab) or nil
        local tab_labels = { TabBasic = "常规设置", TabSound = "声音设置", TabLanguage = "语言设置" }
        local tab_indices = { TabBasic = 0, TabSound = 1, TabLanguage = 2 }
        local item_labels = {
            [0] = "画质",
            [1] = "窗口模式",
            [2] = "分辨率",
            [3] = "帧率",
            [4] = "文字速度",
            [5] = "主音量",
            [6] = "背景音乐音量",
            [7] = "音效音量",
            [8] = "语音音量",
            [9] = "语言",
            [10] = "视角灵敏度",
            [11] = "视角反转",
            [12] = "键盘布局",
            [13] = "特殊屏幕效果",
            [14] = "探索视野",
            [15] = "探索移动速度",
        }
        do
            local parent_path = safe_full_name(w):match("%s(.+)$") or ""
            local ok_u, ulist = pcall(FindAllOf, "UserWidget")
            if ok_u and type(ulist) == "table" then
                for _, child in ipairs(ulist) do
                    if is_valid(child) then
                        local fn = safe_full_name(child)
                        local cls = safe_class_short(child)
                        if parent_path ~= "" and fn:find(parent_path .. ".", 1, true)
                            and widget_chain_visible(child)
                            and (cls == "WB_Setting_TabButton_C" or cls == "WB_Setting_OptionRow_C"
                                or cls == "WB_Setting_VolumeRow_C" or cls == "WB_Setting_ChoiceButtonLang_C")
                        then
                            local raw_lbl = read_nav_label(child)
                            local row_name = fn:match("%.([%w_]+)$") or ""
                            local lbl = raw_lbl
                            local extra = { allow_fading = true, use_uinav_select = false }
                            if tab_labels[row_name] then
                                lbl = tab_labels[row_name]
                                if cur_tab_idx ~= nil and tab_indices[row_name] == cur_tab_idx then
                                    extra.selected = true
                                end
                            elseif cls == "WB_Setting_OptionRow_C" or cls == "WB_Setting_VolumeRow_C" then
                                local item_v = safe_get(child, "Item")
                                local item_idx = (type(item_v) == "number") and math.floor(item_v) or nil
                                local friendly = (item_idx ~= nil and item_labels[item_idx]) or ""
                                local val_txt = ""
                                if item_idx ~= nil and is_valid(vm) then
                                    local vt, ok_vt = safe_call(vm, "GetValueText", item_idx)
                                    if ok_vt then val_txt = safe_text(vt) end
                                    local ie, ok_ie = safe_call(vm, "IsItemEnabled", item_idx)
                                    if ok_ie and ie == false then
                                        extra.enabled = false
                                        extra.lock_reason = "当前不可调整"
                                    end
                                end
                                if val_txt == "" then val_txt = raw_lbl end
                                if friendly ~= "" then
                                    lbl = (val_txt ~= "") and (friendly .. "=" .. val_txt) or friendly
                                elseif val_txt ~= "" then
                                    lbl = val_txt
                                else
                                    lbl = "设置项"
                                end
                            elseif lbl == "" then
                                lbl = "语言选项"
                            end
                            extra.force_label = lbl
                            push_btn(child, lbl, "OnButtonClicked", extra)
                        end
                    end
                end
            end
        end
        push_btn(safe_get(w, "DecideButton"), "保存/确定", "settings_decide")
        push_btn(safe_get(w, "BackButton"), "返回", "settings_close")
        push_btn(safe_get(w, "DefaultButton"), "恢复默认", "settings_default", { destructive = true })
        push_btn(safe_get(w, "ControllerConfigButton"), "手柄设置", "OnButtonClicked", { external_link = true })
    elseif kind == "confirm_dialog" then
        push_btn(safe_get(w, "YesButton"), "确认", "OnButtonClicked", { submit_answer = true })
        push_btn(safe_get(w, "NoButton"), "取消", "OnButtonClicked", { submit_answer = false })
    elseif kind == "tutorial_dialog" then
        push_btn(safe_get(w, "OkButton"), "确定", "Confirm", { use_widget_confirm = true })
        push_btn(safe_get(w, "HelpNav"), "帮助(?)", "OnButtonClicked", { force_label = "帮助(?)", use_uinav_select = true, allow_fading = true })
    elseif kind == "soul_result" or kind == "soul_trick_result" or kind == "help_dialog" or kind == "item_get" then
        push_btn(safe_get(w, "OkButton"), "确定", "Confirm", { use_widget_confirm = true })
    elseif kind == "choice_list" then
        foreach_tarray(safe_get(w, "ChoiceButtons"), function(i, b)
            push_btn(b, "选项_" .. tostring(i), "OnButtonClicked", { use_uinav_select = true, choice_index = i - 1 })
        end)
    elseif kind == "coin_flip" then
        push_btn(safe_get(w, "Button_24"), "停止硬币", "coin_flip_press")
    elseif kind == "tips_list" then
        push_btn(safe_get(w, "PreviousPageButton"), "上一页")
        push_btn(safe_get(w, "NextPageButton"), "下一页")
        foreach_tarray(safe_get(w, "EntryButtons"), function(i, b)
            push_btn(b, "提示_" .. tostring(i))
        end)
        push_btn(safe_get(w, "BackButton"), "返回")
    elseif kind == "trick_list" then
        local rank_open, ok_ro = safe_call(w, "IsRankDialogOpen")
        if not (ok_ro and rank_open == true) then
            push_btn(safe_get(w, "BackButton"), "返回", "OnButtonClicked", { use_uinav_select = true })
            local prog_sub = find_subsystem("BCS_PlayerProgressSubsystem")
            local unlocked_ids = {}
            local have_unlock_set = false
            if is_valid(prog_sub) then
                foreach_tarray(safe_get(prog_sub, "UnlockedSkillItems"), function(_, uitem)
                    local uid = is_valid(uitem) and safe_get(uitem, "SkillItemID") or nil
                    if type(uid) == "number" and uid > 0 then
                        unlocked_ids[math.floor(uid)] = true
                        have_unlock_set = true
                    end
                end)
            end
            foreach_tarray(safe_get(w, "Cards"), function(i, b)
                local item = safe_get(b, "SkillItem")
                if not is_valid(item) then return end
                local is_unlocked = false
                if is_valid(prog_sub) then
                    local res, ok_u = safe_call(prog_sub, "IsSkillItemUnlocked", item)
                    if ok_u then
                        is_unlocked = (res == true)
                    elseif have_unlock_set then
                        local sid = safe_get(item, "SkillItemID")
                        is_unlocked = (type(sid) == "number") and (unlocked_ids[math.floor(sid)] == true) or false
                    end
                end
                if is_unlocked then
                    local label = safe_text(safe_get(item, "ItemName"))
                    if label == "" then label = "酒诡卡_" .. tostring(i) end
                    push_btn(b, label, "OnButtonClicked", { use_uinav_select = true })
                end
            end)
        end
    elseif kind == "status_check" then
        push_btn(safe_get(w, "BackButton"), "返回")
    elseif kind == "game_menu" then
        push_btn(safe_get(w, "BackButton"), "返回", "OnButtonClicked", { use_uinav_select = true, allow_fading = true })
        push_btn(safe_get(w, "TrickListButton"), "酒诡列表", "OnButtonClicked", { use_uinav_select = true, allow_fading = true })
        push_btn(safe_get(w, "SettingButton"), "设置", "OnButtonClicked", { use_uinav_select = true, allow_fading = true })
        push_btn(safe_get(w, "TitleButton"), "返回标题", "OnButtonClicked", { use_uinav_select = true, allow_fading = true, destructive = true })
        push_btn(safe_get(w, "QuitButton"), "退出游戏", "OnButtonClicked", { use_uinav_select = true, allow_fading = true, destructive = true })
    elseif kind == "title_menu" then
        -- Expose all visible title menu buttons; external links and destructive actions are tagged for Python/Hub guards.
        local has_save, ok_hs = safe_call(find_subsystem("BCS_PlayerProgressSubsystem"), "DoesSaveDataExist")
        local no_save = (ok_hs and has_save == false)
        local title_defs = {
            { "Button_NewGame",        "新游戏",       "BndEvt__WB_Title_Button_NewGame_K2Node_ComponentBoundEvent_5_OnPressedEvent__DelegateSignature" },
            { "Button_Continue",       "继续游戏",     "BndEvt__WB_Title_Button_Continue_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature" },
            { "Button_Challenge",      "挑战模式",     "BndEvt__WB_Title_Button_Challenge_K2Node_ComponentBoundEvent_4_OnPressedEvent__DelegateSignature" },
            { "Button_Setting",        "设置",         "BndEvt__WB_Title_Button_Setting_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature" },
            { "Button_Credits",        "制作人员",     "BndEvt__WB_Title_Button_Credits_K2Node_ComponentBoundEvent_9_OnPressedEvent__DelegateSignature" },
            { "Button_StreamGuide",    "直播相关规范", "BndEvt__WB_Title_Button_StreamGuide_K2Node_ComponentBoundEvent_10_OnPressedEvent__DelegateSignature", { external_link = true, use_uinav_select = true } },
            { "Button_Discord",        "Discord",      "BndEvt__WB_Title_Button_Discord_K2Node_ComponentBoundEvent_0_OnPressedEvent__DelegateSignature",      { external_link = true, use_uinav_select = true } },
            { "Button_Twitter",        "X (Twitter)",  "BndEvt__WB_Title_Button_X_K2Node_ComponentBoundEvent_2_OnPressedEvent__DelegateSignature",            { external_link = true, use_uinav_select = true } },
            { "Button_Issue",          "问题反馈",     "BndEvt__WB_Title_Button_QQ_K2Node_ComponentBoundEvent_1_OnPressedEvent__DelegateSignature",           { external_link = true, use_uinav_select = true } },
            { "Button_DeleteSaveGame", "删除存档",     "BndEvt__WB_Title_Button_NewGame_1_K2Node_ComponentBoundEvent_3_OnPressedEvent__DelegateSignature",    { destructive = true, use_uinav_select = true } },
            { "Button_Exit",           "退出游戏",     "BndEvt__WB_Title_Button_Exit_K2Node_ComponentBoundEvent_8_OnPressedEvent__DelegateSignature",         { destructive = true, use_uinav_select = true } },
        }
        for _, td in ipairs(title_defs) do
            if not (no_save and (td[1] == "Button_Continue" or td[1] == "Button_DeleteSaveGame")) then
                local btn_obj = safe_get(w, td[1])
                if widget_chain_visible(btn_obj) then
                    local extra = { allow_fading = true }
                    if td[3] then extra.parent_handler = td[3] end
                    if type(td[4]) == "table" then
                        for k, v in pairs(td[4]) do extra[k] = v end
                    end
                    push_btn(btn_obj, td[2], "OnButtonClicked", extra)
                end
            end
        end
    elseif kind == "hand_choice" or kind == "growth_screen" then
        local function collect_choise_buttons(cw, allow_fade)
            if not is_valid(cw) then return end
            local function read_choice_label(tb_field, text_field, fallback, use_money_field, coin_field)
                local lbl = ""
                local tb = safe_get(cw, tb_field)
                if is_valid(tb) then
                    lbl = safe_text(safe_get(tb, "Text"))
                end
                if lbl == "" then
                    lbl = safe_text(safe_get(cw, text_field))
                end
                if lbl == "" then
                    lbl = fallback
                end
                if safe_get(cw, use_money_field) == true then
                    local cost = math.floor(safe_get(cw, coin_field) or 0)
                    if cost > 0 then
                        lbl = lbl .. string.format(" (消耗 %d 金币)", cost)
                    end
                end
                return lbl
            end
            local left_lbl = read_choice_label("TextBox_Left", "Text_Left", "左侧选项", "UseMoney", "UseMoneyCount")
            local right_lbl = read_choice_label("TextBox_Right", "Text_Right", "右侧选项", "UseMoneyRight", "UseMoneyCountRight")
            push_btn(
                safe_get(cw, "NavButtonLeft"),
                left_lbl,
                "OnButtonClicked",
                {
                    force_label = left_lbl,
                    owner_widget = cw,
                    allow_fading = allow_fade,
                    parent_handler = "BndEvt__WB_Choise_NavButtonLeft_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature",
                }
            )
            push_btn(
                safe_get(cw, "NavButtonRight"),
                right_lbl,
                "OnButtonClicked",
                {
                    force_label = right_lbl,
                    owner_widget = cw,
                    allow_fading = allow_fade,
                    parent_handler = "BndEvt__WB_Choise_NavButtonRight_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature",
                }
            )
        end
        if kind == "hand_choice" then
            collect_choise_buttons(w, false)
        else
            -- WB_GameOver_C (UBCS_GrowthScreenWidget) nests its choice buttons inside child WB_Choise_C.
            -- UUserWidget.WidgetTree is not reflected in UE 5.8, so match via FindAllOf + object path prefix.
            local parent_path = safe_full_name(w):match("%s(.+)$") or ""
            local ok_c, clist = pcall(FindAllOf, "BCS_HandChoiceWidget")
            if ok_c and type(clist) == "table" then
                for _, child in ipairs(clist) do
                    if is_valid(child) then
                        local fn = safe_full_name(child)
                        if not fn:find("Default__", 1, true)
                            and (parent_path == "" or fn:find(parent_path .. ".", 1, true))
                            and widget_chain_visible(child)
                        then
                            collect_choise_buttons(child, true)
                        end
                    end
                end
            end
            if #buttons == 0 then
                push_btn(safe_get(w, "OkButton"), "确定", "Confirm", { use_widget_confirm = true })
            end
        end
    elseif kind == "comic_event" then
        local sb = safe_get(w, "SkipButton")
        if is_valid(sb) then
            push_btn(sb, "跳过", "HandleButtonClicked")
        end
    end

    -- Fallback: scan WidgetTree for visible enabled button/nav descendants.
    if #buttons == 0 then
        local tree = safe_get(w, "WidgetTree")
        if is_valid(tree) then
            foreach_tarray(safe_get(tree, "AllWidgets"), function(_, child)
                if not is_valid(child) then return end
                local cname = safe_class_short(child)
                if cname:find("Button", 1, true) or cname:find("NavComponent", 1, true) or cname:find("ChoiceButton", 1, true) then
                    if safe_get(child, "OnButtonClicked") ~= nil then
                        push_btn(child, cname, "OnButtonClicked")
                    elseif safe_get(child, "HandleButtonClicked") ~= nil then
                        push_btn(child, cname, "HandleButtonClicked")
                    end
                end
            end)
        end
    end
    return buttons
end

local HELP_KIND_TO_TOPIC = {
    [0] = "drink_deck",
    [1] = "fam_trick",
    [2] = "round",
    [3] = "coin",
    [4] = "drunk_trick",
    [5] = "active_fam_trick",
    [7] = "bar_drink",
    [8] = "level",
    [9] = "soul_trick",
}

local HELP_TOPIC_TO_KIND = {}
for k, v in pairs(HELP_KIND_TO_TOPIC) do
    HELP_TOPIC_TO_KIND[v] = k
end

local HELP_BLOCKED_UI_KINDS = {
    help_dialog = true,
    tutorial_dialog = true,
    settings_menu = true,
    title_menu = true,
    game_menu = true,
    confirm_dialog = true,
    credits_dialog = true,
    boot_notice = true,
    language_select = true,
    difficulty_select = true,
}

local function find_player_controller()
    local ok, pcs = pcall(FindAllOf, "PlayerController")
    if not ok or type(pcs) ~= "table" then return nil end
    for _, pc in ipairs(pcs) do
        if is_valid(pc) then
            local nm = safe_full_name(pc)
            if not nm:find("Default__", 1, true) then
                return pc
            end
        end
    end
    return nil
end

local function is_help_widget_live(w)
    if not is_valid(w) then return false end
    if safe_full_name(w):find("Default__", 1, true) then return false end
    local en, ok_e = safe_call(w, "GetIsEnabled")
    if ok_e and en == false then return false end
    local vis, ok_v = safe_call(w, "IsVisible")
    if ok_v and vis == false then return false end
    local rend, ok_r = safe_call(w, "IsRendered")
    if ok_r and rend == false then return false end
    local cur = w
    for _ = 1, 16 do
        local p, ok_p = safe_call(cur, "GetParent")
        if not ok_p or not is_valid(p) then break end
        local pvis, ok_pv = safe_call(p, "IsVisible")
        if ok_pv and pvis == false then return false end
        local pve, ok_pve = safe_call(p, "GetVisibility")
        if ok_pve and type(pve) == "number" and (pve == 1 or pve == 2) then return false end
        cur = p
    end
    return true
end

local function collect_help_topics(top_w, top_kind, minimal_only)
    local topics = {}
    local targets = {}
    if top_kind and HELP_BLOCKED_UI_KINDS[top_kind] then
        return topics, targets
    end
    local help_lib = nil
    pcall(function()
        local cand = StaticFindObject("/Script/Bacchus.Default__BCS_HelpDialogLibrary")
        if is_valid(cand) then help_lib = cand end
    end)
    local world_ctx = find_player_controller() or find_subsystem("BCS_MainGameSubsystem") or find_subsystem("BCS_PlayerProgressSubsystem")

    local function can_show_kind(kind_id)
        if kind_id == nil or not is_valid(help_lib) or not is_valid(world_ctx) then
            return true
        end
        local res, ok_c = safe_call(help_lib, "CanShowHelp", world_ctx, kind_id)
        if ok_c and type(res) == "boolean" then
            return res
        end
        return true
    end

    local function register_topic(topic, widget, kind_id, is_open_btn, skip_can_show)
        if not topic or topic == "" then return end
        if not skip_can_show and not can_show_kind(kind_id) then return end
        local existing = targets[topic]
        if existing then
            if is_open_btn and not existing.is_open_btn and is_valid(widget) then
                targets[topic] = { widget = widget, kind_id = kind_id, is_open_btn = true }
            end
            return
        end
        targets[topic] = { widget = widget, kind_id = kind_id, is_open_btn = is_open_btn == true }
        topics[#topics + 1] = topic
    end

    -- 1. ChoiceList HelpButtons (safe even during minimal dialogue snapshot).
    if top_kind == "choice_list" and is_valid(top_w) then
        foreach_tarray(safe_get(top_w, "HelpButtons"), function(_, hb)
            if is_valid(hb) and widget_chain_visible(hb) then
                local hk = safe_get(hb, "HelpKind")
                local kind_int = (type(hk) == "number") and math.floor(hk) or nil
                local topic = (kind_int ~= nil) and HELP_KIND_TO_TOPIC[kind_int] or "bar_drink"
                register_topic(topic, hb, kind_int, true, true)
            end
        end)
    end
    if minimal_only then
        return topics, targets
    end

    -- 2. All actually rendered BCS_HelpOpenButton instances (WB_Guide_Button_C in dialogue/search/coin/gameover/choice).
    local ok_hb, hb_list = pcall(FindAllOf, "BCS_HelpOpenButton")
    if ok_hb and type(hb_list) == "table" then
        for _, hb in ipairs(hb_list) do
            if is_help_widget_live(hb) then
                local hk = safe_get(hb, "HelpKind")
                if type(hk) == "number" then
                    local kind_int = math.floor(hk)
                    local topic = HELP_KIND_TO_TOPIC[kind_int]
                    if topic then
                        register_topic(topic, hb, kind_int, true, false)
                    end
                end
            end
        end
    end

    -- 3. Multi-help HUD widgets: BCS_HandChoiceWidget (8 HelpNav_*) and BCS_HandCardsWidget (4 HelpNav_*).
    local nav_specs = {
        {
            cls = "BCS_HandChoiceWidget",
            fields = {
                { "HelpNav_DrinkDeck",       "drink_deck",       0 },
                { "HelpNav_FamTrick",        "fam_trick",        1 },
                { "HelpNav_FamTrick2",       "fam_trick",        1 },
                { "HelpNav_ActiveFamTrick",  "active_fam_trick", 5 },
                { "HelpNav_ActiveFamTrick2", "active_fam_trick", 5 },
                { "HelpNav_Round",           "round",            2 },
                { "HelpNav_Coin",            "coin",             3 },
                { "HelpNav_Level",           "level",            8 },
            },
        },
        {
            cls = "BCS_HandCardsWidget",
            fields = {
                { "HelpNav_DrunkTrick",      "drunk_trick",      4 },
                { "HelpNav_ActiveFamTrick",  "active_fam_trick", 5 },
                { "HelpNav_ActiveFamTrick2", "active_fam_trick", 5 },
                { "HelpNav_Coin",            "coin",             3 },
            },
        },
    }
    for _, spec in ipairs(nav_specs) do
        local ok_w, wlist = pcall(FindAllOf, spec.cls)
        if ok_w and type(wlist) == "table" then
            for _, w in ipairs(wlist) do
                if is_top_viewport_widget_visible(w) then
                    for _, f in ipairs(spec.fields) do
                        local nav = safe_get(w, f[1])
                        if is_help_widget_live(nav) then
                            register_topic(f[2], nav, f[3], false, false)
                        end
                    end
                end
            end
        end
    end

    return topics, targets
end

local function find_open_game_menu_button()
    local ok, btns = pcall(FindAllOf, "BCS_GameMenuOpenButton")
    if not ok or type(btns) ~= "table" then return nil end
    for _, b in ipairs(btns) do
        if is_valid(b) then
            local nm = safe_full_name(b)
            if not nm:find("Default__", 1, true) and widget_chain_visible(b) then
                return b
            end
        end
    end
    return nil
end

local function extract_widget_text(w, kind, nav_btns)
    local parts = {}
    local seen_txt = {}
    local btn_labels = {}
    if type(nav_btns) == "table" then
        for _, b in ipairs(nav_btns) do
            if type(b) == "table" and type(b.label) == "string" then
                local trimmed = b.label:gsub("^%s+", ""):gsub("%s+$", "")
                if trimmed ~= "" then btn_labels[trimmed] = true end
            end
        end
    end
    local function push_unique_txt(s)
        if type(s) ~= "string" then return end
        local trimmed = s:gsub("^%s+", ""):gsub("%s+$", "")
        if trimmed == "" or seen_txt[trimmed] or btn_labels[trimmed] then return end
        seen_txt[trimmed] = true
        parts[#parts + 1] = trimmed
    end
    if kind == "title_menu" then
        local ver_obj = safe_get(w, "Version")
        if is_valid(ver_obj) and widget_chain_visible(ver_obj) then
            push_unique_txt(safe_text(safe_get(ver_obj, "Text")))
        end
    elseif kind == "trick_list" then
        local rank_open, ok_ro = safe_call(w, "IsRankDialogOpen")
        if ok_ro and rank_open == true then
            local popup_defs = {
                { "RankPopupOnRight", "RightRankPanels" },
                { "RankPopupOnLeft",  "LeftRankPanels" },
            }
            for _, pd in ipairs(popup_defs) do
                local popup = safe_get(w, pd[1])
                if is_valid(popup) and widget_chain_visible(popup) then
                    foreach_tarray(safe_get(w, pd[2]), function(_, panel)
                        if not is_valid(panel) or not widget_chain_visible(panel) then return end
                        local segs = {}
                        for _, tf in ipairs({ "NameText", "RequiredAlcoholText", "DescriptionText" }) do
                            local tb = safe_get(panel, tf)
                            if is_valid(tb) then
                                local s = safe_text(safe_get(tb, "Text")):gsub("^%s+", ""):gsub("%s+$", "")
                                if s ~= "" then segs[#segs + 1] = s end
                            end
                        end
                        if #segs > 0 then
                            push_unique_txt(table.concat(segs, " | "))
                        end
                    end)
                end
            end
        end
        if #parts > 0 then
            return table.concat(parts, " | ")
        end
        return "酒诡图鉴（选择已解锁酒诡查看各等级详情）"
    elseif kind == "settings_menu" then
        local tab_names = { [0] = "常规设置", [1] = "声音设置", [2] = "语言设置" }
        local cur_tab, ok_ct = safe_call(w, "GetCurrentTab")
        if ok_ct and type(cur_tab) == "number" and tab_names[math.floor(cur_tab)] then
            push_unique_txt("当前页签: " .. tab_names[math.floor(cur_tab)])
        end
        local vm = safe_get(w, "ViewModel")
        if is_valid(vm) then
            local pending, ok_pd = safe_call(vm, "HasPendingChanges")
            if ok_pd and type(pending) == "boolean" then
                push_unique_txt(pending and "有未保存修改" or "无未保存修改")
            end
        end
    end
    local soul_popup = safe_get(w, "SoulPopup")
    local soul_popup_visible = (soul_popup ~= nil) and widget_chain_visible(soul_popup)
    local fields = {
        "Text_Title", "Text_SubTitle", "Text_Body",
        "MessageText", "TitleText", "NoticeText",
        "SoulPopupNameText", "SoulPopupDescriptionText",
        "Text_Heading", "Text_DescMain", "Text_DescSub",
        "HeadingTextBlock", "PageText",
        "Text_AlcoholMax", "Text_LP", "Text_InitialHandCount", "Text_HandLimit",
        "CoinText", "PlayerLevelText", "PlayerLevelMaxText", "XPText",
        "NameText", "FullVoiceText",
        "GameLevelRoundText", "TurnText",
        "AlcoholMaxValueText", "AlcoholMaxBonusText",
        "LPValueText", "LPBonusText",
        "InitialHandValueText", "InitialHandBonusText",
        "HandLimitValueText", "HandLimitBonusText",
    }
    for _, field in ipairs(fields) do
        if (field == "SoulPopupNameText" or field == "SoulPopupDescriptionText") and not soul_popup_visible then
            -- Skip stale template text inside hidden/collapsed SoulPopup.
        else
            local obj = safe_get(w, field)
            if is_valid(obj) then
                push_unique_txt(safe_text(safe_get(obj, "Text")))
            end
        end
    end
    if #parts == 0 then
        local text_props = { "PreviewTitle", "PreviewBody", "FamTrickSubTitle", "Message", "Title", "Text" }
        for _, prop in ipairs(text_props) do
            local v = safe_get(w, prop)
            if v ~= nil and not is_valid(v) then
                push_unique_txt(safe_text(v))
            end
        end
    end
    if #parts == 0 or kind == "title_menu" then
        local parent_path = safe_full_name(w):match("%s(.+)$") or ""
        if parent_path ~= "" then
            for _, tb_cls in ipairs({ "TextBlock", "RichTextBlock" }) do
                local ok_tb, tblist = pcall(FindAllOf, tb_cls)
                if ok_tb and type(tblist) == "table" then
                    for _, child in ipairs(tblist) do
                        if #parts >= 12 then break end
                        if is_valid(child) then
                            local fn = safe_full_name(child)
                            if not fn:find("Default__", 1, true)
                                and fn:find(parent_path .. ".", 1, true)
                                and not fn:find("WB_Choise_C", 1, true)
                                and widget_chain_visible(child)
                            then
                                local op, ok_op = safe_call(child, "GetRenderOpacity")
                                if not (ok_op and type(op) == "number" and op < 0.05) then
                                    local s = safe_text(safe_get(child, "Text"))
                                    if #s >= 4 then
                                        push_unique_txt(s)
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end
    return table.concat(parts, " | ")
end

local function serialize_ui_buttons(nav_btns)
    local out = json.array()
    for i, b in ipairs(nav_btns or {}) do
        local btn_obj = {
            index = i - 1,
            label = b.label,
            class_name = b.class_name,
        }
        if b.enabled == false then btn_obj.enabled = false end
        if b.lock_reason and b.lock_reason ~= "" then btn_obj.lock_reason = b.lock_reason end
        if b.selected == true then btn_obj.selected = true end
        if b.destructive == true then btn_obj.destructive = true end
        if b.external_link == true then btn_obj.external_link = true end
        out[i] = json.object(btn_obj)
    end
    return out
end

local function find_interacting_object(search_sub)
    if not is_valid(search_sub) then return nil end
    local cur = safe_get(search_sub, "CurrentInteractingObject")
    if not is_valid(cur) then
        foreach_tarray(safe_get(search_sub, "InteractObjects"), function(_, obj)
            if is_valid(cur) or not is_valid(obj) then return end
            if safe_get(obj, "bIsFocused") == true then
                cur = obj
            end
        end)
    end
    if not is_valid(cur) then return nil end
    return cur
end

local function read_interacting_point_data(search_sub)
    local cur = find_interacting_object(search_sub)
    if not is_valid(cur) then return nil end
    return safe_get(cur, "InteractPointData")
end

local SETTING_ITEM_DEFS = {
    { id = 0,  key = "quality",               tab = "basic",    label = "画质" },
    { id = 1,  key = "window_mode",           tab = "basic",    label = "窗口模式" },
    { id = 2,  key = "resolution",            tab = "basic",    label = "分辨率" },
    { id = 3,  key = "frame_rate",            tab = "basic",    label = "帧率" },
    { id = 4,  key = "text_speed",            tab = "basic",    label = "文字速度" },
    { id = 5,  key = "volume_master",         tab = "sound",    label = "主音量" },
    { id = 6,  key = "volume_bgm",            tab = "sound",    label = "背景音乐音量" },
    { id = 7,  key = "volume_se",             tab = "sound",    label = "音效音量" },
    { id = 8,  key = "volume_voice",          tab = "sound",    label = "语音音量" },
    { id = 9,  key = "language",              tab = "language", label = "语言" },
    { id = 10, key = "look_sensitivity",      tab = "basic",    label = "视角灵敏度" },
    { id = 11, key = "look_invert",           tab = "basic",    label = "视角反转" },
    { id = 12, key = "keyboard_layout",       tab = "basic",    label = "键盘布局" },
    { id = 13, key = "special_screen_effect", tab = "basic",    label = "特殊屏幕效果" },
    { id = 14, key = "search_fov",            tab = "basic",    label = "探索视野" },
    { id = 15, key = "search_move_speed",     tab = "basic",    label = "探索移动速度" },
}
local SETTING_KEY_TO_ID = {}
for _, d in ipairs(SETTING_ITEM_DEFS) do
    SETTING_KEY_TO_ID[d.key] = d.id
end
local SETTING_TAB_NAMES = { [0] = "basic", [1] = "sound", [2] = "language" }
local SETTING_TAB_TO_ID = { basic = 0, sound = 1, language = 2 }
local SETTING_LANGUAGE_OPTIONS = {
    "English", "日本語", "简体中文", "繁體中文", "한국어",
    "Русский", "Français", "Deutsch", "Español (España)", "Español (Latinoamérica)",
    "Italiano", "Português (Brasil)", "Polski", "Türkçe", "ไทย",
}
local SETTING_STRING_OPTION_GETTERS = {
    [1] = "GetWindowModeOptions",
    [2] = "GetScreenResolutionOptions",
    [3] = "GetFramerateOptions",
    [4] = "GetTextSpeedOptions",
}

local function build_settings_snapshot(w)
    if not is_valid(w) then return json.null end
    local vm = safe_get(w, "ViewModel")
    if not is_valid(vm) then return json.null end

    local active_tab = "basic"
    local cur_tab, ok_ct = safe_call(w, "GetCurrentTab")
    if ok_ct and type(cur_tab) == "number" and SETTING_TAB_NAMES[math.floor(cur_tab)] then
        active_tab = SETTING_TAB_NAMES[math.floor(cur_tab)]
    end

    local has_pending = false
    local pending_res, ok_pd = safe_call(vm, "HasPendingChanges")
    if ok_pd and pending_res == true then
        has_pending = true
    end

    local items_arr = json.array()
    for _, def in ipairs(SETTING_ITEM_DEFS) do
        local item_id = def.id
        local sel_idx = -1
        local idx_res, ok_idx = safe_call(vm, "GetSelectedIndex", item_id)
        if ok_idx and type(idx_res) == "number" then
            sel_idx = math.floor(idx_res)
        end

        local val_txt = ""
        local vt, ok_vt = safe_call(vm, "GetValueText", item_id)
        if ok_vt then val_txt = safe_text(vt) end

        local opts_arr = json.array()
        if SETTING_STRING_OPTION_GETTERS[item_id] then
            local s_res, ok_s = safe_call(vm, SETTING_STRING_OPTION_GETTERS[item_id])
            if ok_s and s_res ~= nil then
                pcall(function()
                    foreach_tarray(s_res, function(_, elem)
                        local s = safe_text(elem)
                        if s ~= "" then opts_arr[#opts_arr + 1] = s end
                    end)
                end)
            end
        elseif item_id == 9 then
            for i, lang in ipairs(SETTING_LANGUAGE_OPTIONS) do
                opts_arr[i] = lang
            end
        end
        if #opts_arr == 0 then
            local raw_count = 0
            local opt_res, ok_opts = safe_call(vm, "GetOptionTexts", item_id)
            if ok_opts and opt_res ~= nil then
                pcall(function()
                    foreach_tarray(opt_res, function(_, elem)
                        raw_count = raw_count + 1
                        local s = safe_text(elem)
                        if s ~= "" then opts_arr[#opts_arr + 1] = s end
                    end)
                end)
            end
            if #opts_arr == 0 and raw_count > 0 then
                for i = 0, raw_count - 1 do
                    opts_arr[#opts_arr + 1] = tostring(i)
                end
            end
        end

        local enabled = true
        local en_res, ok_en = safe_call(vm, "IsItemEnabled", item_id)
        if ok_en and en_res == false then
            enabled = false
        end

        if not (sel_idx < 0 and #opts_arr == 0 and val_txt == "") then
            local obj = {
                item = def.key,
                tab = def.tab,
                label = def.label,
                selected_index = sel_idx,
                value = val_txt,
                options = opts_arr,
            }
            if enabled == false then
                obj.enabled = false
            end
            items_arr[#items_arr + 1] = json.object(obj)
        end
    end

    return json.object({
        active_tab = active_tab,
        has_pending_changes = has_pending,
        items = items_arr,
    })
end

local function is_one_time_reward_spot(obj)
    local pdata = safe_get(obj, "InteractPointData")
    local spends_cost = nil
    local soul_id_txt = ""
    if pdata ~= nil then
        local sc = safe_get(pdata, "bIsSpendSearchCost")
        if type(sc) == "boolean" then spends_cost = sc end
        soul_id_txt = safe_text(safe_get(pdata, "SoulID"))
    end
    -- Explicit soul assignment in InteractPointData (e.g. ToiletMirror) is one-time.
    if soul_id_txt ~= "" then return true end
    -- Explicit non-cost reward spots (e.g. ToiletPainting / lore spots) are repeatable.
    if spends_cost == false then return false end
    -- Otherwise conservatively treat interacted reward spots as one-time.
    return true
end

local function inject_action_tap(ia_obj)
    if not is_valid(ia_obj) then return false end
    local ei_sub = find_subsystem("EnhancedInputLocalPlayerSubsystem")
    if not is_valid(ei_sub) then return false end
    local _, ok_press = safe_call(ei_sub, "InjectInputVectorForAction", ia_obj, { X = 1.0, Y = 0.0, Z = 0.0 }, {}, {})
    if ok_press and ExecuteWithDelay ~= nil and ExecuteInGameThread ~= nil then
        ExecuteWithDelay(50, function()
            ExecuteInGameThread(function()
                local ei_rel = find_subsystem("EnhancedInputLocalPlayerSubsystem")
                if is_valid(ei_rel) and is_valid(ia_obj) then
                    safe_call(ei_rel, "InjectInputVectorForAction", ia_obj, { X = 0.0, Y = 0.0, Z = 0.0 }, {}, {})
                end
            end)
        end)
    end
    return ok_press
end

local function read_fallback_dialogue_text(dlg_sub, include_widgets)
    if is_valid(dlg_sub) then
        local req = safe_get(dlg_sub, "CurrentDialogueRequest")
        if req ~= nil then
            local rt = safe_text(safe_get(req, "Text"))
            if rt ~= "" then return rt end
        end
    end
    if not include_widgets then return "" end
    local parts = {}
    local seen = {}
    local widget_specs = {
        { "BCS_DialogueTextWidget", { "TextBlock_1Line", "TextBlock_2Line_0", "TextBlock_2Line_1" } },
        { "WB_CommonDialogue_ForSearch_C", { "Text_Heading", "Text_Sub" } },
    }
    for _, spec in ipairs(widget_specs) do
        local ok_w, wlist = pcall(FindAllOf, spec[1])
        if ok_w and type(wlist) == "table" then
            for i = #wlist, 1, -1 do
                local dw = wlist[i]
                if is_valid(dw) and not safe_full_name(dw):find("Default__", 1, true) and widget_chain_visible(dw) then
                    for _, f in ipairs(spec[2]) do
                        local tb = safe_get(dw, f)
                        if is_valid(tb) and widget_chain_visible(tb) then
                            local s = safe_text(safe_get(tb, "Text")):gsub("^%s+", ""):gsub("%s+$", "")
                            if s ~= "" and not seen[s] then
                                seen[s] = true
                                parts[#parts + 1] = s
                            end
                        end
                    end
                end
            end
        end
    end
    return table.concat(parts, " | ")
end

local function extract_hand_choice_prompt(dlg_sub, search_sub, dialogue_text, dialogue_visible)
    local parts = {}
    local seen = {}
    local function push_txt(s)
        if type(s) ~= "string" then return end
        s = s:gsub("^%s+", ""):gsub("%s+$", "")
        if s ~= "" and not seen[s] then
            seen[s] = true
            parts[#parts + 1] = s
        end
    end

    -- 1. Active dialogue text shown by ABCS_InteractObjectReward:ShowChoiceDialogueText().
    if dialogue_visible and type(dialogue_text) == "string" and dialogue_text ~= "" then
        push_txt(dialogue_text)
    end

    -- 2. Visible dialogue / approach message widgets (green-bar prompt box).
    if #parts == 0 then
        local widget_specs = {
            { "BCS_DialogueTextWidget", { "TextBlock_1Line", "TextBlock_2Line_0", "TextBlock_2Line_1" } },
            { "WB_CommonDialogue_ForSearch_C", { "Text_Heading", "Text_Sub" } },
            { "BCS_ApproachMessageWidget", { "TextBlock_Message" } },
        }
        for _, spec in ipairs(widget_specs) do
            local ok_w, wlist = pcall(FindAllOf, spec[1])
            if ok_w and type(wlist) == "table" then
                for i = #wlist, 1, -1 do
                    local dw = wlist[i]
                    if is_valid(dw) and not safe_full_name(dw):find("Default__", 1, true) and widget_chain_visible(dw) then
                        for _, f in ipairs(spec[2]) do
                            local tb = safe_get(dw, f)
                            if is_valid(tb) and widget_chain_visible(tb) then
                                push_txt(safe_text(safe_get(tb, "Text")))
                            end
                        end
                    end
                end
            end
        end
    end

    -- 3. Player-visible reward choice prompt fields on CurrentInteractingObject.InteractPointData
    --    (strictly excludes hidden SoulID / RewardEffects).
    if #parts == 0 then
        local pdata = read_interacting_point_data(search_sub)
        if pdata ~= nil then
            push_txt(safe_text(safe_get(pdata, "RewardChoiceTitle")))
            push_txt(safe_text(safe_get(pdata, "RewardChoiceDescriptionMain")))
            push_txt(safe_text(safe_get(pdata, "RewardChoiceDescriptionSub")))
        end
    end

    -- 4. Context fallback from the focused/interacting search object (never exposes hidden fields).
    --    (Avoids calling FText-returning UFunction GetApproachMessage, which crashes UE4SS FText::ToFString.)
    if #parts == 0 then
        local cur = find_interacting_object(search_sub)
        if is_valid(cur) then
            local focus_txt = safe_text(safe_get(cur, "FocusingText"))
            local act_txt = safe_text(safe_get(cur, "InteractActionText"))
            local pid_raw = safe_get(cur, "InteractPointID")
            local pid = (type(pid_raw) == "number") and math.floor(pid_raw) or 0
            push_txt(focus_txt)
            if act_txt ~= "" and act_txt ~= focus_txt then push_txt(act_txt) end
            if #parts == 0 and pid > 0 then
                push_txt(string.format("调查点 #%d 确认", pid))
            end
        end
    end

    return table.concat(parts, " | ")
end

local UI_MODES_SET = {
    boot_notice = true,
    language_select = true,
    difficulty_select = true,
    credits_dialog = true,
    settings_menu = true,
    confirm_dialog = true,
    tutorial_dialog = true,
    item_get = true,
    growth_screen = true,
    soul_result = true,
    soul_trick_result = true,
    help_dialog = true,
    choice_list = true,
    coin_flip = true,
    reward_accept = true,
    tips_list = true,
    trick_list = true,
    status_check = true,
    game_menu = true,
    title_menu = true,
    comic_event = true,
    ending = true,
    menu = true,
}

local function detect_top_ui()
    -- Ordered top-most modals/overlays first; avoid subclass collisions via class-name guards.
    local priority = {
        { "BCS_DifficultySelectDialog",    "difficulty_select" },
        { "BCS_CreditsDialog",             "credits_dialog" },
        { "BCS_SettingConfirmDialog",      "confirm_dialog",   { "DifficultySelect", "Credits" } },
        { "BCS_SettingMenuWidget",         "settings_menu" },
        { "BCS_TutorialDialogWidget",      "tutorial_dialog" },
        { "BCS_ItemGetWidget",             "item_get" },
        { "BCS_GrowthScreenWidget",        "growth_screen" },
        { "BCS_SoulResultWidget",          "soul_result" },
        { "BCS_SoulTrickResultWidget",     "soul_trick_result" },
        { "BCS_SoulTrickHelpDialogWidget", "help_dialog" },
        { "BCS_FamTrickHelpDialogWidget",  "help_dialog" },
        { "BCS_ChoiceListWidget",          "choice_list" },
        { "WB_CoinFlip_C",                 "coin_flip" },
        { "WB_RewardAcceptDialogue_C",     "reward_accept" },
        { "BCS_LanguageSelectWidget",      "language_select" },
        { "BCS_BootNoticeWidget",          "boot_notice" },
        { "BCS_TipsListWidget",            "tips_list" },
        { "BCS_TrickListWidget",           "trick_list",       { "SoulTrickResult" } },
        { "BCS_StatusCheckWidget",         "status_check" },
        { "BCS_GameMenuWidget",            "game_menu" },
        { "WB_Title_C",                    "title_menu" },
        { "BCS_HandChoiceWidget",          "hand_choice" },
        { "BCS_EndingWidget",              "ending" },
        { "BCS_ComicEventWidget",          "comic_event" },
    }
    for _, entry in ipairs(priority) do
        local cls_name, kind, excludes = entry[1], entry[2], entry[3]
        local ok, list = pcall(FindAllOf, cls_name)
        if ok and type(list) == "table" then
            for i = #list, 1, -1 do
                local w = list[i]
                if is_top_viewport_widget_visible(w) then
                    local skip = false
                    if excludes then
                        local wcls = safe_class_short(w)
                        for _, ex in ipairs(excludes) do
                            if wcls:find(ex, 1, true) then
                                skip = true
                                break
                            end
                        end
                    end
                    if not skip then
                        local btns = collect_nav_buttons_from_widget(w, kind)
                        return w, kind, btns
                    end
                end
            end
        end
    end

    -- Generic fallback: look for any visible UINavWidget (settings / misc menus).
    local ok, list = pcall(FindAllOf, "UINavWidget")
    if ok and type(list) == "table" then
        for i = #list, 1, -1 do
            local w = list[i]
            if is_top_viewport_widget_visible(w) then
                local cname = safe_class_short(w)
                if not cname:find("HandCardsWidget", 1, true) and not cname:find("StatusCheck", 1, true) then
                    local btns = collect_nav_buttons_from_widget(w, "menu")
                    if #btns > 0 then
                        return w, "menu", btns
                    end
                end
            end
        end
    end
    return nil, nil, {}
end

local function drink_info(d_asset)
    if not is_valid(d_asset) then return nil end
    local did = safe_get(d_asset, "DrinkID")
    if type(did) ~= "number" or did <= 0 then return nil end
    return json.object({
        drink_id = math.floor(did),
        name = safe_text(safe_get(d_asset, "DrinkName")),
        alcohol = math.floor(safe_get(d_asset, "Alcohol") or 0),
        final_alcohol = math.floor(safe_get(d_asset, "FinalAlcohol") or 0),
        tp = math.floor(safe_get(d_asset, "TP") or 0),
        is_special = safe_get(d_asset, "bIsSpecial") == true,
    })
end

local function capture_pre_shuffle_deck(main_sub)
    if bridge.is_shuffled or not is_valid(main_sub) then return end
    local handler = safe_get(main_sub, "GlassPlacementHandler")
    local glasses_arr = is_valid(handler) and safe_get(handler, "GlassesOnBoard") or nil
    local glass_count = 0
    local glasses = {}
    if glasses_arr ~= nil then
        foreach_tarray(glasses_arr, function(_, g)
            if is_valid(g) then
                glass_count = glass_count + 1
                glasses[glass_count] = g
            end
        end)
    end

    if glass_count == 0 then
        local deck = safe_get(main_sub, "DrinkDeck")
        local items = {}
        foreach_tarray(deck, function(_, d)
            local info = drink_info(d)
            if info then items[#items + 1] = info end
        end)
        if #items == 3 then
            table.sort(items, function(a, b) return a.drink_id < b.drink_id end)
            bridge.pre_shuffle_drinks = items
        end
    elseif glass_count == 3 then
        local all_open = true
        local items = {}
        for i = 1, 3 do
            if safe_get(glasses[i], "bIsOpenedToPlayer") ~= true then
                all_open = false
                break
            end
            local info = drink_info(safe_get(glasses[i], "DrinkData"))
            if not info then
                all_open = false
                break
            end
            items[#items + 1] = info
        end
        if all_open and #items == 3 then
            table.sort(items, function(a, b) return a.drink_id < b.drink_id end)
            bridge.pre_shuffle_drinks = items
        end
    end
end

local function read_drinker_status(drinker)
    if not is_valid(drinker) then return json.null end
    local st = safe_get(drinker, "DrinkerStatus")
    if not is_valid(st) then return json.null end
    return json.object({
        alcohol = math.floor(safe_get(st, "AlcoholCurrent") or 0),
        alcohol_max = math.floor(safe_get(st, "AlcoholMax") or 0),
        busted = safe_get(st, "bBusted") == true,
        level = math.floor(safe_get(st, "Level") or 1),
    })
end

local function build_snapshot()
    local main_sub   = find_subsystem("BCS_MainGameSubsystem")
    local prog_sub   = find_subsystem("BCS_PlayerProgressSubsystem")
    local dlg_sub    = find_subsystem("BCS_DialogueSubsystem")
    local st_sub     = find_subsystem("BCS_StatusCheckSubsystem")
    local sel_sub    = find_subsystem("BCS_ActorSelectionSubsystem")
    local search_sub = find_subsystem("BCS_SearchModeSubsystem")
    local soul_sub   = find_subsystem("BCS_SoulSubsystem")

    local in_main, ok_main = safe_call(main_sub, "IsInGamePhase")
    local main_active = ok_main and in_main == true

    local in_search, ok_search = safe_call(search_sub, "IsInGamePhase")
    local search_active = ok_search and in_search == true
    local search_in_event = is_valid(search_sub) and safe_get(search_sub, "bIsEventScene") == true

    local in_event = is_valid(main_sub) and safe_get(main_sub, "bIsEventScene") == true
    local dlg_vis, ok_dv = safe_call(dlg_sub, "IsDialogueVisible")
    local dlg_wait, ok_dw = safe_call(dlg_sub, "IsWaitingForNext")
    local dialogue_visible = ok_dv and dlg_vis == true
    local dialogue_waiting = ok_dw and dlg_wait == true
    local dialogue_text = is_valid(dlg_sub) and safe_text(safe_get(dlg_sub, "CurrentDialogueText")) or ""
    if dialogue_visible and dialogue_text == "" then
        dialogue_text = read_fallback_dialogue_text(dlg_sub, not main_active and (search_active or search_in_event))
    end

    local input_lock_sub_m = find_subsystem("BCS_InputLockSubsystem")
    local input_locked_m = is_valid(input_lock_sub_m) and (select(1, safe_call(input_lock_sub_m, "IsInputLocked")) == true) or false

    -- Story dialogue in search mode: publish a minimal snapshot and skip
    -- every heavy scan (top UI, widgets, spots, hand, chobi instances).
    -- Full scans during ChoiceDialogue confirm crash the game.
    if dialogue_visible and dialogue_text ~= "" and not main_active and (dialogue_waiting or input_locked_m or not (search_active and not search_in_event)) then
        -- Still surface hand_choice (不喝/喝下) so agents can pick; other
        -- top-UI kinds stay hidden in minimal mode.
        local top_w_m, top_kind_m, nav_btns_m = detect_top_ui()
        local ui_m = json.null
        local mode_m = "dialogue"
        if (UI_MODES_SET[top_kind_m] or top_kind_m == "hand_choice") and is_valid(top_w_m) then
            bridge.active_ui_widget = top_w_m
            bridge.active_ui_kind = top_kind_m
            bridge.active_nav_buttons = nav_btns_m
            mode_m = top_kind_m
            local btns_m = serialize_ui_buttons(nav_btns_m)
            ui_m = json.object({
                kind = top_kind_m,
                text = extract_widget_text(top_w_m, top_kind_m, nav_btns_m),
                buttons = btns_m,
            })
        else
            bridge.active_ui_widget = nil
            bridge.active_ui_kind = nil
            bridge.active_nav_buttons = {}
        end
        local settings_m = (top_kind_m == "settings_menu" and is_valid(top_w_m)) and build_settings_snapshot(top_w_m) or json.null
        local wins_m = is_valid(prog_sub) and math.floor(safe_get(prog_sub, "CurrentLevelWinCount") or 0) or 0
        local coins_m = 0
        if is_valid(prog_sub) then
            local cv, ok_cv = safe_call(prog_sub, "GetCoin")
            coins_m = (ok_cv and type(cv) == "number") and math.floor(cv)
                or math.floor(safe_get(prog_sub, "CurrentCoins") or 0)
        end
        -- Bar-drink cup selection: WaitSelectGlass runs under dialogue; surface pick_cup.
        local wait_glass_m = false
        pcall(function()
            local script_sub_m = find_subsystem("CBS_ScriptSubsystem")
            if is_valid(script_sub_m) then
                foreach_tarray(safe_get(script_sub_m, "RunningInstances"), function(_, inst)
                    if wait_glass_m or not is_valid(inst) then return end
                    local cur_cmd, ok_c = safe_call(inst, "GetCurrentCommand")
                    if not ok_c or not is_valid(cur_cmd) then cur_cmd = safe_get(inst, "CurrentCommand") end
                    if is_valid(cur_cmd) and safe_class_short(cur_cmd) == "BCS_ChobiCommand_WaitSelectGlass" then
                        wait_glass_m = true
                    end
                end)
            end
        end)
        local glasses_m = json.array()
        if wait_glass_m then
            mode_m = "select_glass"
            local handler_m = is_valid(main_sub) and safe_get(main_sub, "GlassPlacementHandler") or nil
            local slot_defs_m = { { "left", "GetGlassLeft" }, { "center", "GetGlassCenter" }, { "right", "GetGlassRight" } }
            for idx_m, sd_m in ipairs(slot_defs_m) do
                local g_m, ok_g_m = safe_call(handler_m, sd_m[2])
                glasses_m[idx_m] = json.object({
                    slot = sd_m[1],
                    present = (ok_g_m and is_valid(g_m)) or false,
                    selected_by = "none",
                    opened_to_player = false,
                    known_to_bartender = false,
                    multiplier = 1.0,
                    visible_drink = json.null,
                    bartender_drink = json.null,
                    omniscient_drink = json.null,
                })
            end
        end
        local help_topics_m, help_targets_m = collect_help_topics(top_w_m, top_kind_m, true)
        bridge.active_help_targets = help_targets_m
        local help_topics_m_out = json.array()
        for i, t in ipairs(help_topics_m) do help_topics_m_out[i] = t end
        return json.object({
            state_seq = bridge.state_seq + 1,
            mode = mode_m,
            active_seat = "player_1",
            in_main_game = false,
            in_event = search_in_event,
            round = wins_m + 1,
            turn = 1,
            coins = coins_m,
            dialogue = json.object({
                visible = true,
                waiting_for_next = dialogue_waiting,
                text = dialogue_text,
            }),
            search = json.object({
                active = search_active,
                in_event = search_in_event,
                spots = json.array(),
            }),
            glasses = glasses_m,
            ui = ui_m,
            settings = settings_m,
            help_topics = help_topics_m_out,
            can_open_game_menu = false,
        })
    end

    local top_w, top_kind, nav_btns = detect_top_ui()
    bridge.active_ui_widget = top_w
    bridge.active_ui_kind = top_kind
    bridge.active_nav_buttons = nav_btns

    local ui_buttons_out = serialize_ui_buttons(nav_btns)

    local ui_info = json.null
    if is_valid(top_w) then
        local ui_text = extract_widget_text(top_w, top_kind, nav_btns)
        if ui_text == "" and top_kind == "hand_choice" then
            ui_text = extract_hand_choice_prompt(dlg_sub, search_sub, dialogue_text, dialogue_visible)
        end
        if top_kind == "hand_choice" then
            local cur_obj = find_interacting_object(search_sub)
            local pdata = is_valid(cur_obj) and safe_get(cur_obj, "InteractPointData") or nil
            local rej_txt = pdata ~= nil and safe_text(safe_get(pdata, "ChoiceRejectText")) or ""
            local acc_txt = pdata ~= nil and safe_text(safe_get(pdata, "ChoiceAcceptText")) or ""
            for _, btn in ipairs(ui_buttons_out) do
                if btn.label == "左侧选项" and rej_txt ~= "" then
                    btn.label = rej_txt
                elseif btn.label == "右侧选项" and acc_txt ~= "" then
                    btn.label = acc_txt
                end
            end
        end
        ui_info = json.object({
            kind = top_kind or "menu",
            class_name = safe_class_short(top_w),
            text = ui_text,
            buttons = ui_buttons_out,
        })
    end

    local mode = "idle"
    local available_phase = -1
    if is_valid(st_sub) then
        local ap, ok_ap = safe_call(st_sub, "GetAvailablePhase")
        if ok_ap and type(ap) == "number" then
            available_phase = math.floor(ap)
        end
    end

    local player = is_valid(main_sub) and safe_get(main_sub, "Player") or nil
    local bartender = is_valid(main_sub) and safe_get(main_sub, "Bartender") or nil
    local director = is_valid(main_sub) and safe_get(main_sub, "MainGameDirector") or nil
    local hand_widget = is_valid(director) and safe_get(director, "HandCardsWidget") or nil
    local discard_mode = is_valid(hand_widget) and safe_get(hand_widget, "bDiscardMode") == true

    -- Only emit omniscient fields into ipc/state.json when the server explicitly opts in.
    local allow_omni = file_exists(OMNI_FLAG_PATH)

    -- Read canonical visual glass slots (Left, Center, Right).
    local glasses_out = json.array()
    if main_active then
        local handler = safe_get(main_sub, "GlassPlacementHandler")
        if is_valid(handler) then
            local slot_defs = {
                { "left",   "GetGlassLeft" },
                { "center", "GetGlassCenter" },
                { "right",  "GetGlassRight" },
            }
            for idx, sd in ipairs(slot_defs) do
                local slot_name, getter = sd[1], sd[2]
                local g, ok_g = safe_call(handler, getter)
                if ok_g and is_valid(g) then
                    local sel_by = safe_get(g, "SelectedBy")
                    local selected_by_str = "none"
                    if is_valid(sel_by) then
                        if same_obj(sel_by, player) then selected_by_str = "player"
                        elseif same_obj(sel_by, bartender) then selected_by_str = "bartender"
                        else selected_by_str = "other" end
                    end
                    local raw_opened = safe_get(g, "bIsOpenedToPlayer") == true
                    local opened = raw_opened
                    if bridge.is_shuffled then
                        -- After Shuffle starts, ignore pre-close transition frames; only reveal glasses
                        -- that were explicitly re-opened by OpenToPlayer after Shuffle.
                        opened = raw_opened and (bridge.opened_after_shuffle[safe_full_name(g)] == true)
                    end
                    local known_bartender = safe_get(g, "bIsKnownToBartender") == true
                    local eff = safe_get(g, "EffectToDrink")
                    local mult = 1.0
                    if eff ~= nil then
                        local mv = safe_get(eff, "Multiplier")
                        if type(mv) == "number" and mv > 0 then mult = mv end
                    end
                    local real_drink = nil
                    -- Note: bIsKnownToPlayer stays true after Shuffle/CloseFromPlayer; use strict opened.
                    if opened or known_bartender or allow_omni then
                        real_drink = drink_info(safe_get(g, "DrinkData"))
                    end
                    glasses_out[idx] = json.object({
                        slot = slot_name,
                        present = true,
                        selected_by = selected_by_str,
                        opened_to_player = opened,
                        known_to_bartender = known_bartender,
                        multiplier = mult,
                        -- Strict anti-spoiler: visible_drink is ONLY populated if currently opened to player.
                        visible_drink = opened and (real_drink or json.null) or json.null,
                        -- bartender_drink is ONLY exposed to player_2 (bartender seat) or omniscient.
                        bartender_drink = known_bartender and (real_drink or json.null) or json.null,
                        -- omniscient_drink is omitted from IPC unless ipc/enable_omniscient is present.
                        omniscient_drink = (allow_omni and real_drink) or json.null,
                    })
                else
                    glasses_out[idx] = json.object({
                        slot = slot_name,
                        present = false,
                        selected_by = "none",
                        opened_to_player = false,
                        known_to_bartender = false,
                        multiplier = 1.0,
                        visible_drink = json.null,
                        bartender_drink = json.null,
                        omniscient_drink = json.null,
                    })
                end
            end
        end
    end

    -- Hand skill items (trick cards) with live CanUse / deny_reason check.
    local deny_reason_names = {
        [1] = "invalid_item",
        [2] = "not_selectable",
        [3] = "required_alcohol",
        [4] = "fam_restriction",
        [5] = "trick_type_locked",
        [6] = "coin_shortage",
        [7] = "sealed",
        [8] = "no_target_glass",
    }
    local visible_skill_cards = {}
    if main_active then
        local ok_sc, slist = pcall(FindAllOf, "WB_MainGame_SkillCard_C")
        if ok_sc and type(slist) == "table" then
            for _, sc in ipairs(slist) do
                if is_valid(sc) and not safe_full_name(sc):find("Default__", 1, true) then
                    local vis, ok_v = safe_call(sc, "IsVisible")
                    if ok_v and vis == true then
                        visible_skill_cards[#visible_skill_cards + 1] = sc
                    end
                end
            end
        end
    end
    local player_alc_now = 0
    local player_alc_max = 0
    if is_valid(player) then
        local pst = safe_get(player, "DrinkerStatus")
        if is_valid(pst) then
            player_alc_now = math.floor(safe_get(pst, "AlcoholCurrent") or 0)
            player_alc_max = math.floor(safe_get(pst, "AlcoholMax") or 0)
        end
    end
    local skill_lib = nil
    pcall(function()
        local cand = StaticFindObject("/Script/Bacchus.Default__BCS_SkillDataFunctionLibrary")
        if is_valid(cand) then skill_lib = cand end
    end)
    local world_ctx = is_valid(main_sub) and main_sub or prog_sub
    local function extract_skill_desc(item)
        if not is_valid(item) then return "", 1 end
        local rank = 1
        if is_valid(skill_lib) and is_valid(world_ctx) then
            local r, ok_r = safe_call(skill_lib, "GetEffectiveTrickRank", world_ctx, item)
            if ok_r and type(r) == "number" and r >= 1 then rank = math.floor(r) end
        end
        local best_desc = ""
        local best_rank = -1
        pcall(function()
            local sdm = safe_get(item, "SkillDataMap")
            if not sdm then return end
            sdm:ForEach(function(_, sv)
                local sd = nil
                pcall(function() sd = sv:get() end)
                if not sd then return end
                local rdm = safe_get(sd, "RankDataMap")
                if rdm then
                    rdm:ForEach(function(rk, rv)
                        local r_num = 1
                        pcall(function() r_num = math.floor(tonumber(rk:get()) or 1) end)
                        local rd = nil
                        pcall(function() rd = rv:get() end)
                        if not rd then return end
                        local txt = safe_text(safe_get(rd, "SkillDescriptionMain"))
                        if txt ~= "" then
                            if r_num == rank then
                                best_desc = txt
                                best_rank = r_num
                            elseif best_rank ~= rank and r_num <= rank and r_num > best_rank then
                                best_desc = txt
                                best_rank = r_num
                            elseif best_desc == "" then
                                best_desc = txt
                                best_rank = r_num
                            end
                        end
                    end)
                end
            end)
        end)
        best_desc = best_desc:gsub("\r\n", "\n"):gsub("%s+$", ""):gsub("^%s+", "")
        return best_desc, rank
    end

    -- Discard mode selection state (UBCS_HandDiscardSelection).
    local dsel = (discard_mode and is_valid(hand_widget)) and safe_get(hand_widget, "DiscardSelection") or nil
    local discard_req = 0
    local discard_sel_cnt = 0
    local discard_can_confirm = false
    local discard_msg = ""
    local discard_sel_indices = json.array()
    if discard_mode and is_valid(hand_widget) then
        discard_msg = safe_text(safe_get(hand_widget, "DiscardMessage"))
    end
    if is_valid(dsel) then
        local rc, ok_rc = safe_call(dsel, "GetRequiredCount")
        if ok_rc and type(rc) == "number" then discard_req = math.floor(rc) end
        local sc, ok_sc = safe_call(dsel, "GetSelectedCount")
        if ok_sc and type(sc) == "number" then discard_sel_cnt = math.floor(sc) end
        local cc, ok_cc = safe_call(dsel, "CanConfirm")
        if ok_cc and type(cc) == "boolean" then discard_can_confirm = cc end
    end

    local hand_out = json.array()
    if is_valid(prog_sub) then
        local idx = 0
        foreach_tarray(safe_get(prog_sub, "CurrentSkillItems"), function(_, item)
            if not is_valid(item) then return end
            local sid = safe_get(item, "SkillItemID")
            if type(sid) ~= "number" or sid <= 0 then return end
            local sid_int = math.floor(sid)
            local sealed = safe_get(item, "bIsSealed") == true
            local req_alc = math.floor(safe_get(item, "RequiredAlcohol") or 0)
            local req_is_pct = safe_get(item, "bRequiredAlcoholIsPercentage") == true
            local can_sel = safe_get(item, "bCanSelect") ~= false
            local can_use = (not sealed) and can_sel
            local deny_reason = nil
            if sealed then
                deny_reason = "sealed"
            elseif not can_sel then
                deny_reason = "not_selectable"
            elseif req_alc > 0 then
                local needed = req_is_pct and math.floor(player_alc_max * req_alc / 100) or req_alc
                if player_alc_now < needed then
                    can_use = false
                    deny_reason = "required_alcohol"
                end
            end
            -- Prefer live WB_MainGame_SkillCard_C:CanUse(Result, OutReason) when visible.
            for _, sc in ipairs(visible_skill_cards) do
                local sd = safe_get(sc, "SkillData")
                if is_valid(sd) and math.floor(safe_get(sd, "SkillItemID") or -1) == sid_int then
                    local out_cu = {}
                    local ok_cu = pcall(function() sc:CanUse(out_cu) end)
                    if ok_cu and type(out_cu.Result) == "boolean" then
                        can_use = out_cu.Result
                        local rcode = tonumber(out_cu.OutReason) or 0
                        if not can_use then
                            deny_reason = deny_reason_names[math.floor(rcode)] or ("denied_" .. tostring(rcode))
                        else
                            deny_reason = nil
                        end
                    elseif safe_get(sc, "CanSelect") == false then
                        can_use = false
                        deny_reason = deny_reason or "not_selectable"
                    end
                    break
                end
            end
            local desc_txt, card_rank = extract_skill_desc(item)
            local card_obj = {
                index = idx,
                skill_id = sid_int,
                name = safe_text(safe_get(item, "ItemName")),
                sealed = sealed,
                required_alcohol = req_alc,
                can_select = can_sel,
                can_use = can_use,
            }
            if card_rank > 1 then
                card_obj.rank = card_rank
            end
            if desc_txt ~= "" then
                card_obj.description = desc_txt
            end
            if not can_use and deny_reason then
                card_obj.deny_reason = deny_reason
            end
            if is_valid(dsel) then
                local is_sel, ok_is = safe_call(dsel, "IsSelected", item)
                local sel_flag = (ok_is and is_sel == true)
                card_obj.discard_selected = sel_flag
                if sel_flag then
                    discard_sel_indices[#discard_sel_indices + 1] = idx
                end
            end
            hand_out[#hand_out + 1] = json.object(card_obj)
            idx = idx + 1
        end)
    end

    -- Active bartender rules.
    local rules_out = json.array()
    if is_valid(main_sub) then
        foreach_tarray(safe_get(main_sub, "CurrentFamSkills"), function(_, fa)
            if not is_valid(fa) then return end
            local sid = safe_get(fa, "SkillItemID")
            if type(sid) == "number" and sid > 0 then
                local desc_txt = extract_skill_desc(fa)
                local rule_obj = {
                    skill_id = math.floor(sid),
                    name = safe_text(safe_get(fa, "ItemName")),
                }
                if desc_txt ~= "" then
                    rule_obj.description = desc_txt
                end
                rules_out[#rules_out + 1] = json.object(rule_obj)
            end
        end)
    end

    -- Pre-shuffle multiset.
    local dealt_out = json.array()
    if bridge.pre_shuffle_drinks then
        for i, d in ipairs(bridge.pre_shuffle_drinks) do
            dealt_out[i] = d
        end
    end

    -- 3D Exploration (SearchMode) semantic hotspot abstraction.
    local search_spots = json.array()
    local search_is_lose = false
    local search_remaining = 0
    local search_max = 0
    if search_active and is_valid(search_sub) then
        local lose_res, ok_lose = safe_call(search_sub, "IsLoseSearch")
        if ok_lose and type(lose_res) == "boolean" then
            search_is_lose = lose_res
        else
            local won_flag = safe_get(search_sub, "bIsWon")
            if type(won_flag) == "boolean" then search_is_lose = not won_flag end
        end
        search_remaining = math.floor(safe_get(search_sub, "CurrentCanSearchCount") or 0)
        search_max = math.floor(safe_get(search_sub, "MaxSearchCount") or 0)
        local active_rabbit_raw, ok_rab = safe_call(search_sub, "GetActiveRabbitSpot")
        local active_rabbit_pid = (ok_rab and type(active_rabbit_raw) == "number") and math.floor(active_rabbit_raw) or nil

        foreach_tarray(safe_get(search_sub, "InteractObjects"), function(_, obj)
            if not is_valid(obj) then return end
            local hidden, ok_h = safe_call(obj, "IsActorHiddenInGame")
            if ok_h and hidden == true then return end
            local pid_raw = safe_get(obj, "InteractPointID")
            local pid = (type(pid_raw) == "number") and math.floor(pid_raw) or 0
            if pid <= 0 then return end

            local label = safe_text(safe_get(obj, "InteractActionText"))
            if label == "" then
                label = safe_text(safe_get(obj, "FocusingText"))
            end

            local interacted = safe_get(obj, "bIsInteracted") == true
            local can_res, ok_can = safe_call(obj, "CanAcceptInteractInput")
            local can_interact
            if ok_can and type(can_res) == "boolean" then
                can_interact = can_res
            else
                can_interact = not interacted
            end
            -- Consumed or inactive reward spots keep CanAcceptInteractInput=true
            -- and CanInteract=true in the game, but HasAnyWardData() is false
            -- (empty RewardEffects); calling Interacted() on them crashes
            -- (e.g. ToiletMirror after taking soul, FamWallet in win search).
            -- Note: unique lose-search souls (e.g. SOULS_UNIQUE_ICE02 on ToiletMirror)
            -- and non-soul spots (ToiletPainting) live in InteractPointData rather than
            -- BCS_SoulSubsystem.SearchAssignments, so trust HasAnyWardData() when available.
            -- Non-cost lore/painting spots (bIsSpendSearchCost == false, no SoulID) stay repeatable.
            local is_reward = safe_class_short(obj):find("Reward", 1, true) ~= nil
            local repeatable_reward = (pid ~= 15 and label ~= "返回吧台" and is_reward and not is_one_time_reward_spot(obj))
            local hw_res_log = nil
            if can_interact and pid ~= 15 and label ~= "返回吧台" and is_reward then
                local hw_res, ok_hw = safe_call(obj, "HasAnyWardData")
                hw_res_log = tostring(hw_res) .. "/" .. tostring(ok_hw)
                if ok_hw and hw_res == false then
                    can_interact = false
                elseif interacted and not repeatable_reward then
                    can_interact = false
                elseif not ok_hw and search_is_lose and is_valid(soul_sub) then
                    local sr, ok_sr = safe_call(soul_sub, "GetAssignedSoul", pid)
                    if ok_sr and safe_text(sr) == "" then
                        can_interact = false
                    end
                end
            end
            if can_interact and active_rabbit_pid ~= nil
                and safe_class_short(obj):find("Rabbit", 1, true)
                and pid ~= active_rabbit_pid then
                can_interact = false
            end
            if can_interact then
                if search_is_lose and safe_get(obj, "bCanInteractWhenLose") == false then
                    can_interact = false
                elseif not (interacted and repeatable_reward) then
                    -- BP_InteractObjectReward_C:CanInteract checks IsCanSearch() && !bIsInteracted,
                    -- so skip it for repeatable non-cost lore/painting spots after first view.
                    local out_ci = {}
                    local ci_res, ok_ci = safe_call(obj, "CanInteract", out_ci)
                    local ci_val = (type(out_ci.Result) == "boolean") and out_ci.Result or ci_res
                    if ok_ci and ci_val == false then
                        can_interact = false
                    end
                end
            end
            if pid == 19 and interacted and not can_interact and not bridge.logged_pid19_state then
                bridge.logged_pid19_state = true
                log("pid=19 hidden after interact: can_input=" .. tostring(can_res) .. "/" .. tostring(ok_can)
                    .. " hw=" .. tostring(hw_res_log)
                    .. " lose_ok=" .. tostring(safe_get(obj, "bCanInteractWhenLose"))
                    .. " repeatable=" .. tostring(repeatable_reward))
            elseif pid == 19 and can_interact then
                bridge.logged_pid19_state = false
            end
            local inside_fam_room = safe_get(obj, "bInsideFamRoom") == true
            local focused = safe_get(obj, "bIsFocused") == true

            -- Strictly omniscient-only soul assignment (omitted from IPC unless ipc/enable_omniscient is present).
            local omni_soul = json.null
            if allow_omni and is_valid(soul_sub) then
                local soul_res, ok_soul = safe_call(soul_sub, "GetAssignedSoul", pid)
                if ok_soul then
                    local s_txt = safe_text(soul_res)
                    if s_txt ~= "" then omni_soul = s_txt end
                end
            end

            search_spots[#search_spots + 1] = json.object({
                point_id = pid,
                label = label,
                interacted = interacted,
                can_interact = can_interact,
                inside_fam_room = inside_fam_room,
                focused = focused,
                omniscient_soul_id = omni_soul,
            })
        end)
    end

    -- Scan active ChobiScript instances BEFORE mode selection so stale dialogue flags cannot mask search_mode/main_game.
    local debug_chobi_cmds = json.array()
    local has_active_dialogue_cmd = false
    local has_any_dialogue_cmd = false
    local active_dialogue_cmd_text = ""
    local has_wait_select_glass = false
    local has_wait_choice = false
    pcall(function()
        local seen_addr = {}
        local function add_cmd(inst)
            if not is_valid(inst) or safe_full_name(inst):find("Default__", 1, true) then return end
            local a = safe_addr(inst)
            if not a or seen_addr[a] then return end
            seen_addr[a] = true
            local st, _ = safe_call(inst, "GetState")
            local cur_cmd, ok_c = safe_call(inst, "GetCurrentCommand")
            if not ok_c or not is_valid(cur_cmd) then
                cur_cmd = safe_get(inst, "CurrentCommand")
            end
            local ccls, tag_name = "", ""
            if is_valid(cur_cmd) then
                ccls = safe_class_short(cur_cmd)
                if ccls == "BCS_ChobiCommand_WaitSelectGlass" then
                    has_wait_select_glass = true
                elseif ccls == "BCS_ChobiCommand_WaitChoice" then
                    has_wait_choice = true
                elseif ccls == "BCS_ChobiCommand_WaitNext" then
                    has_active_dialogue_cmd = true
                    has_any_dialogue_cmd = true
                elseif ccls:find("Dialogue", 1, true) then
                    has_any_dialogue_cmd = true
                    if active_dialogue_cmd_text == "" then
                        local ct = safe_text(safe_get(cur_cmd, "Text"))
                        if ct ~= "" then active_dialogue_cmd_text = ct end
                    end
                    if ccls ~= "BCS_ChobiCommand_VoiceSyncDialogue"
                        and not ccls:find("Choice", 1, true)
                        and not ccls:find("Accept", 1, true)
                        and safe_get(cur_cmd, "Auto") ~= true
                    then
                        has_active_dialogue_cmd = true
                    end
                end
                local tag_struct = safe_get(cur_cmd, "Tag")
                if tag_struct ~= nil then
                    tag_name = safe_text(safe_get(tag_struct, "TagName"))
                end
            end
            debug_chobi_cmds[#debug_chobi_cmds + 1] = json.object({
                state = tostring(st),
                cmd_class = ccls,
                tag = tag_name,
            })
        end
        local script_sub = find_subsystem("CBS_ScriptSubsystem")
        if is_valid(script_sub) then
            foreach_tarray(safe_get(script_sub, "RunningInstances"), function(_, inst)
                add_cmd(inst)
            end)
        end
    end)

    local input_lock_sub = find_subsystem("BCS_InputLockSubsystem")
    local input_locked = is_valid(input_lock_sub) and (select(1, safe_call(input_lock_sub, "IsInputLocked")) == true) or false

    local selection_enabled = is_valid(sel_sub) and (select(1, safe_call(sel_sub, "IsSelectionEnabled")) == true) or false
    local has_selectable_glass = false
    pcall(function()
        if is_valid(sel_sub) then
            local reg = safe_get(sel_sub, "RegisteredActors")
            if reg ~= nil and reg.ForEach ~= nil then
                reg:ForEach(function(k, _)
                    if has_selectable_glass then return end
                    local actor = k
                    pcall(function() actor = k:get() end)
                    if is_valid(actor) and safe_class_short(actor):find("Glass", 1, true) then
                        has_selectable_glass = true
                    end
                end)
            end
        end
    end)

    local trick_cancel_visible = false
    pcall(function()
        local tcb = is_valid(main_sub) and safe_get(main_sub, "TrickCancelButton") or nil
        if is_valid(tcb) and is_top_viewport_widget_visible(tcb) then
            trick_cancel_visible = true
            return
        end
        local ok_tc, tlist = pcall(FindAllOf, "WB_Common_TrickCancelButton_C")
        if ok_tc and type(tlist) == "table" then
            for _, w in ipairs(tlist) do
                if is_top_viewport_widget_visible(w) then
                    trick_cancel_visible = true
                    break
                end
            end
        end
    end)

    -- Determine high-level semantic mode using unified UI_MODES_SET.
    local gauge = is_valid(main_sub) and math.floor(safe_get(main_sub, "FamRuleGauge") or 0) or 0
    local gauge_max = 3
    if is_valid(main_sub) then
        local gm, ok_gm = safe_call(main_sub, "GetFamRuleGaugeMax")
        if ok_gm and type(gm) == "number" and gm >= 1 then gauge_max = math.floor(gm) end
    end
    local fam_rule_gauge_full = false
    if is_valid(main_sub) then
        local gf, ok_gf = safe_call(main_sub, "IsFamRuleGaugeFull")
        if ok_gf and type(gf) == "boolean" then
            fam_rule_gauge_full = gf
        else
            fam_rule_gauge_full = (gauge_max > 0 and gauge >= gauge_max)
        end
    end

    if top_kind and UI_MODES_SET[top_kind] then
        mode = top_kind
    elseif top_kind == "hand_choice" then
        if main_active and not in_event and not has_wait_choice and not fam_rule_gauge_full then
            mode = "board_reroll"
        else
            mode = "hand_choice"
        end
    elseif has_active_dialogue_cmd then
        mode = "dialogue"
    elseif has_wait_select_glass and main_active then
        mode = "select_glass"
    elseif dialogue_visible and dialogue_text ~= "" and not main_active and (dialogue_waiting or has_any_dialogue_cmd or input_locked or not (search_active and not search_in_event)) then
        mode = "dialogue"
    elseif search_active and (not search_in_event or not input_locked) and not main_active then
        mode = "search_mode"
    elseif main_active and not in_event then
        if discard_mode then
            mode = "discard"
        elseif top_kind == "hand_choice" then
            mode = fam_rule_gauge_full and "hand_choice" or "board_reroll"
        elseif trick_cancel_visible and (selection_enabled or has_selectable_glass) then
            mode = "trick_target"
        elseif available_phase == 1 then
            mode = "trick_phase"
        elseif available_phase == 2 then
            mode = "select_glass"
        elseif selection_enabled and has_selectable_glass then
            mode = "select_glass"
        else
            mode = "duel_waiting"
        end
    elseif dialogue_visible and dialogue_waiting and #debug_chobi_cmds == 0 then
        mode = "dialogue"
    else
        mode = "idle"
    end

    -- Enrich FamRule suggestion hand_choice with the suggested FamRule name & effect.
    if mode == "hand_choice" and main_active and fam_rule_gauge_full and type(ui_info) == "table" and is_valid(main_sub) then
        local sug_parts = {}
        for _, field_name in ipairs({ "LastSuggestedFamSkill", "LastSuggestedFamSkillPartner" }) do
            local fa = safe_get(main_sub, field_name)
            if is_valid(fa) then
                local fname = safe_text(safe_get(fa, "ItemName"))
                local fdesc = extract_skill_desc(fa)
                if fname ~= "" then
                    if fdesc ~= "" then
                        sug_parts[#sug_parts + 1] = fname .. "：" .. fdesc
                    else
                        sug_parts[#sug_parts + 1] = fname
                    end
                end
            end
        end
        if #sug_parts > 0 then
            local sug_text = "建议梵诡: " .. table.concat(sug_parts, " + ")
            local cur_t = type(ui_info.text) == "string" and ui_info.text or ""
            if cur_t == "" then
                ui_info.text = sug_text
            elseif not cur_t:find(sug_parts[1], 1, true) then
                ui_info.text = sug_text .. " | " .. cur_t
            end
        end
    end

    if mode == "board_reroll" and bridge.is_shuffled then
        bridge.is_shuffled = false
        bridge.opened_after_shuffle = {}
    end

    -- IPC-only diagnostics removed: per-snapshot FindAllOf scans crashed
    -- story dialogue confirm. Keep empty arrays for state.json compat.
    local debug_widgets = json.array()
    local debug_actors = json.array()
    local debug_input_guide = json.array()

    local coins = 0
    local coins_getcoin, coins_current = -1, -1
    if is_valid(prog_sub) then
        local c_val, ok_c = safe_call(prog_sub, "GetCoin")
        if ok_c and type(c_val) == "number" then
            coins_getcoin = math.floor(c_val)
        end
        local cur = safe_get(prog_sub, "CurrentCoins")
        if type(cur) == "number" then
            coins_current = math.floor(cur)
        end
        coins = coins_getcoin >= 0 and coins_getcoin or math.max(coins_current, 0)
    end
    local wins = is_valid(prog_sub) and math.floor(safe_get(prog_sub, "CurrentLevelWinCount") or 0) or 0
    local in_challenge, ok_ch = safe_call(prog_sub, "IsInChallengeMode")
    local turn = is_valid(main_sub) and math.floor(safe_get(main_sub, "CurrentTurn") or 0) + 1 or 0

    local help_topics, help_targets = collect_help_topics(top_w, top_kind, false)
    bridge.active_help_targets = help_targets
    local help_topics_out = json.array()
    for i, t in ipairs(help_topics) do help_topics_out[i] = t end

    if dialogue_text == "" and active_dialogue_cmd_text ~= "" then
        dialogue_text = active_dialogue_cmd_text
    end

    local settings_info = (top_kind == "settings_menu" and is_valid(top_w)) and build_settings_snapshot(top_w) or json.null

    return json.object({
        state_seq = bridge.state_seq + 1,
        mode = mode,
        active_seat = "player_1",
        in_main_game = main_active,
        in_event = in_event,
        is_challenge = ok_ch and in_challenge == true,
        available_phase = available_phase,
        is_shuffled = bridge.is_shuffled,
        round = wins + 1,
        turn = turn,
        coins = coins,
        debug_coins_getcoin = coins_getcoin,
        debug_coins_current = coins_current,
        fam_rule_gauge = gauge,
        fam_rule_gauge_max = gauge_max,
        active_fam_rules = rules_out,
        dealt_drinks = dealt_out,
        player = read_drinker_status(player),
        bartender = read_drinker_status(bartender),
        glasses = glasses_out,
        hand = hand_out,
        discard_mode = discard_mode,
        discard = json.object({
            active = discard_mode,
            required_count = discard_req,
            selected_count = discard_sel_cnt,
            can_confirm = discard_can_confirm,
            message = discard_msg,
            selected_indices = discard_sel_indices,
        }),
        search = json.object({
            active = search_active,
            in_event = search_in_event,
            is_lose_search = search_is_lose,
            remaining_searches = search_remaining,
            max_searches = search_max,
            spots = search_spots,
        }),
        dialogue = json.object({
            visible = dialogue_visible,
            waiting_for_next = (dialogue_visible or mode == "dialogue") and (has_active_dialogue_cmd or dialogue_waiting),
            text = (dialogue_visible or mode == "dialogue") and dialogue_text or "",
        }),
        ui = ui_info,
        settings = settings_info,
        help_topics = help_topics_out,
        can_open_game_menu = (function()
            if top_kind and UI_MODES_SET[top_kind] then return false end
            if is_valid(find_open_game_menu_button()) then return true end
            local ui_sub = find_subsystem("BCS_UISubsystem")
            local pc = find_player_controller()
            if is_valid(ui_sub) and is_valid(pc) then
                local can_open, ok_co = safe_call(ui_sub, "CanOpenGameMenu", pc)
                if ok_co and can_open == true then return true end
            end
            return false
        end)(),
        selection_enabled = selection_enabled,
        trick_cancel_available = trick_cancel_visible,
        debug_visible_widgets = debug_widgets,
        debug_selectable_actors = debug_actors,
        debug_chobi_cmds = debug_chobi_cmds,
        debug_input_guide = debug_input_guide,
    })
end

local function publish_snapshot()
    local snap = build_snapshot()
    local ok, err = write_atomic_json(STATE_TMP, STATE_PATH, snap)
    if not ok then return nil, err end
    bridge.state_seq = snap.state_seq
    return snap.state_seq
end

local function write_ack(cmd_id, ok, err_code, detail, state_seq)
    local written, err = write_atomic_json(ACK_TMP, ACK_PATH, json.object({
        cmd_id = cmd_id,
        ok = ok == true,
        state_seq = state_seq,
        error = err_code or json.null,
        detail = detail or "",
    }))
    if not written then log("Failed writing ack.json: " .. tostring(err)) end
end

local function same_menu(expected, current)
    if type(expected) ~= "table" or not current or current == json.null then return false end
    if expected.kind ~= current.kind or expected.text ~= current.text
       or expected.class_name ~= current.class_name then return false end
    local buttons = expected.buttons
    if type(buttons) ~= "table" or #buttons ~= #current.buttons then return false end
    for i, before in ipairs(buttons) do
        local now = current.buttons[i]
        if before.index ~= now.index or before.label ~= now.label or before.class_name ~= now.class_name
           or before.enabled ~= now.enabled or before.destructive ~= now.destructive then
            return false
        end
    end
    return true
end

local function execute_command(cmd)
    local cmd_id = cmd.cmd_id or ""
    if cmd_id == "" or cmd_id == bridge.last_cmd_id then
        return
    end
    bridge.last_cmd_id = cmd_id

    local action = tostring(cmd.action or "")
    local params = type(cmd.params) == "table" and cmd.params or {}
    local ok, err_msg = false, ""

    -- A file surviving a crash or timeout must not be replayed in a new game.
    if type(cmd.expected_state_seq) ~= "number" or cmd.expected_state_seq <= bridge.initial_seq
       or cmd.expected_state_seq > bridge.state_seq
       or type(cmd.expires_at) ~= "number" or os.time() >= cmd.expires_at then
        write_ack(cmd_id, false, "stale_frame", "Expired command or previous game session")
        return
    end
    -- Check the live widget tree on the game thread, even if the widget
    -- cached by the previous tick is still valid.
    local current = build_snapshot()
    if os.time() >= cmd.expires_at or cmd.expected_mode ~= current.mode
       or ((action == "click_nav" or cmd.expected_ui) and not same_menu(cmd.expected_ui, current.ui)) then
        write_ack(cmd_id, false, "stale_frame", "Game mode or menu changed")
        return
    end

    if action == "click_nav" then
        local idx = tonumber(params.button_index)
        if not idx then
            write_ack(cmd_id, false, "invalid_params", "button_index must be integer")
            return
        end
        local entry = bridge.active_nav_buttons[math.floor(idx) + 1]
        if not entry or not is_valid(entry.widget) then
            write_ack(cmd_id, false, "illegal_action", "button_index not available: " .. tostring(idx))
            return
        end
        if entry.enabled == false then
            write_ack(cmd_id, false, "illegal_action", "button locked/disabled: " .. tostring(idx))
            return
        end
        if is_valid(entry.widget) then
            safe_call(entry.widget, "SetKeyboardFocus")
            safe_call(entry.widget, "OnHovered")
            safe_call(entry.widget, "OnButtonHovered")
        end
        local call_ok = false
        if entry.kind == "boot_notice" then
            if is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "OnLogoMovieFinished", true)
            end
        elseif entry.use_widget_confirm and is_valid(bridge.active_ui_widget) then
            _, call_ok = safe_call(bridge.active_ui_widget, "Confirm")
            if not call_ok then
                _, call_ok = safe_call(entry.widget, "OnButtonClicked")
            end
        elseif entry.kind == "credits_dialog" and is_valid(bridge.active_ui_widget) then
            _, call_ok = safe_call(bridge.active_ui_widget, "HandleBackClicked")
            if not call_ok then
                _, call_ok = safe_call(entry.widget, "OnButtonClicked")
            end
        elseif entry.click_method == "coin_flip_press" and is_valid(bridge.active_ui_widget) then
            _, call_ok = safe_call(
                bridge.active_ui_widget,
                "BndEvt__WB_CoinFlip_Button_24_K2Node_ComponentBoundEvent_0_OnButtonPressedEvent__DelegateSignature"
            )
            if not call_ok then
                local on_clicked = safe_get(entry.widget, "OnClicked")
                if on_clicked ~= nil then
                    _, call_ok = safe_call(on_clicked, "Broadcast")
                end
            end
        elseif entry.submit_answer ~= nil and is_valid(bridge.active_ui_widget) then
            _, call_ok = safe_call(bridge.active_ui_widget, "SubmitAnswer", entry.submit_answer)
            if not call_ok then
                _, call_ok = safe_call(entry.widget, "OnButtonPressed")
                if is_valid(entry.widget) then
                    local _, ok_c = safe_call(entry.widget, "OnButtonClicked")
                    call_ok = call_ok or ok_c
                end
            end
        elseif entry.parent_handler and is_valid(entry.owner_widget or bridge.active_ui_widget) then
            local target_owner = is_valid(entry.owner_widget) and entry.owner_widget or bridge.active_ui_widget
            _, call_ok = safe_call(target_owner, entry.parent_handler)
            if not call_ok then
                local _, ok_p = safe_call(entry.widget, "OnButtonPressed")
                local ok_c = false
                if is_valid(entry.widget) then
                    _, ok_c = safe_call(entry.widget, "OnButtonClicked")
                end
                call_ok = ok_p or ok_c
            end
        end
        if not call_ok and entry.use_uinav_select and is_valid(bridge.active_ui_widget) then
            local w = bridge.active_ui_widget
            local target = entry.widget
            local function obj_fname(o)
                if not is_valid(o) then return nil end
                local ok_n, n = pcall(function() return o:GetFName():ToString() end)
                return ok_n and n or nil
            end
            local target_name = obj_fname(target)
            -- Unlock temporary LockInputAfterSelectSeconds if the menu widget just opened.
            local locked, ok_lk = safe_call(w, "IsMenuInputLocked")
            if ok_lk and locked == true then
                safe_call(w, "SetMenuInputLocked", false)
            end
            if (bridge.active_ui_kind == "game_menu" or bridge.active_ui_kind == "trick_list") and target_name == "BackButton" then
                _, call_ok = safe_call(w, "OnReturn")
            elseif is_valid(target) then
                local pc = safe_get(w, "UINavPC")
                local function cur_name()
                    return obj_fname(safe_get(w, "CurrentComponent"))
                end
                if is_valid(pc) and target_name then
                    if cur_name() ~= target_name then
                        -- Pass 1: single-axis sweep (2=Down, 3=Up, 0=Left, 1=Right).
                        for _, dir in ipairs({ 2, 3, 0, 1 }) do
                            if cur_name() == target_name then break end
                            for _ = 1, 16 do
                                local before = cur_name()
                                safe_call(pc, "NavigateInDirection", dir, 0)
                                local after = cur_name()
                                if after == target_name or after == before then break end
                            end
                        end
                    end
                    if cur_name() ~= target_name then
                        -- Pass 2: 2D grid fallback (step across rows/columns for grid menus like trick_list).
                        for _, row_dir in ipairs({ 2, 3 }) do
                            if cur_name() == target_name then break end
                            for _ = 1, 8 do
                                local before_row = cur_name()
                                safe_call(pc, "NavigateInDirection", row_dir, 0)
                                if cur_name() == target_name then break end
                                for _, col_dir in ipairs({ 1, 0 }) do
                                    if cur_name() == target_name then break end
                                    for _ = 1, 8 do
                                        local before_col = cur_name()
                                        safe_call(pc, "NavigateInDirection", col_dir, 0)
                                        local after_col = cur_name()
                                        if after_col == target_name or after_col == before_col then break end
                                    end
                                end
                                if cur_name() == target_name or cur_name() == before_row then break end
                            end
                        end
                    end
                    if cur_name() == target_name then
                        _, call_ok = safe_call(pc, "SimulateSelect")
                    else
                        err_msg = "UINav could not navigate to " .. tostring(target_name) .. " (stuck at " .. tostring(cur_name()) .. ")"
                    end
                else
                    err_msg = "UINavPC unavailable or target widget invalid for " .. tostring(target_name)
                end
            end
        end
        if not call_ok and bridge.active_ui_kind == "settings_menu" and is_valid(entry.widget) then
            local m = entry.click_method or "OnButtonClicked"
            if m == "settings_decide" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "Decide")
            elseif m == "settings_close" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "RequestClose")
            elseif m == "settings_default" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "ResetCurrentTabToDefaults")
            end
            local lang_idx = { English = 0, ["日本語"] = 1, ["简体中文"] = 2, ["繁體中文"] = 3, ["한국어"] = 4, ["Русский"] = 5, ["Français"] = 6, Deutsch = 7, ["Español (España)"] = 8, ["Español (Latinoamérica)"] = 9, Italiano = 10, ["Português (Brasil)"] = 11, Polski = 12, ["Türkçe"] = 13, ["ไทย"] = 14 }
            if not call_ok and entry.label and lang_idx[entry.label] ~= nil then
                local vm = safe_get(bridge.active_ui_widget, "ViewModel")
                if is_valid(vm) then
                    local _, ok_set = safe_call(vm, "SetSelectedIndex", 9, lang_idx[entry.label])
                    local vt, _ = safe_call(vm, "GetValueText", 9)
                    local _, ok_commit = safe_call(vm, "Commit")
                    local _, ok_decide = safe_call(bridge.active_ui_widget, "Decide")
                    log("settings SetLanguage " .. entry.label .. " ok=" .. tostring(ok_set) .. " val=" .. safe_text(vt) .. " commit=" .. tostring(ok_commit) .. " decide=" .. tostring(ok_decide))
                    if ok_set then call_ok = true end
                end
            end
            if not call_ok then
                local item_v = safe_get(entry.widget, "Item")
                if type(item_v) == "number" then
                    local vm = safe_get(bridge.active_ui_widget, "ViewModel")
                    if is_valid(vm) then
                        local _, ok_step = safe_call(vm, "StepSelectedIndex", item_v, 1)
                        local vt, _ = safe_call(vm, "GetValueText", item_v)
                        log("settings StepSelectedIndex item=" .. tostring(item_v) .. " ok=" .. tostring(ok_step) .. " val=" .. safe_text(vt))
                        if ok_step then call_ok = true end
                    end
                end
            end
            if not call_ok and is_valid(bridge.active_ui_widget) then
                local tab_index = { TabBasic = 0, TabSound = 1, TabLanguage = 2 }
                local tab_pressed_fn = { TabBasic = "OnSectionButtonPressed1", TabSound = "OnSectionButtonPressed2", TabLanguage = "OnSectionButtonPressed3" }
                local tname = ""
                local ok_fn, fnv = pcall(function() return entry.widget:GetFName():ToString() end)
                if ok_fn then tname = fnv end
                if tab_index[tname] ~= nil then
                    local target_idx = tab_index[tname]
                    local _, ok_goto = safe_call(bridge.active_ui_widget, "GoToSection", target_idx)
                    local cur_tab, ok_cur = safe_call(bridge.active_ui_widget, "GetCurrentTab")
                    log("settings GoToSection " .. tname .. "(" .. tostring(target_idx) .. ") ok=" .. tostring(ok_goto) .. " current=" .. tostring(cur_tab) .. "/" .. tostring(ok_cur))
                    if not (ok_cur and cur_tab == target_idx) then
                        local _, ok_btn = safe_call(bridge.active_ui_widget, tab_pressed_fn[tname])
                        cur_tab, ok_cur = safe_call(bridge.active_ui_widget, "GetCurrentTab")
                        log("settings " .. tab_pressed_fn[tname] .. " ok=" .. tostring(ok_btn) .. " current=" .. tostring(cur_tab) .. "/" .. tostring(ok_cur))
                    end
                    local switcher = safe_get(bridge.active_ui_widget, "UINavSwitcher")
                    if is_valid(switcher) then
                        local sw_idx, ok_sw_get = safe_call(switcher, "GetActiveWidgetIndex")
                        if not (ok_sw_get and sw_idx == target_idx) then
                            local _, ok_sw_set = safe_call(switcher, "SetActiveWidgetIndex", target_idx)
                            log("settings UINavSwitcher SetActiveWidgetIndex(" .. tostring(target_idx) .. ") ok=" .. tostring(ok_sw_set))
                        else
                            log("settings UINavSwitcher active=" .. tostring(sw_idx))
                        end
                    end
                    if ok_cur and cur_tab == target_idx then
                        call_ok = true
                    else
                        local _, ok_sel = safe_call(entry.widget, "SetTabSelected", true)
                        log("settings fallback SetTabSelected " .. tname .. " ok=" .. tostring(ok_sel))
                        if ok_goto or ok_sel then call_ok = true end
                    end
                end
            end
            if not call_ok then
                for _, dn in ipairs({"OnClicked", "OnPressed", "OnButtonClicked", "OnSelect", "OnSelected"}) do
                    local d = safe_get(entry.widget, dn)
                    if d ~= nil then
                        local _, ok_b = safe_call(d, "Broadcast")
                        log("settings click delegate " .. dn .. " ok=" .. tostring(ok_b))
                        if ok_b then call_ok = true; break end
                    end
                end
            end
            if not call_ok and is_valid(bridge.active_ui_widget) then
                for _, hn in ipairs({"OnTabClicked", "OnTabSelected", "SelectTab", "ChangeTab", "OnClickedTab", "HandleTabClicked"}) do
                    if call_ok then break end
                    local _, ok_h = safe_call(bridge.active_ui_widget, hn, entry.widget)
                    log("settings click parent " .. hn .. " ok=" .. tostring(ok_h))
                    if ok_h then call_ok = true; break end
                end
            end
        end
        if not call_ok and entry.choice_index ~= nil and is_valid(bridge.active_ui_widget) then
            -- Last-resort fallback for choice_list if UINavPC is unavailable.
            local ok_wc, wc_list = pcall(FindAllOf, "BCS_ChobiCommand_WaitChoice")
            if ok_wc and type(wc_list) == "table" then
                for _, wc in ipairs(wc_list) do
                    if is_valid(wc) and same_obj(safe_get(wc, "ActiveWidget"), bridge.active_ui_widget) then
                        _, call_ok = safe_call(wc, "HandleChoiceSelected", entry.choice_index)
                        if call_ok then break end
                    end
                end
            end
        elseif not call_ok then
            local m = entry.click_method or "OnButtonClicked"
            if m == "settings_decide" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "Decide")
            elseif m == "settings_close" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "RequestClose")
            elseif m == "settings_default" and is_valid(bridge.active_ui_widget) then
                _, call_ok = safe_call(bridge.active_ui_widget, "ResetCurrentTabToDefaults")
            elseif m == "help_open" and is_valid(entry.widget) then
                local _, ok_hc = safe_call(entry.widget, "HandleClicked")
                if ok_hc then
                    call_ok = true
                else
                    local _, ok_oh = safe_call(entry.widget, "OpenHelp")
                    call_ok = ok_oh
                end
                log("help_open HandleClicked/OpenHelp ok=" .. tostring(call_ok))
            end
            if not call_ok then
                if m == "OnButtonClicked" or m == "settings_decide" or m == "settings_close" or m == "settings_default" then
                    local _, ok_p = safe_call(entry.widget, "OnButtonPressed")
                    local ok_c = false
                    if is_valid(entry.widget) then
                        _, ok_c = safe_call(entry.widget, "OnButtonClicked")
                    end
                    call_ok = ok_p or ok_c
                else
                    _, call_ok = safe_call(entry.widget, m)
                end
            end
        end
        if call_ok then
            ok = true
        elseif err_msg == "" then
            err_msg = tostring(entry.click_method or "OnButtonClicked") .. " failed on " .. tostring(entry.class_name)
        end

    elseif action == "set_setting" then
        if bridge.active_ui_kind ~= "settings_menu" or not is_valid(bridge.active_ui_widget) then
            write_ack(cmd_id, false, "illegal_action", "settings_menu not active")
            return
        end
        local w = bridge.active_ui_widget
        local vm = safe_get(w, "ViewModel")
        if not is_valid(vm) then
            write_ack(cmd_id, false, "illegal_action", "settings ViewModel unavailable")
            return
        end
        local item_key = tostring(params.item or "")
        local item_id = SETTING_KEY_TO_ID[item_key]
        if item_id == nil then
            write_ack(cmd_id, false, "invalid_params", "unknown setting item=" .. item_key)
            return
        end
        local idx_num = tonumber(params.index)
        if idx_num == nil or idx_num < 0 or math.floor(idx_num) ~= idx_num then
            write_ack(cmd_id, false, "invalid_params", "index must be a non-negative integer")
            return
        end
        idx_num = math.floor(idx_num)
        local en_res, ok_en = safe_call(vm, "IsItemEnabled", item_id)
        if ok_en and en_res == false then
            write_ack(cmd_id, false, "illegal_action", "setting item is disabled: " .. item_key)
            return
        end
        local _, ok_set = safe_call(vm, "SetSelectedIndex", item_id, idx_num)
        if ok_set then
            safe_call(w, "OnSettingValuesChanged")
            ok = true
            log("set_setting " .. item_key .. "(" .. tostring(item_id) .. ") -> " .. tostring(idx_num))
        else
            err_msg = "ViewModel:SetSelectedIndex failed for " .. item_key
        end

    elseif action == "settings_save" then
        if bridge.active_ui_kind ~= "settings_menu" or not is_valid(bridge.active_ui_widget) then
            write_ack(cmd_id, false, "illegal_action", "settings_menu not active")
            return
        end
        local w = bridge.active_ui_widget
        local vm = safe_get(w, "ViewModel")
        if not is_valid(vm) then
            write_ack(cmd_id, false, "illegal_action", "settings ViewModel unavailable")
            return
        end
        local _, ok_commit = safe_call(vm, "Commit")
        local _, ok_decide = safe_call(w, "Decide")
        ok = ok_commit or ok_decide
        log("settings_save commit=" .. tostring(ok_commit) .. " decide=" .. tostring(ok_decide))
        if not ok then err_msg = "settings_save failed" end

    elseif action == "settings_reset" then
        if bridge.active_ui_kind ~= "settings_menu" or not is_valid(bridge.active_ui_widget) then
            write_ack(cmd_id, false, "illegal_action", "settings_menu not active")
            return
        end
        local w = bridge.active_ui_widget
        local vm = safe_get(w, "ViewModel")
        if not is_valid(vm) then
            write_ack(cmd_id, false, "illegal_action", "settings ViewModel unavailable")
            return
        end
        local tab_key = tostring(params.tab or "")
        local tab_idx = SETTING_TAB_TO_ID[tab_key]
        if tab_idx == nil then
            write_ack(cmd_id, false, "invalid_params", "tab must be basic, sound, or language")
            return
        end
        local _, ok_rst = safe_call(vm, "ResetTabToDefaults", tab_idx)
        if ok_rst then
            safe_call(w, "OnSettingValuesChanged")
            ok = true
            log("settings_reset tab=" .. tab_key .. "(" .. tostring(tab_idx) .. ")")
        else
            err_msg = "ViewModel:ResetTabToDefaults failed for tab=" .. tab_key
        end

    elseif action == "ui_back" then
        local w = bridge.active_ui_widget
        if is_valid(w) then
            if bridge.active_ui_kind == "credits_dialog" then
                _, ok = safe_call(w, "HandleBackClicked")
            elseif bridge.active_ui_kind == "settings_menu" then
                _, ok = safe_call(w, "RequestClose")
            elseif bridge.active_ui_kind == "confirm_dialog" or bridge.active_ui_kind == "difficulty_select" then
                _, ok = safe_call(w, "SubmitAnswer", false)
            elseif bridge.active_ui_kind == "game_menu" then
                _, ok = safe_call(w, "OnReturn")
            end
            if not ok then
                _, ok = safe_call(w, "OnReturn")
            end
        end
        if not ok then err_msg = "No active widget accepted ui_back" end

    elseif action == "board_accept" or action == "board_reroll" then
        local want_accept = (action == "board_accept")
        -- On WB_Choise_C: Left = 更改 (Reroll), Right = 就是它了 (Accept).
        local want_left = not want_accept
        local w = bridge.active_ui_widget
        if is_valid(w) and bridge.active_ui_kind == "hand_choice" then
            local handler = want_left
                and "BndEvt__WB_Choise_NavButtonLeft_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature"
                or "BndEvt__WB_Choise_NavButtonRight_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature"
            _, ok = safe_call(w, handler)
            if not ok then
                local btn = safe_get(w, want_left and "NavButtonLeft" or "NavButtonRight")
                local _, ok_p = safe_call(btn, "OnButtonPressed")
                local ok_c = false
                if is_valid(btn) then
                    _, ok_c = safe_call(btn, "OnButtonClicked")
                end
                ok = ok_p or ok_c
            end
            if not ok then err_msg = "NavButton click failed" end
        else
            -- Fallback: invoke Accept / Reroll on active PlayDrinkToBoard ability.
            local ok_f, list = pcall(FindAllOf, "GA_MainGameState_PlayDrinkToBoard_C")
            if ok_f and type(list) == "table" then
                for _, ab in ipairs(list) do
                    if is_valid(ab) and not safe_full_name(ab):find("Default__", 1, true) then
                        local active, ok_a = safe_call(ab, "IsActive")
                        if ok_a and active == true then
                            local _, call_ok = safe_call(ab, want_accept and "Accept" or "Reroll")
                            ok = call_ok
                            break
                        end
                    end
                end
            end
            if not ok then err_msg = "No active PlayDrinkToBoard / HandChoiceWidget found" end
        end

    elseif action == "select_glass" then
        local slot = tostring(params.slot or "")
        local getter_map = { left = "GetGlassLeft", center = "GetGlassCenter", right = "GetGlassRight" }
        local getter = getter_map[slot]
        if not getter then
            write_ack(cmd_id, false, "invalid_params", "slot must be left/center/right")
            return
        end
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        local handler = is_valid(main_sub) and safe_get(main_sub, "GlassPlacementHandler") or nil
        local player = is_valid(main_sub) and safe_get(main_sub, "Player") or nil
        local glass, ok_g = safe_call(handler, getter)
        if not ok_g or not is_valid(glass) then
            write_ack(cmd_id, false, "illegal_action", "Glass not present in slot: " .. slot)
            return
        end
        local sel_sub = find_subsystem("BCS_ActorSelectionSubsystem")
        local in_trick_target = safe_get(glass, "WaitSelectForSkill") == true
        if not in_trick_target then
            pcall(function()
                local tcb = is_valid(main_sub) and safe_get(main_sub, "TrickCancelButton") or nil
                if is_valid(tcb) and is_top_viewport_widget_visible(tcb) then
                    in_trick_target = true
                    return
                end
                local ok_tc, tlist = pcall(FindAllOf, "WB_Common_TrickCancelButton_C")
                if ok_tc and type(tlist) == "table" then
                    for _, w in ipairs(tlist) do
                        if is_top_viewport_widget_visible(w) then
                            in_trick_target = true
                            break
                        end
                    end
                end
            end)
        end
        if is_valid(sel_sub) then
            safe_call(sel_sub, "SetSelectedActor", glass)
        end
        if in_trick_target then
            -- 1. Try native mouse-click Blueprint event on BP_Glass_C (exact human input path).
            safe_call(glass, "ReceiveActorBeginCursorOver")
            local click_ok, click_err = pcall(function()
                local fn = glass.ReceiveActorOnClicked
                if fn == nil then error("missing ReceiveActorOnClicked") end
                fn(glass, { KeyName = FName("LeftMouseButton") })
            end)
            local still_waiting = safe_get(glass, "WaitSelectForSkill") == true
            if click_ok and not still_waiting then
                ok = true
                log("select_glass trick_target: ReceiveActorOnClicked succeeded for " .. slot)
            else
                -- 2. Fallback: invoke OnSelected / OnSelectedGlass directly on the active GA_SkillEffect_SelectGlass_* ability.
                local ga_specs = {
                    { cls = "GA_SkillEffect_SelectGlass_CheckGlassAlcohol_C", fn = "OnSelected" },
                    { cls = "GA_SkillEffect_SelectGlass_RemoveGlass_C", fn = "OnSelected" },
                    { cls = "GA_SkillEffect_SelectGlass_ChangeDrinkByCoinflip_C", fn = "OnSelected" },
                    { cls = "GA_SkillEffect_SelectGlass_MultiplyAlcohol_C", fn = "OnSelectedGlass" },
                }
                local found_active_ga = false
                for _, spec in ipairs(ga_specs) do
                    local ok_f, glist = pcall(FindAllOf, spec.cls)
                    if ok_f and type(glist) == "table" then
                        for _, ga in ipairs(glist) do
                            if is_valid(ga) and not safe_full_name(ga):find("Default__", 1, true) then
                                local is_act, ok_a = safe_call(ga, "IsActive")
                                if ok_a and is_act == true then
                                    found_active_ga = true
                                    local _, ok_cb = safe_call(ga, spec.fn, glass)
                                    if ok_cb then
                                        ok = true
                                        log("select_glass trick_target: " .. spec.cls .. ":" .. spec.fn .. " succeeded for " .. slot)
                                        break
                                    end
                                end
                            end
                        end
                    end
                    if ok then break end
                end
                if not ok and click_ok and not found_active_ga then
                    -- ReceiveActorOnClicked succeeded and no GA_SkillEffect_SelectGlass_* remains active.
                    ok = true
                    log("select_glass trick_target: ReceiveActorOnClicked completed (no active GA) for " .. slot)
                elseif not ok then
                    err_msg = "trick_target select_glass failed (click_ok=" .. tostring(click_ok)
                        .. ", still_waiting=" .. tostring(still_waiting)
                        .. ", active_ga=" .. tostring(found_active_ga)
                        .. ", click_err=" .. tostring(click_err) .. ")"
                    log(err_msg)
                end
            end
        else
            local _, ok_sel = safe_call(glass, "Select", player)
            ok = ok_sel
            if not ok then err_msg = "ABCS_Glass:Select failed" end
        end

    elseif action == "cancel_trick" then
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        local tcb = is_valid(main_sub) and safe_get(main_sub, "TrickCancelButton") or nil
        if not (is_valid(tcb) and is_top_viewport_widget_visible(tcb)) then
            local ok_tc, tlist = pcall(FindAllOf, "WB_Common_TrickCancelButton_C")
            if ok_tc and type(tlist) == "table" then
                for _, w in ipairs(tlist) do
                    if is_top_viewport_widget_visible(w) then
                        tcb = w
                        break
                    end
                end
            end
        end
        if is_valid(tcb) then
            local _, ok_h = safe_call(tcb, "HandleButtonClicked")
            ok = ok_h
            if not ok then
                local _, ok_c = safe_call(tcb, "OnButtonClicked")
                ok = ok_c
            end
        end
        if not ok then
            local ok_rs, rlist = pcall(FindAllOf, "BCS_RunSkillWidget")
            if ok_rs and type(rlist) == "table" then
                for _, rw in ipairs(rlist) do
                    if is_valid(rw) and not safe_full_name(rw):find("Default__", 1, true) then
                        local _, ok_cc = safe_call(rw, "CancelByTrickCancel")
                        if ok_cc then ok = true; break end
                    end
                end
            end
        end
        if not ok and is_valid(main_sub) then
            local _, ok_cl = safe_call(main_sub, "CloseTrickCancelWindow")
            ok = ok_cl
        end
        if not ok then err_msg = "cancel_trick failed" end

    elseif action == "use_trick" then
        local idx = tonumber(params.index)
        if not idx then
            write_ack(cmd_id, false, "invalid_params", "index must be integer")
            return
        end
        idx = math.floor(idx)

        local bs = nil
        local ok_b, blist = pcall(FindAllOf, "WB_MainGame_BeforeStart_V2_C")
        if ok_b and type(blist) == "table" then
            for i = #blist, 1, -1 do
                if is_top_viewport_widget_visible(blist[i]) then
                    bs = blist[i]
                    break
                end
            end
        end

        local prog_sub = find_subsystem("BCS_PlayerProgressSubsystem")
        local hand_items = {}
        if is_valid(prog_sub) then
            foreach_tarray(safe_get(prog_sub, "CurrentSkillItems"), function(_, item)
                if not is_valid(item) then return end
                local sid = safe_get(item, "SkillItemID")
                if type(sid) == "number" and sid > 0 then
                    hand_items[#hand_items + 1] = { item = item, skill_id = math.floor(sid) }
                end
            end)
        end
        local hand_count = #hand_items
        local want_entry = hand_items[idx + 1]
        local want_sid = want_entry and want_entry.skill_id or nil

        local target_card = nil
        local want_name = (hand_count >= 1 and hand_count <= 5) and ("Card_" .. tostring(hand_count) .. tostring(idx + 1)) or nil
        local by_name_card = nil
        local visible_selectable = {}
        local ok_sc, slist = pcall(FindAllOf, "WB_MainGame_SkillCard_C")
        if ok_sc and type(slist) == "table" then
            for _, sc in ipairs(slist) do
                if is_valid(sc) and not safe_full_name(sc):find("Default__", 1, true) then
                    local vis, ok_v = safe_call(sc, "IsVisible")
                    if ok_v and vis == true then
                        local sd = safe_get(sc, "SkillData")
                        if want_sid and is_valid(sd) and math.floor(safe_get(sd, "SkillItemID") or -1) == want_sid then
                            target_card = sc
                            break
                        end
                        local short_nm = safe_full_name(sc):match("[^.:]+$") or ""
                        if want_name and short_nm == want_name then
                            by_name_card = sc
                        end
                        if safe_get(sc, "CanSelect") == true then
                            visible_selectable[#visible_selectable + 1] = sc
                        end
                    end
                end
            end
        end
        if not is_valid(target_card) and is_valid(by_name_card) then
            target_card = by_name_card
        end
        if not is_valid(target_card) and idx == 0 and is_valid(bs) then
            local fc = safe_get(bs, "FirstComponent")
            if is_valid(fc) and safe_class_short(fc) == "WB_MainGame_SkillCard_C" then
                target_card = fc
            end
        end
        if not is_valid(target_card) and visible_selectable[idx + 1] ~= nil then
            target_card = visible_selectable[idx + 1]
        end

        if is_valid(target_card) then
            local out_cu = {}
            local ok_cu = pcall(function() target_card:CanUse(out_cu) end)
            if ok_cu and out_cu.Result == false then
                local rcode = tonumber(out_cu.OutReason) or 0
                write_ack(cmd_id, false, "illegal_action", "trick cannot be used (deny_reason=" .. tostring(rcode) .. ")")
                return
            end
            if safe_get(target_card, "CanSelect") == false then
                write_ack(cmd_id, false, "illegal_action", "trick card is not selectable")
                return
            end
            local _, ok_p = safe_call(target_card, "Pressed")
            ok = ok_p
            if not ok and is_valid(bs) then
                local _, ok_ev = safe_call(bs, "OnSelected_Event", target_card)
                ok = ok_ev
            end
        elseif not is_valid(bs) then
            local main_sub = find_subsystem("BCS_MainGameSubsystem")
            local player = is_valid(main_sub) and safe_get(main_sub, "Player") or nil
            local skill_comp = is_valid(player) and safe_get(player, "DrinkerSkill") or nil
            if is_valid(skill_comp) then
                local _, ok_act = safe_call(skill_comp, "ActivateSkillItem", idx)
                ok = ok_act
            end
        end
        if not ok then err_msg = "use_trick failed for index " .. tostring(idx) end

    elseif action == "skip_trick" then
        local bs = nil
        local ok_b, blist = pcall(FindAllOf, "WB_MainGame_BeforeStart_V2_C")
        if ok_b and type(blist) == "table" then
            for i = #blist, 1, -1 do
                if is_top_viewport_widget_visible(blist[i]) then
                    bs = blist[i]
                    break
                end
            end
        end
        if is_valid(bs) then
            local _, ok_s = safe_call(
                bs,
                "BndEvt__WB_MainGame_BeforeStart_V2_WB_ChoiseHandItem_Right_K2Node_ComponentBoundEvent_1_OnPressedRight__DelegateSignature"
            )
            ok = ok_s
        end
        if not ok then err_msg = "WB_MainGame_BeforeStart_V2_C skip handler failed" end

    elseif action == "toggle_discard" then
        local idx = math.floor(tonumber(params.index) or -1)
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        local prog_sub = find_subsystem("BCS_PlayerProgressSubsystem")
        local director = is_valid(main_sub) and safe_get(main_sub, "MainGameDirector") or nil
        local hw = is_valid(director) and safe_get(director, "HandCardsWidget") or nil
        local dsel = (is_valid(hw) and safe_get(hw, "bDiscardMode") == true) and safe_get(hw, "DiscardSelection") or nil
        if not is_valid(dsel) then
            write_ack(cmd_id, false, "illegal_action", "not in discard mode")
            return
        end
        local target_item = nil
        local cur = 0
        foreach_tarray(safe_get(dsel, "AvailableItems"), function(_, it)
            if is_valid(it) then
                if cur == idx then target_item = it end
                cur = cur + 1
            end
        end)
        if not is_valid(target_item) and is_valid(prog_sub) then
            cur = 0
            foreach_tarray(safe_get(prog_sub, "CurrentSkillItems"), function(_, it)
                if is_valid(it) and type(safe_get(it, "SkillItemID")) == "number" and safe_get(it, "SkillItemID") > 0 then
                    if cur == idx then target_item = it end
                    cur = cur + 1
                end
            end)
        end
        if not is_valid(target_item) then
            write_ack(cmd_id, false, "invalid_params", "invalid discard card index " .. tostring(idx))
            return
        end
        local _, ok_t = safe_call(dsel, "Toggle", target_item)
        if ok_t then
            safe_call(hw, "RefreshDiscardVisuals")
            ok = true
        else
            err_msg = "DiscardSelection:Toggle failed for index " .. tostring(idx)
        end

    elseif action == "confirm_discard" then
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        local director = is_valid(main_sub) and safe_get(main_sub, "MainGameDirector") or nil
        local hw = is_valid(director) and safe_get(director, "HandCardsWidget") or nil
        if is_valid(hw) then
            local dsel = safe_get(hw, "DiscardSelection")
            if is_valid(dsel) then
                local cc, ok_cc = safe_call(dsel, "CanConfirm")
                if ok_cc and cc == false then
                    local sc = select(1, safe_call(dsel, "GetSelectedCount")) or 0
                    local rc = select(1, safe_call(dsel, "GetRequiredCount")) or 0
                    write_ack(cmd_id, false, "illegal_action", "discard selection incomplete (" .. tostring(sc) .. "/" .. tostring(rc) .. ")")
                    return
                end
            end
            local _, ok_c = safe_call(hw, "ConfirmDiscard")
            ok = ok_c
        end
        if not ok then err_msg = "ConfirmDiscard failed" end

    elseif action == "dialogue_next" then
        local dlg_sub = find_subsystem("BCS_DialogueSubsystem")
        local waiting, ok_w = safe_call(dlg_sub, "IsWaitingForNext")
        local req_id, ok_r = safe_call(dlg_sub, "GetDialogueRequestId")
        if is_valid(dlg_sub) and not (ok_w and waiting == true) and ok_r and type(req_id) == "number" then
            local _, ok_rev = safe_call(dlg_sub, "RequestCompleteDialogueTextReveal", math.floor(req_id))
            ok = ok_rev
            -- Reveal-complete alone does not advance prompt lines (e.g. round-open
            -- "呃……！！"); also inject IA_Common_Next like the waiting branch.
            local ia_next = StaticFindObject("/Game/Bacchus/Gameplay/Input/IA_Common_Next.IA_Common_Next")
            if is_valid(ia_next) then
                local ok_inj = inject_action_tap(ia_next)
                log("dialogue_next reveal+tap IA_Common_Next ok=" .. tostring(ok_inj))
                if ok_inj then ok = true end
            end
        else
            local candidates = {}
            local seen_addr = {}
            local function add_inst(inst)
                if not is_valid(inst) then return end
                if safe_full_name(inst):find("Default__", 1, true) then return end
                local a = safe_addr(inst)
                if not a or seen_addr[a] then return end
                seen_addr[a] = true
                candidates[#candidates + 1] = inst
            end

            local script_sub = find_subsystem("CBS_ScriptSubsystem")
            if is_valid(script_sub) then
                foreach_tarray(safe_get(script_sub, "RunningInstances"), function(_, inst)
                    add_inst(inst)
                end)
            end
            local ok_all, all_inst = pcall(FindAllOf, "CBS_ScriptInstance")
            if ok_all and type(all_inst) == "table" then
                for _, inst in ipairs(all_inst) do
                    add_inst(inst)
                end
            end

            local seen_cmds = {}
            local voice_busy = false
            local wait_next_cmd = nil
            for _, inst in ipairs(candidates) do
                local cur_cmd, ok_c = safe_call(inst, "GetCurrentCommand")
                if not ok_c or not is_valid(cur_cmd) then
                    cur_cmd = safe_get(inst, "CurrentCommand")
                end
                if is_valid(cur_cmd) then
                    local ccls = safe_class_short(cur_cmd)
                    seen_cmds[#seen_cmds + 1] = ccls
                    if ccls == "BCS_ChobiCommand_WaitNext" then
                        wait_next_cmd = cur_cmd
                    end
                    if ccls:find("Dialogue", 1, true)
                        and ccls ~= "BCS_ChobiCommand_VoiceSyncDialogue"
                        and not ccls:find("Choice", 1, true)
                        and not ccls:find("Accept", 1, true)
                        and safe_get(cur_cmd, "Auto") ~= true
                    then
                        -- Never cut active voice: report busy so the caller waits.
                        local vc = safe_get(cur_cmd, "VoiceComponent")
                        local playing, ok_p = false, false
                        if is_valid(vc) then
                            playing, ok_p = safe_call(vc, "IsPlaying")
                        end
                        if ok_p and playing == true then
                            voice_busy = true
                            err_msg = "voice still playing; wait before dialogue_next"
                        end
                    end
                else
                    seen_cmds[#seen_cmds + 1] = "<nil>"
                end
            end

            if not voice_busy then
                -- Primary path: ALWAYS inject native IA_Common_Next tap (matching Space/Enter/Click).
                -- Calling FinishExecute() directly on BCS_ChobiCommand_DialogueNoVoice/Dialogue
                -- bypasses the native handler, skips multi-line scripts (e.g. ToiletPainting),
                -- and corrupts script/reward completion state (causing a crash on re-interact).
                local injected = false
                local ia_next = StaticFindObject("/Game/Bacchus/Gameplay/Input/IA_Common_Next.IA_Common_Next")
                if not is_valid(ia_next) then
                    local ok_ia, ia_list = pcall(FindAllOf, "InputAction")
                    if ok_ia and type(ia_list) == "table" then
                        for _, ia in ipairs(ia_list) do
                            if is_valid(ia) and safe_full_name(ia):find("IA_Common_Next", 1, true) then
                                ia_next = ia
                                break
                            end
                        end
                    end
                end
                if is_valid(ia_next) then
                    local ok_inj = inject_action_tap(ia_next)
                    log("dialogue_next tap IA_Common_Next ok=" .. tostring(ok_inj)
                        .. " waiting=" .. tostring(waiting)
                        .. " seen=" .. table.concat(seen_cmds, ","))
                    if ok_inj then
                        injected = true
                        ok = true
                    end
                else
                    log("dialogue_next IA_Common_Next not found; seen=" .. table.concat(seen_cmds, ","))
                end

                -- Fallback ONLY for plain WaitNext when IA_Common_Next injection is unavailable.
                if not injected and is_valid(wait_next_cmd) then
                    local _, ok_fin = safe_call(wait_next_cmd, "FinishExecute")
                    if ok_fin then
                        ok = true
                        log("dialogue_next fallback FinishExecute(WaitNext) seen=" .. table.concat(seen_cmds, ","))
                    end
                end

                -- Fallback for reward_accept banner when IA_Common_Next is unavailable.
                if not ok and not injected and bridge.active_ui_kind == "reward_accept" and is_valid(bridge.active_ui_widget) then
                    local on_bp = safe_get(bridge.active_ui_widget, "OnButtonPressed")
                    if on_bp ~= nil then
                        local _, ok_bp = safe_call(on_bp, "Broadcast")
                        if ok_bp then
                            ok = true
                            log("dialogue_next fallback reward_accept.OnButtonPressed Broadcast")
                        end
                    end
                end
                if not ok and not injected and is_valid(dlg_sub) then
                    local req, ok_req = safe_call(dlg_sub, "GetDialogueRequestId")
                    local rid = (ok_req and type(req) == "number") and math.floor(req) or nil
                    for _, method in ipairs({
                        "BroadcastFinishDialogueTextAnimationForRequest",
                        "BroadcastFinishDialogueTextAnimation",
                        "NotifyDialogueTextRevealed",
                        "RequestCompleteDialogueTextReveal",
                    }) do
                        local _, ok_m = safe_call(dlg_sub, method, rid)
                        if ok_m then
                            ok = true
                            log("dialogue_next fallback via dlg_sub." .. method)
                            break
                        end
                    end
                    local ok_pc, pcs = pcall(FindAllOf, "PlayerController")
                    if ok_pc and type(pcs) == "table" then
                        for _, pc in ipairs(pcs) do
                            if is_valid(pc) and not safe_full_name(pc):find("Default__", 1, true) then
                                local _, ok_on = safe_call(pc, "OnNext")
                                log("dialogue_next fallback pc.OnNext ok=" .. tostring(ok_on))
                                if ok_on then ok = true end
                                break
                            end
                        end
                    end
                end
            end

            if not ok and not voice_busy then
                -- Race guard: if dialogue already advanced/closed on its own before command arrived, treat as idempotent success.
                local still_wait, ok_sw = safe_call(dlg_sub, "IsWaitingForNext")
                if not (ok_sw and still_wait == true) then
                    ok = true
                    log("dialogue_next race absorbed (already advanced); seen=" .. table.concat(seen_cmds, ","))
                else
                    if not err_msg then
                        err_msg = "No active dialogue command finished; seen=" .. table.concat(seen_cmds, ",")
                    end
                    log("dialogue_next miss: " .. err_msg)
                end
            end
        end

    elseif action == "wait" then
        ok = true

    elseif action == "bartender_select_glass" then
        -- Dual-seat stub for future demon/bartender AI takeover (Phase 3).
        local slot = tostring(params.slot or "")
        local getter_map = { left = "GetGlassLeft", center = "GetGlassCenter", right = "GetGlassRight" }
        local getter = getter_map[slot]
        if not getter then
            write_ack(cmd_id, false, "invalid_params", "slot must be left/center/right")
            return
        end
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        local handler = is_valid(main_sub) and safe_get(main_sub, "GlassPlacementHandler") or nil
        local bartender = is_valid(main_sub) and safe_get(main_sub, "Bartender") or nil
        local glass, ok_g = safe_call(handler, getter)
        if not ok_g or not is_valid(glass) or not is_valid(bartender) then
            write_ack(cmd_id, false, "illegal_action", "Glass or Bartender unavailable for slot: " .. slot)
            return
        end
        local _, ok_sel = safe_call(glass, "Select", bartender)
        ok = ok_sel
        if not ok then err_msg = "ABCS_Glass:Select(bartender) failed" end

    elseif action == "search_interact" then
        local pid = tonumber(params.point_id)
        if not pid then
            write_ack(cmd_id, false, "invalid_params", "point_id must be integer")
            return
        end
        pid = math.floor(pid)
        local search_sub = find_subsystem("BCS_SearchModeSubsystem")
        if not is_valid(search_sub) then
            write_ack(cmd_id, false, "illegal_action", "BCS_SearchModeSubsystem not found")
            return
        end
        local target, ok_f = safe_call(search_sub, "FindInteractObject", pid)
        if not ok_f or not is_valid(target) then
            foreach_tarray(safe_get(search_sub, "InteractObjects"), function(_, obj)
                if is_valid(target) or not is_valid(obj) then return end
                local opid = safe_get(obj, "InteractPointID")
                if type(opid) == "number" and math.floor(opid) == pid then
                    target = obj
                end
            end)
        end
        if not is_valid(target) then
            write_ack(cmd_id, false, "illegal_action", "InteractObject not found for point_id=" .. tostring(pid))
            return
        end
        local hidden, ok_h = safe_call(target, "IsActorHiddenInGame")
        if ok_h and hidden == true then
            write_ack(cmd_id, false, "illegal_action", "spot is hidden for point_id=" .. tostring(pid))
            return
        end
        local lose_res, ok_lose = safe_call(search_sub, "IsLoseSearch")
        local is_lose_search = (ok_lose and lose_res == true) or (not ok_lose and safe_get(search_sub, "bIsWon") == false)
        if is_lose_search and safe_get(target, "bCanInteractWhenLose") == false then
            write_ack(cmd_id, false, "illegal_action", "spot unavailable in lose search for point_id=" .. tostring(pid))
            return
        end
        if safe_class_short(target):find("Rabbit", 1, true) then
            local active_rabbit_raw, ok_rab = safe_call(search_sub, "GetActiveRabbitSpot")
            if ok_rab and type(active_rabbit_raw) == "number" and math.floor(active_rabbit_raw) ~= pid then
                write_ack(cmd_id, false, "illegal_action", "rabbit spot not active for point_id=" .. tostring(pid))
                return
            end
        end
        -- Re-interacting a consumed/inactive reward object crashes the game
        -- (e.g. ToiletMirror after taking soul, FamWallet in win search).
        -- Non-cost lore/painting spots (bIsSpendSearchCost == false, no SoulID) stay repeatable.
        local is_reward = safe_class_short(target):find("Reward", 1, true) ~= nil
        local lbl = safe_text(safe_get(target, "InteractActionText"))
        local interacted = safe_get(target, "bIsInteracted") == true
        local repeatable_reward = (pid ~= 15 and lbl ~= "返回吧台" and is_reward and not is_one_time_reward_spot(target))
        if is_reward and pid ~= 15 and lbl ~= "返回吧台" then
            local hw_res, ok_hw = safe_call(target, "HasAnyWardData")
            if ok_hw and hw_res == false then
                write_ack(cmd_id, false, "illegal_action", "spot already consumed (no reward data) for point_id=" .. tostring(pid))
                return
            end
            if interacted and not repeatable_reward then
                write_ack(cmd_id, false, "illegal_action", "spot already interacted for point_id=" .. tostring(pid))
                return
            end
            if not ok_hw and is_lose_search then
                local soul_sub = find_subsystem("BCS_SoulSubsystem")
                if is_valid(soul_sub) then
                    local sr, ok_sr = safe_call(soul_sub, "GetAssignedSoul", pid)
                    if ok_sr and safe_text(sr) == "" then
                        write_ack(cmd_id, false, "illegal_action", "spot already consumed for point_id=" .. tostring(pid))
                        return
                    end
                end
            end
        end
        local can_input, ok_input = safe_call(target, "CanAcceptInteractInput")
        local out_ci = {}
        local can_i, ok_ci = safe_call(target, "CanInteract", out_ci)
        local ci_val = (type(out_ci.Result) == "boolean") and out_ci.Result or can_i
        do
            local pd = safe_get(target, "InteractPointData")
            local fields = {}
            if pd ~= nil then
                for _, fn in ipairs({"bIsSpendSearchCost","bIsSkipRewardChoiceUI","ChoiceRejectText","ChoiceAcceptText"}) do
                    local v = safe_get(pd, fn)
                    if v ~= nil then fields[#fields + 1] = fn .. "=" .. tostring(v) end
                end
                local sid_txt = safe_text(safe_get(pd, "SoulID"))
                if sid_txt ~= "" then fields[#fields + 1] = "has_soul_id=true" end
            end
            log("search_interact guard pid=" .. pid
                .. " interacted=" .. tostring(interacted)
                .. " repeatable=" .. tostring(repeatable_reward)
                .. " can_input=" .. tostring(can_input) .. "/" .. tostring(ok_input)
                .. " can_i=" .. tostring(ci_val) .. "/" .. tostring(ok_ci)
                .. " pdata=" .. table.concat(fields, ","))
        end
        if (ok_input and can_input == false) or (not (interacted and repeatable_reward) and ok_ci and ci_val == false) then
            write_ack(cmd_id, false, "illegal_action", "spot not currently interactable for point_id=" .. tostring(pid))
            return
        end
        -- Clear stale focus on other interact objects before focusing the new target.
        foreach_tarray(safe_get(search_sub, "InteractObjects"), function(_, other)
            if is_valid(other) and safe_addr(other) ~= safe_addr(target) and safe_get(other, "bIsFocused") == true then
                safe_call(other, "EndFocus")
            end
        end)
        local player_pawn = safe_get(search_sub, "SearchModePlayer")
        pcall(function()
            if player_pawn ~= nil and player_pawn.Get ~= nil then
                player_pawn = player_pawn:Get()
            end
        end)
        if not is_valid(player_pawn) then
            local ok_ps, ps_list = pcall(FindAllOf, "BP_Player_Search_C")
            if ok_ps and type(ps_list) == "table" then
                for i = #ps_list, 1, -1 do
                    local p = ps_list[i]
                    if is_valid(p) and not safe_full_name(p):find("Default__", 1, true) then
                        player_pawn = p
                        break
                    end
                end
            end
        end
        local target_yaw = nil
        if is_valid(player_pawn) then
            local ploc, ok_pl = safe_call(player_pawn, "K2_GetActorLocation")
            local prot, ok_pr = safe_call(player_pawn, "K2_GetActorRotation")
            local tloc, ok_tl = safe_call(target, "K2_GetActorLocation")
            if ok_pl and ok_tl and ploc ~= nil and tloc ~= nil then
                local tx = ploc.X + (tloc.X - ploc.X) * 0.85
                local ty = ploc.Y + (tloc.Y - ploc.Y) * 0.85
                local tz = ploc.Z
                local ok_yaw, yaw = pcall(function()
                    return math.deg(math.atan(tloc.Y - ploc.Y, tloc.X - ploc.X))
                end)
                if not ok_yaw or type(yaw) ~= "number" then
                    yaw = (ok_pr and prot ~= nil and type(prot.Yaw) == "number") and prot.Yaw or 0.0
                end
                target_yaw = yaw
                local _, ok_tp = safe_call(
                    player_pawn,
                    "K2_TeleportTo",
                    { X = tx, Y = ty, Z = tz },
                    { Pitch = 0.0, Yaw = yaw, Roll = 0.0 }
                )
                log(string.format(
                    "search_interact pid=%d cls=%s ploc=(%.1f,%.1f,%.1f) tloc=(%.1f,%.1f,%.1f) teleport_ok=%s",
                    pid,
                    safe_class_short(target),
                    ploc.X, ploc.Y, ploc.Z,
                    tloc.X, tloc.Y, tloc.Z,
                    tostring(ok_tp)
                ))
            end
        end
        local pc = find_player_controller()
        if is_valid(pc) and type(target_yaw) == "number" then
            safe_call(pc, "SetControlRotation", { Pitch = 0.0, Yaw = target_yaw, Roll = 0.0 })
        end
        if safe_get(target, "bIsFocused") ~= true then
            safe_call(target, "StartFocus")
        end
        -- Bind the exact target onto live interact ability instances and trigger the real
        -- IA_Interact Enhanced Input path (calling ABCS_InteractObject:Interacted directly
        -- can bypass the ability flow and skip multi-paragraph painting story scripts).
        local ga_found = false
        local ok_ga, ga_list = pcall(FindAllOf, "GA_SearchMode_Player_SearchInteractObject_C")
        if ok_ga and type(ga_list) == "table" then
            for _, ga in ipairs(ga_list) do
                if is_valid(ga) and not safe_full_name(ga):find("Default__", 1, true) then
                    local ok_set = pcall(function()
                        ga["Current Intractable Object"] = target
                    end)
                    if ok_set then ga_found = true end
                end
            end
        end
        local ia_interact = StaticFindObject("/Game/Bacchus/Gameplay/Input/IA_Interact.IA_Interact")
        if not is_valid(ia_interact) then
            local ok_ia, ia_list = pcall(FindAllOf, "InputAction")
            if ok_ia and type(ia_list) == "table" then
                for _, ia in ipairs(ia_list) do
                    if is_valid(ia) and safe_full_name(ia):find("IA_Interact", 1, true) then
                        ia_interact = ia
                        break
                    end
                end
            end
        end
        if is_valid(ia_interact) then
            local ok_inj = inject_action_tap(ia_interact)
            log("search_interact tap IA_Interact pid=" .. tostring(pid) .. " ga_found=" .. tostring(ga_found) .. " ok=" .. tostring(ok_inj))
            if ok_inj then ok = true end
        end
        if not ok then
            -- Fallback only if IA_Interact input injection is unavailable.
            -- Do NOT call EndFocus() immediately after Interacted(): reward/choice blueprints
            -- rely on active focus and clear focus themselves when the interaction closes.
            local _, ok_i = safe_call(target, "Interacted")
            ok = ok_i
            if not ok then err_msg = "ABCS_InteractObject:Interacted failed for point_id=" .. tostring(pid) end
        end

    elseif action == "start_new_game" then
        local prog_sub = find_subsystem("BCS_PlayerProgressSubsystem")
        local diff = (tostring(params.difficulty or "normal") == "hard") and 1 or 0
        if is_valid(prog_sub) then
            local _, ok_s = safe_call(prog_sub, "StartNewGameWithDifficulty", diff)
            ok = ok_s
        end
        if not ok then err_msg = "StartNewGameWithDifficulty failed" end

    elseif action == "start_challenge" then
        local prog_sub = find_subsystem("BCS_PlayerProgressSubsystem")
        if is_valid(prog_sub) then
            local _, ok_s = safe_call(prog_sub, "StartChallengeFromTitle")
            ok = ok_s
        end
        if not ok then err_msg = "StartChallengeFromTitle failed" end

    elseif action == "open_game_menu" then
        local btn = find_open_game_menu_button()
        if is_valid(btn) then
            _, ok = safe_call(btn, "OpenGameMenu")
        end
        if not ok then
            local ui_sub = find_subsystem("BCS_UISubsystem")
            local pc = find_player_controller()
            if is_valid(ui_sub) and is_valid(pc) then
                _, ok = safe_call(ui_sub, "OpenGameMenu", pc)
            end
        end
        if not ok then err_msg = "open_game_menu failed (no visible open button or UISubsystem rejected)" end

    elseif action == "open_help" then
        local topic = tostring(params.topic or "")
        local target = bridge.active_help_targets and bridge.active_help_targets[topic] or nil
        local kind_id = (target and target.kind_id) or HELP_TOPIC_TO_KIND[topic]
        if target and target.is_open_btn and is_valid(target.widget) then
            local _, ok_hc = safe_call(target.widget, "HandleClicked")
            if ok_hc then
                ok = true
            else
                local _, ok_oh = safe_call(target.widget, "OpenHelp")
                ok = ok_oh
            end
        end
        if not ok and kind_id ~= nil then
            local help_lib = nil
            pcall(function()
                local cand = StaticFindObject("/Script/Bacchus.Default__BCS_HelpDialogLibrary")
                if is_valid(cand) then help_lib = cand end
            end)
            local world_ctx = find_player_controller() or find_subsystem("BCS_MainGameSubsystem") or find_subsystem("BCS_PlayerProgressSubsystem")
            if is_valid(help_lib) and is_valid(world_ctx) then
                local _, ok_sh = safe_call(help_lib, "ShowHelp", world_ctx, kind_id)
                ok = ok_sh
            end
        end
        if not ok and target and is_valid(target.widget) then
            local _, ok_p = safe_call(target.widget, "OnButtonPressed")
            local ok_c = false
            if is_valid(target.widget) then
                _, ok_c = safe_call(target.widget, "OnButtonClicked")
            end
            ok = ok_p or ok_c
        end
        log("open_help topic=" .. topic .. " kind=" .. tostring(kind_id) .. " ok=" .. tostring(ok))
        if not ok then err_msg = "open_help failed for topic=" .. topic end

    else
        write_ack(cmd_id, false, "illegal_action", "Unknown bridge action: " .. action)
        return
    end

    if ok then
        -- An acknowledgement cannot refer to a state that failed to publish.
        local state_seq, err = publish_snapshot()
        if not state_seq then
            write_ack(cmd_id, false, "illegal_action", "State publish failed: " .. tostring(err))
            return
        end
        write_ack(cmd_id, true, nil, "", state_seq)
        return true
    else
        write_ack(cmd_id, false, "illegal_action", err_msg)
    end
end

local function install_hook(path, pre_cb, post_cb)
    if bridge.hooks_installed[path] then return end
    local ok, err = pcall(function()
        if post_cb then
            RegisterHook(path, pre_cb, post_cb)
        else
            RegisterHook(path, pre_cb)
        end
    end)
    if ok then
        bridge.hooks_installed[path] = true
    else
        log("Hook skipped (" .. path .. "): " .. tostring(err))
    end
end

local function install_hooks()
    install_hook("/Script/Bacchus.BCS_MainGameSubsystem:Start", function()
        bridge.is_shuffled = false
        bridge.opened_after_shuffle = {}
        bridge.pre_shuffle_drinks = nil
    end)
    install_hook("/Script/Bacchus.BCS_MainGameSubsystem:RestartRoundForDraw", function()
        bridge.is_shuffled = false
        bridge.opened_after_shuffle = {}
        bridge.pre_shuffle_drinks = nil
    end)
    install_hook("/Script/Bacchus.BCS_MainGameSubsystem:SetupDrinkDeck",
        function()
            bridge.is_shuffled = false
            bridge.opened_after_shuffle = {}
            bridge.pre_shuffle_drinks = nil
        end,
        function()
            local main_sub = find_subsystem("BCS_MainGameSubsystem")
            capture_pre_shuffle_deck(main_sub)
        end
    )
    install_hook("/Script/Bacchus.BCS_GlassPlacementHandler:Shuffle", function()
        local main_sub = find_subsystem("BCS_MainGameSubsystem")
        capture_pre_shuffle_deck(main_sub)
        bridge.is_shuffled = true
        bridge.opened_after_shuffle = {}
    end)
    install_hook("/Script/Bacchus.BCS_Glass:OpenToPlayer", function() end, function(self_ctx)
        if bridge.is_shuffled then
            pcall(function()
                local gobj = self_ctx and self_ctx:get() or nil
                if is_valid(gobj) then
                    bridge.opened_after_shuffle[safe_full_name(gobj)] = true
                end
            end)
        else
            local main_sub = find_subsystem("BCS_MainGameSubsystem")
            capture_pre_shuffle_deck(main_sub)
        end
    end)
end

local function poll_tick()
    -- Claim a command before reading it. A timeout and subsequent send from
    -- Python must never make us remove a different command at CMD_PATH.
    local raw_cmd
    local claimed, claim_err = os.rename(CMD_PATH, CLAIMED_PATH)
    if not claimed and file_exists(CMD_PATH) then
        -- A stale claimed file (failed remove, crash) would block every
        -- future command forever. Clear it and retry once; log loudly.
        os.remove(CLAIMED_PATH)
        claimed, claim_err = os.rename(CMD_PATH, CLAIMED_PATH)
        if not claimed then
            if not bridge.claim_fail_logged then
                bridge.claim_fail_logged = true
                log("Failed claiming cmd.json: " .. tostring(claim_err))
            end
        end
    end
    if claimed then
        bridge.claim_fail_logged = false
        raw_cmd = read_file_all(CLAIMED_PATH)
        os.remove(CLAIMED_PATH)
    end
    if raw_cmd and raw_cmd ~= "" then
        local cmd, dec_err = json.decode(raw_cmd)
        if cmd and type(cmd) == "table" then
            local ok_exec, exec_err = pcall(execute_command, cmd)
            if ok_exec and exec_err == true then
                return -- execute_command already published the post-action snapshot.
            elseif not ok_exec then
                log("Command execution error: " .. tostring(exec_err))
                write_ack(cmd.cmd_id or "", false, "illegal_action", tostring(exec_err))
            end
        else
            log("Invalid cmd.json: " .. tostring(dec_err))
        end
    end

    -- Write fresh snapshot.
    local ok_s, state_seq, err = pcall(publish_snapshot)
    if ok_s and state_seq then
        bridge.last_state_write_ok = true
    elseif bridge.last_state_write_ok then
        bridge.last_state_write_ok = false
        log("Failed writing state.json: " .. tostring(err or state_seq))
    end
end

local function start_bridge()
    os.remove(CLAIMED_PATH)
    local previous = json.decode(read_file_all(STATE_PATH) or read_file_all(STATE_PATH .. ".previous"))
    if type(previous) == "table" and type(previous.state_seq) == "number" then
        bridge.state_seq = previous.state_seq
    end
    bridge.initial_seq = bridge.state_seq
    install_hooks()
    log("GameJackBridge loaded. IPC dir: " .. IPC_DIR)
    if LoopAsync ~= nil and ExecuteInGameThread ~= nil then
        bridge.tick_running = false
        LoopAsync(150, function()
            if bridge.tick_running then
                return false -- previous game-thread tick still running; skip to prevent queue pileup
            end
            bridge.tick_running = true
            ExecuteInGameThread(function()
                local ok_t, err_t = pcall(poll_tick)
                bridge.tick_running = false
                if not ok_t then
                    log("poll_tick uncaught error: " .. tostring(err_t))
                end
            end)
            return false -- keep looping
        end)
    else
        log("WARNING: LoopAsync or ExecuteInGameThread unavailable!")
    end
end

if ExecuteWithDelay ~= nil then
    ExecuteWithDelay(2000, start_bridge)
else
    start_bridge()
end
