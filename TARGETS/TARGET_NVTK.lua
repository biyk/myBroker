--[[
Индикатор: TARGET_NVTK
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    { level = 1263, color = RGB(0, 200, 0),     date_start = 20260614, date_end = 20270615 },
    { level = 974.34, color = RGB(255, 0, 0),   date_start = 20260614, date_end = 20270615 },
    -- Примеры дополнительных линий:
    -- { level = 300.0, color = RGB(0, 0, 255) },  -- без ограничений по дате
    -- { level = 280.0, color = RGB(255, 255, 0), date_start = 20260401 }, -- с началом, без конца
    { level = 1380.0, color = RGB(0, 200, 0), date_start = 20260930, date_end = 20270930 }, -- auto sid=2868-4
    { level = 1200.0, color = RGB(0, 200, 0), date_start = 20261005, date_end = 20270103 }, -- auto sid=2892-1
    { level = 1227.3, color = RGB(0, 200, 0), date_start = 20261105, date_end = 20271105 }, -- auto sid=3004-1
    { level = 1021.59, color = RGB(255, 0, 0), date_start = 20261105, date_end = 20271105 }, -- auto sid=3004-1 стоп_правило_90%
    { level = 1015.83, color = RGB(255, 0, 0), date_start = 20261113, date_end = 20271113 }, -- auto sid=3061-3 стоп_правило_90%
    { level = 1073.7, color = RGB(0, 200, 0), date_start = 20261202, date_end = 20261230 }, -- auto sid=3151-1
    { level = 961.5, color = RGB(0, 200, 0), date_start = 20261202, date_end = 20271203 }, -- auto sid=3157-3 прогноз_на_год
    { level = 865.35, color = RGB(255, 0, 0), date_start = 20261202, date_end = 20271203 }, -- auto sid=3157-3 стоп_правило_90%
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

local MAX_LINES = 10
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
    Name = "TARGET_NVTK",
    line = line_settings
}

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
