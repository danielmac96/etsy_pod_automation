-- The shop's database on Supabase (Postgres). Replaces pod.db.
--
-- Table and column names match pod.db, so src/db.py works on both.
--
-- Who can do what:
--   authenticated  Dan on the approval page. Only a user listed in
--                  private.approvers sees or changes anything.
--   anon           Scheduled Claude work. No table access. It can only call the
--                  claude_* functions, and only with the key in the x-shop-key header.
--   pod_pipeline   Code on GitHub Actions. Reads and writes the pipeline tables.
--   service_role   No access. Nothing in the shop needs Supabase's all-access key.
--
-- The two human checks are lineage.prompt_status (check 1) and
-- lineage.publish_status (check 2). The guard_lineage trigger is what keeps every
-- role except a listed approver from approving or rejecting.

-- ── locked down by default ───────────────────────────────────────────────────

alter default privileges in schema public revoke all on tables    from anon, authenticated, service_role;
alter default privileges in schema public revoke all on sequences from anon, authenticated, service_role;
alter default privileges in schema public revoke all on functions from anon, authenticated, service_role;
alter default privileges revoke execute on functions from public;

create schema private;  -- never exposed through the web API
revoke all on schema private from public;

do $$ begin
  if not exists (select from pg_roles where rolname = 'pod_pipeline') then
    create role pod_pipeline nologin noinherit;
  end if;
end $$;

-- ── tables ───────────────────────────────────────────────────────────────────

create table public.research_runs (
  run_id       text primary key,
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  config_json  text not null check (config_json is json),
  config_hash  text not null,
  brand_voice  text not null,
  notes        text
);

create table public.themes (
  theme_id          text primary key,
  run_id            text not null references public.research_runs,
  theme_name        text not null,
  description       text not null,
  category          text not null,
  cultural_tension  text not null,
  seeded_from       text,
  parent_brief_id   text,
  created_at        timestamptz not null default now(),
  notes             text
);
create index on public.themes (run_id);

create table public.etsy_probes (
  probe_id           text primary key,
  theme_id           text not null references public.themes,
  query              text not null,
  intent             text not null,
  sort_on            text not null,
  listings_returned  integer not null,
  cache_hit          integer not null,
  fetched_at         timestamptz not null,
  raw_response_path  text,
  error              text
);
create index on public.etsy_probes (theme_id);

create table public.etsy_listings (
  listing_id          bigint not null,
  probe_id            text not null references public.etsy_probes,
  title               text not null,
  tags_json           text not null check (tags_json is json),
  price_usd           double precision,
  currency_code       text,
  num_favorers        integer,
  views               integer,
  shop_id             bigint,
  taxonomy_path_json  text check (taxonomy_path_json is json),
  is_digital          integer,
  is_personalizable   integer,
  creation_tsz        bigint,
  listing_url         text,
  primary_image_url   text,
  primary key (listing_id, probe_id)
);
create index on public.etsy_listings (probe_id);

create table public.concepts (
  concept_id                 text primary key,
  theme_id                   text not null references public.themes,
  concept_name               text not null,
  headline_text              text not null,
  visual_concept             text not null,
  style_tags_json            text not null check (style_tags_json is json array),
  color_palette_hint         text,
  target_buyer               text,
  differentiation_note       text,
  evidence_listing_ids_json  text not null check (evidence_listing_ids_json is json array),
  selected                   integer not null default 0,
  rejection_reason           text,
  created_at                 timestamptz not null default now()
);
create index on public.concepts (theme_id);

create table public.design_briefs (
  brief_id            text primary key,
  run_id              text not null references public.research_runs,
  concept_id          text not null references public.concepts,
  rank                integer not null,
  category            text not null,
  headline_text       text not null,
  visual_concept      text not null,
  style_tags_json     text not null check (style_tags_json is json array),
  color_palette_hint  text,
  target_buyer        text,
  image_prompt_seed   text not null,
  saturation          text not null,
  volume_signal       text not null,
  price_p25_usd       double precision,
  price_p75_usd       double precision,
  composite_score     double precision not null,
  created_at          timestamptz not null default now()
);
create index on public.design_briefs (run_id);
create index on public.design_briefs (concept_id);

create table public.lineage (
  lineage_id           text primary key,
  brief_id             text references public.design_briefs,
  prompt_text          text,
  image_url            text,
  printify_draft_url   text,
  etsy_listing_url     text,
  created_at           timestamptz not null default now(),
  last_updated_at      timestamptz not null default now(),
  prompt_status        text not null default 'unreviewed'
    check (prompt_status in ('unreviewed','approved','rejected')),
  image_status         text not null default 'unreviewed'
    check (image_status in ('unreviewed','approved','rejected')),
  draft_status         text not null default 'pending'
    check (draft_status in ('pending','drafted','published')),
  category             text,
  etsy_title           text,
  etsy_description     text,
  etsy_tags_json       text check (etsy_tags_json is json array),
  publish_status       text not null default 'unreviewed'
    check (publish_status in ('unreviewed','approved','rejected','published')),
  ai_score             double precision,
  ai_feedback          text,
  generated_image_url  text,
  price_cents          integer,
  cost_cents           integer,
  mockup_urls_json     text check (mockup_urls_json is json array),
  -- Goes up when anything a person reviews changes. The approval page sends back
  -- the number it showed, so a decision never lands on a version nobody saw.
  revision             integer not null default 1
);
create index on public.lineage (brief_id);

create table public.listing_stats (
  snapshot_id      bigint generated by default as identity primary key,
  lineage_id       text not null references public.lineage,
  snapshot_at      timestamptz not null default now(),
  views            integer not null,
  favorites        integer not null,
  views_delta      integer,
  favorites_delta  integer,
  hot_signal       integer not null default 0
);
create index on public.listing_stats (lineage_id, snapshot_at);

create table public.product_checks (
  lineage_id    text not null references public.lineage,
  code          text not null,
  severity      text not null check (severity in ('pass','warn','fail','error')),
  message       text not null,
  content_hash  text not null,
  checked_at    timestamptz not null default now(),
  primary key (lineage_id, code)
);

create table public.etsy_publish_jobs (
  lineage_id  text primary key references public.lineage,
  product_id  text not null unique,
  state       text not null check (state in ('failed','sent','live','needs_attention')),
  attempts    integer not null default 0,
  last_error  text,
  sent_at     timestamptz,
  updated_at  timestamptz not null default now()
);

-- Designs drawn by Claude. Code turns the SVG into the print file and then sets
-- lineage.image_url.
create table public.designs (
  lineage_id    text primary key references public.lineage,
  svg           text not null,
  submitted_at  timestamptz not null default now()
);

create table private.approvers (
  user_id   uuid primary key references auth.users on delete cascade,
  added_at  timestamptz not null default now()
);

create table private.claude_keys (
  key_hash    bytea primary key,
  created_at  timestamptz not null default now()
);
alter table private.approvers enable row level security;
alter table private.claude_keys enable row level security;

-- ── the two human checks ─────────────────────────────────────────────────────

create function private.is_approver() returns boolean
language sql stable security definer set search_path = ''
as $$ select exists (select from private.approvers where user_id = (select auth.uid())) $$;

-- Reasons a finished product can't be approved at check 2 (empty = none).
-- Same rules as product_review_problems and publish_blockers in Python. The
-- approval page can read it like a column: select=*,review_problems
create function public.review_problems(l public.lineage) returns text[]
language plpgsql stable security invoker set search_path = ''
as $$
declare
  out  text[] := '{}';
  tags text[] := array(select jsonb_array_elements_text(coalesce(l.etsy_tags_json, '[]')::jsonb));
begin
  if l.prompt_status <> 'approved' then out := out || 'The idea was not approved.'::text; end if;
  if l.image_status = 'rejected' then out := out || 'The design was rejected.'::text; end if;
  if l.draft_status <> 'drafted' or coalesce(l.printify_draft_url, '') = '' then
    out := out || 'There is no Printify draft.'::text;
  end if;
  if coalesce(l.image_url, '') = '' then out := out || 'The design image is missing.'::text; end if;
  if jsonb_array_length(coalesce(l.mockup_urls_json, '[]')::jsonb) = 0 then
    out := out || 'The Printify mockups are missing.'::text;
  end if;
  if btrim(coalesce(l.etsy_title, '')) = '' then
    out := out || 'The title is missing.'::text;
  elsif char_length(btrim(l.etsy_title)) > 140 then
    out := out || format('The title has %s characters; Etsy allows 140.', char_length(btrim(l.etsy_title)));
  end if;
  if btrim(coalesce(l.etsy_description, '')) = '' then
    out := out || 'The description is missing.'::text;
  end if;
  if cardinality(tags) = 0 then
    out := out || 'The tags are missing.'::text;
  elsif cardinality(tags) > 13 then
    out := out || format('There are %s tags; Etsy allows 13.', cardinality(tags));
  end if;
  if exists (select from unnest(tags) t where char_length(t) > 20) then
    out := out || format('Tags over 20 characters: %s.',
      (select string_agg(t, ', ') from unnest(tags) t where char_length(t) > 20));
  end if;
  if coalesce(l.price_cents, 0) <= 0 then out := out || 'The price is missing.'::text; end if;

  if not exists (select from public.product_checks c where c.lineage_id = l.lineage_id) then
    out := out || 'The policy and quality checks have not run on the current version.'::text;
  end if;
  return out || array(select c.message from public.product_checks c
                      where c.lineage_id = l.lineage_id and c.severity in ('fail','error')
                      order by c.code);
end $$;

-- Runs as whoever makes the change, so current_user is the real role. Inside a
-- "security definer" function it is that function's owner, never 'authenticated',
-- so no such function can approve anything.
create function private.guard_lineage() returns trigger
language plpgsql security invoker set search_path = ''
as $$
declare
  approver  boolean := false;
  problems  text[];
  product_changed boolean;
begin
  if tg_op = 'INSERT' then
    if new.prompt_status <> 'unreviewed' or new.publish_status <> 'unreviewed' then
      raise exception 'a new design starts unreviewed' using errcode = 'insufficient_privilege';
    end if;
    new.revision := 1;
    return new;
  end if;

  if current_user = 'authenticated' then approver := private.is_approver(); end if;

  if new.lineage_id <> old.lineage_id then raise exception 'lineage_id is fixed'; end if;

  -- Everything the person sees at check 2.
  product_changed :=
    (new.image_url, new.printify_draft_url, new.etsy_title, new.etsy_description,
     new.etsy_tags_json, new.price_cents, new.mockup_urls_json)
    is distinct from
    (old.image_url, old.printify_draft_url, old.etsy_title, old.etsy_description,
     old.etsy_tags_json, old.price_cents, old.mockup_urls_json);

  if approver and old.publish_status = 'published'
     and (product_changed or new.prompt_text is distinct from old.prompt_text) then
    raise exception 'this product is already published';
  end if;

  -- Changing something that was approved withdraws the approval.
  if new.prompt_text is distinct from old.prompt_text and old.image_url is null then
    new.generated_image_url := null;
    if old.prompt_status = 'approved' and new.prompt_status = 'approved' then
      new.prompt_status := 'unreviewed';
    end if;
  end if;
  if product_changed and old.publish_status = 'approved'
     and new.publish_status in ('approved','published') then
    new.publish_status := 'unreviewed';
  end if;

  -- Check 1.
  if new.prompt_status <> old.prompt_status then
    if not approver and not (old.prompt_status = 'approved' and new.prompt_status = 'unreviewed') then
      raise exception 'only the shop owner can decide check 1' using errcode = 'insufficient_privilege';
    end if;
    if new.prompt_status = 'approved' and btrim(coalesce(new.prompt_text, '')) = '' then
      raise exception 'can''t approve an idea without a prompt';
    end if;
  end if;

  -- Check 2.
  if new.publish_status <> old.publish_status then
    if old.publish_status = 'published' then
      raise exception 'this product is already published';
    elsif new.publish_status = 'published' then
      if old.publish_status <> 'approved' then
        raise exception 'this product was not approved' using errcode = 'insufficient_privilege';
      elsif new.etsy_listing_url is null then
        raise exception 'a published product needs its Etsy link';
      end if;
    elsif not approver and not (old.publish_status = 'approved' and new.publish_status = 'unreviewed') then
      raise exception 'only the shop owner can decide check 2' using errcode = 'insufficient_privilege';
    elsif new.publish_status = 'approved' then
      problems := public.review_problems(new);
      if cardinality(problems) > 0 then
        raise exception 'can''t approve this product: %', array_to_string(problems, ' ');
      end if;
    end if;
  end if;

  new.revision := old.revision
    + (product_changed or new.prompt_text is distinct from old.prompt_text)::integer;
  new.last_updated_at := now();
  return new;
end $$;

create trigger guard_lineage before insert or update on public.lineage
  for each row execute function private.guard_lineage();

-- Check results and drawings describe one version of a product. Drop them when it
-- changes, so an old pass can't carry over. (The publisher also compares hashes.)
create function private.drop_outdated() returns trigger
language plpgsql security definer set search_path = ''
as $$
begin
  if (new.etsy_title, new.etsy_description, new.etsy_tags_json, new.image_url, new.prompt_text)
     is distinct from
     (old.etsy_title, old.etsy_description, old.etsy_tags_json, old.image_url, old.prompt_text) then
    delete from public.product_checks where lineage_id = new.lineage_id;
  end if;
  if new.prompt_text is distinct from old.prompt_text and new.image_url is null then
    delete from public.designs where lineage_id = new.lineage_id;
  end if;
  return null;
end $$;

create trigger drop_outdated after update on public.lineage
  for each row execute function private.drop_outdated();

-- ── the entry point for scheduled Claude work ────────────────────────────────

create function private.require_claude_key() returns void
language plpgsql stable security definer set search_path = ''
as $$
declare
  sent text := nullif(current_setting('request.headers', true), '')::jsonb ->> 'x-shop-key';
begin
  if sent is null or not exists (
    select from private.claude_keys where key_hash = sha256(convert_to(sent, 'UTF8'))
  ) then
    raise exception 'missing or wrong x-shop-key' using errcode = 'insufficient_privilege';
  end if;
end $$;

-- What there is to do, plus the shop's own past decisions. It leaves out views and
-- favorites on purpose: they come from Etsy, whose terms bar using them to prompt AI.
create function public.claude_work() returns jsonb
language plpgsql stable security definer set search_path = ''
as $$
begin
  perform private.require_claude_key();
  return jsonb_build_object(
    'ideas_waiting_for_review',
      (select count(*) from public.lineage where prompt_status = 'unreviewed'),
    'needs_design', (
      select coalesce(jsonb_agg(jsonb_build_object(
        'lineage_id', l.lineage_id, 'headline', b.headline_text, 'category', l.category,
        'design_prompt', l.prompt_text) order by l.created_at), '[]')
      from public.lineage l left join public.design_briefs b using (brief_id)
      where l.prompt_status = 'approved' and l.image_status <> 'rejected' and l.image_url is null
        and not exists (select from public.designs d where d.lineage_id = l.lineage_id)),
    'needs_copy', (
      select coalesce(jsonb_agg(jsonb_build_object(
        'lineage_id', l.lineage_id, 'headline', b.headline_text, 'category', l.category,
        'design_prompt', l.prompt_text, 'image_url', l.image_url,
        'target_buyer', b.target_buyer) order by l.created_at), '[]')
      from public.lineage l left join public.design_briefs b using (brief_id)
      where l.prompt_status = 'approved' and l.image_status <> 'rejected'
        and l.image_url is not null and l.etsy_title is null),
    'past_ideas', (
      select coalesce(jsonb_agg(p), '[]') from (
        select b.headline_text as headline, l.category, l.prompt_text as design_prompt,
               case when l.prompt_status = 'rejected' then 'idea rejected'
                    when l.image_status = 'rejected' then 'design rejected'
                    when l.publish_status = 'rejected' then 'product rejected'
                    when l.publish_status in ('approved','published') then 'product approved'
                    when l.prompt_status = 'approved' then 'idea approved'
                    else 'waiting' end as decision
        from public.lineage l left join public.design_briefs b using (brief_id)
        order by l.created_at desc limit 200) p));
end $$;

create function private.need_text(item jsonb, field text, max_length integer) returns text
language plpgsql immutable set search_path = ''
as $$
declare v text := btrim(item ->> field);
begin
  if coalesce(v, '') = '' then raise exception '% is missing', field; end if;
  if char_length(v) > max_length then
    raise exception '% has % characters; the limit is %', field, char_length(v), max_length;
  end if;
  return v;
end $$;

-- Adds ideas to check 1. Each item needs headline, theme, category, visual_concept,
-- target_buyer, why_different and design_prompt. A headline the shop already has is
-- skipped, so sending the same list twice is safe.
create function public.claude_submit_ideas(p_ideas jsonb) returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
  item jsonb;
  run text; theme text; concept text; brief text; idea text;
  headline text; theme_name_ text; category_ text;
  created jsonb := '[]'; skipped jsonb := '[]';
  position_ integer := 0;
begin
  perform private.require_claude_key();
  if jsonb_typeof(p_ideas) is distinct from 'array'
     or jsonb_array_length(p_ideas) not between 1 and 20 then
    raise exception 'send a list of 1 to 20 ideas';
  end if;
  perform pg_advisory_xact_lock(hashtext('claude_submit_ideas'));
  if (select count(*) from public.lineage where prompt_status = 'unreviewed')
     + jsonb_array_length(p_ideas) > 60 then
    raise exception 'too many ideas are already waiting for review';
  end if;

  run := gen_random_uuid()::text;
  for item in select * from jsonb_array_elements(p_ideas) loop
    position_   := position_ + 1;
    headline    := private.need_text(item, 'headline', 120);
    theme_name_ := private.need_text(item, 'theme', 120);
    category_   := private.need_text(item, 'category', 60);
    if exists (select from public.design_briefs b where lower(b.headline_text) = lower(headline)) then
      skipped := skipped || to_jsonb(headline);
      continue;
    end if;
    insert into public.research_runs (run_id, finished_at, config_json, config_hash, brand_voice)
      values (run, now(), '{"source": "claude"}',
              encode(sha256('{"source": "claude"}'), 'hex'), 'claude')
      on conflict do nothing;

    select t.theme_id into theme from public.themes t
      where t.run_id = run and t.theme_name = theme_name_ and t.category = category_;
    if theme is null then
      theme := gen_random_uuid()::text;
      insert into public.themes (theme_id, run_id, theme_name, description, category, cultural_tension)
        values (theme, run, theme_name_, theme_name_, category_, theme_name_);
    end if;

    concept := gen_random_uuid()::text;
    brief   := gen_random_uuid()::text;
    idea    := replace(gen_random_uuid()::text, '-', '');
    insert into public.concepts (concept_id, theme_id, concept_name, headline_text, visual_concept,
        style_tags_json, target_buyer, differentiation_note, evidence_listing_ids_json, selected)
      values (concept, theme, headline, headline, private.need_text(item, 'visual_concept', 1000),
        '[]', private.need_text(item, 'target_buyer', 300),
        private.need_text(item, 'why_different', 600), '[]', 1);
    insert into public.design_briefs (brief_id, run_id, concept_id, rank, category, headline_text,
        visual_concept, style_tags_json, target_buyer, image_prompt_seed, saturation,
        volume_signal, composite_score)
      values (brief, run, concept, position_, category_, headline,
        private.need_text(item, 'visual_concept', 1000), '[]',
        private.need_text(item, 'target_buyer', 300),
        private.need_text(item, 'design_prompt', 2000), 'unknown', 'unknown', 0);
    insert into public.lineage (lineage_id, brief_id, prompt_text, category)
      values (idea, brief, private.need_text(item, 'design_prompt', 2000), category_);
    created := created || jsonb_build_object('lineage_id', idea, 'headline', headline);
  end loop;
  return jsonb_build_object('created', created, 'skipped', skipped);
end $$;

-- Saves the drawing for an approved idea. It can be replaced until the print file exists.
create function public.claude_submit_design(p_lineage_id text, p_svg text) returns void
language plpgsql security definer set search_path = ''
as $$
begin
  perform private.require_claude_key();
  perform from public.lineage
    where lineage_id = p_lineage_id and prompt_status = 'approved'
      and image_status <> 'rejected' and image_url is null
    for update;
  if not found then raise exception 'this idea is not waiting for a design'; end if;
  if p_svg is null or octet_length(p_svg) > 2000000 then
    raise exception 'the SVG is missing or over 2 MB';
  end if;
  if p_svg !~* '^\s*(<\?xml[^>]*\?>\s*)?<svg[\s>]' or p_svg !~* '</svg>\s*$' then
    raise exception 'send one complete SVG';
  end if;
  -- Artwork only: nothing that runs, and nothing loaded from another address.
  if p_svg ~* '<!(doctype|entity)|<(script|foreignobject|iframe)[\s>/]|\son[a-z]+\s*=|javascript:|@import'
     or p_svg ~* 'href\s*=\s*["'']\s*(?!#|data:image/(png|jpeg);)'
     or p_svg ~* 'url\(\s*["'']?\s*(?!["''#\s]|data:font/)' then
    raise exception 'the SVG may not contain scripts or outside links';
  end if;
  insert into public.designs (lineage_id, svg) values (p_lineage_id, p_svg)
    on conflict (lineage_id) do update set svg = excluded.svg, submitted_at = now();
end $$;

-- Saves the listing text for a design that has none yet.
create function public.claude_submit_copy(
  p_lineage_id text, p_title text, p_description text, p_tags text[]) returns void
language plpgsql security definer set search_path = ''
as $$
declare
  fields jsonb := jsonb_build_object('title', p_title, 'description', p_description);
begin
  perform private.require_claude_key();
  if p_tags is null or cardinality(p_tags) not between 1 and 13 or exists (
    select from unnest(p_tags) t where t is null or btrim(t) = '' or char_length(t) > 20
  ) then
    raise exception 'send 1 to 13 tags of at most 20 characters';
  end if;
  update public.lineage set
    etsy_title       = private.need_text(fields, 'title', 140),
    etsy_description = private.need_text(fields, 'description', 10000),
    etsy_tags_json   = to_jsonb(p_tags)::text
  where lineage_id = p_lineage_id and prompt_status = 'approved' and image_status <> 'rejected'
    and image_url is not null and etsy_title is null;
  if not found then raise exception 'this product is not waiting for listing text'; end if;
end $$;

-- ── setup helpers, run by hand in the Supabase SQL editor ────────────────────
-- Each returns a new secret once. Copy it straight into its settings page.

-- select private.new_claude_key();          for Claude's network secrets
create function private.new_claude_key() returns text
language plpgsql set search_path = ''
as $$
declare k text := 'shop_' || replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
begin
  delete from private.claude_keys where true;  -- the old key stops working
  insert into private.claude_keys (key_hash) values (sha256(convert_to(k, 'UTF8')));
  return k;
end $$;

-- select private.new_pipeline_password();   for the GitHub secret POD_DATABASE_URL
create function private.new_pipeline_password() returns text
language plpgsql set search_path = ''
as $$
declare p text := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
begin
  execute format('alter role pod_pipeline with login password %L', p);
  return p;
end $$;

-- ── access ───────────────────────────────────────────────────────────────────

revoke all on all tables    in schema public, private from public, anon, authenticated, service_role;
revoke all on all sequences in schema public, private from public, anon, authenticated, service_role;
revoke all on all functions in schema public, private from public, anon, authenticated, service_role;

grant execute on function public.claude_work(), public.claude_submit_ideas(jsonb),
  public.claude_submit_design(text, text), public.claude_submit_copy(text, text, text, text[]) to anon;

grant usage on schema private to authenticated;
grant execute on function private.is_approver(), public.review_problems(public.lineage) to authenticated;

grant usage on schema public to pod_pipeline;

do $$
declare t text;
begin
  foreach t in array array['research_runs','themes','etsy_probes','etsy_listings','concepts',
      'design_briefs','lineage','listing_stats','product_checks','etsy_publish_jobs','designs'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('grant select on public.%I to authenticated, pod_pipeline', t);
    execute format('create policy approver_reads on public.%I for select to authenticated '
                   'using ((select private.is_approver()))', t);
    if t = 'designs' then
      execute format('create policy pipeline_reads on public.%I for select to pod_pipeline using (true)', t);
    else
      execute format('grant insert, update on public.%I to pod_pipeline', t);
      execute format('create policy pipeline_works on public.%I for all to pod_pipeline '
                     'using (true) with check (true)', t);
    end if;
  end loop;
end $$;
grant delete on public.product_checks to pod_pipeline;

-- The approval page: decide, edit what is under review, and unblock a stuck listing.
grant update (prompt_status, publish_status, prompt_text, etsy_title, etsy_description,
              etsy_tags_json, price_cents, etsy_listing_url) on public.lineage to authenticated;
create policy approver_decides on public.lineage for update to authenticated
  using ((select private.is_approver())) with check ((select private.is_approver()));

grant update (state, attempts, sent_at, updated_at) on public.etsy_publish_jobs to authenticated;
create policy approver_allows_retry on public.etsy_publish_jobs for update to authenticated
  using ((select private.is_approver()) and state = 'needs_attention')
  with check ((select private.is_approver()) and state = 'failed');
