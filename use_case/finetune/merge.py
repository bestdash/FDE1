"""TC8 Milestone 7: merge the chosen adapter into the base, for GGUF conversion.

Merging folds the LoRA matrices into the base weights, so the result is one
ordinary model that any tool can load without PEFT (Session 15 Task 5).
Saved in bfloat16, the base model's own storage type, to halve the size.

Run from the repo root (~/workspace/FDE1):
    uv run python use_case/finetune/merge.py use_case/finetune/adapters/r4-lr1e3 ~/models/tc8/merged-r4

The merged folder is about 1 GB: it goes OUTSIDE the repo and is not committed
(the adapter and its card are what we commit). Refuses to overwrite.
Reads the base model and the adapter. Writes only the merged folder.
"""
import sys
from pathlib import Path

import torch
from huggingface_hub import snapshot_download
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

BASE = "Qwen/Qwen2.5-0.5B-Instruct"
REVISION = "7ae557604adf67be50417f59c2c2f167def9a775"   # same pinned base as train.py


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: merge.py <adapter folder> <merged folder, outside the repo>")
    adapter, out = Path(sys.argv[1]), Path(sys.argv[2]).expanduser()
    if out.exists():
        raise SystemExit(f"{out} already exists: pick another folder.")
    base_dir = snapshot_download(BASE, revision=REVISION)
    model = AutoModelForCausalLM.from_pretrained(base_dir, dtype=torch.float32)
    model = PeftModel.from_pretrained(model, str(adapter)).merge_and_unload()   # adapter folded into the weights
    model.to(torch.bfloat16).save_pretrained(str(out))
    AutoTokenizer.from_pretrained(base_dir).save_pretrained(str(out))           # the converter needs the tokenizer
    print(f"merged {adapter} into {BASE}@{REVISION[:8]}; saved {out} ({type(model).__name__})")


if __name__ == "__main__":
    main()
