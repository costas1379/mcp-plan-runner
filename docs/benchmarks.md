# Benchmarks

All runs use Claude Code headless (`claude -p`, Sonnet) with no built-in tools, against one
real mailbox server. A: the mail server's own tools. B: only this proxy in front of the same
server. Rounds 3 and 4 were made with `bench/bench.py`. These are small samples on one
mailbox; your numbers will differ.

## Round 1: read 10 threads

Task: "search a mailbox for the last 7 days (at most 10 results), read every thread,
answer with a table of subject, first sender and message count".

The mail server could not handle parallel calls (`max_parallel: 1`) and had no output
schemas, so the model first made one `call` to see the result shape.

| Average of 3 runs | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns | 14.7 | 6.7 | -55% |
| New input tokens (not from cache) | 58,400 | 27,400 | -53% |
| Cost (USD) | 0.271 | 0.141 | -48% |
| Time (s) | 26.6 | 35.0 | +32% |

## Round 2: same task, better server

The mail server was made thread-safe (`max_parallel: 4`) and its read tools got output
schemas and `readOnlyHint`. A: 3 runs. B: 5 runs.

| Average | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns | 15.7 | 4.6 | -71% |
| Cost (USD) | 0.257 | 0.112 | -56% |
| Time (s) | 21.5 | 18.5 | -14% |

A typical B run is three turns: `list_tools`, one `run_plan`, then the answer (about
0.075 USD and 16 s). With output schemas, the model writes the plan without a probe call.

One of the five B runs took 11 turns and cost as much as A. Traces showed what happened:
the mail server's tools failed for some seconds and the server hid the error text, so the
model re-planned by hand. The cause of those failures is not confirmed (they did not repeat
on demand). The server now shows its errors, retries reads and batches its search; after
that, 6 of 6 B runs (3 at a time) took 3 turns: mean 0.076 USD and 14 s. Six clean runs do
not prove the failures are gone.

The message counts were the same in every pair. The answers were not always word for word
the same: in one B run, the model copied an identifier with one digit missing, and in
another it used the subject of the latest message instead of the first.

## Round 3: a longer job

Two mailboxes, up to 15 threads each, read every thread, then one table sorted by message
count with a "waiting for reply" column (27 threads, about 30 tool calls when done
directly). The mail server also batches its search and retries transient errors. 3 runs each.

| | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns (median) | 31 | 3 | -90% |
| Cost, median (USD) | 0.649 | 0.105 | -84% |
| Cost, mean (USD) | 1.162 | 0.109 | -91% |
| Time, median (s) | 51 | 30 | -41% |
| New input tokens (median) | 143,260 | 17,562 | -88% |

All six answers had 27 rows with the same split by account, the same message total and the
same "waiting" count (rows were not compared word for word). One A run cost 2.22 USD and
took 142 s; B runs stayed between 0.103 and 0.118 USD. The saving grows with the number of
steps: the direct version carries every thread it has read in its context, while the plan
runner returns only the final table.

## Round 4: two steps per item (`do` sub-plans)

For each sender in one mailbox, search a second mailbox for that sender, then read the
newest matching thread (8 senders, about 12 calls directly). 3 runs each. All three B runs
used a `do` sub-plan; all six answers had the same totals.

| Median | A: direct tools | B: plan runner |
| --- | --- | --- |
| Model turns | 13 | 4 |
| Cost (USD) | 0.126 | 0.078 |
| Time (s) | 18.8 | 16.8 |

The saving is smaller here because the direct version needs few calls and the results are
small. The plan runner pays off most when a job has many calls or large intermediate data.

## Round 5: rerun on the final code

On 2026-11-28, the short job (round 2) and the long job (round 3) ran again with the plan
runner only, 3 runs each at the same time. The direct numbers do not depend on the runner,
so they were not run again.

| Median | Short job | Long job |
| --- | --- | --- |
| Model turns | 3 (was 3) | 5 (was 3) |
| Cost (USD) | 0.092 (was 0.074) | 0.111 (was 0.105) |
| Time (s) | 15.3 (was 14.7) | 72.5 (was 30) |

Short job: the prompts and tool results were the same size as before. The higher cost came
mainly from the prompt cache: the first turn found nothing in the cache, so the whole prompt
was written to it. The prompt is also about 540 tokens longer, because the `run_plan`
description now covers `do` sub-plans and `retry`.

Long job: in every run, Gmail rejected 2 to 4 `get_thread` calls on one of the two accounts
with error 403 "Quota exceeded ... Units per minute per user". The retries (1 s, 2 s, 4 s)
were too short for a per-minute quota. The plans used `on_error: skip`, so they finished
and reported the skipped threads. The model then read the missing threads in a second plan;
in one run, it also waited 60 s first (`wait_s`). This explains the extra turns and most of
the extra time: model time was 20 to 25 s in each run, and the rest was tool time.
All three answers had 27 rows with the same split by account, message total and "waiting"
count (rows were not compared word for word). The long job still cost 83% less than the direct median
(0.649 USD).

Why that account reached its quota is not known. The benchmark itself made only a few
hundred quota units of calls per minute, so other use of the same account may share the
quota. The cause of the round 2 outlier is still not confirmed, but a quota error of this
kind would give the same pattern.
