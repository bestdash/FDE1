"""TC8 Milestone 5: training and held-out data for the date-answer fine-tune.

The task the model learns: a question about when a contract ends, renews or can
be cancelled, plus the contract record the agent reads (the text that
get_contract_record returns in retrieval.py), gives an answer that states the end
date, the start date, the renewal and the notice deadline, each with its section.

No eval vendor is used. The 13 eval questions use Vendor02, 03, 04, 05, 07, 09
and 10, so training records are made up (SYN-11 to SYN-90) in the same text
format, and code computes every notice deadline, so every label is correct.
Held-out: made-up vendors never used in training (SYN-91 to SYN-99), plus the
3 real records no eval question uses (SYN-01, SYN-06, SYN-08).

Run from 01_Product_Engineering/challenge (its environment can import retrieval.py):
    uv run python ../../use_case/finetune/make_data.py

Writes, next to this file: train.jsonl, heldout.jsonl (one {"messages": [user,
assistant]} per line). Same seed, same files: anyone can rebuild them.
Reads the contract database (read-only). Writes only those two files.
"""
import hashlib
import json
import random
import re
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHALLENGE = HERE.parents[1] / "01_Product_Engineering" / "challenge"
sys.path.insert(0, str(CHALLENGE))
import retrieval                    # LABELS and get_contract_record: the exact record text the agent sees

SEED = 8                            # fixed: the same files every run
EVAL_VENDORS = {2, 3, 4, 5, 7, 9, 10}           # used by the 13 eval questions: never in training
TRAIN_VENDORS = range(11, 91)                   # 80 made-up vendors, one question each
HELDOUT_VENDORS = range(91, 100)                # 9 made-up vendors, two questions each
REAL_HELDOUT = ["SYN-01", "SYN-06", "SYN-08"]   # real records, no eval question uses them

QUESTIONS = [                                   # 6 phrasings: end, renew, cancel, notice, deadline, term
    "When does the {v} contract end?",
    "What are the renewal terms of the {v} contract?",
    "What's the cancellation period for the {v} contract?",
    "By when do we have to give notice to {v}?",
    "What is the notice deadline for the {v} contract?",
    "How long is the {v} contract term?",
]
SUFFIXES = ["Software Inc.", "Cloud Ltd.", "Systems GmbH", "Analytics Ltd.", "Networks Inc.",
            "Data Services Ltd.", "Security Inc.", "Platforms AG", "Labs Ltd.", "Solutions Inc."]
L = retrieval.LABELS                            # field -> label, e.g. "notice period in days (...)"


# --- 1. Made-up records, in the same text format as get_contract_record -------------

def add_months(day: date, months: int) -> date:
    """Same day of the month, `months` later (start dates are always the 1st, so no month-end problem)."""
    month = day.month - 1 + months
    return date(day.year + month // 12, month % 12 + 1, day.day)


def made_up_record(rng: random.Random, number: int) -> str:
    """One made-up contract record: random dates, notice period and renewal; sources like the real ones."""
    key = f"SYN-{number:02d}"
    start = date(rng.choice([2025, 2026, 2027]), rng.randint(1, 12), 1)
    months = rng.choice([12, 12, 24, 36])
    end = add_months(start, months) - timedelta(days=1)          # 12 months from 1 Jan ends on 31 Dec
    term_file = rng.choice(["order", "order", "renewal"])        # some records come from a renewal document
    term_source = f"{key}-{term_file}.md#" + ("Subscription Term" if term_file == "order" else "Renewal Term")
    annual = rng.choice(range(6000, 90001, 1500))
    lines = [f"Contract record {key}, Vendor{number:02d} {rng.choice(SUFFIXES)}: current version, "
             f"{rng.choice(['not yet confirmed by the owner', 'confirmed by contract owner'])}.",
             f"{L['start_date']}: {start.isoformat()}", f"[{term_source}]",
             f"{L['end_date']}: {end.isoformat()}", f"[{term_source}]",
             f"{L['auto_renewal']}: {rng.choice(['yes', 'yes', 'no'])}", f"[{key}-terms.md#8. Term and Termination]",
             f"{L['notice_days']}: {rng.choice([30, 60, 90])}", f"[{key}-terms.md#8. Term and Termination]",
             f"{L['total_contract_value']}: {float(annual * months // 12)}",
             f"[{key}-order.md#Products and Fees]", f"[{term_source}]",
             "(computed by code from the cited section(s) above)",
             f"{L['annual_contract_value']}: {float(annual)}", f"[{key}-order.md#Products and Fees]"]
    return "\n".join(lines)


# --- 2. Read any record text back into values and sources ---------------------------

def parse(record: str) -> dict:
    """Field -> (value, first cited section). Works for made-up and real records alike."""
    out, field = {}, None
    for line in record.splitlines():
        for name, label in L.items():
            if line.startswith(label + ": "):
                field = name
                out[name] = [line[len(label) + 2:], None]
        cited = re.fullmatch(r"\[(.+)\]", line)
        if cited and field and out[field][1] is None:
            out[field][1] = cited.group(1)
    out["vendor"] = re.match(r"Contract record SYN-(\d+)", record).group(1)
    return out


# --- 3. The answer: Darya's template (Chunk 5a, Dec 3) -------------------------------

def answer(record: str) -> str | None:
    """The label. Code computes the notice deadline, so it is always right. None if a field is missing."""
    f = parse(record)
    needed = ["start_date", "end_date", "auto_renewal", "notice_days"]
    if any(f.get(n, ["not found"])[0] == "not found" or f[n][1] is None for n in needed):
        return None
    vendor = f"Vendor{f['vendor']}"
    start, start_src = f["start_date"]
    end, end_src = f["end_date"]
    renews, renew_src = f["auto_renewal"]
    days, notice_src = f["notice_days"]
    text = (f"The current term of the {vendor} contract ends on {end} [{end_src}]. "
            f"It started on {start} [{start_src}]. ")
    if renews == "yes":
        deadline = date.fromisoformat(end) - timedelta(days=int(days))
        text += (f"The contract renews automatically unless notice is given [{renew_src}]. "
                 f"The notice period is {days} days [{notice_src}], so the notice deadline is "
                 f"{deadline.isoformat()} (computed: end date {end} minus {days} days).")
    else:
        text += (f"The contract does not renew automatically, so no notice is needed to stop it; "
                 f"it ends on {end} [{renew_src}].")
    return text


def row(question: str, record: str) -> dict:
    """One training example: what the model reads (question + record) and what it should write."""
    user = f"Question: {question}\n\nContract record:\n{record}"
    return {"messages": [{"role": "user", "content": user},
                         {"role": "assistant", "content": answer(record)}]}


# --- 4. Build, check, write ---------------------------------------------------------

def main():
    rng = random.Random(SEED)
    train = [row(rng.choice(QUESTIONS).format(v=f"Vendor{n:02d}"), made_up_record(rng, n)) for n in TRAIN_VENDORS]
    heldout = []
    for n in HELDOUT_VENDORS:
        record = made_up_record(rng, n)
        for question in rng.sample(QUESTIONS, 2):
            heldout.append(row(question.format(v=f"Vendor{n:02d}"), record))
    for key in REAL_HELDOUT:                                     # real records, read from the database
        record = retrieval.get_contract_record(key)
        if answer(record) is None:
            print(f"skipped {key}: a needed field is missing in its record")
            continue
        heldout.append(row(rng.choice(QUESTIONS).format(v=f"Vendor{key[-2:]}"), record))

    # Leakage checks: loud, not silent.
    def vendors(rows):
        return {int(m) for r in rows for m in re.findall(r"SYN-(\d+)", r["messages"][0]["content"])}
    assert not vendors(train) & EVAL_VENDORS, "an eval vendor is in the training file"
    assert not vendors(train) & vendors(heldout), "a held-out vendor is in the training file"
    assert all(r["messages"][1]["content"] for r in train + heldout), "a row has no answer"

    for name, rows in (("train.jsonl", train), ("heldout.jsonl", heldout)):
        path = HERE / name
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"{name}: {len(rows)} rows, sha256 {digest}")
    renewing = sum("renews automatically unless" in r["messages"][1]["content"] for r in train)
    print(f"train: {renewing} with auto-renewal, {len(train) - renewing} without; vendors "
          f"{min(vendors(train))} to {max(vendors(train))}; held-out vendors {sorted(vendors(heldout))}")


if __name__ == "__main__":
    main()
