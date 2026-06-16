# Phase 3 — AI Layer

## What this phase does

Takes the ranked context from Phase 2 and passes it to OpenAI to produce
four AI-powered features: email summary, action item extraction, draft reply
generation, and Q&A over the thread.

**Input:** ranked `RetrievalResult` list or raw email text
**Output:** `AnalysisResult` (summary + actions) or `ReplyResult` / `QAResult`

---

## Files built in this phase

```
ai/
├── openai_client.py   OpenAI SDK wrapper — the only file that imports openai
├── prompts.py         All prompt templates in one place
├── analyzer.py        Summary + action item extraction
└── responder.py       Draft reply generation + Q&A

tests/
└── test_ai.py         17 end-to-end tests — all passing
```

---

## How it works — the AI chain

Every feature follows the same pattern:

```
User request
      ↓
Retriever.retrieve_text()     ← question or broad query
      ↓
Ranker.rank()                 ← filter noise, dedup, cap
      ↓
Retriever.build_context()     ← format as labelled blocks
      ↓
prompts.py                    ← wrap context in prompt template
      ↓
OpenAIClient.chat()           ← call gpt-4o-mini
      ↓
Parse response                ← extract structured fields
      ↓
AnalysisResult / ReplyResult / QAResult
```

---

## Key design decisions

### One call for summary + actions (analyze_full_prompt)
Calling the API twice — once for summary, once for action items — doubles
latency and cost. `analyze_full_prompt()` asks for both in one structured
response and `_parse_analysis_response()` splits on `ACTION ITEMS:` to
separate them. One call, half the wait.

### Temperature differences by feature

| Feature | Temperature | Why |
|---|---|---|
| Summary | 0.2 | Factual, consistent — always the same summary |
| Action items | 0.2 | Precise extraction — no creative variation |
| Q&A | 0.2 | Grounded answers — no hallucination risk |
| Draft reply | 0.5 | Natural phrasing — slight variation is desirable |

### Two modes per feature

Every feature has two entry points:

```python
# Mode 1 — retrieval-based (thread already ingested)
result = analyzer.analyze_thread("thread_01")
result = responder.draft_reply("thread_01", instructions="Be brief")
result = responder.answer_question("What is the deadline?", "thread_01")

# Mode 2 — direct text (Chrome extension sends raw email)
result = analyzer.analyze_text(email_body)
result = responder.draft_reply_from_text(email_body, instructions="Be brief")
result = responder.answer_from_text("What is the deadline?", email_body)
```

Mode 1 uses the full Phase 1 + 2 pipeline — retrieval fetches only the
most relevant chunks, keeping costs low for long threads.
Mode 2 skips retrieval — useful when the extension sends the email body
directly without ingesting first.

### Never raises exceptions
Every method returns a result object with `success=True/False` and an
`error` field. The pipeline never crashes — callers always check
`result.success` before using the content.

---

## Files in detail

### openai_client.py

The only file that imports `openai`. Wraps the SDK into one `chat()` method.

```python
client = OpenAIClient()
response = client.chat([
    {"role": "system", "content": "You are an email assistant."},
    {"role": "user",   "content": "Summarise this email: ..."},
])
print(response.content)
print(response)
# AIResponse [OK] model=gpt-4o-mini tokens=312 cost=$0.000089
```

Key features:
- Lazy client initialisation — API key only validated on first call
- `cost_estimate_usd` property tracks spend per call
- `is_within_budget()` prevents accidental large prompts
- `count_tokens_estimate()` rough token counter (len // 4)

### prompts.py

Five prompt builder functions — each returns a `list[dict]` ready for
`OpenAIClient.chat()`.

| Function | Purpose | Temperature |
|---|---|---|
| `analyze_full_prompt()` | Summary + actions in one call | 0.2 |
| `summarize_prompt()` | Summary only | 0.2 |
| `extract_actions_prompt()` | Actions only | 0.2 |
| `draft_reply_prompt()` | Draft reply with optional instructions | 0.5 |
| `answer_question_prompt()` | Q&A grounded in context | 0.2 |

All prompts include a system message that says:
"Only use information present in the emails provided."
This is the single most important guard against hallucination.

### analyzer.py

Two public methods, same output shape.

```python
# AnalysisResult fields
result.summary           # "Alice flagged a revenue error..."
result.action_items      # [ActionItem, ActionItem, ...]
result.has_action_items  # True
result.action_items_text # "• Bob Jones — Review figures (due: Wed EOD)\n..."
result.ai_response       # AIResponse — tokens, cost
result.success           # True / False
result.error             # error message if failed
```

ActionItem parsing handles the model's `- Owner - Task - Deadline` format
with graceful fallback for malformed lines.

### responder.py

Four public methods across two features.

```python
# ReplyResult fields
result.draft         # "Hi Alice,\nThanks for flagging..."
result.instructions  # the user instructions that shaped it
result.ai_response   # AIResponse — tokens, cost

# QAResult fields
result.answer              # "The correct figure is $2.4M..."
result.question            # the original question
result.sources             # ["Alice Smith", "Bob Jones"]
result.answer_with_sources # answer + "Sources: Alice Smith, Bob Jones"
```

---

## Prompt design — key rules

Every system prompt enforces three rules:

1. **Only use provided context** — prevents hallucination
2. **Be concise** — busy professionals scan, not read
3. **Attribute clearly** — "According to Alice..." not just "The figure is..."

The Q&A prompt includes an explicit fallback:
"If the answer is not in the context, say 'I could not find that
information in this email thread.'" — this prevents confident wrong answers.

---

## Model and cost

**Model:** `gpt-4o-mini` (default)
**Context window:** 128K tokens — you will never hit the limit
**Practical budget:** 3000 tokens context + 200 prompt + 500 response ≈ 3700 tokens per call
**Cost per call:** ~$0.0006 (well under $0.001)
**Cost per 1000 emails:** ~$0.60

To switch to a higher quality model:

```python
from ai.openai_client import OpenAIConfig
config   = OpenAIConfig(model="gpt-4o", temperature=0.2)
analyzer = EmailAnalyzer(openai_config=config)
```

---

## Running the tests

```bash
python -m tests.test_ai
```

**17 tests across three groups:**

```
Analyzer (6 tests)
  test_01  summary is non-empty and on-topic
  test_02  action items extracted with owner + task
  test_03  action_items_text property works
  test_04  token and cost tracking works
  test_05  empty input fails gracefully
  test_06  str(result) is a clean summary line

Responder (7 tests)
  test_07  draft reply is non-empty and coherent
  test_08  reply respects custom instructions
  test_09  sender name influences reply
  test_10  Q&A answers three specific questions correctly
  test_11  answer_with_sources property works
  test_12  empty question fails gracefully
  test_13  empty text fails gracefully

Integration (4 tests)
  test_14  full chain: ingest → analyze_thread() via retrieval
  test_15  full chain: ingest → draft_reply() via retrieval
  test_16  full chain: ingest → answer_question() via retrieval
           (pure RAG — question drives retrieval)
  test_17  teacher/student: confirmation numbers in answer
           (proves RAG updates as new emails are ingested)
```

**Cost:** ~$0.01 per full test run with gpt-4o-mini.

---

## Known limitations (addressed in future phases)

| Limitation | Phase |
|---|---|
| No API endpoints yet — features called directly | Phase 4 |
| No conversation memory — each call is independent | Future |
| Attachment content not analysed | Phase 5 |
| No streaming responses — waits for full completion | Future |

---

## What comes next — Phase 4 (API layer)

Phase 4 wraps everything built so far in FastAPI endpoints so the
Chrome extension can call them over HTTP.

```
POST /ingest          → IngestionPipeline.ingest_thread()
POST /analyze         → EmailAnalyzer.analyze_text()
POST /reply           → EmailResponder.draft_reply_from_text()
POST /ask             → EmailResponder.answer_from_text()
GET  /health          → store.count() + model info
```

The entire Phase 1-3 codebase stays unchanged.
Phase 4 is a thin HTTP wrapper around what already works.