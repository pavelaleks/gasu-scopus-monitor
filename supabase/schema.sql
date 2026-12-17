-- Scopus Monitor: таблицы в Supabase.
-- Скрипт можно запускать повторно: он ничего не удаляет.
-- Таблицы с префиксом scopus_, чтобы не мешать другим проектам в той же базе.
-- RLS включён и политик нет: читать и писать может только service_role
-- (notifier.py в GitHub Actions и Edge Function бота). Анонимный ключ ничего не видит.

create table if not exists public.scopus_papers (
  eid              text primary key,
  scopus_id        text,
  doi              text,
  title            text not null default '',
  journal          text,
  cover_date       date,
  year             int,
  volume           text,
  issue            text,
  pages            text,
  authors          text,
  author_count     int,
  affiliation      text,
  issns            text[],
  quartile         text,
  sjr              numeric,
  cited_by         int,
  is_mine          boolean not null default false,
  is_gasu          boolean not null default false,
  -- Когда монитор впервые увидел статью в Scopus (≈ дата индексации).
  -- null: статья была в Scopus ещё до подключения монитора.
  first_seen_at    timestamptz,
  notified_at      timestamptz,
  -- Премия вуза: none — не подавал, submitted — подал, paid — получил, rejected — отказ.
  bonus_status     text not null default 'none'
                   check (bonus_status in ('none', 'submitted', 'paid', 'rejected')),
  bonus_note       text,
  bonus_updated_at timestamptz,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now()
);

create index if not exists scopus_papers_mine_idx on public.scopus_papers (is_mine, cover_date desc);
create index if not exists scopus_papers_year_idx on public.scopus_papers (year);
create index if not exists scopus_papers_doi_idx on public.scopus_papers (lower(doi));

-- Статьи, которые сданы в журнал и ждут индексации.
create table if not exists public.scopus_watchlist (
  id          bigint generated always as identity primary key,
  query       text not null,           -- то, что прислали боту: DOI или название
  doi         text,
  title       text,
  note        text,
  added_at    timestamptz not null default now(),
  matched_eid text references public.scopus_papers (eid) on delete set null,
  matched_at  timestamptz
);

create index if not exists scopus_watchlist_open_idx on public.scopus_watchlist (matched_at) where matched_at is null;

-- Журнал запусков проверки.
create table if not exists public.scopus_runs (
  id            bigint generated always as identity primary key,
  started_at    timestamptz not null default now(),
  finished_at   timestamptz,
  ok            boolean,
  bootstrap     boolean not null default false,
  mine_total    int,
  gasu_total    int,
  new_mine      int,
  new_gasu      int,
  watch_matched int,
  error         text
);

alter table public.scopus_runs add column if not exists new_citations int;

-- index: ждём индексации; profile: статья в Scopus, ждём привязки к профилю автора.
alter table public.scopus_watchlist add column if not exists kind text not null default 'index';

alter table public.scopus_papers    enable row level security;
alter table public.scopus_watchlist enable row level security;
alter table public.scopus_runs      enable row level security;

create or replace function public.scopus_touch_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at := now();
  if new.bonus_status is distinct from old.bonus_status then
    new.bonus_updated_at := now();
  end if;
  return new;
end;
$$;

drop trigger if exists scopus_papers_touch on public.scopus_papers;
create trigger scopus_papers_touch
  before update on public.scopus_papers
  for each row execute function public.scopus_touch_updated_at();

-- Белый список журналов (ЕГПНИ): уровень 1–4. Источник статьи: scopus, openalex, crossref (/add).
alter table public.scopus_papers add column if not exists wl_level int;       -- уровень на год публикации
alter table public.scopus_papers add column if not exists wl_level_now int;   -- текущий уровень журнала
alter table public.scopus_papers add column if not exists wl_title text;
alter table public.scopus_papers add column if not exists source text not null default 'scopus';
alter table public.scopus_runs add column if not exists openalex boolean;
alter table public.scopus_runs add column if not exists new_whitelist int;

-- Копия data/whitelist.json.gz; заполняет notifier.py (sync_whitelist), когда меняется версия выгрузки.
create table if not exists public.scopus_whitelist (
  key          text primary key,       -- первый ISSN журнала
  title        text not null,
  issns        text[] not null,        -- ISSN без дефиса: 24099554
  levels       jsonb not null,         -- {"2023": 3, "2025": 4}: уровень по годам пересмотра
  level_now    int,
  state        text,
  accepted     date,
  discontinued date,
  in_scopus    boolean not null default false,
  version      text not null           -- дата выгрузки
);
create index if not exists scopus_whitelist_issns_idx on public.scopus_whitelist using gin (issns);
alter table public.scopus_whitelist enable row level security;
