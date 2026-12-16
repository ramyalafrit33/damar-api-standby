# Deploying this box: the trap that cost a night

The Sillydev host runs this repository, but a git deploy does **not** restart the app.
The deploy updates the files on disk and the running process keeps the modules it
imported at boot. So a deploy can report "Deployed dcfd0a7, 7 updated, 0 removed"
while the old code is still serving requests, and every edit looks inert.

The sequence that actually puts new code live:

1. Commit to `main` on GitHub (`ramyalafrit33/damar-api-standby`).
2. Panel -> Git deploys -> **Deploy now**. Wait for `Deployed <sha>` and check the file
   count is what you expect.
3. Panel -> **Stop**, then **Start**. `Restart` alone did not reload code on 16 Dec.
4. Prove it: `curl http://92.118.206.86:6352/healthz` returns
   `supervisor_sha256_16`, the first 16 hex characters of the sha256 of the
   `app/services/runtime/manager.py` the process imported. Compare it with
   `sha256sum app/services/runtime/manager.py`. If they differ, the old process is
   still up.

The app also logs a boot banner (`boot identity: app.main = ... sha256:...`,
`boot identity: supervisor = ...`, plus the git HEAD and the executable), but the
panel's console websocket is unreliable, so `/healthz` is the check to trust.

Two more facts worth keeping:

- The startup entrypoint is the panel's `PY_FILE` setting, run as
  `/usr/local/bin/python /home/container/<PY_FILE>`. It is `app.py`. Anything else
  there (for example a temporary script) is load-bearing and must be put back.
- The box is capped at 25% CPU. A pip install takes minutes and a bot can take over a
  minute to reach its first network call, so never judge a start from the first ten
  seconds.
