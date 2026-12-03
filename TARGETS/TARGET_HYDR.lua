--[[
Индикатор: TARGET_HYDR
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    -- Примеры дополнительных линий:
    -- { level = 300.0, color = RGB(0, 0, 255) },  -- без ограничений по дате
    -- { level = 280.0, color = RGB(255, 255, 0), date_start = 20260401 }, -- с началом, без конца
    { level = 0.33, color = RGB(255, 0, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091640-4 стоп_правило_90%
    { level = 0.51, color = RGB(255, 0, 0), date_start = 20261130, date_end = 20271126 }, -- auto sid=3138-5 прогноз_на_год
    { level = 0.56, color = RGB(0, 200, 0), date_start = 20261130, date_end = 20271126 }, -- auto sid=3138-5 стоп_правило_110%
    { level = 0.56, color = RGB(255, 0, 0), date_start = 20261130, date_end = 20271201 }, -- auto sid=стоп_правило_110%
    { level = 0.65, color = RGB(0, 200, 0), date_start = 20261202, date_end = 20271128 }, -- auto sid=3157-2
    { level = 0.44, color = RGB(255, 0, 0), date_start = 20261202, date_end = 20271128 }, -- auto sid=3157-2 стоп_правило_90%
}

-- ========== ВЫЧИСЛЕНИЕ КОНЕЧНЫХ ДАТ ==========
local function setEndDates(tbl)
    for i, entry in ipairs(tbl) do
        if entry.date_end == nil or entry.date_end == 0 then
        end
    end
end
setEndDates(Levels)

-- ============================================================

local function drawLevels()
    local old_lines = Indicators.findByName("TARGET_HYDR")
    if old_lines then
        for i = #old_lines, 1, -1 do
            old_lines[i]:Delete()
        end
    end

    local current_year = tonumber(os.date("%Y"))
    for i, entry in ipairs(Levels) do
        local color = entry.color
        local level = entry.level
        local date_start = entry.date_start
        local date_end = entry.date_end

        if date_start == nil or date_start <= tonumber(os.date("%Y%m%d")) then
            local line = nil
            if date_end ~= nil and date_end > 0 then
                line = IndicatorLine.Create(level, color, date_start, date_end)
            else
                line = IndicatorLine.Create(level, color)
            end

            if line then
                line:SetName(string.format("TARGET_HYDR_%04d", i + current_year * 10000))
                line:SetInteractive(true)
                line:SetEditable(true)
                line:SetMovable(true)
                line:SetWidth(1)
            end
        end
    end
end

drawLevels()
