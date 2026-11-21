--[[
Индикатор: TARGET_MTSS
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    { level = 270, color = RGB(0, 200, 0),      date_start = 20260708, date_end = 20270708 },
    { level = 148.37, color = RGB(255, 0, 0),   date_start = 20260708, date_end = 20270708 },
    -- Примеры дополнительных линий:
    -- { level = 300.0, color = RGB(0, 0, 255) },  -- без ограничений по дате
    -- { level = 280.0, color = RGB(255, 255, 0), date_start = 20260401 }, -- с началом, без конца
    { level = 243.15, color = RGB(0, 200, 0), date_start = 20260925, date_end = 20270925 }, -- auto sid=1091564-1
    { level = 185.0, color = RGB(0, 200, 0), date_start = 20261026, date_end = 20271026 }, -- auto sid=2970-1
    { level = 159.12, color = RGB(255, 0, 0), date_start = 20261026, date_end = 20271026 }, -- auto sid=2970-1 стоп_правило_90%
    { level = 164.75, color = RGB(255, 0, 0), date_start = 20261116, date_end = 20271111 }, -- auto sid=3065-1 стоп_правило_90%
    { level = 165.69, color = RGB(255, 0, 0), date_start = 20261118, date_end = 20271118 }, -- auto sid=3077-1 стоп_правило_90%
    { level = 1700.0, color = RGB(0, 200, 0), date_start = 20261119, date_end = 20271119 }, -- auto sid=3084-1
    { level = 157.64, color = RGB(255, 0, 0), date_start = 20261119, date_end = 20271119 }, -- auto sid=3084-1 стоп_правило_90%
    { level = 1467.0, color = RGB(0, 200, 0), date_start = 20261120, date_end = 20271120 }, -- auto sid=3089-1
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
    local old_lines = Indicators.findByName("TARGET_MTSS")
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
                line:SetName(string.format("TARGET_MTSS_%04d", i + current_year * 10000))
                line:SetInteractive(true)
                line:SetEditable(true)
                line:SetMovable(true)
                line:SetWidth(1)
            end
        end
    end
end

drawLevels()
