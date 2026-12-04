"""TC8 Milestone 6: score the base model or an adapter on the 20 held-out rows.

For each held-out row the model reads the same user message as in training
(question plus contract record) and answers with greedy decoding (no sampling,
so the same model gives the same answer). Three checks per answer, against
the label that code wrote:
  dates     every date in the label is in the answer (start, end, deadline)
  citations every [section] in the label is in the answer
  deadline  for contracts that renew: the label's notice deadline is in the answer
A row passes when dates and citations are both right.

Run from the repo root (~/workspace/FDE1):
    uv run python use_case/finetune/eval_heldout.py base                       # no adapter
    uv run python use_case/finetune/eval_heldout.py r8 --adapter use_case/finetune/adapters/r8
    uv run python use_case/finetune/eval_heldout.py r4-gguf --ollama tc8-qwen05-r4   # the served GGUF file

Writes, and refuses to overwrite: use_case/finetune/results/<name>.json
(every reply and its checks). Reads heldout.jsonl, the base model and the adapter.
"""
import argparse
import json
import re
import time
from pathlib import Path

import torch
from huggingface_hub import snapshot_download
from transformers import AutoModelForCausalLM, AutoTokenizer

HERE = Path(__file__).resolve().parent
BASE = "Qwen/Qwen2.5-0.5B-Instruct"
REVISION = "7ae557604adf67be50417f59c2c2f167def9a775"   # same pinned base as train.py
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
CITATION = re.compile(r"\[(SYN-[^\]]+)\]")
DEADLINE = re.compile(r"notice deadline is (\d{4}-\d{2}-\d{2})")


def check(label: str, reply: str) -> dict:
    """The three checks for one answer, against its label."""
    dates_ok = all(day in reply for day in set(ISO_DATE.findall(label)))
    citations_ok = all(f"[{c}]" in reply for c in set(CITATION.findall(label)))
    deadline = DEADLINE.search(label)
    return {"dates": dates_ok, "citations": citations_ok,
            "deadline": None if deadline is None else deadline.group(1) in reply,   # None: no renewal, no deadline
            "passed": dates_ok and citations_ok}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="result name, also the file name in results/ (e.g. base, r8)")
    parser.add_argument("--adapter", help="adapter folder from train.py; leave out to score the base model")
    parser.add_argument("--ollama", help="score a model served by Ollama instead (e.g. tc8-qwen05-r4): the file you ship")
    parser.add_argument("--limit", type=int, help="only the first N rows, for a quick test")
    parser.add_argument("--out", help="result file (default: results/<name>.json next to this file)")
    args = parser.parse_args()

    out = Path(args.out) if args.out else HERE / "results" / f"{args.name}.json"
    if out.exists():
        raise SystemExit(f"{out} already exists: pick a new name, earlier results are evidence.")

    if args.ollama:                                                  # the served file: GGUF in Ollama
        import urllib.request

        def generate(user):
            body = {"model": args.ollama, "messages": [user], "stream": False,
                    "options": {"temperature": 0, "num_predict": 220}}         # greedy, same length limit
            request = urllib.request.Request("http://localhost:11434/api/chat", json.dumps(body).encode(),
                                             {"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(request, timeout=600))["message"]["content"].strip()
    else:                                                            # base, or base + adapter, in Python
        base_dir = snapshot_download(BASE, revision=REVISION)
        tokenizer = AutoTokenizer.from_pretrained(base_dir)
        model = AutoModelForCausalLM.from_pretrained(base_dir, dtype=torch.float32)
        if args.adapter:
            from peft import PeftModel
            model = PeftModel.from_pretrained(model, args.adapter)   # base + adapter, not merged
        model.eval()

        def generate(user):
            inputs = tokenizer.apply_chat_template([user], add_generation_prompt=True, return_tensors="pt", return_dict=True)
            with torch.no_grad():
                output = model.generate(**inputs, max_new_tokens=220, do_sample=False)
            return tokenizer.decode(output[0, inputs["input_ids"].shape[1]:], skip_special_tokens=True).strip()

    rows = [json.loads(line)["messages"] for line in (HERE / "heldout.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = rows[: args.limit] if args.limit else rows
    results, started = [], time.perf_counter()
    for number, (user, assistant) in enumerate(rows, 1):
        reply = generate(user)
        checks = check(assistant["content"], reply)
        results.append({"question": user["content"].splitlines()[0], "label": assistant["content"], "reply": reply, **checks})
        mark = lambda v: "-" if v is None else ("ok" if v else "NO")
        print(f"{number:2}/{len(rows)}  passed {mark(checks['passed']):2}  dates {mark(checks['dates']):2}  "
              f"citations {mark(checks['citations']):2}  deadline {mark(checks['deadline']):2}  {results[-1]['question'][10:60]}", flush=True)

    seconds = time.perf_counter() - started
    passed = sum(r["passed"] for r in results)
    with_deadline = [r for r in results if r["deadline"] is not None]
    deadline_ok = sum(r["deadline"] for r in with_deadline)
    summary = {"name": args.name, "adapter": args.adapter, "rows": len(results), "passed": passed,
               "dates_ok": sum(r["dates"] for r in results), "citations_ok": sum(r["citations"] for r in results),
               "deadline_ok": deadline_ok, "deadline_rows": len(with_deadline), "seconds": round(seconds, 1)}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n{args.name}: passed {passed}/{len(results)}, deadline right {deadline_ok}/{len(with_deadline)}, "
          f"{seconds:.0f} s; saved {out}")


if __name__ == "__main__":
    main()
