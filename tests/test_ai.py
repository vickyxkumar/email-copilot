"""
FILE:    tests/test_ai.py
PURPOSE: End-to-end tests for Phase 3 — analyzer and responder.
HOW TO RUN (from project root):
    python -m tests.test_ai

NOTE: These tests make real OpenAI API calls.
      Each run costs a few cents. Run after code changes only.

WHAT THIS TESTS:
    Analyzer
      - analyze_text() returns summary and action items
      - Summary is non-empty and meaningful
      - Action items have owner, task fields populated
      - has_action_items and action_items_text properties work
      - analyze_text() handles empty input gracefully
      - Token and cost tracking works

    Responder
      - draft_reply_from_text() generates a coherent reply
      - Reply respects custom instructions
      - answer_from_text() answers questions correctly
      - answer_with_sources property works
      - Empty question handled gracefully
      - Empty text handled gracefully

    Integration
      - Full chain: ingest → retrieve → analyze_thread()
      - Full chain: ingest → retrieve → draft_reply()
      - Full chain: ingest → retrieve → answer_question()
      - Teacher/student: question answered from correct emails
"""

import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ai.analyzer  import EmailAnalyzer, AnalysisResult
from ai.responder import EmailResponder, ReplyResult, QAResult
from ingestion.pipeline   import IngestionPipeline
from storage.chroma_store import ChromaStore


FIXTURES_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')


def load_fixture(filename: str) -> str:
    path = os.path.join(FIXTURES_DIR, filename)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def fresh_setup(test_name: str):
    """Clean pipeline + store for each integration test."""
    db_path = f'/tmp/email_copilot_{test_name}'
    if os.path.exists(db_path):
        shutil.rmtree(db_path)
    store    = ChromaStore(persist_directory=db_path)
    pipeline = IngestionPipeline(store)
    return store, pipeline


# shared email text used across multiple tests
SAMPLE_THREAD = """
From: Alice Smith <alice@example.com>
To: Bob Jones <bob@example.com>, Sarah Lee <sarah@example.com>
Subject: Q3 Report Review

Hi team,

The revenue figure on page 4 is wrong. The correct number is 2.4M not 2.04M.
Please review and confirm by Thursday before the board meeting on Friday.

From: Bob Jones <bob@example.com>
To: Alice Smith <alice@example.com>
Subject: Re: Q3 Report Review

Got it Alice. I will check the figures and have my comments ready by Wednesday EOD.

From: Sarah Lee <sarah@example.com>
To: Alice Smith <alice@example.com>, Bob Jones <bob@example.com>
Subject: Re: Q3 Report Review

Good catch Alice. I will push a corrected version of the report tonight.
The CFO also asked for a regional breakdown to be added this quarter.
""".strip()


# ─────────────────────────────────────────────
#  ANALYZER TESTS
# ─────────────────────────────────────────────

def test_01_analyze_text_returns_summary():
    """analyze_text() must return a non-empty meaningful summary."""
    analyzer = EmailAnalyzer()
    result   = analyzer.analyze_text(SAMPLE_THREAD, thread_id='test_01')

    assert result.success,        f"analysis failed: {result.error}"
    assert isinstance(result, AnalysisResult)
    assert result.summary != "",  "summary should not be empty"
    assert len(result.summary) > 20, \
        f"summary too short: {repr(result.summary)}"

    # summary should mention the key topic
    summary_lower = result.summary.lower()
    assert any(word in summary_lower for word in ['revenue', 'report', 'figure', 'q3']), \
        f"summary doesn't mention the key topic: {result.summary}"

    print(f"  PASS  summary ({len(result.summary)} chars):")
    print(f"        {result.summary[:120]}...")


def test_02_analyze_text_extracts_action_items():
    """analyze_text() must extract action items with owner and task."""
    analyzer = EmailAnalyzer()
    result   = analyzer.analyze_text(SAMPLE_THREAD, thread_id='test_02')

    assert result.success
    assert result.has_action_items, \
        f"expected action items, got none. raw_response:\n{result.raw_response}"
    assert len(result.action_items) >= 1, \
        f"expected at least 1 action item, got {len(result.action_items)}"

    for item in result.action_items:
        assert item.owner != "", f"action item missing owner: {item.raw}"
        assert item.task  != "", f"action item missing task: {item.raw}"

    print(f"  PASS  {len(result.action_items)} action items extracted:")
    for item in result.action_items:
        print(f"        {item}")


def test_03_action_items_text_property():
    """action_items_text property must return a bulleted string."""
    analyzer = EmailAnalyzer()
    result   = analyzer.analyze_text(SAMPLE_THREAD, thread_id='test_03')

    assert result.success
    text = result.action_items_text
    assert text != "", "action_items_text should not be empty"

    if result.has_action_items:
        assert "•" in text, f"expected bullet points in: {text}"

    print(f"  PASS  action_items_text:")
    print(f"        {text[:200]}")


def test_04_analyze_text_token_tracking():
    """AIResponse must track token counts and cost."""
    analyzer = EmailAnalyzer()
    result   = analyzer.analyze_text(SAMPLE_THREAD, thread_id='test_04')

    assert result.success
    assert result.ai_response is not None
    assert result.ai_response.total_tokens  > 0
    assert result.ai_response.input_tokens  > 0
    assert result.ai_response.output_tokens > 0
    assert result.ai_response.cost_estimate_usd >= 0

    print(f"  PASS  token tracking: {result.ai_response.total_tokens} tokens "
          f"cost=${result.ai_response.cost_estimate_usd:.6f}")


def test_05_analyze_empty_text_fails_gracefully():
    """Empty input must return a failed result, not crash."""
    analyzer = EmailAnalyzer()

    result_empty = analyzer.analyze_text("", thread_id='test_05a')
    assert result_empty.success  == False
    assert result_empty.error    != ""
    assert result_empty.summary  == ""

    result_whitespace = analyzer.analyze_text("   \n  ", thread_id='test_05b')
    assert result_whitespace.success == False

    print(f"  PASS  empty input handled: error='{result_empty.error}'")


def test_06_analysis_result_str():
    """str(result) must be a clean summary line."""
    analyzer = EmailAnalyzer()
    result   = analyzer.analyze_text(SAMPLE_THREAD, thread_id='test_06')

    assert result.success
    s = str(result)
    assert "OK"         in s
    assert "test_06"    in s
    assert "tokens"     in s

    print(f"  PASS  str(result): {s}")


# ─────────────────────────────────────────────
#  RESPONDER TESTS
# ─────────────────────────────────────────────

def test_07_draft_reply_from_text():
    """draft_reply_from_text() must return a non-empty coherent reply."""
    responder = EmailResponder()
    result    = responder.draft_reply_from_text(
        SAMPLE_THREAD,
        thread_id='test_07',
    )

    assert result.success,     f"reply failed: {result.error}"
    assert isinstance(result, ReplyResult)
    assert result.draft != "", "draft should not be empty"
    assert len(result.draft.split()) >= 5, \
        f"draft too short: {repr(result.draft)}"

    print(f"  PASS  draft reply ({len(result.draft.split())} words):")
    print(f"        {result.draft[:150]}...")


def test_08_draft_reply_respects_instructions():
    """Custom instructions must influence the reply."""
    responder = EmailResponder()

    # Ask for a very short reply
    result_short = responder.draft_reply_from_text(
        SAMPLE_THREAD,
        instructions = "Reply in exactly one sentence only.",
        thread_id    = 'test_08a',
    )
    assert result_short.success
    assert result_short.instructions == "Reply in exactly one sentence only."
    # A one-sentence reply should have no more than ~40 words
    words = len(result_short.draft.split())
    assert words <= 60, \
        f"expected short reply, got {words} words: {result_short.draft}"

    # Ask for a formal reply
    result_formal = responder.draft_reply_from_text(
        SAMPLE_THREAD,
        instructions = "Be very formal. Use 'Dear' to open.",
        thread_id    = 'test_08b',
    )
    assert result_formal.success
    assert "dear" in result_formal.draft.lower(), \
        f"expected formal opening, got: {result_formal.draft[:80]}"

    print(f"  PASS  short reply: {words} words")
    print(f"  PASS  formal reply starts with: {result_formal.draft[:50]}")


def test_09_draft_reply_with_sender_name():
    """Sender name must appear in or influence the reply."""
    responder = EmailResponder()
    result    = responder.draft_reply_from_text(
        SAMPLE_THREAD,
        sender_name = "Dave Manager",
        thread_id   = 'test_09',
    )

    assert result.success
    assert result.draft != ""

    print(f"  PASS  reply with sender name:")
    print(f"        {result.draft[:150]}...")


def test_10_answer_from_text_correct_answer():
    """answer_from_text() must answer questions correctly from the thread."""
    responder = EmailResponder()

    # Question 1: specific figure
    r1 = responder.answer_from_text(
        "What is the correct revenue figure?",
        SAMPLE_THREAD,
        thread_id='test_10a',
    )
    assert r1.success, f"Q&A failed: {r1.error}"
    assert r1.answer  != ""
    assert "2.4" in r1.answer, \
        f"expected 2.4M in answer, got: {r1.answer}"

    # Question 2: deadline
    r2 = responder.answer_from_text(
        "When is the board meeting?",
        SAMPLE_THREAD,
        thread_id='test_10b',
    )
    assert r2.success
    assert "friday" in r2.answer.lower() or "board" in r2.answer.lower(), \
        f"expected Friday in answer, got: {r2.answer}"

    # Question 3: who confirmed
    r3 = responder.answer_from_text(
        "Who will push the corrected report?",
        SAMPLE_THREAD,
        thread_id='test_10c',
    )
    assert r3.success
    assert "sarah" in r3.answer.lower(), \
        f"expected Sarah in answer, got: {r3.answer}"

    print(f"  PASS  Q1 answer: {r1.answer[:80]}")
    print(f"  PASS  Q2 answer: {r2.answer[:80]}")
    print(f"  PASS  Q3 answer: {r3.answer[:80]}")


def test_11_answer_with_sources_property():
    """answer_with_sources must append Sources: line when sources exist."""
    responder = EmailResponder()
    result    = responder.answer_from_text(
        "What is the deadline for the report?",
        SAMPLE_THREAD,
        thread_id='test_11',
    )

    assert result.success

    # answer_from_text has no retrieval so sources=[]
    # answer_with_sources should just return the answer
    aws = result.answer_with_sources
    assert aws == result.answer or "Sources" in aws

    print(f"  PASS  answer_with_sources: {aws[:100]}")


def test_12_empty_question_fails_gracefully():
    """Empty question must return a failed result, not crash."""
    responder = EmailResponder()

    r1 = responder.answer_from_text("", SAMPLE_THREAD, thread_id='test_12a')
    assert r1.success == False
    assert r1.error   != ""

    r2 = responder.answer_from_text("  ", SAMPLE_THREAD, thread_id='test_12b')
    assert r2.success == False

    print(f"  PASS  empty question handled: error='{r1.error}'")


def test_13_empty_text_fails_gracefully():
    """Empty text must return failed results for both features."""
    responder = EmailResponder()

    r1 = responder.draft_reply_from_text("", thread_id='test_13a')
    assert r1.success == False

    r2 = responder.answer_from_text("Any question?", "", thread_id='test_13b')
    assert r2.success == False

    print(f"  PASS  empty text handled")


# ─────────────────────────────────────────────
#  INTEGRATION TESTS
# ─────────────────────────────────────────────

def test_14_full_chain_analyze_thread():
    """
    Full chain: ingest thread_01 → analyze_thread() via retrieval.
    Verifies the retrieval-based path works end-to-end.
    """
    store, pipeline = fresh_setup('ai_test_14')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    analyzer = EmailAnalyzer(store=store)
    result   = analyzer.analyze_thread('thread_01')

    assert result.success, f"analyze_thread failed: {result.error}"
    assert result.summary      != ""
    assert result.has_action_items

    print(f"  PASS  analyze_thread via retrieval:")
    print(f"        summary: {result.summary[:100]}...")
    print(f"        actions: {len(result.action_items)}")


def test_15_full_chain_draft_reply():
    """
    Full chain: ingest thread_01 → draft_reply() via retrieval.
    """
    store, pipeline = fresh_setup('ai_test_15')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    responder = EmailResponder(store=store)
    result    = responder.draft_reply(
        thread_id    = 'thread_01',
        instructions = 'Keep it brief and professional',
    )

    assert result.success, f"draft_reply failed: {result.error}"
    assert result.draft != ""
    assert len(result.draft.split()) >= 5

    print(f"  PASS  draft_reply via retrieval ({len(result.draft.split())} words):")
    print(f"        {result.draft[:150]}...")


def test_16_full_chain_answer_question():
    """
    Full chain: ingest thread_01 → answer_question() via retrieval.
    This is the pure RAG path — question drives retrieval.
    """
    store, pipeline = fresh_setup('ai_test_16')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    responder = EmailResponder(store=store)
    result    = responder.answer_question(
        question  = 'What is the correct revenue figure?',
        thread_id = 'thread_01',
    )

    assert result.success, f"answer_question failed: {result.error}"
    assert result.answer  != ""
    assert "2.4" in result.answer, \
        f"expected 2.4M in answer, got: {result.answer}"
    assert len(result.sources) > 0, "expected sources from retrieval"

    print(f"  PASS  answer_question via retrieval:")
    print(f"        answer: {result.answer[:100]}")
    print(f"        sources: {result.sources}")


def test_17_teacher_student_qa():
    """
    Ingest teacher/student thread. Ask if all students submitted.
    Answer must reference the submission confirmations.
    This proves RAG answers update correctly as emails are ingested.
    """
    store, pipeline = fresh_setup('ai_test_17')
    pipeline.ingest_thread(load_fixture('thread_03.txt'), thread_id='thread_03')

    responder = EmailResponder(store=store)
    result    = responder.answer_question(
        question  = 'Did all students confirm submission? What are their confirmation numbers?',
        thread_id = 'thread_03',
    )

    assert result.success, f"Q&A failed: {result.error}"
    assert result.answer  != ""

    # At least one confirmation number should appear in the answer
    confirmation_numbers = ['STU-4421', 'STU-4438', 'STU-4429']
    found = [cn for cn in confirmation_numbers if cn in result.answer]
    assert len(found) >= 1, \
        f"expected confirmation numbers in answer, got: {result.answer}"

    print(f"  PASS  teacher/student Q&A:")
    print(f"        answer: {result.answer[:150]}...")
    print(f"        confirmation numbers found: {found}")


# ─────────────────────────────────────────────
#  RUNNER
# ─────────────────────────────────────────────

def run_all():
    tests = [
        # Analyzer
        test_01_analyze_text_returns_summary,
        test_02_analyze_text_extracts_action_items,
        test_03_action_items_text_property,
        test_04_analyze_text_token_tracking,
        test_05_analyze_empty_text_fails_gracefully,
        test_06_analysis_result_str,
        # Responder
        test_07_draft_reply_from_text,
        test_08_draft_reply_respects_instructions,
        test_09_draft_reply_with_sender_name,
        test_10_answer_from_text_correct_answer,
        test_11_answer_with_sources_property,
        test_12_empty_question_fails_gracefully,
        test_13_empty_text_fails_gracefully,
        # Integration
        test_14_full_chain_analyze_thread,
        test_15_full_chain_draft_reply,
        test_16_full_chain_answer_question,
        test_17_teacher_student_qa,
    ]

    print("=" * 62)
    print("  Phase 3 — AI Layer  End-to-End Tests")
    print("=" * 62)
    print("  NOTE: Makes real OpenAI API calls. Costs a few cents.")
    print("=" * 62)

    passed, failed = 0, 0
    for test_fn in tests:
        print(f"\n[{test_fn.__name__}]")
        try:
            test_fn()
            passed += 1
        except Exception as e:
            import traceback
            print(f"  FAIL  {e}")
            traceback.print_exc()
            failed += 1

    print()
    print("=" * 62)
    print(f"  Results:  {passed} passed   {failed} failed   ({len(tests)} total)")
    print("=" * 62)

    if failed > 0:
        sys.exit(1)


if __name__ == '__main__':
    run_all()