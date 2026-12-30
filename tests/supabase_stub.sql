-- The parts of a Supabase project that supabase/migrations relies on, for tests.
-- shop_owner stands in for Supabase's "postgres" login, which is not a superuser.
do $$
declare r text;
begin
  foreach r in array array['anon','authenticated','service_role','shop_owner'] loop
    if not exists (select from pg_roles where rolname = r) then
      execute format('create role %I nologin', r);
    end if;
  end loop;
end $$;
alter role service_role bypassrls;
alter role shop_owner createrole bypassrls;

create schema auth;
create table auth.users (id uuid primary key);
create function auth.uid() returns uuid language sql stable
  as $$ select (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')::uuid $$;
grant usage on schema auth to anon, authenticated, service_role, shop_owner;
grant select, references on auth.users to shop_owner;

alter schema public owner to shop_owner;
grant usage on schema public to anon, authenticated, service_role;
do $$ begin execute format('grant create on database %I to shop_owner', current_database()); end $$;
-- Supabase's older default: new objects are open to the web roles.
alter default privileges for role shop_owner in schema public
  grant all on tables to anon, authenticated, service_role;
alter default privileges for role shop_owner in schema public
  grant all on functions to anon, authenticated, service_role;
