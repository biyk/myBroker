---
name: telegram-poller
description: "Получение и обработка сообщений из Telegram. Команды: «запусти анализ», «анализ», «get_messages». Полный автомат без вопросов: получить сообщение → если фото→LM Studio → извлечь тикеры → signal-processing."
---

# Telegram Poller

## Когда использовать
- «запусти анализ», «анализ» — полный автомат, без вопросов
- Ручной запуск: `python -m lib.get_messages`

## Порядок (автомат)
1. **Запустить** `$env:PYTHONIOENCODING='utf-8'; python -m lib.get_messages` (1 сообщение за запуск)
2. Если в сообщении есть `photo` или `document` (любого типа) — распознавание выполняет **пайплайн** (`lib/attachments.py`: PDF через текстовый слой, иначе зрение LM Studio); полный автомат — `python pipeline.py --source telegram`. Отдельного CLI для вложений больше нет
3. Извлечь **все** тикеры из caption/text И из результата анализа attachment
4. Для **КАЖДОГО** тикера → **signal-processing**: цена → портфель → таргет/стоп → TARGETS

## Особенности
- MARK_READ=1 в `.env` — сообщения автоматически помечаются прочитанными
- Порядок подключения: PROXY первым (15s), direct fallback (5s)
- Распознавание вложений кэшируется в `attachments/` по `file_unique_id` — это делает `lib/attachments.py`
