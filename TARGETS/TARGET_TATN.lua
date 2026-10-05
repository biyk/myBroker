--[[
Индикатор: TARGET_TATN
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    { level = 710.0, color = RGB(0, 200, 0), date_start = 20260821, date_end = 20270816 }, -- auto sid=1091353-1
    { level = 680.0, color = RGB(0, 200, 0), date_start = 20260821, date_end = 20270816 }, -- auto sid=1091353-2
    { level = 570.0, color = RGB(255, 0, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091547-1
    { level = 540.0, color = RGB(255, 0, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091547-2
    { level = 750.0, color = RGB(0, 200, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091560-2
    { level = 567.27, color = RGB(255, 0, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091560-2 стоп_правило_90%
    { level = 747.0, color = RGB(0, 200, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091566-1
    { level = 705.9, color = RGB(0, 200, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091566-2
    { level = 740.0, color = RGB(0, 200, 0), date_start = 20260930, date_end = 20270930 }, -- auto sid=2868-2
    { level = 576.45, color = RGB(255, 0, 0), date_start = 20260930, date_end = 20270930 }, -- auto sid=2868-2 стоп_правило_90%
}

-- ========== ВЫЧИСЛЕНИЕ КОНЕЧНЫХ ДАТ ==========
do
    local now = os.date("*t")
    for i, L in ipairs(Levels) do
        if L.date_end and L.date_end >= 20260000 then
            local y = math.floor(L.date_end / 10000)
            local m = math.floor((L.date_end % 10000) / 100)
            local d = L.date_end % 100
            if now.year == y and now.month == m then
                L.date_end = y * 10000 + m * 100 + math.min(now.day, d)
            end
        end
    end
end

-- ========== ФОРМИРОВАНИЕ НАСТРОЕК ИНДИКАТОРА ==========
local MAX_LINES = 10  -- при необходимости измените на большее число
local active_lines = math.min(#Levels, MAX_LINES)

local line_settings = {}
for i = 1, active_lines do
    line_settings[i] = {
        Name = "Level_" .. i,
        Color = Levels[i].color,
        Type = TYPE_LINE,
        Width = 1
    }
end

Settings = {
    Name = "TARGET_TATN",
    line = line_settings
}

-- ========== ФУНКЦИИ ИНДИКАТОРА ==========
function Init()
    return active_lines
end

function OnCalculate(index)
    local raw = T(index)
    local bar_date = nil
    if type(raw) == "number" then
        bar_date = math.floor(raw / 1000000)
    elseif type(raw) == "table" and raw.year then
        bar_date = raw.year * 10000 + raw.month * 100 + raw.day
    end
    if not bar_date then
        return get_nil_values(active_lines)
    end
    local vals = {}
    for i = 1, active_lines do
        local L = Levels[i]
        local start_ok = (not L.date_start) or (bar_date >= L.date_start)
        local end_ok   = (not L.date_end)   or (bar_date <= L.date_end)
        vals[i] = (start_ok and end_ok) and L.level or nil
    end
    return unpack_vals(vals, active_lines)
end

-- ========== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==========
function get_nil_values(n)
    if n == 1 then return nil
    elseif n == 2 then return nil, nil
    elseif n == 3 then return nil, nil, nil
    elseif n == 4 then return nil, nil, nil, nil
    elseif n == 5 then return nil, nil, nil, nil, nil
    elseif n == 6 then return nil, nil, nil, nil, nil, nil
    elseif n == 7 then return nil, nil, nil, nil, nil, nil, nil
    elseif n == 8 then return nil, nil, nil, nil, nil, nil, nil, nil
    elseif n == 9 then return nil, nil, nil, nil, nil, nil, nil, nil, nil
    else return nil, nil, nil, nil, nil, nil, nil, nil, nil, nil end
end

function unpack_vals(t, n)
    if n == 1 then return t[1]
    elseif n == 2 then return t[1], t[2]
    elseif n == 3 then return t[1], t[2], t[3]
    elseif n == 4 then return t[1], t[2], t[3], t[4]
    elseif n == 5 then return t[1], t[2], t[3], t[4], t[5]
    elseif n == 6 then return t[1], t[2], t[3], t[4], t[5], t[6]
    elseif n == 7 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7]
    elseif n == 8 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8]
    elseif n == 9 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9]
    else return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9], t[10] end
end
