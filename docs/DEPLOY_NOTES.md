# Deploying this box: the trap that cost a night

The Sillydev host runs this repository, but a git deploy does **not** restart the app.
The deploy updates the files on disk and the running process keeps the modules it
imported at boot. So a deploy can report "Deployed dcfd0a7, 7 updated, 0 removed"
while the old code is still serving requests, and every edit looks inert.

The sequence that actually puts new code live:

1. Commit to \`main\` on GitHub (\`ramyalafrit33/damar-api-standby\`).
2. Panel -> Git deploys -> **Deploy now**. Wait for \`Deployed \` and check the file
 count is what you expect.
3. Panel -> **Stop**, then **Start**. \`Restart\` alone did not reload code on 16 Dec.
4. Prove it: \`curl http://92.118.206.86:6352/healthz\` returns
 \`supervisor_sha256_16\`, the first 16 hex characters of the sha256 of the
 \`app/services/runtime/manager.py\` the process imported. Compare it with
 \`sha256sum app/services/runtime/manager.py\`. If they differ, the old process is
 still up.

The app also logs a boot banner (\`boot identity: app.main = ... sha256:...\`,
\`boot identity: supervisor = ...\`, plus the git HEAD and the executable), but the
panel's console websocket is unreliable, so \`/healthz\` is the check to trust.

Two more facts worth keeping:

- The startup entrypoint is the panel's \`PY_FILE\` setting, run as
 \`/usr/local/bin/python /home/container/<PY_FILE>\`. It is \`app.py\`. Anything else
 there (for example a temporary script) is load-bearing and must be put back.
- The box is capped at 25% CPU. A pip install takes minutes and a bot can take over a
 minute to reach its first network call, so never judge a start from the first ten
 seconds.

---

# DAMAR deploy notes

Things that cost us a night. Read before touching the Workers, the front door, or the smoke suite.

## The smoke suite leaves production state behind if it times out

\`api/smoke_full.sh\` creates real rows: a user, its trial and refresh tokens, a notification, two
payment proofs, an activation code, and a **release row plus its stored blob**. It deletes all of
them at the end.

If the run is killed mid-suite (a tool timeout, a dropped shell, a laptop sleeping), the cleanup
never runs and the artifacts stay live. That is exactly how version code \`999\` ("smoke") ended up
as the active \`user\` release on 2026-12-16, which made every app launch report an update to a test
artifact.

Rules that follow from it:

- The release upload check runs **last**, or cleanup runs from an \`EXIT\` trap, so a timeout cannot
 strand a release row.
- After any interrupted run, check the residue before anything else:
 \`select * from app_releases order by created_at desc;\` and \`select * from users where email like 'smoke-%';\`
- The suite's own residue query prints counts at the end. If you never saw that line, assume the
 cleanup did not run.

## Front door

- \`BACKENDS\` is a **plain-text binding with a 5.1 kB hard limit**. Long per-row notes silently turn
 into a deploy failure: \`Text binding 'BACKENDS' is too large\`. Notes are one line each for a
 reason. If you add a backend, trim a note.
- A \`*/\` sequence inside a block comment in \`worker.js\` breaks the build with
 **"Unterminated string literal"**, which reads like a JavaScript bug and is not. Use \`//\`.
- Path entries in a backend row:
 - plain \`/a/b\` matches that path **and its subpaths**;
 - \`/a/*/start\` matches one segment in the wildcard position;
 - \`=/a/b\` (leading \`=\`) matches that path **exactly**. Use it whenever a route has subroutes that
 belong to a different backend: \`=/api/v1/users/me\` must not swallow \`/api/v1/users/me/avatar\`.
- A backend that answers 5xx is treated as a failure and the chain fails over. A 503 carrying
 \`Retry-After\` is kept and returned if nothing else can serve the route.

## Auth routes: one argon2 route per small Worker

\`damar-auth\` (login), \`damar-register\` (signup + trial), \`damar-password\` (change-password) are
separate Workers on purpose. Two argon2 routes in one module failed under a burst of calls while
each single call fit. Do not merge them back.

A Worker cannot reach another Worker in the same account by its \`workers.dev\` URL, and a service
binding charges the callee's CPU to the caller. That is why the front door **proxies** these routes
instead of redirecting: a redirect depends on the app re-sending a POST body across origins.

## Tokens

Every Worker and host that signs or verifies a JWT must use the same \`JWT_SECRET\`. When two of them
disagreed, login answered 200 and every authenticated route answered 401: the platform looked
broken while each individual test passed. \`smoke_full.sh\` has a permanent check for it.

## Seams that bite

- Neon returns \`bytea\` as \`\x \` and every column as text: \`is_active\` is \`"t"\`/\`"f"\`.
 \`atob\` on bytea and \`if (row.is_active)\` are both silent bugs.
- \`bots.env_vars\` is \`json\`, not \`jsonb\`: the \`||\` merge operator needs casts on both sides.
- A Worker cannot fetch a Cloudflare-fronted **raw IP**: it answers \`403 error code: 1003\`.
 Do not build inbound routes to a host that has no hostname.

## Committing from the web editor: the dialog is unreliable

Observed on 16 Dec 2026, same account and repo, two browser sessions:

- One session: clicking the green "Commit changes..." button in the file editor did nothing at all.
  No dialog appeared, and Enter on the focused button did nothing either. The page's scripts had all
  returned HTTP 200, but none of its buttons carried framework props, so that page's JavaScript had
  not taken over and every control on it was inert.
- Another session: a plain click on the same button opened the commit dialog at once, and clicking
  "Commit changes" inside the dialog committed the file normally.

Both a click and Enter have been observed to work, and both have been observed to do nothing. The
honest record is that the commit dialog is flaky, not that one input method is the rule. When the
button does nothing, do not hunt for a different key or click target: check whether any other button
on the page responds, and if the page is inert, reopen it in a fresh session.

## The front door is the only honest surface

`damar-api` is a frozen bundle that cannot be re-pushed, so two contract violations it produces are
repaired in `damar-frontdoor` on the way out, in `shapedJsonResponse`:

- Every Postgres timestamp comes out as `2026-12-16 18:24:22.73`. The Android app parses
  `yyyy-MM-dd'T'HH:mm:ss` and force-unwraps the result, so a space where the T belongs is a null date
  and a crash on the active-subscription screen. The door rewrites the named datetime fields to
  `2026-12-16T18:24:22`: same UTC wall clock, sub-second part dropped, no trailing Z.
- `plans.allowed_languages` is a `json` column serialised as a JSON *string*; the contract says an
  array of strings. The door parses it into a real array.

Two rules follow.

1. **Test through the door.** `https://damar-frontdoor.ramyalafrit33.workers.dev` is the only surface
   that matches the contract. A direct call to `damar-api.ramyalafrit33.workers.dev` still returns
   SQL-style timestamps and the string `allowed_languages`, so a smoke script pointed at it will
   either miss these bugs or report them as new ones.
2. **The rewrite matches field names, not values.** `DATETIME_FIELDS` in the worker lists the
   datetime columns read off the Neon schema. Anything not on that list passes through byte for
   byte, so a bot's log line containing `2026-12-16 18:00:00` comes back exactly as the bot printed
   it. `bot_logs.ts` is deliberately not on the list. A new datetime column is one line in that set.
