-- Ежедневный запуск проверки из Supabase.
-- Расписание GitHub Actions в публичном репозитории отключается после 60 дней
-- без коммитов (так уже случилось с keep_alive.yml). pg_cron в Supabase этим не
-- страдает: раз в день он вызывает функцию scopus-telegram-bot?cron=1, а она
-- запускает workflow scopus_notify.yml (токен GitHub — секрет функции
-- SCOPUS_GITHUB_DISPATCH_TOKEN, в базе его нет).
--
-- __SUPABASE_URL__ подставляется при запуске (https://<ref>.supabase.co).

create extension if not exists pg_cron;
create extension if not exists pg_net;

do $$
begin
  if exists (select 1 from cron.job where jobname = 'scopus-notify-dispatch') then
    perform cron.unschedule('scopus-notify-dispatch');
  end if;
end;
$$;

-- 02:17 UTC = 09:17 по Горно-Алтайску.
select cron.schedule(
  'scopus-notify-dispatch',
  '17 2 * * *',
  $job$
  select net.http_get(
    url := '__SUPABASE_URL__/functions/v1/scopus-telegram-bot?cron=1',
    timeout_milliseconds := 20000
  );
  $job$
);
