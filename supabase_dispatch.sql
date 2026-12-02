-- Настройка Supabase Cron для запуска GitHub Actions.
-- Выполнять в Supabase → SQL Editor после включения расширений pg_cron, pg_net и http.
-- Реальный токен GitHub в этот файл не вписывается: используйте update_dispatch_token.py.

create table if not exists public.bot_dispatch_secret (
    id boolean primary key default true,
    token text not null,
    constraint bot_dispatch_secret_single_row check (id)
);

alter table public.bot_dispatch_secret enable row level security;
revoke all on public.bot_dispatch_secret from anon, authenticated;

create or replace function public.dispatch_bot_workflow()
 returns void
 language plpgsql
 security definer
as $function$
declare
  gh_token text;
  resp record;
  active_count integer;
begin
  select token into gh_token from public.bot_dispatch_secret where id = true;
  if gh_token is null then
    raise exception 'GitHub token missing in bot_dispatch_secret';
  end if;

  -- Без параметра status: GitHub понимает только один status за раз,
  -- поэтому раньше pending-запуски не считались и создавались дубли.
  select status, content into resp
  from extensions.http(
    row(
      'GET',
      'https://api.github.com/repos/Flibb3rCat/staticgram-bot/actions/runs?per_page=30'::varchar,
      array[
        extensions.http_header('Authorization'::varchar, 'Bearer ' || gh_token),
        extensions.http_header('Accept'::varchar, 'application/vnd.github+json'),
        extensions.http_header('X-GitHub-Api-Version'::varchar, '2022-11-28')
      ],
      null,
      null
    )::extensions.http_request
  );

  if resp.status <> 200 then
    raise exception 'GitHub runs check failed with HTTP %: %', resp.status, left(resp.content, 200);
  end if;

  select count(*) into active_count
  from jsonb_array_elements((resp.content::jsonb) -> 'workflow_runs') as r
  where r ->> 'status' in ('queued', 'in_progress', 'pending', 'requested', 'waiting');

  if active_count > 0 then
    return;
  end if;

  perform net.http_post(
    url := 'https://api.github.com/repos/Flibb3rCat/staticgram-bot/actions/workflows/434702321/dispatches',
    body := '{"ref":"main"}'::jsonb,
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || gh_token,
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'Content-Type', 'application/json'
    ),
    timeout_milliseconds := 10000
  );
end;
$function$;

-- Пересоздаём задание, чтобы не плодить дубли при повторном запуске файла.
do $$
begin
  perform cron.unschedule('staticgram-bot-dispatch');
exception when others then
  null;
end $$;

select cron.schedule(
  'staticgram-bot-dispatch',
  '* * * * *',
  $$select public.dispatch_bot_workflow();$$
);
