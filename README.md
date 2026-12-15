# Scopus Monitor (ГАГУ)

Streamlit-приложение для мониторинга публикаций в Scopus для проректора по науке ГАГУ.

## Быстрый старт (Windows через .bat)
1. Установите Python 3.10+.
2. Дважды кликните `run_app.bat`.
3. Откройте ссылку, которую покажет терминал (обычно `http://localhost:8501`).
4. Введите API-ключ Scopus в боковой панели и нажмите «Сохранить ключ».

## Ручной запуск (любая ОС)
```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

## Где взять API-ключ Scopus
1. Зарегистрируйтесь на [Elsevier Developer Portal](https://dev.elsevier.com/).
2. Создайте ключ для **Scopus Search API**.

## Деплой в Streamlit Cloud за 5 минут
1. Создайте репозиторий на GitHub и загрузите файлы `app.py`, `requirements.txt`, `README.md`.
2. Перейдите на [Streamlit Cloud](https://streamlit.io/cloud) и нажмите **New app**.
3. Выберите репозиторий, ветку и файл `app.py`.
4. В разделе **Advanced settings → Secrets** добавьте:
```
SCOPUS_API_KEY = "ваш_ключ"
APP_PASSWORD = "12345"
```
5. Нажмите **Deploy**.

Без `SCOPUS_API_KEY` в Secrets ключ придётся вводить снова после каждого перезапуска Cloud. Пароль `12345` задан и в коде (на случай, если `APP_PASSWORD` ещё не добавлен); в Secrets его можно сменить без правки программы.

После входа можно включить «Запомнить в этом браузере» — повторно пароль не спросят около 30 дней.

## Уведомления в Telegram: статья проиндексирована

Отдельно от Streamlit работает ежедневная проверка Scopus. Ей не нужно, чтобы приложение было открыто.

```
Supabase pg_cron (09:17 по Горно-Алтайску)
  └─ запускает GitHub Actions «Scopus notify» (notifier.py)
       ├─ ваши статьи: AU-ID 58102647800 или ORCID 0000-0003-3680-1785
       ├─ статьи ГАГУ за текущий и прошлый год
       ├─ список ожидания (сданные статьи, добавленные боту командой /add)
       ├─ новое → таблицы scopus_* в Supabase
       └─ новое → сообщение в Telegram
Telegram-бот = Supabase Edge Function (supabase/functions/scopus-telegram-bot), не засыпает
```

Что приходит:
- **🎉 Новая ваша статья в Scopus**: название, журнал, квартиль SCImago, ссылки на Scopus и DOI. Под сообщением кнопки «📝 Подал на премию» и «💰 Премия получена».
- **✅ Проиндексирована!**: статья из списка ожидания появилась в Scopus, и видно, сколько дней её ждали. Сданные статьи ищутся ещё и по DOI или названию, поэтому найдутся, даже если Scopus завёл для них отдельный профиль автора.
- **🏛 Новые статьи ГАГУ**: одна сводка за день. Переменная `GASU_NOTIFY`: `digest` (по умолчанию), `each` или `off`.
- **⚠️** — если проверка не удалась.

Первый запуск ничего не присылает о старых статьях: он только заполняет базу и сообщает «Мониторинг подключён».

Команды бота: `/mine [год]`, `/bonus` (за какие статьи премия ещё не получена), `/add DOI или название`, `/pending`, `/del N`, `/stats`, `/check` (проверить прямо сейчас). Можно просто прислать боту DOI.

### Настройка (один раз, ~10 минут)

1. **Supabase.** Подойдёт и существующий проект (например, Лексикона). Всё, что создаётся, носит префикс scopus: таблицы `scopus_*` с включённым RLS, функция `scopus-telegram-bot`, секреты функций `SCOPUS_*`, задача pg_cron `scopus-notify-dispatch`. Чужие таблицы, функции и секреты не затрагиваются, историю миграций настройка тоже не трогает.
   - Project ref: Project Settings → General (`abcdefghijklmnop` из `https://abcdefghijklmnop.supabase.co`).
   - Секретный ключ: Project Settings → API Keys → `service_role` (или новый `sb_secret_…`).
   - Токен аккаунта: https://supabase.com/dashboard/account/tokens → Generate new token. Он нужен только для workflow настройки, после настройки его можно удалить.
2. **Telegram.** В @BotFather отправьте `/newbot` и получите токен бота. Свой `chat_id` можно узнать у @userinfobot.
3. **GitHub-токен для ежедневного запуска.** GitHub → Settings → Developer settings → Fine-grained tokens → Generate:
   - Repository access: только `gasu-scopus-monitor`;
   - Permissions: **Actions — Read and write**;
   - срок действия — год.

   С этим токеном Supabase запускает проверку каждый день, а бот выполняет `/check`.
4. **Секреты репозитория** (Settings → Secrets and variables → Actions → New repository secret):

   | Секрет | Значение |
   |---|---|
   | `SCOPUS_API_KEY` | ключ Elsevier (тот же, что в Streamlit) |
   | `SUPABASE_PROJECT_REF` | ref проекта |
   | `SUPABASE_SERVICE_KEY` | `service_role` / `sb_secret_…` |
   | `SUPABASE_ACCESS_TOKEN` | токен аккаунта Supabase |
   | `TELEGRAM_BOT_TOKEN` | токен от @BotFather |
   | `TELEGRAM_CHAT_ID` | ваш chat_id (можно несколько через запятую) |
   | `GH_DISPATCH_TOKEN` | токен из п. 3 |

5. Влейте изменения в `main`: запуск workflow вручную и из Supabase работает только для основной ветки.
6. Откройте Actions → **Supabase setup** → Run workflow. Он создаст таблицы, задачу pg_cron, бота и webhook.
7. Откройте Actions → **Scopus notify** → Run workflow. В Telegram придёт «Мониторинг подключён».
8. Отметьте премии по старым статьям: `/bonus` в боте и кнопки под статьями.

Свой Author ID или ORCID меняется переменными репозитория `MY_SCOPUS_ID` и `MY_ORCID` (Settings → Variables), в код лезть не нужно.

**Почему pg_cron, а не расписание GitHub.** В публичном репозитории GitHub отключает расписание workflow после 60 дней без коммитов. Так уже случилось с «Keep Streamlit Alive»: он отключён с ноября, поэтому приложение и засыпает. Запуск из Supabase так не отключается. В `scopus_notify.yml` оставлено запасное вечернее расписание, и повторный запуск ничего не дублирует.

## Streamlit Cloud засыпает

Streamlit Community Cloud усыпляет приложение примерно через **12 часов без визитов**. Workflow **Keep Streamlit Alive** (headless-браузер раз в 6 часов) работает, только пока GitHub не отключит его расписание за неактивность. Включить снова: Actions → Keep Streamlit Alive → Enable workflow. Для уведомлений Streamlit не нужен вовсе.

Другой URL можно задать переменной репозитория `STREAMLIT_APP_URL`.

## Примечания
- Приложение сначала ищет ключ в `st.secrets`, затем в локальном `.env`. Если не находит — показывает поле ввода.
- Ключ хранится локально в `.env`, чтобы не вводить его каждый раз.
