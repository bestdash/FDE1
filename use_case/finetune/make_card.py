"""TC8 Milestone 8: the adapter card for the chosen adapter (rank 4).

Fills helpers.adapter.AdapterCard from the files on disk, not from memory:
the base model's config.json (geometry), train.jsonl (hash), the adapter's
run.json (settings), and the held-out results (the two eval numbers).
Eval numbers (Darya's choice, Dec 7): the base model and the served adapter
on the same 20 held-out rows. The Week 4 harness numbers go in the notes.

Run from the repo root (~/workspace/FDE1):
    uv run python use_case/finetune/make_card.py

Writes one file: use_case/finetune/adapters/r4-lr1e3/adapter_card.json
(beside the weights). Prints card.gaps(), which must be [], and verify_base().
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))                 # repo root, so helpers/ is importable
from helpers.adapter import AdapterCard
from huggingface_hub import snapshot_download

ADAPTER = HERE / "adapters" / "r4-lr1e3"
OUT = ADAPTER / "adapter_card.json"


def held_out_share(name: str) -> float:
    """Share of the 20 held-out rows that passed, from results/<name>.json."""
    summary = json.loads((HERE / "results" / f"{name}.json").read_text(encoding="utf-8"))["summary"]
    return summary["passed"] / summary["rows"]


def main():
    run = json.loads((ADAPTER / "run.json").read_text(encoding="utf-8"))
    base_dir = Path(snapshot_download(run["base_model"], revision=run["base_revision"]))   # already on disk

    card = AdapterCard(
        name="tc8-qwen05-r4: contract date answers",
        base_model=run["base_model"],
        base_licence="Apache-2.0 (LICENSE file of the base, checked Dec 4); commercial use allowed",
        base_revision=run["base_revision"],
        rank=run["rank"],
        alpha=run["alpha"],
        target_modules=run["target_modules"],
        trained_at="2026-12-04, laptop CPU, PEFT (Session 15 CPU recipe), "
                   f"learning rate {run['learning_rate']}, {run['epochs']:g} epochs, {run['steps']} steps, {run['seconds']:.0f} s",
        notes=("Task: question about when a contract ends, renews or can be cancelled, plus the contract record, "
               "in ONE user message -> answer with end date, start date, renewal and notice deadline, each with its "
               "cited section. Held-out: 17 of 20 passed, 6 of 9 notice deadlines right (the 60 and 90-day "
               "subtractions fail): shape learned, date arithmetic not. Served as 8-bit GGUF in Ollama "
               "(tc8-qwen05-r4, use_case/finetune/Modelfile): set repeat_penalty 1.0, the default 1.1 drops it "
               "to 13 of 20. Not usable as the agent: Week 4 harness headline 0.154 (false 'missing' claims judge, "
               "0 to 1), against 0.769 for qwen2.5:3b prompted and 1.000 for Claude Sonnet 5.5 (closed, v2 prompt). "
               "Synthetic data only."),
    )
    card.record_base(base_dir / "config.json")
    card.record_data(HERE / "train.jsonl", rows=run["data_rows"],
                     notes="made by use_case/finetune/make_data.py (seed 8): made-up vendors SYN-11 to SYN-90, "
                           "labels written by code from one hand-written template; no eval or held-out vendor")
    card.record_eval(baseline=held_out_share("base"), candidate=held_out_share("r4-gguf-rp1"),
                     harness="use_case/finetune/eval_heldout.py: 20 held-out rows (SYN-91 to SYN-99, SYN-01, "
                             "SYN-06), share that passed (every date and citation of the label); baseline = base "
                             "model alone, candidate = the served GGUF file with repeat_penalty 1.0")

    if not run["data_sha256"].startswith(card.data_sha256):   # the card keeps the first 32 hex characters

        raise SystemExit("train.jsonl changed since training: the card would describe other data.")
    card.save(OUT)
    print("gaps:", card.gaps())
    print("verify_base:", card.verify_base(base_dir / "config.json"))
    print(f"improvement: {card.improvement:+.2f}; saved {OUT.relative_to(HERE.parents[1])}")


if __name__ == "__main__":
    main()
