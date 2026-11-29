# ADR-0123: A cancelled advisor fetch is abandoned, not answered

- **Status:** Accepted. Implemented in phase 1.1 lane H66.
- **Date:** 2026-11-29
- **Decider:** Saber (owner), phase 1.1 lane H66, from the H37 recheck re-run
  (Antigravity steps 5 and 6, `agy-recheck2-results.md`, finding N18; "yes
  start all three lanes").
- **Related:** [ADR-0114](0114-the-advisor-answers-inside-the-client-call-cap.md)
  (the advisor answers inside the client's call cap),
  [ADR-0119](0119-a-waiting-advisor-call-never-fences-the-session.md) (a waiting
  call never fences the session), [ADR-0107](0107-the-advisor-has-its-own-call-bound.md)
  (the advisor's own 600 s bound).

## 1. Context

The owner re-ran the Antigravity walkthrough on `main` (`d24358e`) and the
advisor failed in a real session (N18):

- a fetch with `wait_seconds: 240` was cancelled by Antigravity at 180 s
  (`timed out after 3m0s: context deadline exceeded`); no advice arrived;
- a later fetch ended with `connection closed: calling "tools/call": invalid
  request`, the `orch mcp serve` process was gone, and the work gate paused
  (`no planning session holds the lease`) within 0.1 s.

The code (ADR-0114, ADR-0119) knew two client caps, Codex's measured 300 s and
Claude's 360 s turn, and set the poll bound to 240 s. Antigravity's cap is
**180 s**, so the fetch outlived the client. The transport also read stdin only
between messages: while a handler waited, a cancellation notification sat
unread in the pipe, the wait ran to its own end, and the server then wrote a
response for a request the client had already abandoned. That unmatched reply
is what the client reports as `invalid request` and closes the transport over;
the process then exits on EOF and releasing the lease pauses the gate.

H62's tests (ADR-0119) modelled handler failures, stale heartbeats and a
restart around a wait, but never a client that stops waiting mid-call.

## 2. Decision

1. **The poll bound sits under the smallest known cap.**
   `MAX_ADVISOR_POLL_SECONDS` is 120 s (default poll unchanged at 60 s), a third
   below Antigravity's measured 180 s and far below Codex's 300 s and Claude's
   360 s. A requested `wait_seconds` is clamped to it, and the tool result keeps
   telling the planner to poll the same `call_id` again. The advisor's own route
   bound (ADR-0107, default 600 s) does not change: it is the model turn's
   outer limit, not a client call.
2. **The transport reads while a handler runs.** `serve_stdio` decodes stdin on
   its own reader thread and hands decoded messages to the dispatcher in order.
   A `notifications/cancelled` is matched against the requests that are queued
   or in flight, so it is observed immediately instead of after the slow call
   returns.
3. **A cancelled request is abandoned.** MCP says the receiver stops processing
   a cancelled request and sends no response for it. The dispatcher skips a
   request cancelled before it started, and drops the response of one cancelled
   while it ran. The leases, the heartbeat and every started background call are
   untouched: cancelling is not a reason to end the session or release the
   planning lease.
4. **A waiting handler stops waiting.** `ask_advisor`'s poll and `wait_job` check
   `current_request_cancelled()` between sleeps and return at once. The started
   advisor call keeps running in the background; its advice is still recorded on
   the run and fetched by a later call with the same `call_id`, and the
   cancelled fetch spends nothing from the job's budget.
5. **The transport still never dies for one message.** An unrenderable result,
   a handler failure or a client that closed its end costs at most one JSON-RPC
   error or a clean stop, exactly as ADR-0119 decided.

## 3. Consequences

- A planner on Antigravity, Codex or Claude always gets its advisor handle back
  inside the client's own call cap; a slow advisor needs one or more polls
  instead of losing the answer to a client timeout.
- A client that cancels a fetch (its own cap, the user pressing stop) keeps its
  MCP session: the next `ping`/`tools/call` is served at once, the lease stays
  held, the gate stays open, and the advisor's answer arrives on a later fetch.
- A cancelled request produces no protocol traffic, so a client never has to
  reconcile a reply with a request it forgot.
- Evidence: `test_n18_a_client_that_gives_up_mid_wait_keeps_the_session` drives
  a real stdio server and fake worker/advisor with a fetch that outlives the
  wait, cancels it the way Antigravity does, and then proves the same session
  serves a later call, keeps the lease and the gate, and fetches the recorded
  advice; the client-cap test pins the bound and the clamp under 180 s; the
  H62 tests still pass.
