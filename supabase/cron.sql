-- Ежедневный запуск проверки из Supabase.
-- Расписание GitHub Actions в публичном репозитории отключается после 60 дней
-- без коммитов (так уже случилось с keep_alive.yml). pg_cron в Supabase этим не
-- страдает: он раз в день просит GitHub запустить workflow scopus_notify.yml.
--
-- Токен GitHub лежит в Supabase Vault под именем scopus_github_token.
-- Его кладёт workflow «Supabase setup» (секрет GH_DISPATCH_TOKEN).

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
  select net.http_post(
    url := 'https://api.github.com/repos/pavelaleks/gasu-scopus-monitor/actions/workflows/scopus_notify.yml/dispatches',
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || (
        select decrypted_secret from vault.decrypted_secrets where name = 'scopus_github_token'
      ),
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'User-Agent', 'scopus-monitor-cron',
      'Content-Type', 'application/json'
    ),
    body := '{"ref": "main"}'::jsonb
  );
  $job$
);
