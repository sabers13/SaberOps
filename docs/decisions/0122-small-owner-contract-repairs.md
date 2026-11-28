# ADR-0122: Small owner contracts tell the truth

- **Status:** Accepted. Implemented in phase 1.1 lane H65.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), phase 1.1 lane H65, from the H37r recheck on
  SaberOps `main` (`d740ff2`).
- **Related:** [ADR-0090](0090-mode-switch-from-chat.md) (the typed away
  duration), [ADR-0110](0110-connect-never-leaves-a-half-installed-setup.md)
  (connect leaves the agent's own setup intact), [ADR-0112](0112-one-bad-run-never-stops-the-scheduler.md)
  (scheduler liveness and status).

## 1. Context

The owner's Antigravity run found four small contract mismatches that cost
trust without hiding a safety defect:

- `orch mode request away --until 30m` was refused, while the typed chat
  command and the owner's checklist use exactly that duration form.
- `orch scheduler status` said "not running" in the window where a scheduler
  an MCP turn-on had started held its startup lock or was between renewals,
  and `orch scheduler start` then reported "already running".
- A preempted run kept `Needs attention: yes — this run needs owner review`
  after its continuation succeeded.
- `orch job get --json` exposed `review_focus` only under `requirements`.
- `orch connect antigravity --remove` left `{"mcpServers": {}}` where the
  owner's file had been empty.

## 2. Decision

1. **One duration parser.** `owner_mode.parse_away_duration` is the single
   `30m`/`2h`/`1d` parser (1 minute..30 days). `--until` on `mode set` and
   `mode request` accepts it through `normalize_until`, exactly like the typed
   `/saberops-away` command. A persisted mode document still stores only the
   normalized absolute UTC timestamp; loading a duration from the document is
   refused, because a relative value would move on every read.
2. **Scheduler liveness names a live holder.** `scheduler_alive` keeps an
   unexpired lease authoritative, and also counts a lease whose timestamp has
   lapsed by at most `LEASE_RENEWAL_GRACE` (10 s) while its recorded
   `process:` holder still probes `LIVE`. A provably dead holder is never
   counted, and takeover still uses the timestamp alone, so a wedged process
   cannot block work past the grace. `read_scheduler_status` additionally
   reports `starting` while another process holds the startup lock, so the
   status verb no longer claims "not running" inside an MCP turn-on's startup
   window.
3. **A terminal run does not ask for review.** Terminalizing a preempted run
   clears its stale supervision attention (`settle_supervision_terminal`), and
   `orch status` never prints the attention line for a run in a terminal
   status. The job owns any continuation.
4. **The job payload mirrors its reviewer focus.** `Job.to_dict()` carries
   `review_focus` at the top level from the same `requirements.review_focus`
   value, so a consumer does not have to mirror the requirements projection.
5. **Connect restores a private registry.** For a CLI whose MCP registry path
   this repository cannot name (Antigravity), `connect` snapshots the
   candidate registry files under the agent home before adding the entry and
   `--remove` restores the exact pre-connect bytes (an empty file stays
   empty; a file that did not exist is removed again). Restoration happens
   only when the registry has no other server left, so an entry the owner
   added later is never discarded.

## 3. Consequences

These are presentation and contract repairs: no permission, admission,
review, acceptance, or publication rule changes. The scheduler grace is
bounded and does not replace the lease gate; the mode document remains
absolute; the connect restore covers only files this repository already
treats as the agent's own configuration.
