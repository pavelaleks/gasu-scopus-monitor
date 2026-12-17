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
Supabase pg_cron (09:17 по Горно-Алтайску) → функция бота ?cron=1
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

Команды бота:
- `/mine [год]` — ваши статьи и статусы премий;
- `/bonus` — за какие статьи премия ещё не получена (с кнопками);
- `/list`, `/list 2025`, `/list 2021-2026` — ваши статьи файлами: Word по ГОСТ 7.0.5, Word по APA 7th и Excel (квартили, DOI, цитирования, статус премии);
- `/gasu`, `/gasu 2025`, `/gasu 2021-2026` — сводка по статьям ГАГУ (по годам, квартили, самые активные авторы, журналы) и Excel;
- `/author ORCID` или `/author Scopus_ID` (можно с периодом, можно просто прислать ORCID) — публикации другого человека: цитирования, h-индекс, квартили, области, журналы, соавторы, последние статьи, а также список по ГОСТ и Excel;
- `/add DOI или название`, `/pending`, `/del N` — список сданных статей, ждущих индексации;
- `/stats` — сводка; `/check` — проверить Scopus прямо сейчас.

Можно просто прислать боту DOI. Если у вашей статьи прибавились цитирования, ежедневная проверка пришлёт **📈** с тем, сколько было и сколько стало.

### Настройка

Таблицы `scopus_*`, функция `scopus-telegram-bot` и задача pg_cron `scopus-notify-dispatch` уже созданы в проекте Supabase «Lexicon school» (`mhlpcwquvphrnpxsjzne`). Всё носит префикс scopus, поэтому чужие таблицы, функции и секреты не затрагиваются.

1. **Секреты функции.** В Supabase откройте Edge Functions → Secrets (https://supabase.com/dashboard/project/mhlpcwquvphrnpxsjzne/functions/secrets) и добавьте:

   | Секрет | Значение |
   |---|---|
   | `SCOPUS_BOT_TOKEN` | токен @scopusmonitorbot от @BotFather |
   | `SCOPUS_BOT_CHAT_ID` | ваш chat_id |
   | `SCOPUS_GITHUB_DISPATCH_TOKEN` | GitHub fine-grained token: только этот репозиторий, Permissions → Actions: Read and write |

2. **Подключите бота.** Откройте https://mhlpcwquvphrnpxsjzne.supabase.co/functions/v1/scopus-telegram-bot?setup=1 — должно показать `"ok": true`.
3. **Секреты репозитория.** В GitHub откройте Settings → Secrets and variables → Actions и добавьте: `SCOPUS_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SUPABASE_PROJECT_REF` (= `mhlpcwquvphrnpxsjzne`) и `SUPABASE_SERVICE_KEY` (Project Settings → API Keys → `service_role` или `sb_secret_…`).
4. **Влейте изменения в `main`.** Запуск workflow вручную и из Supabase работает только для основной ветки.
5. **Первый запуск.** Отправьте боту `/check` или откройте Actions → **Scopus notify** → Run workflow. Придёт сообщение «Мониторинг подключён».
6. **Отметьте премии по старым статьям:** `/bonus` в боте и кнопки под статьями.

Чтобы развернуть всё в другом проекте Supabase, есть workflow **Supabase setup**. Ему нужны секреты `SUPABASE_ACCESS_TOKEN`, `SUPABASE_PROJECT_REF`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` и, по желанию, `GH_DISPATCH_TOKEN`.

Свой Author ID или ORCID меняется переменными репозитория `MY_SCOPUS_ID` и `MY_ORCID` (Settings → Variables), в код лезть не нужно.

**Почему pg_cron, а не расписание GitHub.** В публичном репозитории GitHub отключает расписание workflow после 60 дней без коммитов. Так уже случилось с «Keep Streamlit Alive»: он отключён с ноября, поэтому приложение и засыпает. Поэтому в `scopus_notify.yml` нет расписания, только `workflow_dispatch`: такой workflow GitHub не отключает, а каждый день его запускает Supabase.

## Белый список журналов

Кроме квартиля Scopus у каждой статьи есть уровень журнала в Белом списке (ЕГПНИ, journalrank.rcsi.science): 1 — высший, 4 — низший.

- **Как считается уровень.** Берётся уровень на год публикации статьи: последний пересмотр списка не позже этого года (2023, 2025, 2026…). Для статей до 2023 года берётся уровень 2023 года. Если с тех пор уровень пересмотрели, рядом показывается «сейчас N». Статьи в журнале, исключённом из списка, после даты исключения уровня не получают.
- **Как сверяется журнал.** По ISSN (печатному и электронному), если ISSN нет — по названию.
- **Где видно.** В приложении у таблицы есть колонки «Белый список» и «Индексация» («Scopus + БС», «Scopus», «БС»), фильтр по уровню и сводка по уровням. В боте у каждой статьи есть метка вроде «Scopus Q1 · БС 2». Те же колонки есть в Excel из `/list`, `/gasu` и `/author`.
- **Статьи вне Scopus.** Бот каждый день берёт ваши статьи из OpenAlex по ORCID и добавляет те, что вышли в журналах Белого списка. Когда такую статью проиндексирует Scopus, бот заменит её на запись Scopus и сохранит статус премии. Если прислать боту `/add DOI` вышедшей статьи, он найдёт журнал через Crossref и сразу покажет уровень.
- **Обновление списка.** Скачайте новую выгрузку с journalrank (CSV) и выполните `python scripts/build_whitelist.py journalrank_ДД.ММ.ГГГГ.csv`. Скрипт пересоберёт `data/whitelist.json.gz`. Закоммитьте этот файл: бот сам обновит копию в Supabase при следующей проверке.

## Streamlit Cloud засыпает

Streamlit Community Cloud усыпляет приложение примерно через **12 часов без визитов**. Workflow **Keep Streamlit Alive** (headless-браузер раз в 6 часов) работает, только пока GitHub не отключит его расписание за неактивность. Включить снова: Actions → Keep Streamlit Alive → Enable workflow. Для уведомлений Streamlit не нужен вовсе.

Другой URL можно задать переменной репозитория `STREAMLIT_APP_URL`.

## Примечания
- Приложение сначала ищет ключ в `st.secrets`, затем в локальном `.env`. Если не находит — показывает поле ввода.
- Ключ хранится локально в `.env`, чтобы не вводить его каждый раз.
