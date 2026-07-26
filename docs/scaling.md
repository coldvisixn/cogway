# Limits, scaling and risk

An engineering assessment of running cogway across several independent
Notion accounts. It covers where throughput actually stops, how rate limiting
is likely to behave, which parts of this codebase break first, and what you are
taking on if you scale it.

Read the [risk section](#5-risks) before the optimisation sections. The
throughput ceiling here is not primarily a software problem.

---

## 1. The throughput ceiling

### One request in flight per account

`_AccountSlot.busy` is a boolean. `NotionAccountPool._acquire` will not select
a busy slot, and a caller that finds every slot busy waits on an
`asyncio.Condition` until one frees. So:

```
max concurrent Notion requests = number of unique valid accounts
```

Throughput follows directly:

```
requests/minute ≈ 60 × accounts / mean_latency_seconds
```

Notion AI at high reasoning effort typically answers in tens of seconds. With
five accounts and a 40-second mean, that is roughly **7–8 requests per minute**,
regardless of how fast your machine is.

This matters more than it looks, because an agent turn is not one request. A
Claude Code task that reads three files, edits two and runs the tests is six or
more planner turns. Six turns at 40 seconds is four minutes of wall clock on a
single account, and the accounts do not help a *single* conversation at all —
[affinity](#one-conversation-is-pinned-to-one-account) pins it to one account
on purpose.

**Accounts scale concurrent conversations, not the speed of one conversation.**

### One conversation is pinned to one account

`turn_affinities` and `conversation_segments` both record `account_id`, and
`run_turn` passes it as `preferred_account_id`. This is deliberate: a Notion
thread lives on the account that created it, so continuing the thread — rather
than resending the whole history — requires the same account.

The consequence is that a burst of ten turns in one conversation serialises on
one account even when nine others are idle.

### Where the parallelism actually is

| Scenario | Scales with accounts? |
|---|---|
| Several developers sharing one bridge | Yes |
| Several editor windows / projects at once | Yes |
| Codex subagents (each gets its own `thread_id`) | Yes |
| One long agent task | **No** |
| Retry after a failure | Yes — that is what failover is |

---

## 2. How rate limiting actually behaves

Notion does not document limits for its private API. The section below was
originally inference from this codebase's defensive behaviour; it has since
been replaced by measurement, and the measurement corrected part of it.

### What was measured

One account, minimal prompts, as fast as the round-trip allowed:

| Observation | Value |
|---|---|
| Requests before the limiter tripped, sequential | 94, over 296 s (~19/min) |
| Requests before the limiter tripped, 6 concurrent | 84, over 58 s (~87/min) |
| Fixed input tokens per request | ~16,000, regardless of prompt size |
| HTTP status when refused | **200 OK** |

Both runs tripped at a similar **request count** despite a 4.5× difference in
rate, so this behaves like a request quota per window rather than a
requests-per-second throttle. Pacing alone does not avoid it; spreading across
accounts does.

The refusal is not an HTTP error. It arrives *inside* the NDJSON stream:

```json
{"type": "error", "message": "Please try again later.",
 "errorCode": 429, "isRetryable": true,
 "stack": "UserRateLimitResponse: ... at async applyAIRateLimit (entitlementHelpers.js)"}
```

Three things follow, and two of them matter more than the arithmetic:

- **A 200 response can be a refusal.** Anything that keys on HTTP status alone
  sees success. The client library flattens this to `notion_error`; it reads
  `subType`, which this payload does not carry, so `errorCode: 429` is lost.
  `isRetryable` does survive, and the bridge branches on it — that is the only
  way it can tell "slow down" from "you are blocked".
- **The limiter is per entitlement, not per IP.** `UserRateLimitResponse` raised
  from `applyAIRateLimit` inside `entitlementHelpers` is keyed to the user's
  entitlement. **This corrects §2's original claim** that limits were probably
  shared across accounts on one IP: for *this* limiter they are not, and adding
  accounts does raise the ceiling. The linkage risk in §5 is unchanged — that is
  about enforcement, not rate limiting.
- **~16,000 input tokens ship with every request** no matter how small the
  prompt, because Notion's own system context travels with it. Any estimate of
  "how many requests fit in an allowance" has to start from that floor, and a
  real coding turn adds its own thousands on top.

### Two different end states, often confused

| Signal | Meaning | Recovery |
|---|---|---|
| `notion_error` + `isRetryable: true` | Rate limiter. Nothing consumed. | Minutes |
| `notion_error` + `isRetryable: false` | Refused as automated traffic | Back off much longer |
| `empty_text`, plus an upgrade banner on notion.so | Free AI allowance spent | Never, on the free plan |

The first is a pacing problem you can engineer around. The last is the end of
that account's usefulness.

### What the pool already assumes

- `retry_policy_for(error.code)` supplies a per-error-code `(retryable,
  retry_after)`. The library therefore expects Notion to return retry hints.
- Transient failure → **30 s** cooldown for that account.
- Non-retryable denial → **300 s** cooldown.
- `AUTH_INVALID` / `PREMIUM_REQUIRED` → account disabled permanently.

### The circuit breaker is the interesting part

```python
GLOBAL_FAILURE_WINDOW = 30
GLOBAL_FAILURE_THRESHOLD = 3
```

If the *same error signature* appears on **three or more distinct accounts**
within 30 seconds, the whole pool goes into a global cooldown.

It was tempting to read that as evidence of a shared, non-per-account limit.
The measurement says otherwise: the AI rate limiter is per entitlement. The
breaker is still worth keeping, because correlated failure does happen for
other reasons — a Notion outage, an expired batch of sessions, or an
enforcement action taken against linked accounts at once (§5.2).

### The asymmetry you need to plan for

Rate limits on a consumer web product are usually enforced on more than one
dimension at once:

| Dimension | Adding accounts helps? |
|---|---|
| Per account / per workspace quota | Yes |
| Per source IP | **No** |
| Per device or client fingerprint | **No** |
| Per payment method or billing entity | **No** |
| Abuse heuristics on correlated behaviour | **Makes it worse** |

All your accounts are driven from one process, on one machine, behind one IP,
with one client version, in a tightly correlated timing pattern.

The measurement above shows the AI rate limiter is keyed per entitlement, so on
*that* dimension accounts do add headroom. The rest of the table is still
unverified, and the abuse-heuristic row is the one that ends accounts rather
than throttling them — see §5.

---

## 3. Bottlenecks in this implementation

Concrete, ordered by when you will meet them.

### 3.1 Pool state is written on every transition — fixed, partially

`_save_state()` is called on every acquire, every success and every failure. It
is a synchronous `write_text` plus `replace`, executed while holding
`self._condition`. At 5 accounts and 8 requests/minute this is invisible. At
10 accounts under sustained load it becomes a synchronous disk write in the
event loop on every state change, serialised behind one lock.

*Not yet changed.* It is measurable only above roughly 60 requests/minute,
which the per-account concurrency limit makes hard to reach. If you ever raise
per-account concurrency, fix this first: debounce the write, or move it to a
background task.

### 3.2 Conversation state grew with history length — **fixed**

`ConversationSegmentStore` rewrites its entire file on every turn. It used to
store one 64-character hash per message, for up to 500 conversations. A
500-message conversation contributed 32 KB on its own; a busy install could
reach megabytes rewritten synchronously per turn.

Now bounded: `SEGMENT_FINGERPRINT_WINDOW = 64` trailing hashes plus a count.
Rewrites inside the window are still detected, and the file size no longer
depends on conversation length. This was the sharpest scaling edge in the
codebase.

### 3.3 A timed-out account was reused immediately — **fixed**

`AccountLease.run` wrapped the call in `asyncio.wait_for`, and on timeout
raised straight out — without recording a failure, without a cooldown, and
without failing over. The stalled account stayed at the head of the LRU order
and was handed out again on the next request.

Now a timeout is treated like any other transport failure: cooldown, then
failover to the next account. Under a Notion slowdown this is the difference
between degrading gracefully and stalling every request in turn.

### 3.4 An exhausted allowance used to be retried forever — **fixed**

The library advises `retry_after = 0` for an empty response, meaning "try
again now". That is right for a one-off hiccup and wrong for the case that
actually produces it in practice: a spent Notion AI allowance answers with an
empty stream, identically, for hours.

The first failure still honours the advice. A repeat of the *same* error
signature on the same account now escalates the cooldown (30s, 60s, 120s …
capped at 30 minutes) and resets on the next success. Without this, an
exhausted pool re-probes every account every 30 seconds indefinitely.

Note the diagnostic consequence: an exhausted allowance is indistinguishable
from a transient fault at the API level, so `cogway doctor --live` names quota
as the first thing to check rather than guessing.

### 3.5 No coordination between processes

`pool-state.json` is written by whichever bridge process is running. Two
checkouts, or one bridge plus a manual script, both load the same account files
and neither knows about the other's in-flight requests. They will happily use
the same account concurrently, and the last writer wins on the state file.

If you ever want more than one bridge process, the account pool needs a real
shared lock, not a JSON file.

### 3.6 Startup reads every credential twice

`build_account_pool` calls `client.load_account()` once to validate and again
inside the `account_ids=[...]` comprehension. Harmless — it is startup only,
and account files are small — but it is why adding accounts slows startup
slightly more than it should.

### 3.7 One lock for everything

Every pool operation — selection, release, success, failure, status — takes the
same `asyncio.Condition`. With disk writes under that same lock (3.1), all
account bookkeeping is fully serialised. Again: fine at the current ceiling,
first thing to split if the ceiling moves.

---

## 4. What actually buys throughput

Ranked by leverage, and all of them are ordinary engineering rather than
attempts to look like more users than you are.

### 4.1 Fewer requests per task — the big one

Halving the number of planner turns doubles effective throughput without
touching an account. Already in place:

- **Several actions per turn.** The planner may return
  `{"actions": [...]}`, and every adapter converts them into several
  `tool_use` / `function_call` items. Independent reads now cost one Notion
  request instead of three.
- **Thread reuse.** A continued conversation sends only the new events, not the
  whole transcript, so requests stay small as the task grows.
- **Response cache.** An identical retried request returns the stored answer
  instead of hitting Notion again.

Room left: the planner is conservative about batching. A prompt that pushed
harder for parallel reads would cut turns further.

### 4.2 More than one concurrent request per account

The current limit of one is a simplification, not a Notion constraint. Two
turns in *different* threads on the same account are independent as far as the
thread state is concerned. Allowing, say, two concurrent requests per account
would double the ceiling with no extra accounts.

The catch: it doubles your request rate against whatever per-account limit
exists, and `thread_state_dir` writes would need review for concurrent access.
Try it with one account and watch the cooldown counters before scaling it.

### 4.3 Right-sizing reasoning effort

`COGWAY_REASONING_EFFORT=high` on everything is expensive in latency. Cheap
mechanical turns do not need it. There is currently no per-request override —
adding one would be a genuine improvement.

### 4.4 What I am deliberately not adding

Rotating IPs or proxies, randomising client fingerprints, jittering requests to
look human, or staggering account creation to avoid correlation. These do not
make the system faster or more reliable; their only purpose is to make
multi-account use harder for Notion to detect. That is not a bottleneck fix,
and building it would be helping to evade a provider's enforcement rather than
engineering around a technical limit. If throughput matters more than the
constraint allows, the honest answer is a provider whose terms permit
programmatic access.

---

## 5. Risks

### 5.1 Terms of service and account suspension

This is the dominant risk, and it grows with account count.

Using `token_v2` to drive Notion's private API from something that is not the
Notion client is very likely a terms violation on its own. Running several
accounts specifically to get more capacity than one account allows is the
pattern anti-abuse systems are built to find, and the signals are all present:
one IP, one machine, one client version, correlated request timing, accounts
often created close together with related billing.

Realistic outcomes, roughly in order of likelihood:

1. Rate limiting that tightens over time.
2. One account suspended.
3. **All linked accounts suspended together** — same IP, same payment method,
   same email domain are exactly how linkage is established.
4. Workspace data access lost along with the account.

Note that (3) is not a fraction of your capacity, it is all of it. The pool
gives you resilience against a *technical* failure of one account. It gives you
no protection at all against an enforcement action, because enforcement targets
the thing the accounts have in common.

### 5.2 Accounts created together behave as one account

Accounts registered from the same browser, on the same machine, behind the same
IP, in the same sitting, share nearly every signal a provider uses to link
identities: source address, client build, TLS and header ordering, cookie
lifecycle, timing, and often the email or payment pattern used to create them.

Two consequences follow, and both matter more than the throughput arithmetic
above:

- **They are unlikely to last.** A batch of accounts created this way tends to
  be actioned as a batch, sooner than any single account used normally would be.
- **Failure arrives everywhere at once.** See below — the pool cannot route
  around a limit that all accounts share.

There is no configuration in Cogway that changes this, and there deliberately
is none: anything that made the accounts look less related would exist purely
to defeat that linkage, which is a different activity from running the software.
Plan on the basis that a pool of self-registered accounts is a temporary
resource, not infrastructure.

### 5.3 Correlated failure, not independent failure

The failover logic assumes accounts fail independently. If the limit is
per-IP, they fail together: three accounts hit the same error inside 30
seconds, the circuit breaker opens, and every request returns 503 until the
global cooldown expires. You get an outage rather than degraded service —
which is the correct behaviour, but it means the pool cannot rescue you from
the failure mode that is actually most likely.

### 5.4 Where your code ends up

Every prompt becomes a real conversation in a real Notion workspace. Source
code, file contents, error messages and tool output are stored there and are
visible to anyone with workspace admin access, subject to that workspace's
retention. With several accounts, your project's context is scattered across
several workspaces rather than one.

### 5.5 Cost

A free Notion account does reach all three models — verified on clean ones,
Opus 5 included — so the entry cost is zero. It stays zero only until the free
Notion AI allowance runs out, and that allowance is a one-time trial: it is
granted once and does not renew. After that the account answers nothing until
it is upgraded.

So sustained use means a paid Notion AI seat per account, and ten accounts is
ten subscriptions. The alternative — replacing each spent account with a newly
registered one — is not a cost model but the pattern described in §5.2, which
tends to be actioned as a batch. Compare either against the list price of the
API you are substituting before assuming this is cheaper.

### 5.6 Credential blast radius

`token_v2` is a full-session cookie, not a scoped API key. It grants everything
the account can do in Notion, not just AI. Ten accounts means ten
password-equivalent secrets on one disk in one directory. They are stored
`0600` and never logged, but the exposure scales linearly with account count.

### 5.7 Undocumented and unversioned

Notion can change the private API without notice. The model aliases
(`fable-5 → acai-budino-high` and friends) are internal names; if they change,
requests silently route to a different model rather than failing. `cogway
doctor` checks them against the shipped table for exactly this reason.

---

## 6. Practical guidance

If you are going ahead anyway:

- **Two or three accounts, not ten.** The marginal throughput per account falls
  once the shared limits bind, while the linkage risk keeps rising.
- **Watch the counters.** `cogway status` shows per-account assignments,
  failures and cooldowns. Cooldowns appearing on several accounts at once is
  the signal that the limit is shared, not per-account — at that point more
  accounts buy nothing.
- **Alert on the circuit breaker.** `circuit_breaker_opened` in the logs means
  correlated failure. It is the earliest warning you get.
- **Keep one bridge process.** There is no cross-process account coordination.
- **Do not put anything in a prompt that must not live in a Notion workspace.**
- **Have a fallback provider configured.** Suspension is not a graceful
  degradation, and it can take all accounts at once.
