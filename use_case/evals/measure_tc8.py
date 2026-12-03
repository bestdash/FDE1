"""TC8: one Week 4 harness run that also records tokens per question.

Same cases, same scorers, same judge as run.py. The harness is not changed:
this file only wraps the system under test to keep the token counts that
retrieval.py already computes. Used for every column of the four-number table:
Milestone 2 (closed), 3 (open, prompted), 7 (open, fine-tuned).

Run from 01_Product_Engineering/challenge (its environment has the app's packages, e.g. fastapi):
    uv run python ../../use_case/evals/measure_tc8.py tc8-dry --limit 1   # dry run: 1 case, no judge, no compare
    uv run python ../../use_case/evals/measure_tc8.py tc8-closed          # full run: 13 cases, judge, compare

Writes, and refuses to overwrite:
    use_case/evals/runs/<name>.json          the run report (scores, seconds per case)
    use_case/evals/runs/<name>-tokens.jsonl  tokens and tool calls per case
"""
import argparse
import json
import os
import sys
from datetime import date

import harness as evals                              # use_case/evals/harness.py: cases, scorers, endpoint, judge
from helpers import harness                          # run, save, load, compare (harness.py put the repo root on sys.path)
from run import BASELINE, HEADLINE, bootstrap_ci     # same baseline file, headline scorer and interval as Week 4

if str(evals.CHALLENGE) not in sys.path:
    sys.path.insert(0, str(evals.CHALLENGE))         # app.py imports schema, llm, retrieval from its folder
import app                                           # the TC3 endpoint module; importing it also loads .env via llm.py

RUNS = evals.EVALS / "runs"


# --- Token counting -------------------------------------------------------------
# answer_contract_question (app.py) calls run_agent (retrieval.py), which already
# sums tokens_in and tokens_out over every model call for one question. The
# endpoint returns only the answer text, so the counts are lost. We wrap
# run_agent and keep them. app.py did "from retrieval import run_agent", so the
# name to replace is app.run_agent, not retrieval.run_agent.
# Read-only: the wrapper changes nothing the agent does, it only reads its result.

_original_run_agent = app.run_agent
_current = {}      # counts for the question being answered right now
TOKENS = {}        # question -> its counts, filled by system() below


def counted_run_agent(*args, **kwargs):
    """Call the real run_agent, then add its token counts to the current question."""
    result = _original_run_agent(*args, **kwargs)
    _current["tokens_in"] = _current.get("tokens_in", 0) + result["tokens_in"]
    _current["tokens_out"] = _current.get("tokens_out", 0) + result["tokens_out"]
    _current["tool_calls"] = _current.get("tool_calls", 0) + len(result["trace"])
    _current["stopped"] = result["stopped"]              # "answer", "final_turn" or "max_turns"
    return result


app.run_agent = counted_run_agent


def system(question: str) -> str:
    """The system under test: exactly evals.endpoint, plus a note of the tokens it used.

    The harness times this function only. The judge scores afterwards, outside
    it, so neither the judge's seconds nor its tokens are counted here.
    """
    _current.clear()
    answer = evals.endpoint(question)
    TOKENS[question] = dict(_current) or {"tokens_in": 0, "tokens_out": 0, "tool_calls": 0,
                                          "stopped": "no model call"}   # e.g. the "no contracts assigned" reply
    return answer


# --- The run --------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="run name, also the file name in runs/ (e.g. tc8-closed)")
    parser.add_argument("--limit", type=int, help="dry run: only the first N cases, no judge, no compare")
    parser.add_argument("--against", default="tc8-closed",
                        help="closed run in runs/ to compare with, same prompt version (e.g. tc8-closed-v2)")
    args = parser.parse_args()

    report_file = RUNS / f"{args.name}.json"
    tokens_file = RUNS / f"{args.name}-tokens.jsonl"
    if report_file.exists() or tokens_file.exists():
        raise SystemExit(f"{report_file.name} already exists: pick a new name, earlier runs are evidence.")

    cases = evals.CASES[: args.limit] if args.limit else evals.CASES
    scorers = dict(evals.SCORERS)                        # the 4 model-free scorers
    meta = {"date": date.today().isoformat(), "llm_model": os.environ.get("LLM_MODEL"),
            "llm_api_base": os.environ.get("LLM_API_BASE"), "judge_model": None}

    if not args.limit:                                   # full run: add the judge, as run.py does
        judge = evals.make_judge()
        print(judge.calibrate(evals.JUDGE_CASES, wrong_answer=evals.BAD_ANSWER))
        if not judge.calibration.passed:
            raise SystemExit("The judge failed calibration: no numbers from an unchecked judge.")
        scorers[HEADLINE] = evals.judge_scorer(judge)
        meta["judge_model"] = os.environ.get("JUDGE_MODEL")
        meta["calibration"] = str(judge.calibration)

    report = harness.run(cases, system, scorers, name=args.name, meta=meta,
                         progress=lambda done, total: print(f"  {done}/{total}", flush=True))
    print(report)
    evals.show_failures(report)

    if not args.limit:                                   # headline and compare only make sense on all 13 cases
        scores = [result.scores[HEADLINE] for result in report.results]
        mean = sum(scores) / len(scores)
        low, high = bootstrap_ci(scores)
        report.meta["headline"] = {"scorer": HEADLINE, "mean": mean, "ci95": [low, high], "n": len(scores)}
        print(f"Headline {HEADLINE}: {mean:.3f}, 95% CI [{low:.3f}, {high:.3f}], n={len(scores)}")
        # 1. Required by the README: against the frozen Week 4 baseline (Nov 2).
        #    Must say PASS or REGRESSION, not NOT COMPARABLE.
        print("vs Week 4 baseline.json:", harness.compare(harness.load(BASELINE), report))
        # 2. Extra, stricter: against today's closed run with the same prompt (--against).
        #    Skipped for that closed run itself, and before it exists.
        closed = RUNS / f"{args.against}.json"
        if closed.exists() and args.name != args.against:
            print(f"vs {args.against}:", harness.compare(harness.load(closed), report))

    # Write the two files (the only writes this script makes).
    harness.save(report, report_file)
    rows = [{"question": result.input, "seconds": round(result.seconds, 2), **TOKENS.get(result.input, {})}
            for result in report.results]
    tokens_file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")

    print(f"\nPer case (model {meta['llm_model']}):")
    for row in rows:
        print(f"  {row['seconds']:6.1f} s  in {row.get('tokens_in', 0):6}  out {row.get('tokens_out', 0):5}"
              f"  tools {row.get('tool_calls', 0)}  {row['question'][:55]}")
    print(f"saved {report_file.relative_to(evals.ROOT)} and {tokens_file.relative_to(evals.ROOT)}")


if __name__ == "__main__":
    main()
