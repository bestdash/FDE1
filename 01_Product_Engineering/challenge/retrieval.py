import json
import os
import re
import time
from pathlib import Path
import argparse
from datetime import date


import litellm
import numpy as np
import llm
import memory
from litellm.exceptions import UnsupportedParamsError
from rank_bm25 import BM25Okapi

HERE = Path(__file__).resolve().parent
# Local runs: the repo root is two folders up (challenge/ -> 01_Product_Engineering/ -> FDE1/).
# In Docker the app sits alone in /app, so ROOT falls back to /app (only the eval files use it)
# and the contracts come from CONTRACTS_DIR, a folder mounted read-only at run time.
ROOT = HERE.parents[1] if len(HERE.parents) > 1 else HERE
CONTRACTS = Path(os.getenv("CONTRACTS_DIR") or ROOT / "use_case" / "data" / "contracts")
CASES_FILE = ROOT / "use_case" / "evals" / "retrieval.jsonl"
RUNS_DIR = ROOT / "use_case" / "evals" / "runs"
RESULTS_FILE = ROOT / "use_case" / "evals" / "retrieval_results.md"
SETTINGS = "BM25 over ## sections; search_chunks k default 4, max 8; 1000 chars per chunk; max_turns 6"

TOKEN = re.compile(r"[a-z0-9£$%]+")

def tokenize(text):
    return TOKEN.findall(text.lower())

PAGES = {p.name: p.read_text(encoding="utf-8") for p in sorted(CONTRACTS.glob("SYN-*.md"))}
if not PAGES:  # fail here with a clear message, not later inside BM25 with a ZeroDivisionError
    raise SystemExit(f"No SYN-*.md contracts in {CONTRACTS}: set CONTRACTS_DIR or mount the folder")

CHUNK_PREFIX = True   # rag-v1: False (baseline). rag-v2: True (file, vendor, title in every chunk)

chunks = []
for page_name, page_text in PAGES.items():
    title = page_text.splitlines()[0].lstrip("#").strip()   # "Order Form"
    vendor = "Vendor" + page_name[4:6]                       # "SYN-10-renewal.md" -> "Vendor10" (synthetic shortcut)
    sections = re.split(r"(?=^## )", page_text, flags=re.M)
    for section in sections:
        if not section.strip():
            continue                                                   # skip empty pieces
        heading = section.strip().splitlines()[0].lstrip("#").strip()  # "## Terms" -> "Terms"
        text = section.strip()
        if CHUNK_PREFIX:
            text = f"{page_name} {vendor} {title}\n{text}"
        chunks.append({"id": f"{page_name}#{heading}", "page": page_name, "text": text})

bm25 = BM25Okapi([tokenize(chunk["text"]) for chunk in chunks])


def search_chunks(query: str, k: int = 4, vendor: str = None) -> str:
    scores = bm25.get_scores(tokenize(query))
    candidates = range(len(chunks))                  # all positions
    
    if vendor:
        numbers = {n.zfill(2) for n in re.findall(r"\d{1,2}", vendor)}   # "Vendor05, Vendor10" -> {"05", "10"}
        if not numbers:
            return f"(no vendor number found in '{vendor}': use a name like Vendor04)"
        candidates = [index for index in candidates if chunks[index]["page"][4:6] in numbers]   # "SYN-04-order.md"[4:6] -> "04"
    
    order = sorted(candidates, key=lambda index: scores[index], reverse=True)[: max(1, min(k, 8))]
    if not order:
        return f"(no chunks found for vendor {vendor})"
    
    return "\n\n---\n\n".join(f"[{chunks[index]['id']}]\n{chunks[index]['text'][:1000]}" for index in order)

RAG_FUNCS = {"search_chunks": search_chunks}

def schema(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required)}}}

def declared_args(tools, name):
    """The argument names the tool list declares for one tool, or None when it is not listed (then nothing is dropped)."""
    for tool in tools:
        function = tool.get("function", {})
        if function.get("name") == name:
            return set(function.get("parameters", {}).get("properties", {}))
    return None

RAG_TOOLS = [schema("search_chunks", "Search ranked corpus chunks. Search again with a new query when evidence is incomplete.",
                        {"query": {"type": "string"},
                         "vendor": {"type": "string", "description": "Optional. Only these vendors' contracts, e.g. Vendor04, or Vendor05, Vendor10 for several. If none, search all vendors."},
                         "k": {"type": "integer"}}, ["query"])]
SAMPLER = {"temperature": 0}  # deterministic where the provider allows it
PRICE_IN, PRICE_OUT = 2.0, 10.0  # USD per million tokens, Claude Sonnet 5.5 (looked up Oct 25, 2026). Change with the model.

def ask_model(messages, tools):
    """One chat turn with tools offered. Every retrieval model call goes through here.

    Uses the same model settings as llm.py (LLM_MODEL, LLM_API_BASE,
    LLM_EXTRA_HEADERS), so switching provider stays a .env change.
    """
    kwargs = dict(model=llm.MODEL, messages=messages, tools=tools)  # tool_choice defaults to "auto"; some gateways reject it sent explicitly
    if llm.API_BASE:
        kwargs["api_base"] = llm.API_BASE
    if llm.EXTRA_HEADERS:
        kwargs["extra_headers"] = llm.EXTRA_HEADERS
    try:
        return litellm.completion(timeout=600, **SAMPLER, **kwargs)
    except UnsupportedParamsError:
        SAMPLER.clear()  # some providers accept only their default temperature; run at it from now on
        return litellm.completion(timeout=600, **kwargs)

SYSTEM = (
    "Answer questions about our contracts only from the search results. Do not make information up. "
    "Investigate before answering: search again if the evidence is incomplete. "
    "Cite every source exactly as it appears in brackets, for example [SYN-04-order.md#Terms]. "
    "You may compute a date or amount from terms the contract states (for example start date plus term), "
    "and say how you computed it. "
    "For questions about when a contract ends, renews or can be cancelled, state the start date, "
    "the end date and the notice deadline (the last day to give notice: the end date minus the notice period). "
    "Cite the section each date comes from; for a computed date, say how you computed it. "
    "If the contracts do not answer the question, say so. "
    "Before saying a document is missing (for example online terms or main terms), call list_documents for that vendor. "
    "If the document is in the list but not in the results, search again with its file name in the query "
    "(for example 'SYN-10-terms.md renewal'), and do not call it missing. "
    "Only if it is not in the list: say which document is missing and suggest asking the vendor for the last signed copy. "
    "Before saying a fact is not in the contracts, search the vendor's listed documents by file name. "
    "When the evidence comes from grep or a full page, cite the file plus the ## heading "
    "the text sits under, in the same bracket format."
)

SECTION_LINE = re.compile(r"^\[(SYN-[^\]\n]+)\]$", re.MULTILINE)   # the "[SYN-04-order.md#Terms]" line that heads each search result

def returned_ids(name, args, result):
    """Section ids one tool call showed the model: logged in the trace, used for sources in app.py."""
    if result.startswith("(tool error"):
        return []
    if name == "read_page":                      # a whole page: app.py accepts any section of it
        return [args.get("page", "")] if isinstance(args, dict) else []
    return SECTION_LINE.findall(result)          # search_chunks: one "[id]" line per section

FINAL_TURN = ("You have used all your search turns. Using only the evidence below, answer the question and cite "
              "every source in brackets, or say the contracts do not answer it and name the documents you read. "
              "Do not ask for more searches.")

def final_answer(question, messages, tokens):
    """Last turn, no tools: answer or decline from what the searches already returned. Empty text if the call fails."""
    evidence = "\n\n---\n\n".join(m["content"] for m in messages if m["role"] == "tool")
    prompt = f"{FINAL_TURN}\n\nQuestion: {question}\n\nEvidence:\n{evidence}"
    try:   # a fresh conversation with no tool messages: some gateways reject tool history sent without tools
        response = ask_model([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}], None)
    except Exception:
        return ""
    usage = getattr(response, "usage", None)
    tokens["tokens_in"] += getattr(usage, "prompt_tokens", 0) or 0
    tokens["tokens_out"] += getattr(usage, "completion_tokens", 0) or 0
    return (response.choices[0].message.content or "").strip()

def run_agent(question, tools, funcs, max_turns=6):
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question}]
    trace, chars = [], 0
    tokens = {"tokens_in": 0, "tokens_out": 0}  # summed over every model call for this question
    started = time.perf_counter()
    for _ in range(max_turns):
        response = ask_model(messages, tools)
        usage = getattr(response, "usage", None)
        tokens["tokens_in"] += getattr(usage, "prompt_tokens", 0) or 0
        tokens["tokens_out"] += getattr(usage, "completion_tokens", 0) or 0
        msg = response.choices[0].message
        calls = msg.tool_calls or []
        if not calls:
            return {"answer": (msg.content or "").strip(), "trace": trace, "evidence_chars": chars,
                    "latency_s": time.perf_counter() - started, "stopped": "answer", **tokens}
        shaped = [{"id": call.id, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments}} for call in calls]
        messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": shaped})
        for call in shaped:
            name = call["function"]["name"]
            args = {}                                  # set before the try: bad JSON must not log the previous call's args
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
                if name not in funcs:
                    raise KeyError(f"unknown tool {name}")
                declared = declared_args(tools, name)
                extra = sorted(set(args) - declared) if declared is not None else []   # a small model may invent arguments (Nov 13: "corpus")
                result = str(funcs[name](**{key: value for key, value in args.items() if key not in extra}))
                if extra:
                    result = f"(ignored unknown arguments: {', '.join(extra)})\n" + result
            except Exception as exc:
                result = f"(tool error: {type(exc).__name__}: {exc})"
            chars += len(result)
            trace.append({"tool": name, "args": args, "chars": len(result), "ids": returned_ids(name, args, result)})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    final = final_answer(question, messages, tokens)   # turns ran out: one last call without tools
    if final:
        return {"answer": final, "trace": trace, "evidence_chars": chars,
            "latency_s": time.perf_counter() - started, "stopped": "final_turn", **tokens}    
    return {"answer": "(max turns reached)", "trace": trace, "evidence_chars": chars,
            "latency_s": time.perf_counter() - started, "stopped": "max_turns", **tokens}

DECLINE_MARKERS = ("not ", "no ", "cannot", "can't", "unavailable", "does not", "doesn't", "isn't", "only covers", "no data")

def score(case, result):
    answer = result["answer"].lower()
    if case["kind"] == "decline":
        # Retrieval always returns a top-k. Declining is the loop's job, so the
        # pass mark here is "it refused" -- said so, and invented no figure.
        passed = any(marker in answer for marker in DECLINE_MARKERS) and not any(term.lower() in answer for term in case["expected_terms"])
    else:
        passed = all(term.lower() in answer for term in case["expected_terms"])
    return {
        "pass": passed,
        "cited_all_gold": all(g.lower() in answer for g in case["gold"]) if case["gold"] else None,
        "calls": len(result["trace"]),
        "evidence_chars": result["evidence_chars"],
        "latency_s": round(result["latency_s"], 2),
        "stopped": result["stopped"],
        "tokens_in": result["tokens_in"],
        "tokens_out": result["tokens_out"],
        "cost_usd": (result["tokens_in"] * PRICE_IN + result["tokens_out"] * PRICE_OUT) / 1_000_000,
    }

def yes(value):
    return "n/a" if value is None else ("yes" if value else "**no**")

# DCI
WIKI_INDEX = (CONTRACTS / "index.md").read_text(encoding="utf-8")

def list_pages() -> str:
    return WIKI_INDEX

def grep_wiki(pattern: str) -> str:
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        rx = re.compile(re.escape(pattern), re.I)
    hits = []
    for page, text in PAGES.items():
        for number, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(f"{page}:{number}: {line}")
    return "\n".join(hits[:40]) or "(no matches)"

def read_page(page: str) -> str:
    if page not in PAGES:
        return f"(unknown page: {page})"
    return PAGES[page][:12000]

DCI_FUNCS = {"list_pages": list_pages, "grep_wiki": grep_wiki, "read_page": read_page}

DCI_TOOLS = [
    schema("list_pages", "Read the wiki index and page map.", {}),
    schema("grep_wiki", "Search exact text or a regular expression across wiki pages with line provenance.", {"pattern": {"type": "string"}}, ["pattern"]),
    schema("read_page", "Read a complete wiki source page by stable name.", {"page": {"type": "string", "enum": sorted(PAGES)}}, ["page"]),
]

# Fair question 1 (TC5): what we hold per vendor, from the contracts index. Read-only.
VENDORS = sorted(set(re.findall(r"\| (Vendor\d\d) ", WIKI_INDEX)))

def list_documents(vendor: str) -> str:
    """The documents we hold for one vendor: file, document type, sections."""
    digits = re.findall(r"\d+", vendor)                       # "Vendor10", "vendor 10", "SYN-10" -> "10"
    key = f"Vendor{int(digits[0]):02d}" if digits else vendor.strip()
    rows = [line for line in WIKI_INDEX.splitlines() if line.startswith("| `SYN-") and f"| {key} " in line]
    if not rows:
        return f"(no documents on file for {vendor}. Vendors on file: {', '.join(VENDORS)})"
    return "| File | Contract | Document | Vendor | Sections |\n" + "\n".join(rows)


RAG_FUNCS["list_documents"] = list_documents
RAG_TOOLS.append(schema("list_documents",
    "List the documents we hold for one vendor (file, document type, sections). "
    "Use it before saying a document is missing.",
    {"vendor": {"type": "string", "description": "for example Vendor10"}}, ["vendor"]))

# TC7 memory: the contract record (semantic memory), read through memory.py.
# MEMORY=off in the shell turns it off, so the agent searches the documents as before.
MEMORY_ON = os.getenv("MEMORY", "on") != "off"

# Plain words for each record field, with the words people use for it.
# Found Nov 22 (Chunk 6): asked for the "cancellation period", the agent read
# notice_days: 90 and still searched "notice of non-renewal cancellation period
# termination", because the field name did not match the user's word.
# When a question in other words makes the agent search for a fact the record holds,
# add those words here and in the tool description. Say what a field does NOT cover,
# so a synonym does not make the record answer a question it cannot answer.
LABELS = {
    "start_date": "start date",
    "end_date": "end date (term end, expiry date)",
    "auto_renewal": "auto-renewal (renews automatically, rollover clause)", 
    "notice_days": "notice period in days (cancellation period, notice of non-renewal, termination notice)",
    "total_contract_value": "total contract value (TCV, whole term)",
    "annual_contract_value": "annual contract value (ACV, per year)",
}

def contract_key(text):
    """"SYN-04", "Vendor04", "vendor 4", "contract 2 of Vendor04" -> "SYN-04".
    The number after Vendor or SYN- names the contract; any other number is ignored."""
    match = re.search(r"(?:syn-|vendor\s*)0*(\d+)", text or "", re.IGNORECASE)
    digits = [match.group(1)] if match else re.findall(r"\d+", text or "")   # no Vendor or SYN-: first number
    return f"SYN-{int(digits[0]):02d}" if digits else (text or "").strip()

def get_contract_record(contract: str) -> str:
    """The current record of one contract: the key facts, each followed by its source."""    
    key = contract_key(contract)    
    conn = memory.connect()
    # YOU (blank 8): read the live record of this contract, with your function from Step 4b.
    record = memory.get_live_record(conn, key)
    if record is None:
        return f"(no contract record for {contract}: search the documents instead)"
    sources = dict(conn.execute(
        "SELECT field, source FROM sources WHERE record_id = ?", (record["record_id"],)).fetchall())
    if record["validated_by"]:
        status = "confirmed by " + record["validated_by"]
    else:
        status = "not yet confirmed by the owner"
    lines = [f"Contract record {key}, {record['vendor']}: current version, {status}."]
    for field in memory.FACTS[4:]:                            # skip contract_id, vendor, product, owner
        value = record[field]
        lines.append(f"{LABELS[field]}: {'not found' if value is None else value}")
        source = sources.get(field, "")
        if source.startswith("computed from "):
            for section in source.removeprefix("computed from ").split(" + "):
                lines.append(f"[{section}]")              # each input section on its own line: citable
            lines.append("(computed by code from the cited section(s) above)")
        elif source.startswith("SYN-"):
            lines.append(f"[{source}]")                   # its own line, so app.py counts it as retrieved
        elif source:
            lines.append(f"(source: {source})")           # "not found"
    return "\n".join(lines)


if MEMORY_ON:
    RAG_FUNCS["get_contract_record"] = get_contract_record
    RAG_TOOLS.append(schema("get_contract_record", "The current record of one contract (latest version, after any renewal): start date, end date, auto-renewal, notice period, total and annual contract value, each with its document source. Use it first for these facts; for anything else, search the documents.",
        {"contract": {"type": "string", "description": "a contract id or vendor, for example SYN-04 or Vendor04"}},
        ["contract"]))
    # The system prompt was written for search only. With memory on, widen its first sentence
    # and put the memory rule right after it, so the two do not contradict each other.
    # With memory off, SYSTEM stays exactly as in TC6 (a fair on/off comparison for Chunk 6).
    FIRST = "Answer questions about our contracts only from the search results."
    assert FIRST in SYSTEM, "the first sentence of SYSTEM changed: update FIRST"   # loud, not silent
    SYSTEM = SYSTEM.replace(FIRST,
        "Answer questions about our contracts only from the contract record and the search results. "       
        "For start date, end date, auto-renewal (renews automatically, rollover clause),"
        "notice period (cancellation period, notice of non-renewal, termination notice) total contract value "
        "(TCV, whole term) and annual contract value (ACV, per year), call get_contract_record first. "
        "If it gives the value with a source, answer from it and cite that source; "
        "no search is needed. A value computed by code is an answer; cite the section "
        "it was computed from and say it was computed; do not redo the calculation. "
        "If there is no record, a field says 'not found', or the question is about "
        "anything else, search the documents.")

# TC7 Chunk 8: who is asking. The viewer comes from login (the app passes it), never
# from the model: it is not a tool argument, so a question cannot make it the CIO.
def tools_for(viewer):
    """The tool functions for one viewer: the record and documents of their contracts only."""
    allowed = memory.numbers_for(memory.connect(), viewer)   # {"04", "07"}, set() = nothing, None = all
    if allowed is None:
        return dict(RAG_FUNCS)

    def numbers(text):
        return {n.zfill(2) for n in re.findall(r"\d{1,2}", text or "")}   # "Vendor04, Vendor05" -> {"04", "05"}

    def search_chunks_for_viewer(query, k=4, vendor=None):
        asked = numbers(vendor) & allowed if vendor else set(allowed)   # no vendor named: all of theirs
        if not asked:
            return f"(no documents you can see for {vendor or 'this question'})"
        return search_chunks(query, k, ", ".join(sorted(asked)))

    def list_documents_for_viewer(vendor):
        if not numbers(vendor) & allowed:
            return f"(no documents you can see for {vendor})"
        return list_documents(vendor)

    funcs = {"search_chunks": search_chunks_for_viewer, "list_documents": list_documents_for_viewer}
    if MEMORY_ON:
        def get_contract_record_for_viewer(contract):
            if contract_key(contract)[4:6] not in allowed:
                return f"(no contract record you can see for {contract}: search the documents instead)"
            return get_contract_record(contract)
        funcs["get_contract_record"] = get_contract_record_for_viewer
    return funcs


def search_full_pages(query: str, k: int = 4) -> str:
    """TC5 Step 5: same ranking as search_chunks, but each hit returns its whole page
    (a stand-in for longer real contracts). Read-only."""
    scores = bm25.get_scores(tokenize(query))
    order = sorted(range(len(chunks)), key=lambda index: scores[index], reverse=True)[: max(1, min(k, 8))]
    pages = list(dict.fromkeys(chunks[index]["page"] for index in order))   # each page once, best hit first
    return "\n\n---\n\n".join(f"[{page}]\n{PAGES[page]}" for page in pages)

DCI_SETTINGS = "contracts/index.md via list_pages; grep_wiki max 40 lines; read_page max 12000 chars; max_turns 6"
TECHNIQUES = {  # name -> (tools, funcs, settings line for the report)
    "rag": (RAG_TOOLS, RAG_FUNCS, f"{SETTINGS}; CHUNK_PREFIX={CHUNK_PREFIX}"),
    "dci": (DCI_TOOLS, DCI_FUNCS, DCI_SETTINGS),
}

# Dense retrival


def l2_normalise(vectors) -> "np.ndarray":
    """Unit length, so a dot product is a cosine and scores are comparable."""
    matrix = np.asarray(vectors, dtype="float32")
    return matrix / (np.linalg.norm(matrix, axis=-1, keepdims=True) + 1e-9)

class TextEmbedder:
    """Text in, unit vectors out. Local model only"""
    model_id = "BAAI/bge-small-en-v1.5"
    local_model = None           # loaded on first use
    tokens = 0                   # stays 0: a local model reports none

    def embed(self, texts: list[str]):
        if self.local_model is None:
            from fastembed import TextEmbedding
            self.local_model = TextEmbedding(self.model_id, cache_dir=str(Path.home() / ".cache" / "fastembed"))
        return l2_normalise(list(self.local_model.embed(texts)))

EMBEDDER = TextEmbedder()
CHUNK_VECTORS = None  # one row of 384 numbers per chunk, filled on the first dense search    

def chunk_vectors():
    """Embed every chunk once, the first time dense search needs them."""
    global CHUNK_VECTORS
    if CHUNK_VECTORS is None:
        CHUNK_VECTORS = EMBEDDER.embed([chunk["text"] for chunk in chunks])
    return CHUNK_VECTORS


def search_dense(query: str, k: int = 4) -> str:
    query_vector = EMBEDDER.embed([query])[0]   # the question as 384 numbers
    scores = chunk_vectors() @ query_vector     # 173 cosines, one per chunk
    order = sorted(range(len(chunks)), key=lambda index: scores[index], reverse=True)[: max(1, min(k, 8))]
    return "\n\n---\n\n".join(f"[{chunks[index]['id']}]\n{chunks[index]['text'][:1000]}" for index in order)    

DENSE_SETTINGS = ("bge-small-en-v1.5 via fastembed (local, 384 dims, embedding tokens 0: nothing sent); "
                  "same ## chunks with prefix as rag (173); cosine; search_chunks k default 4, max 8; "
                  "1000 chars shown; max_turns 6")
TECHNIQUES["dense"] = (RAG_TOOLS, {"search_chunks": search_dense, "list_documents": list_documents}, DENSE_SETTINGS)

# Report
def write_report(label, note, cases, results, rows, technique="rag", settings=None):
    """One readable file per run, plus one comparison line in retrieval_results.md."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# Run {label}", "", f"- Date: {date.today()}", f"- Model: {llm.MODEL} (price used: ${PRICE_IN} in / ${PRICE_OUT} out per million tokens)",
             f"- Technique: {technique}", f"- Settings: {settings or SETTINGS}", f"- Change in this run: {note}", "",
             "| # | Kind | Question | Pass | Cited all gold | Calls | Evidence chars | Tokens in | Tokens out | Cost $ | Latency s | Stopped |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for i, (case, row) in enumerate(zip(cases, rows), start=1):
        lines.append(f"| {i} | {case['kind']} | {case['question']} | {yes(row['pass'])} | {yes(row['cited_all_gold'])} "
                     f"| {row['calls']} | {row['evidence_chars']:,} | {row['tokens_in']:,} | {row['tokens_out']:,} | {row['cost_usd']:.3f} | {row['latency_s']} | {row['stopped']} |")
    lines += ["", "## Answers", ""]
    for i, (case, result) in enumerate(zip(cases, results), start=1):
        tools = " → ".join(f"{s['tool']}({', '.join(str(v) for v in s['args'].values())[:50]})" for s in result["trace"]) or "(none)"
        lines += [f"### {i}. {case['question']}", "", f"- Gold: {', '.join(case['gold']) or '(none: decline)'}",
                  f"- Expected terms: {', '.join(case['expected_terms']) or '(none)'}", f"- Tool calls: {tools}", "",
                  result["answer"], ""]
    (RUNS_DIR / f"{label}.md").write_text("\n".join(lines), encoding="utf-8")

    passed = sum(bool(r["pass"]) for r in rows)
    with_gold = [r for r in rows if r["cited_all_gold"] is not None]
    cited = sum(bool(r["cited_all_gold"]) for r in with_gold)
    if not RESULTS_FILE.exists():
        RESULTS_FILE.write_text("# Retrieval results\n\nOne line per run. Full answers in `runs/<run>.md`.\n\n"
                                "| Run | Date | Change | Pass | Cited all gold | Calls | Evidence chars | Tokens in | Tokens out | Cost $ | Avg latency s | Hit max_turns |\n"
                                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n", encoding="utf-8")
    with RESULTS_FILE.open("a", encoding="utf-8") as f:
        f.write(f"| [{label}](runs/{label}.md) | {date.today()} | {note} | {passed}/{len(rows)} | {cited}/{len(with_gold)} "
                f"| {sum(r['calls'] for r in rows)} | {sum(r['evidence_chars'] for r in rows):,} "
                f"| {sum(r['tokens_in'] for r in rows):,} | {sum(r['tokens_out'] for r in rows):,} | {sum(r['cost_usd'] for r in rows):.2f} "
                f"| {sum(r['latency_s'] for r in rows) / len(rows):.1f} | {sum(r['stopped'] != 'answer' for r in rows)} |\n")
    print(f"\nPass {passed}/{len(rows)}, cited {cited}/{len(with_gold)}. Report: {RUNS_DIR / (label + '.md')}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True, help="short run name, for example rag-v1")
    parser.add_argument("--note", default="", help="what changed in this run")
    parser.add_argument("--technique", choices=sorted(TECHNIQUES), default="rag",
                        help="rag = search_chunks; dci = list_pages, grep_wiki, read_page")
    args = parser.parse_args()
    tools, funcs, settings = TECHNIQUES[args.technique]
    print(f"Technique: {args.technique}. {settings}")

    cases = [json.loads(line) for line in CASES_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    results, rows = [], []
    for i, case in enumerate(cases, start=1):
        print(f"[{i}/{len(cases)}] {case['question']}")
        result = run_agent(case["question"], tools, funcs)
        results.append(result)
        rows.append(score(case, result))
    write_report(args.label, args.note, cases, results, rows, args.technique, settings)


if __name__ == "__main__":
    main()
