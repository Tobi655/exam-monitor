-- Run once in Supabase: Dashboard -> SQL Editor -> New query -> paste -> Run

create table if not exists notices (
  id           bigint generated always as identity primary key,
  site_id      text        not null,
  fingerprint  text        not null unique,      -- sha256(site_id | canonical_url or title)
  title        text        not null,
  url          text,
  tags         text[]      not null default '{}',
  first_seen   timestamptz not null default now(),
  notified_at  timestamptz                       -- NULL = not yet sent to Telegram
);

create index if not exists notices_pending_idx on notices (site_id) where notified_at is null;
create index if not exists notices_site_seen_idx on notices (site_id, first_seen desc);

create table if not exists site_state (
  site_id              text primary key,
  last_ok_at           timestamptz,
  last_count           int,
  consecutive_failures int         not null default 0,
  last_error           text,
  admin_alerted        boolean     not null default false
);

-- Lock the tables: only the service_role key (used by the script) can touch them.
alter table notices    enable row level security;
alter table site_state enable row level security;
