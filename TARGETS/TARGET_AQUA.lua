--[[
Индикатор: TARGET_AQUA
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {
    { level = 510, color = RGB(0, 200, 0),      date_start = 20260706, date_end = 20270707 },
    { level = 272.7, color = RGB(255, 0, 0),    date_start = 20260706, date_end = 20270707 },
    -- Примеры дополнительных линий:
    -- { level = 300.0, color = RGB(0, 0, 255) },  -- без ограничений по дате
    -- { level = 280.0, color = RGB(255, 255, 0), date_start = 20260401 }, -- с началом, без конца
    { level = 440.0, color = RGB(0, 200, 0), date_start = 20260821, date_end = 20270821 }, -- auto sid=1091355-1
    { level = 322.0, color = RGB(0, 200, 0), date_start = 20261208, date_end = 20271208 }, -- auto sid=3172-2 прогноз_на_год
    { level = 289.8, color = RGB(255, 0, 0), date_start = 20261208, date_end = 20271208 }, -- auto sid=3172-2 стоп_правило_90%
}

-- ========== ВЫЧИСЛЕНИЕ КОНЕЧНЫХ ДАТ ==========
-- Для каждой линии вычисляем date_end относительно date_start
local function setEndDates(tbl)
    for i, entry in ipairs(tbl) do
        if entry.date_end == nil or entry.date_end == 0 then
            -- если date_end не задан, оставляем nil (бесконечно)
        end
    end
end
setEndDates(Levels)

-- ============================================================

-- Функция для отрисовки всех линий
local function drawLevels()
    -- Удаляем все старые линии с именами INDY_YYYY
    local old_lines = Indicators.findByName("TARGET_AQUA")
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

        -- Пропускаем линии, у которых date_start > текущая дата
        if date_start == nil or date_start <= tonumber(os.date("%Y%m%d")) then
            local line = nil
            if date_end ~= nil and date_end > 0 then
                -- Ограниченная по времени линия
                line = IndicatorLine.Create(level, color, date_start, date_end)
            else
                -- Бессрочная линия
                line = IndicatorLine.Create(level, color)
            end

            if line then
                -- Уникальное имя для линии
                line:SetName(string.format("TARGET_AQUA_%04d", i + current_year * 10000))
                line:SetInteractive(true)
                line:SetEditable(true)
                line:SetMovable(true)
                line:SetWidth(1)
            end
        end
    end
end

-- Вызов функции для отрисовки
drawLevels()
