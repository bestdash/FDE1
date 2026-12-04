"""TC8 Milestone 6: one LoRA training run on the date-answer data, on the CPU.

Same recipe as the Session 15 CPU path (train_with_peft in S15_LoRA_Fine_Tuning.py):
LoRA on q_proj and v_proj, the prompt masked with -100 so only the answer is
scored, learning rate 2e-4, batch 2 with 4 accumulation steps. The rank is the
option you sweep.

Run from the repo root (~/workspace/FDE1), where torch, transformers and PEFT live:
    uv run python use_case/finetune/train.py --rank 8

Writes, and refuses to overwrite: use_case/finetune/adapters/r<rank>/ with the
adapter weights (a few MB) and run.json (settings, time, losses, data hash).
Reads train.jsonl and the base model from the Hugging Face cache. Nothing else.
"""
import argparse
import hashlib
import json
import time
from pathlib import Path

import torch
from huggingface_hub import snapshot_download
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, DataCollatorForSeq2Seq, Trainer, TrainingArguments

HERE = Path(__file__).resolve().parent
BASE = "Qwen/Qwen2.5-0.5B-Instruct"
REVISION = "7ae557604adf67be50417f59c2c2f167def9a775"   # checked Dec 4: the snapshot on disk; pinned so the base cannot drift
TRAIN_FILE = HERE / "train.jsonl"


def to_training_example(pair, tokenizer):
    """Token ids for one row. The prompt is masked with -100, so only the answer is scored (as in S15)."""
    prompt = tokenizer.apply_chat_template(pair[:1], add_generation_prompt=True, tokenize=False)
    prompt_ids = tokenizer(prompt, add_special_tokens=False).input_ids
    full_ids = tokenizer(prompt + pair[1]["content"] + tokenizer.eos_token, add_special_tokens=False).input_ids
    return {"input_ids": full_ids, "labels": [-100] * len(prompt_ids) + full_ids[len(prompt_ids):]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rank", type=int, required=True, help="LoRA rank r: the width of the two small matrices")
    parser.add_argument("--alpha", type=int, help="LoRA alpha (default: 2 x rank, as in S15: r=8, alpha=16)")
    parser.add_argument("--epochs", type=float, default=3, help="passes over the 80 rows (default 3)")
    parser.add_argument("--lr", type=float, default=2e-4, help="learning rate: how big each update step is (default 2e-4, as in S15)")
    parser.add_argument("--max-steps", type=int, default=-1, help="stop early, for a quick test only")
    parser.add_argument("--out", help="adapter folder (default: adapters/r<rank> next to this file)")
    args = parser.parse_args()

    out = Path(args.out) if args.out else HERE / "adapters" / f"r{args.rank}"
    if out.exists():
        raise SystemExit(f"{out} already exists: pick another --out, earlier runs are evidence.")
    alpha = args.alpha or 2 * args.rank

    base_dir = snapshot_download(BASE, revision=REVISION)          # already downloaded: no network needed
    tokenizer = AutoTokenizer.from_pretrained(base_dir)
    rows = [json.loads(line)["messages"] for line in TRAIN_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    examples = [to_training_example(pair, tokenizer) for pair in rows]

    model = AutoModelForCausalLM.from_pretrained(base_dir, dtype=torch.float32)   # float32: the CPU path
    model = get_peft_model(model, LoraConfig(r=args.rank, lora_alpha=alpha,
                                             target_modules=["q_proj", "v_proj"], task_type="CAUSAL_LM"))
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total = sum(p.numel() for p in model.parameters())
    print(f"rank {args.rank}, alpha {alpha}: {trainable:,} trainable of {total:,} ({trainable / total:.3%})", flush=True)

    trainer = Trainer(
        model=model,
        args=TrainingArguments(
            output_dir=str(out / "trainer"), num_train_epochs=args.epochs, max_steps=args.max_steps,
            per_device_train_batch_size=2, gradient_accumulation_steps=4, learning_rate=args.lr,
            use_cpu=True, save_strategy="no", report_to=[], logging_steps=1, disable_tqdm=True),
        train_dataset=examples,
        data_collator=DataCollatorForSeq2Seq(tokenizer, padding=True),
    )
    started = time.perf_counter()
    trainer.train()
    seconds = time.perf_counter() - started
    model.save_pretrained(str(out))                                   # the adapter only, not the base

    losses = [entry["loss"] for entry in trainer.state.log_history if "loss" in entry]
    run = {"base_model": BASE, "base_revision": REVISION, "rank": args.rank, "alpha": alpha,
           "target_modules": ["q_proj", "v_proj"], "epochs": args.epochs, "learning_rate": args.lr, "steps": len(losses),
           "seconds": round(seconds, 1), "loss_first": losses[0], "loss_last": losses[-1],
           "trainable_params": trainable, "total_params": total,
           "data_path": "use_case/finetune/train.jsonl", "data_rows": len(rows),
           "data_sha256": hashlib.sha256(TRAIN_FILE.read_bytes()).hexdigest()}
    (out / "run.json").write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
    print(f"done: {len(losses)} steps in {seconds:.0f} s, loss {losses[0]:.3f} -> {losses[-1]:.4f}; saved {out}")


if __name__ == "__main__":
    main()
