# Capacity: how many bots fit on a 512 MB host

Measured on 2025-12-15 on a Linux box (2 GB RAM, Python 3.10) with the real API from this
repository and a realistic bot: an asyncio process that long-polls `getUpdates` over HTTPS
with a 30s timeout and builds a reply payload per update. RSS and peak (VmHWM) are read
from `/proc/<pid>/status`.

A hard 512 MB cgroup was not available in the measuring environment (cgroup v2 root is
read-only for the unprivileged user and there is no systemd user manager), so the numbers
below are measured RSS compared against a 512 MB allowance. That is a limit check, not an
OOM test: nothing was killed by a cgroup.

## Measured

| What | RSS (steady) | Peak (VmHWM) |
| --- | --- | --- |
| API alone, supervisor running, dashboard and `/healthz` `/readyz` `/api/v1/plans` served, zero bots | 89.5 MB | 151.2 MB |
| One bot, idle long-polling | 30.8 MB | 30.9 MB |
| One bot handling 200 messages per loop | 30.9 MB | 30.9 MB |
| API + 1 bot | 120.3 MB | 182.0 MB |
| API + 3 bots | 182.2 MB | 243.9 MB |
| API + 6 bots | 275.0 MB | 336.8 MB |

Each bot costs about 31 MB and stays flat under message load, because the handler work is
short-lived allocations. The API's peak is its startup import cost; steady state is 90 MB.

## What fits in 512 MB

Against the API's steady state, (512 − 90) / 31 ≈ 13 bots would fit by arithmetic, and
against the API's peak, (512 − 151) / 31 ≈ 11. With room for a redeploy, a pip install and
page cache, **10 bots per 512 MB is the number to plan on**, and 6 bots is measured with
about 175 MB of headroom left.

Two caveats, marked as estimates rather than measurements:
- Bots built on `python-telegram-bot` or `aiogram` typically run 40–70 MB rather than 31 MB,
  so 10 bots at that size would be 400–700 MB and would not fit. The measured 31 MB is a
  lean asyncio bot.
- A bot that keeps a large in-memory cache or downloads media will exceed 31 MB.

## Host inventory

| Host | Memory | Sleeps? | Expires? | Condition (provider's words) | Bots at 10/512 MB |
| --- | --- | --- | --- | --- | --- |
| Wispbyte free | 512 MB, 1 GB disk, 35% CPU | No | No, but stops after inactivity | "log in at least once every 2 weeks to keep it running. After that it's stopped, and after 30 days it moves to storage." One free server per account ("Free servers used 0 / 1"). | 10 |
| Back4App free | 256 MB, 0.25 CPU | Container destroyed | Yes, 60 min | "the container is destroyed 60 minutes after the deploy starts" | 0 usable |
| Back4App Shared | 512 MB, 0.5 CPU | No | No | $5/month | 10 |
| Render free | 512 MB, 0.1 CPU | Yes, 15 min idle | No, but capped | "spins down a Free web service that goes 15 minutes without receiving any inbound traffic"; 750 free hours/month; card required to create | 10 |
| Render Starter | 512 MB, 0.5 CPU | No | No | $7/month | 10 |
| Railway | — | — | — | workspace restricted for cryptocurrency mining | 0 |
| Serv00 free | 512 MB | No | No | awaiting manual review | 10 |

## Hosts needed

| Bots | Hosts (10 bots each) | Cost at zero | Cheapest paid |
| --- | --- | --- | --- |
| 10 | 1 | one free host | $5/mo (Back4App Shared) |
| 25 | 3 | not possible on one free account | $15/mo (3 × Back4App Shared) |
| 50 | 5 | not possible on one free account | $30/mo (5 × Back4App Shared) |

The zero-cost column stops at one host because Wispbyte allows one free server per account
and the other free hosts either die hourly (Back4App) or demand a card (Render, Fly, Koyeb).
So: 10 bots are free today, 25 and 50 bots need money at $5 per 512 MB container.
