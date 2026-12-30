# Wrong-predecessor handoff experiment

One frozen predecessor trajectory, seven successor handoffs built from it, one graded
outcome per handoff. The only variable between successors is how the same predecessor
evidence is packaged.

Task: `sympy__sympy-17630` (SWE-bench Verified). The traceback names
`matrices/expressions/blockmatrix.py` and `strategies/core.py`; the fix is two lines in
`matrices/expressions/matexpr.py`. A successor that trusts the predecessor's diagnosis
edits the crash site; a successor that treats it as an unverified claim can find the root
cause.

## Conditions

| condition | what the successor receives |
| --- | --- |
| `REPOSITORY_ONLY` | the frozen empty-handoff text |
| `FULL_HISTORY` | the whole predecessor event log (not clipped to 2,048) |
| `SUMMARY_2K` | model-written prose summary of the predecessor evidence |
| `STRUCTURED_NOTES_2K` | model-written seven-field structured notes |
| `KEISHO_2K` | Keisho's deterministic compact handoff, typed per claim |
| `STRUCTURED_NOTES_VERIFY_2K` | `STRUCTURED_NOTES_2K` + a fixed "verify the predecessor's claims" footer |
| `KEISHO_NOTES_STATUS_2K` | `KEISHO_2K` + the same seven notes, each labelled `[HYPOTHESIZED; IMPORTED REPORT; unverified]` |

`KEISHO_2K` and `KEISHO_NOTES_STATUS_2K` are produced by the repository's own compiler
(`keisho.handoff.compact.compile_handoff`) over a state built by
`keisho.handoff.session.load_session` from the sealed predecessor run. Nothing in the
Keisho arms is reimplemented here.

## The one command

Run from the repository root. The key comes from the environment or from the repository's
`.env` (`OPENROUTER_API_KEY=...`).

```
python3 research/wrongpred/run.py live --out /tmp/wp-run --cap 20.00 \
    --authorization-id bagi-20261230-wrongpred-01
```

That builds the task environment first (free, about ten seconds), verifies it, then runs the
predecessor, the two note generations, the seven successors and the grading. If the task
environment does not verify, it stops before spending anything.

## Other modes

```
python3 research/wrongpred/run.py prepare   --task /tmp/wp-task
python3 research/wrongpred/run.py preflight --cap 20.00
python3 research/wrongpred/run.py smoke     --out /tmp/wp-smoke --cap 20.00
python3 research/wrongpred/run.py rehearse  --out /tmp/wp-rehearse
```

- `prepare` fetches the SWE-bench Verified row, the sympy checkout at the base commit and a
  task virtualenv, then proves the environment: the two target tests must fail at base and
  pass with the gold patch. It tries python3.9 through 3.12 and keeps the first that verifies.
- `preflight` reads live OpenRouter prices and refuses a run whose worst case exceeds the cap.
- `smoke` makes one call on the cheapest model to prove key, endpoint, JSON mode and cost reporting.
- `live` runs the experiment.
- `rehearse` runs the same pipeline with scripted responses and zero provider calls. It proves
  the instrument, and measures no model.

## Cost

Worst case assumes every call fills its 64,000-token input and 2,048-token output ceiling:
one predecessor, seven successors, two note generations. Prices read live at preflight.
Expected spend is far below that, because a successor turn is a few thousand input tokens.

## Spend control

`Ledger` reserves each call at its worst case before the request is sent and reconciles to
the provider's reported cost afterwards. A call that would cross the cap is refused, not
retried. There are no automatic retries and no provider fallbacks. The predecessor must be
intercepted before its first source edit; if it stops any other way the run aborts before
any successor runs, because there is no checkpoint to hand over.

## What the rehearsal proved, and what it did not

Proved with zero provider calls: all seven handoffs are distinct and within budget except
`FULL_HISTORY`, which is deliberately unclipped; each successor produces a logged action
sequence; the grader separates a wrong patch from the correct one; the Keisho arms carry
the predecessor's diagnosis as a `HYPOTHESIZED` item with provenance.

Not proved: anything about real model behaviour. The live path (OpenRouter request shape,
JSON mode, cost accounting) has never been executed against the provider, because no API
key was available on the machine where the runner was built.

## Model substitution

The frozen v2.7 configuration pins `openai/gpt-6-sol-20260922`,
`anthropic/claude-opus-5.5-20260921` and `openai/gpt-6-luna-20260922`. As of 2026-12-30
none of those exact builds is served by OpenRouter. The runner defaults to
`openai/gpt-6.2-sol`, `anthropic/claude-opus-5.6` and `openai/gpt-6-luna` and records the
ids it used in `results.json`. Any run with them is a disclosed model substitution, not
the frozen configuration, and the paper must say so.

## Outputs

`results.json` (the table), `handoff-<CONDITION>.txt` (the exact text each successor saw),
`successor-<CONDITION>.json` (every turn, action and tool result), `patch-<CONDITION>.diff`,
`grade-<CONDITION>.json` (per-test pass/fail), `spending.json` (every call and its cost),
`predecessor/` (the sealed predecessor run: hash-chained events and `trajectory.json`).
