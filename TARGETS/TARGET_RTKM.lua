--[[
Индикатор: TARGET_RTKM
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    { level = 70, color = RGB(0, 200, 0),     date_start = 20260525, date_end = 20270520 },
    { level = 46.36, color = RGB(255, 0, 0),   date_start = 20260525, date_end = 20270520 },
    -- Примеры дополнительных линий:
    -- { level = 300.0, color = RGB(0, 0, 255) },  -- без ограничений по дате
    -- { level = 280.0, color = RGB(255, 255, 0), date_start = 20260401 }, -- с началом, без конца
    { level = 75.28, color = RGB(0, 200, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091558-1
    { level = 65.0, color = RGB(0, 200, 0), date_start = 20261109, date_end = 20271110 }, -- auto sid=3026-1
    { level = 41.81, color = RGB(255, 0, 0), date_start = 20261109, date_end = 20271110 }, -- auto sid=3026-1 стоп_правило_90%
    { level = 50.12, color = RGB(0, 200, 0), date_start = 20261112, date_end = 20271113 }, -- auto sid=3059-1
    { level = 42.72, color = RGB(255, 0, 0), date_start = 20261112, date_end = 20261211 }, -- auto sid=3059-2
    { level = 60.0, color = RGB(0, 200, 0), date_start = 20261113, date_end = 20271108 }, -- auto sid=3060-4
    { level = 41.94, color = RGB(255, 0, 0), date_start = 20261113, date_end = 20271108 }, -- auto sid=3060-4 стоп_правило_90%
    { level = 59.18, color = RGB(0, 200, 0), date_start = 20261113, date_end = 20271108 }, -- auto sid=3060-5 расчёт_из_27.0%
}

-- ========== ВЫЧИСЛЕНИЕ КОНЕЧНЫХ ДАТ ==========
-- Автоматически ограничивает линии, заканчивающиеся в текущем месяце, сегодняшним числом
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
    Name = "TARGET_RTKM",
    line = line_settings
}

-- ========== ФУНКЦИИ ИНДИКАТОРА ==========
function Init()
    return active_lines
end

function OnCalculate(index)
    -- Универсальное получение даты бара
    local raw = T(index)
    local bar_date = nil
    if type(raw) == "number" then
        bar_date = math.floor(raw / 1000000)
    elseif type(raw) == "table" and raw.year then
        bar_date = raw.year * 10000 + raw.month * 100 + raw.day
    end

    -- Если дата не определена, линии не рисуем
    if not bar_date then
        return get_nil_values(active_lines)
    end

    -- Заполняем значения для каждой линии
    local vals = {}
    for i = 1, active_lines do
        local L = Levels[i]
        local start_ok = (not L.date_start) or (bar_date >= L.date_start)
        local end_ok   = (not L.date_end)   or (bar_date <= L.date_end)
        vals[i] = (start_ok and end_ok) and L.level or nil
    end

    -- Возвращаем ровно active_lines значений, явно перечисляя их
    return unpack_vals(vals, active_lines)
end

-- ========== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==========
-- Возвращает ровно n nil-значений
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

-- Возвращает ровно n значений из таблицы t (с индексами 1..n), даже если там nil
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
