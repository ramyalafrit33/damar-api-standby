-- 2026-12-16: referral codes, the referrals table, and promo_acks is already in the other file.
-- Idempotent: a second run creates nothing and changes nobody's code.

-- 1. users.referral_code: six characters from 23456789ABCDEFGHJKLMNPQRSTUVWXYZ (no 0/O/1/I/L),
--    set once and never rewritten.
alter table users add column if not exists referral_code varchar(12);

do $$
declare
  r record;
  code text;
  alphabet text := '23456789ABCDEFGHJKLMNPQRSTUVWXYZ';
begin
  for r in select id from users where referral_code is null loop
    loop
      select string_agg(substr(alphabet, 1 + floor(random() * length(alphabet))::int, 1), '')
        into code
        from generate_series(1, 6);
      exit when not exists (select 1 from users where referral_code = code);
    end loop;
    update users set referral_code = code where id = r.id;
  end loop;
end $$;

create unique index if not exists users_referral_code_key on users (referral_code);

-- 2. referrals: one row per referred account, ever. The unique index on referred_user_id is what
--    makes "one referral per account" true even if two registrations race.
create table if not exists referrals (
  id                varchar(36) primary key default (gen_random_uuid())::text,
  referrer_user_id  varchar(36) not null,
  referred_user_id  varchar(36) not null,
  code_used         varchar(12) not null,
  status            varchar(16) not null default 'rewarded',
  referrer_days     integer     not null default 0,
  referee_days      integer     not null default 0,
  created_at        timestamp   not null default now(),
  rewarded_at       timestamp,
  void_reason       varchar(200) not null default ''
);

create unique index if not exists referrals_referred_user_key on referrals (referred_user_id);
create index if not exists referrals_referrer_created_idx on referrals (referrer_user_id, created_at);
