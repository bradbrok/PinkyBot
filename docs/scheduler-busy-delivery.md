# Bounded scheduler delivery

`SCHEDULER_BUSY_DELIVER_AFTER_S` controls how long a scheduled wake waits for an
idle transport. Set it in registry settings or the daemon environment; the
registry setting takes precedence. The default is 600 seconds. Invalid,
non-finite and non-positive values fall back to the default.

For each fire, the effective delay is the minimum of that setting, half its
replay-age limit, and half the receipt ceiling. The absolute deadline follows
the original fire across release and API routing. Before it, scheduler delivery
waits for idle. After it, Claude and Codex tmux use the ordinary mid-turn paste
path, retaining the context lock, REPL lock, cancellation fence and unresolved
paste veto. A busy hook or active tool alone cannot prolong that wait.

Each scheduler paste writes `pasted_at` and its owning session generation to the
exact-fire ledger, together with the exact pasted prompt, before handing text to tmux. This marker is not acceptance
and does not increment delivery attempts. A crash after the marker may lose a
wake, but its replay cannot duplicate work. If that session is lost before
acceptance while its receipt is still active, the row records `PASTED_UNCONFIRMED_SESSION_LOST` and follows the
existing owner-alert route. Restart context lists its schedule name and fire
time with a warning to check before redoing the work.
The listing stops once a later fire of the same schedule has been accepted, as
long as that schedule still exists, is recurring and is not a direct-send
schedule. The check reads the schedule as it is configured now and keeps no
history: removing the schedule or switching it to direct sending brings a hidden
line back. The listing ends for good when the ledger row is pruned.

Acceptance means the session read the prompt. The tmux transports, Codex exec
and Codex app-server also record when the accepting turn finishes successfully.
A folded prompt belongs to the running turn. If that turn fails, is interrupted
or loses its session, restart context warns that the work may still be due.
The warning expires 24 hours after acceptance or when a later fire of the same
recurring schedule is accepted. Accepted wakes never replay. Older receipts,
SDK injection and late probes without a known turn keep their existing behavior.

A past-deadline paste has a fresh acceptance window from the paste handoff.
Only existing transcript or queue-dequeue evidence grants acceptance. Released
rows also receive a fresh first receipt window. Neither change resets the
replay staleness clock or counts context rendering as delivery.

An unreceipted scheduler paste has no acceptance evidence when a completion
removes its local entry. Claude tmux settles it after two consecutive watchdog
ticks with fresh idle status and no native queue evidence: exact transcript
proof accepts it immediately, a known unconsumed owner-less paste can be
redelivered, and unavailable proof, disabled recovery or a replay limit reports
it undelivered.
Before redelivering, it re-checks the first paste under the REPL lock: consumed
proof accepts the receipt without another paste, and unavailable proof reports
it undelivered without another paste. If the pane accepts the first paste only
after the second paste, the prompt runs twice. The existing replay of a
surviving entry has no such re-check.
A marked fire is reported undelivered and is never pasted twice. A lost paste
inside a long turn waits for a completion; an idle report older than the paste
waits for a later completion, and native queue evidence waits for dequeue or
fold completion. The idle check still cannot see a harness-started turn before
its first tool call. Recovery of a surviving entry still permits a later wake
before the replay, which waits in the ordinary worker. Codex keeps its existing
receipt rule.

Drain parking applies each row's own age limit. An attempt-cap event parks only
the oldest fire of the current drain episode. Restart context also lists owed
recurring wakes without consuming or receipting them.

Inflight checks use the stored pasted text, so later stale-drop notices cannot
change its identity. A legacy marked row without that text conservatively
fences its schedule until the owning session changes or its original receipt
ceiling expires. At the ceiling it is abandoned with
`PASTED_PROMPT_UNKNOWN_RECEIPT_CEILING` and one owner alert; the marked fire is
never replayed. Pre-marker rows retain the existing reconstructed-prompt probe.

Rows fired after the newest targeted fire start a fresh drain-attempt budget.
Rows sharing a targeted fire time (an attempt-cap tie) and targeted rows whose
park write failed keep the episode's attempt history: they were present for
every counted check.
Owner-alert coverage still includes the observed cohort, so a younger row's
later park does not generate a separate page for that same cohort.
