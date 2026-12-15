# Host admission for the failover pool

A host joins the pool only when it passes both gates below, and the verdict is written
down here with the evidence and the date. One gate is about money, the other is about
whether the thing actually works. A host that passes one and fails the other is out.

Run `python scripts/probe_host.py <base-url>` against a candidate for gate 2. Gate 1
cannot be scripted honestly: it is reading the provider's own pages, so it is recorded
by hand with quotes.

## Gate 1 — genuinely free

The host is admitted only if all of these hold, from the provider's own pages:

- No credit card is required to run the free tier.
- The free tier does not expire on a clock, and does not convert to a paid plan.
- The free tier is not a preview or a trial: the provider's own words must not describe
  it as for prototyping, learning or experimenting.
- Nothing in the terms allows the provider to limit, throttle or suspend the account for
  ordinary sustained activity. A provider that can suspend the whole account because it
  did not like the traffic shape is disqualified, however generous the quota looks.
- Long-running processes and a persistent public endpoint are within the terms, not
  merely tolerated.

## Gate 2 — proven working

All four, from outside the host, with the responses recorded:

1. `GET /healthz` returns 200 with `"status":"ok"`, and the `build` string matches the
   build we intended to run.
2. `GET /readyz` returns 200 with `"database":"ok"`, which proves the instance reaches the
   same Neon database.
3. An authenticated API call succeeds through the host (the probe reports it as not
   checked when no token is supplied; a host is not admitted on health checks alone).
4. A bot runs there: deploy or start one bot and see its log lines and `running` status
   while the previous holder of the runtime lease is stopped. The lease makes this safe:
   only one instance runs bots, so the proof is that the bot moves, not that both run.

## Verdicts

### Railway — DISQUALIFIED (2026-12-15)

Gate 1 failed. The workspace was limited and every deployment was removed, and the only
way to lift the limit is a paid upgrade. Owner's own report on 2026-12-15: "Railway has
limited the whole workspace and every deployment was removed. The only way they lift it is
a paid upgrade, so Railway is out for now."

The free trial was also a trial, not a free tier: the dashboard showed "30 days or $4.91
left" and "Limited Trial — Upgrade to keep your services online." A provider that can
remove every deployment for activity is exactly what gate 1 excludes.

Do not re-add Railway without a written answer from Railway saying what triggered the
limit and what would prevent it.

### Back4App Containers — DISQUALIFIED (2026-12-15)

Gate 1 failed on persistence, and their own words say so. Free tier: 0.25 vCPU, 256 MB
RAM, 100 GB transfer, $0/mo, no credit card required
(https://www.back4app.com/pricing/container-as-a-service). That part is genuinely free.

But the free container is not persistent. From their own engineering post,
https://www.back4app.com/blog/run-a-bot-webhook-or-cron-24-7-without-a-vps :

> "Finding: on the free plan the URL is temporary and the container is destroyed 60
> minutes after the deploy starts — we saw 60 heartbeats, then silence. "24/7" starts at
> the Shared plan, $5/month for 0.5 vCPU and 512 MB."

> "Sixty minutes, counted from the moment the deploy starts — and then the container is
> destroyed, not paused."

> "The 60 minutes include the build. A deploy that spends five minutes in `next build`
> leaves 55 minutes of runtime. For a worker that is fine to test — everything in this
> post fits in one window — and useless to run. The free tier is a preview, and the
> platform says so: "Ideal for developing, learning, and prototyping.""

Observed directly in the dashboard on 2026-12-15 when a container was created to test the
wizard: "Temporary URL Active — URL is temporary and will be live for 60 minutes.
Upgrade for a Permanent URL."

So Back4App's free tier cannot host the API or a bot: it dies after an hour, including the
build time. Their $5/month Shared plan is the cheapest persistent option there, which is
not free, so it is not eligible for the pool.

### Not yet evaluated

Nothing else has been through both gates. Candidates named so far that did not get as far
as gate 1: alwaysdata (refused signup), IBM Cloud (card required for verification),
Render (Google 2FA challenge on the owner's phone), Hugging Face (Docker Spaces require a
paid plan), Zeabur (service shuts down 2026-12-31), PythonAnywhere (no outbound 5432, so it
cannot reach Neon), Oracle Cloud (free tier needs a card on file).
