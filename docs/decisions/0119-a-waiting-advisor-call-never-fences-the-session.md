# ADR-0119: A waiting advisor call never fences the planning session

- **Status:** Accepted. Implemented in phase 1.1 lane H62.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), phase 1.1 plan lane H62, written from the H37
  recheck (§9 N12 and N13; "yes run all of them").
- **Related:** [ADR-0114](0114-the-advisor-answers-inside-the-client-call-cap.md)
  (the advisor answers inside the client's call cap),
  [ADR-0034](0034-advisor-checkpoints.md) (the on-demand advisor), and the
  planning-lease presence rule in `src/saberops/runtime_gate.py`.

## 1. Context

H37's recheck reproduced two failures on the same code path, the advisor
handle/poll pair added by ADR-0114:

- **N12.** `ask_advisor` returned `advisor_1` with `status: started`, and the
  first fetch with that `call_id` failed about 0.85 s later with
  `connection closed: calling "tools/call": invalid request`, followed by
  `server name saberops failed to load: invalid request`. The MCP server
  process was gone, so the in-flight advisor turn died with it and the handle
  stayed `running` forever.
- **N13.** `ask_advisor` with `wait_seconds: 60` against a 60 s planning
  heartbeat limit let the gate auto-pause mid-call
  (`planning session heartbeat is 62s old`), and every later tool was refused
  with `ADVISOR_PAUSED` until the owner resumed.

Both have one cause in this repository: `ToolRegistry.call` fenced every tool
except `wait_job` with `OrchestratorLease.guarded_call`, which holds the
lease's **exclusive flock for the whole handler**. The poll slept inside that
fence, so for the length of the wait:

- the server's heartbeat thread blocked in `Lease.touch()` (it takes the same
  flock) and the recorded `heartbeat_at` went stale, which is exactly what the
  work gate reads as "planning session gone" (N13);
- a client restart (a new `orch mcp serve`) blocked in `Lease.acquire()` on the
  same flock, so its `initialize` handshake timed out — the second half of the
  observed `failed to load` (N12);
- the transport had no boundary of its own: an unexpected non-JSON tool value
  or a handler failure escaping `McpServer.handle` raised out of `serve_stdio`
  and ended the process, taking every in-flight background call with it.

The fence exists to stop a lease handoff from interleaving with a mutating
call. Reading durable advisor state is not a mutation, and a wait is not a
call that needs fencing at all.

## 2. Decision

1. **A waiting tool runs outside the lease fence.** `wait_job` already did.
   `ask_advisor` joins it: its handler reads the start section under a short
   `guarded_call`, then polls without the flock. The advisor's turn is a
   background thread that records durable evidence; nothing about it needs the
   planning lease.
2. **The wait serves the heartbeat.** Every poll iteration touches the lease
   between sleeps, so the fetch itself keeps the planning presence fresh even
   if the heartbeat thread is delayed. The heartbeat thread stays the primary
   beat; the poll is the guarantee that a client-requested wait can never
   outlive a stale-heartbeat window.
3. **The transport never dies for one message.** `serve_stdio` turns a handler
   failure, an unrenderable response or a client that closed its end into at
   most one JSON-RPC internal error (or a clean stop), never a process exit.
   The transport accepts a structural `JsonRpcServer` protocol so this
   boundary is testable without a real session.
4. **A lease read tolerates an in-place write.** `Lease.read` retries an empty
   or partial document briefly. Writers update the record in place under the
   flock; without the retry, a gate evaluation that read the file during a
   heartbeat update could see "no planning session holds the lease" and pause
   every worker.
5. **The advisor's own bounds do not change.** `MAX_ADVISOR_POLL_SECONDS`
   stays 240 s and the route bound stays 600 s (ADR-0114, ADR-0107). The fix is
   that the wait no longer fences the session, not that it gets shorter.

A failed fetch still spends nothing: only `start_advisor_call` records
`advisor_call_started` (the budget count), and an invalid or unknown
`call_id` returns an error without touching it.

## 3. Consequences

- A 60 s-shaped advisor wait keeps `planning session is connected` true and
  the work gate open; the owner is not asked to resume because they waited.
- A client that restarts the MCP server while a fetch is in flight loads a
  read-only session promptly instead of blocking on the old holder's flock.
- A bad request or an unexpected payload costs one JSON-RPC error; a started
  advisor call keeps running and is still fetched to its answer.
- Evidence: `tests/test_h62_advisor_mcp.py` drives a real stdio server process
  with the rig's fake CLI and reproduces each failure first (stale heartbeat
  and auto-pause, a blocked restart, an unrenderable result), then shows the
  started call fetched to its final answer through the transport, an invalid
  fetch answered as an error with the server still serving, the call budget
  unchanged, and a long wait keeping the lease (and the gate) live.
