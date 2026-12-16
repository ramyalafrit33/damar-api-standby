-- 2026-12-16: account numbers and the promo acknowledgement table.
--
-- Both parts are idempotent. Running this file twice changes nothing, creates nothing twice and
-- moves nobody's account number: the backfill only touches rows where account_no IS NULL, and the
-- sequence is reset to the highest number in use.

-- 1. users.account_no: a plain sequential integer from 1001, backfilled oldest-first.
--    New accounts get their number from the sequence at insert time, so two simultaneous
--    registrations cannot collide; the unique index is the backstop.
alter table users add column if not exists account_no integer;
create sequence if not exists users_account_no_seq;
alter table users alter column account_no set default nextval('users_account_no_seq');

update users u
   set account_no = s.n
  from (
        select id,
               (select coalesce(max(account_no), 1000) from users)
               + row_number() over (order by created_at, id) as n
          from users
         where account_no is null
       ) s
 where u.id = s.id;

select setval('users_account_no_seq',
              greatest((select coalesce(max(account_no), 1000) from users), 1000));

create unique index if not exists users_account_no_key on users (account_no);

-- 2. promo_acks: one row per account and promo, unique on (user_id, promo_id), so the in-app
--    promo is a server setting rather than a hardcoded link. The promo itself comes from the
--    Worker's DAMAR_PROMO_ID / DAMAR_PROMO_LABEL / DAMAR_PROMO_URL / DAMAR_PROMO_ENABLED.
create table if not exists promo_acks (
  user_id    varchar   not null,
  promo_id   varchar   not null,
  dismissed  boolean   not null default false,
  created_at timestamp not null default now(),
  updated_at timestamp not null default now(),
  primary key (user_id, promo_id)
);
