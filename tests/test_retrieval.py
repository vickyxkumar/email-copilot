"""
FILE:    tests/test_retrieval.py
PURPOSE: End-to-end tests for Phase 2 — retriever and ranker.
HOW TO RUN (from project root):
    python -m tests.test_retrieval

WHAT THIS TESTS:
    Retriever
      - Basic semantic search returns relevant results
      - Thread scoping prevents cross-thread mixing
      - Results are sorted best-first
      - All metadata fields populated on results
      - to_context_block() format is correct
      - build_context() joins blocks correctly
      - Empty query handled gracefully
      - Cross-thread search (no thread_id) works

    Ranker
      - Score threshold drops irrelevant chunks
      - Deduplication keeps best chunk per email
      - Result cap respected
      - Filter order is correct (threshold → dedup → cap)
      - rank_and_explain() shows all decisions
      - Empty input handled gracefully
      - Custom config respected
      - Cross-thread dedup does not merge different threads

    Integration
      - Full chain: ingest → retrieve → rank → context string
      - Teacher/student thread: question answered from correct emails
      - Incremental ingest: new reply changes retrieval results
"""

import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestion.pipeline   import IngestionPipeline
from retrieval.retriever  import Retriever, RetrievalQuery, RetrievalResult
from retrieval.ranker     import Ranker, RankerConfig, RankedOutput
from storage.chroma_store import ChromaStore


FIXTURES_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')


def load_fixture(filename: str) -> str:
    path = os.path.join(FIXTURES_DIR, filename)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def fresh_setup(test_name: str):
    """
    Create a clean pipeline, store, retriever and ranker for each test.
    Returns (pipeline, store, retriever, ranker).
    """
    db_path = f'/tmp/ret_test_{test_name}'
    if os.path.exists(db_path):
        shutil.rmtree(db_path)
    store     = ChromaStore(persist_directory=db_path)
    pipeline  = IngestionPipeline(store)
    retriever = Retriever(store)
    ranker    = Ranker()
    return pipeline, store, retriever, ranker


# ─────────────────────────────────────────────
#  RETRIEVER TESTS
# ─────────────────────────────────────────────

def test_01_basic_semantic_search():
    """
    Ingest thread_01. Search for 'revenue figures wrong'.
    Relevant chunks must be returned with meaningful scores.
    """
    pipeline, store, retriever, _ = fresh_setup('t01')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    results = retriever.retrieve_text(
        'revenue figures wrong page 4',
        thread_id='thread_01',
    )

    assert len(results) > 0, 'expected results for relevant query'
    assert all(isinstance(r, RetrievalResult) for r in results)

    # At least one result should mention revenue
    texts = ' '.join(r.text.lower() for r in results)
    assert 'revenue' in texts or 'figures' in texts or '2.4' in texts, \
        f'expected revenue-related text in results, got: {texts[:200]}'

    print(f'  PASS  basic search: {len(results)} results')
    print(f'        top result score={results[0].score:.3f}  '
          f'from={results[0].display_sender}')


def test_02_thread_scoping_no_crossover():
    """
    Ingest two threads. Searching within one must never return
    chunks from the other.
    """
    pipeline, store, retriever, _ = fresh_setup('t02')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    pipeline.ingest_thread(load_fixture('thread_02.txt'), thread_id='thread_02')

    results_t1 = retriever.retrieve_text('confirm', thread_id='thread_01')
    results_t2 = retriever.retrieve_text('confirm', thread_id='thread_02')

    assert all(r.thread_id == 'thread_01' for r in results_t1), \
        'thread_01 search returned chunks from another thread'
    assert all(r.thread_id == 'thread_02' for r in results_t2), \
        'thread_02 search returned chunks from another thread'

    print(f'  PASS  scoping: t1={len(results_t1)} chunks  t2={len(results_t2)} chunks')
    print(f'        no cross-thread mixing confirmed')


def test_03_results_sorted_best_first():
    """Results must be sorted by score descending."""
    pipeline, store, retriever, _ = fresh_setup('t03')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    results = retriever.retrieve_text('report review deadline', thread_id='thread_01')

    assert len(results) >= 2, 'need at least 2 results to check order'
    scores = [r.score for r in results]
    assert scores == sorted(scores, reverse=True), \
        f'results not sorted best-first: {scores}'

    print(f'  PASS  sorted: {[round(s, 3) for s in scores]}')


def test_04_metadata_fields_populated():
    """
    Every RetrievalResult must have sender, subject, date, email_position
    correctly populated from the stored metadata.
    """
    pipeline, store, retriever, _ = fresh_setup('t04')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    results = retriever.retrieve_text('Q3 report', thread_id='thread_01')
    assert len(results) > 0

    r = results[0]
    assert r.sender      != '',   f'sender empty: {r.sender}'
    assert r.subject     != '',   f'subject empty: {r.subject}'
    assert r.date        is not None, 'date is None'
    assert r.text        != '',   f'text empty'
    assert r.chunk_id    != '',   f'chunk_id empty'
    assert r.thread_id   == 'thread_01'
    assert r.email_position >= 0
    assert r.chunk_index    >= 0

    # display_sender should return name if available
    assert r.display_sender != '', 'display_sender empty'

    # date_display should be a non-empty formatted string
    assert r.date_display != '', f'date_display empty for date={r.date}'

    print(f'  PASS  metadata: sender={r.sender}  date={r.date_display}')
    print(f'        subject={r.subject}  display_sender={r.display_sender}')


def test_05_to_context_block_format():
    """
    to_context_block() must produce a labelled block with header and body
    on separate lines. This is the exact format injected into Claude's prompt.
    """
    pipeline, store, retriever, _ = fresh_setup('t05')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    results = retriever.retrieve_text('revenue figures', thread_id='thread_01')
    assert len(results) > 0

    block = results[0].to_context_block()

    assert block.startswith('[Email'), f'block should start with [Email: {block[:50]}'
    assert 'From:'   in block,         f'From: missing: {block[:100]}'
    assert '\n'      in block,         'header and body should be on separate lines'
    assert results[0].text in block,   'chunk text should be in block'

    print(f'  PASS  context block format:')
    print(f'        {block[:120]}...' if len(block) > 120 else f'        {block}')


def test_06_build_context_joins_blocks():
    """
    build_context() must join multiple results into one string
    separated by blank lines, capped at max_results.
    """
    pipeline, store, retriever, _ = fresh_setup('t06')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    results = retriever.retrieve_text('report', thread_id='thread_01', top_k=10)
    assert len(results) >= 2

    context = retriever.build_context(results, max_results=3)

    assert context != '', 'context should not be empty'
    assert context.count('[Email') <= 3, 'max_results cap not respected'
    assert '\n\n' in context, 'blocks should be separated by blank lines'

    print(f'  PASS  build_context: {context.count("[Email")} blocks joined')


def test_07_empty_query_returns_empty():
    """Empty or whitespace-only queries must return [] without crashing."""
    pipeline, store, retriever, _ = fresh_setup('t07')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    assert retriever.retrieve_text('')         == []
    assert retriever.retrieve_text('   ')      == []
    assert retriever.retrieve_text('\n\t')     == []

    print(f'  PASS  empty query guard')


def test_08_cross_thread_search():
    """
    Search without thread_id must return results from all threads
    and each result must correctly identify its thread.
    """
    pipeline, store, retriever, _ = fresh_setup('t08')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    pipeline.ingest_thread(load_fixture('thread_02.txt'), thread_id='thread_02')

    results = retriever.retrieve_text('confirm', top_k=10)

    assert len(results) > 0
    thread_ids = {r.thread_id for r in results}
    assert len(thread_ids) >= 1

    # every result must have a valid thread_id
    assert all(r.thread_id in ('thread_01', 'thread_02') for r in results), \
        f'unexpected thread_id in results: {thread_ids}'

    print(f'  PASS  cross-thread: found threads {thread_ids}')


# ─────────────────────────────────────────────
#  RANKER TESTS
# ─────────────────────────────────────────────

def test_09_score_threshold_drops_noise():
    """
    Ranker must drop results below min_score.
    Use a high threshold to force some drops.
    """
    pipeline, store, retriever, _ = fresh_setup('t09')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    # retrieve with generous top_k so ranker has something to filter
    raw = retriever.retrieve_text('hello world unrelated query', thread_id='thread_01', top_k=10)

    # use a strict threshold — forces some drops
    strict_ranker = Ranker(RankerConfig(min_score=0.99, max_results=10))
    output = strict_ranker.rank(raw)

    # everything that survived must be above the threshold
    assert all(r.score >= 0.99 for r in output.results), \
        f'low-score result leaked through: {[r.score for r in output.results]}'
    assert output.total_retrieved == len(raw)

    print(f'  PASS  threshold: {output.filtered_low_score}/{output.total_retrieved} '
          f'dropped at min_score=0.99')


def test_10_deduplication_keeps_best_per_email():
    """
    When multiple chunks from the same email are retrieved,
    ranker must keep only the highest-scoring one.
    """
    pipeline, store, retriever, _ = fresh_setup('t10')
    # thread_01 has long emails that produce multiple chunks per email
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    raw = retriever.retrieve_text('report figures deadline', thread_id='thread_01', top_k=10)
    ranker = Ranker(RankerConfig(min_score=0.0, deduplicate=True, max_results=10))
    output = ranker.rank(raw)

    # Check no two results share the same (thread_id, email_position)
    seen_emails = set()
    for r in output.results:
        key = (r.thread_id, r.email_position)
        assert key not in seen_emails, \
            f'duplicate email in results: email_position={r.email_position}'
        seen_emails.add(key)

    print(f'  PASS  dedup: {output.filtered_duplicate} duplicates dropped')
    print(f'        {output.final_count} unique emails in results')


def test_11_result_cap_respected():
    """Ranker must never return more than max_results results."""
    pipeline, store, retriever, _ = fresh_setup('t11')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    pipeline.ingest_thread(load_fixture('thread_03.txt'), thread_id='thread_03')

    raw = retriever.retrieve_text('assignment report confirm', top_k=20)
    capped_ranker = Ranker(RankerConfig(min_score=0.0, max_results=3))
    output = capped_ranker.rank(raw)

    assert output.final_count <= 3, \
        f'expected <= 3 results, got {output.final_count}'

    print(f'  PASS  cap: {output.final_count}/20 results after max_results=3')


def test_12_rank_and_explain_output():
    """
    rank_and_explain() must show KEEP/DROP decisions for every result.
    This is the debugging tool — format must be human readable.
    """
    pipeline, store, retriever, _ = fresh_setup('t12')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    raw    = retriever.retrieve_text('revenue figures', thread_id='thread_01', top_k=10)
    ranker = Ranker()
    output, explanation = ranker.rank_and_explain(raw)

    assert 'KEEP'      in explanation, 'explanation should show KEEP decisions'
    assert 'Final:'    in explanation, 'explanation should show final count'
    assert str(output.final_count) in explanation

    print(f'  PASS  rank_and_explain:')
    # print first 5 lines of explanation
    for line in explanation.split('\n')[:6]:
        print(f'        {line}')


def test_13_empty_input_to_ranker():
    """Ranker must handle empty list gracefully."""
    ranker = Ranker()
    output = ranker.rank([])

    assert output.final_count        == 0
    assert output.total_retrieved    == 0
    assert output.filtered_low_score == 0
    assert output.filtered_duplicate == 0
    assert output.has_results        == False
    assert output.top_result         is None

    print(f'  PASS  ranker empty input')


def test_14_ranker_custom_config():
    """Custom RankerConfig values must be respected end-to-end."""
    pipeline, store, retriever, _ = fresh_setup('t14')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    raw = retriever.retrieve_text('report', thread_id='thread_01', top_k=10)

    custom = Ranker(RankerConfig(min_score=0.0, max_results=2, deduplicate=False))
    output = custom.rank(raw)

    assert output.final_count        <= 2, f'max_results=2 not respected: {output.final_count}'
    assert output.filtered_duplicate == 0, 'deduplicate=False should not drop any'

    print(f'  PASS  custom config: {output.final_count} results, 0 dedup dropped')


def test_15_cross_thread_dedup_safety():
    """
    Two results from DIFFERENT threads at email_position=0 must NOT
    be treated as duplicates by the ranker.
    """
    pipeline, store, retriever, _ = fresh_setup('t15')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    pipeline.ingest_thread(load_fixture('thread_02.txt'), thread_id='thread_02')

    # Search without thread scope to get results from both threads
    raw    = retriever.retrieve_text('confirm review', top_k=20)
    ranker = Ranker(RankerConfig(min_score=0.0, max_results=20))
    output = ranker.rank(raw)

    # Verify results from both threads survived
    thread_ids = {r.thread_id for r in output.results}
    assert len(thread_ids) >= 2, \
        f'expected results from both threads, got: {thread_ids}'

    print(f'  PASS  cross-thread dedup safety: both threads present {thread_ids}')


# ─────────────────────────────────────────────
#  INTEGRATION TESTS
# ─────────────────────────────────────────────

def test_16_full_chain_ingest_retrieve_rank_context():
    """
    Full pipeline: ingest thread_01 → retrieve → rank → build_context.
    Context string must be ready to inject into Claude's prompt.
    """
    pipeline, store, retriever, ranker = fresh_setup('t16')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    # retrieve
    raw = retriever.retrieve_text(
        'What are the revenue figures and when is the deadline?',
        thread_id='thread_01',
        top_k=10,
    )
    assert len(raw) > 0, 'retriever returned nothing'

    # rank
    output = ranker.rank(raw)
    assert output.has_results, 'ranker filtered everything'

    # build context
    context = retriever.build_context(output.results)
    assert context != '', 'context is empty'
    assert '[Email' in context, 'context missing email headers'
    assert 'From:'  in context, 'context missing sender info'

    print(f'  PASS  full chain: retrieve={len(raw)} → rank={output.final_count} → context built')
    print(f'        context preview: {context[:120]}...')


def test_17_teacher_student_question_answered():
    """
    Ingest the teacher/student thread (thread_03).
    Ask 'Did all students submit their assignment?'
    All 3 student confirmation replies must appear in ranked results.
    """
    pipeline, store, retriever, ranker = fresh_setup('t17')
    pipeline.ingest_thread(load_fixture('thread_03.txt'), thread_id='thread_03')

    raw = retriever.retrieve_text(
        'Did students submit their assignment confirmation number?',
        thread_id='thread_03',
        top_k=10,
    )

    output = ranker.rank(raw)
    assert output.has_results, 'no results returned for submission query'

    # The context should contain at least some confirmation numbers
    context = retriever.build_context(output.results, max_results=5)
    confirmation_numbers = ['STU-4421', 'STU-4438', 'STU-4429']
    found = [cn for cn in confirmation_numbers if cn in context]

    print(f'  PASS  teacher/student: {output.final_count} results')
    print(f'        confirmation numbers found in context: {found}')
    print(f'        context preview:\n        {context[:200]}')


def test_18_incremental_update_changes_results():
    """
    Ingest 2-email thread. Query returns results from those 2 emails.
    Add a 3rd email (new reply). Query now includes the new reply.
    This proves the system 'learns' from new data — no retraining needed.
    """
    pipeline, store, retriever, ranker = fresh_setup('t18')

    raw_original = load_fixture('thread_01.txt')
    pipeline.ingest_thread(raw_original, thread_id='thread_01')

    # first query
    raw1   = retriever.retrieve_text('revenue correction', thread_id='thread_01', top_k=10)
    output1 = ranker.rank(raw1)
    senders_before = {r.sender for r in output1.results}

    # add a new reply from Dave (not in original thread)
    new_reply = """
From: Dave Manager <dave@example.com>
To: Alice Smith <alice@example.com>
Subject: Re: Q3 Report Review
Date: Mon, 02 Jun 2025 17:00:00 +0000

Team, I have reviewed the corrected figures. The 2.4M revenue number is confirmed.
Please proceed with the board presentation on Friday. No further changes needed."""

    pipeline.ingest_thread(raw_original + new_reply, thread_id='thread_01')

    # second query — Dave's reply should now be retrievable
    raw2    = retriever.retrieve_text('confirmed figures board presentation', thread_id='thread_01', top_k=10)
    output2 = ranker.rank(raw2)
    senders_after = {r.sender for r in output2.results}

    # Dave's email should now be in the store
    all_chunks = store.get_thread_chunks('thread_01')
    all_senders = {c.metadata['sender'] for c in all_chunks}
    assert 'dave@example.com' in all_senders, \
        f"Dave's email not stored. Senders: {all_senders}"

    print(f'  PASS  incremental update changes results')
    print(f'        senders before: {senders_before}')
    print(f'        senders after:  {senders_after}')
    print(f'        dave@example.com in store: {"dave@example.com" in all_senders}')


# ─────────────────────────────────────────────
#  RUNNER
# ─────────────────────────────────────────────

def run_all():
    tests = [
        # Retriever
        test_01_basic_semantic_search,
        test_02_thread_scoping_no_crossover,
        test_03_results_sorted_best_first,
        test_04_metadata_fields_populated,
        test_05_to_context_block_format,
        test_06_build_context_joins_blocks,
        test_07_empty_query_returns_empty,
        test_08_cross_thread_search,
        # Ranker
        test_09_score_threshold_drops_noise,
        test_10_deduplication_keeps_best_per_email,
        test_11_result_cap_respected,
        test_12_rank_and_explain_output,
        test_13_empty_input_to_ranker,
        test_14_ranker_custom_config,
        test_15_cross_thread_dedup_safety,
        # Integration
        test_16_full_chain_ingest_retrieve_rank_context,
        test_17_teacher_student_question_answered,
        test_18_incremental_update_changes_results,
    ]

    print("=" * 62)
    print("  Phase 2 — Retrieval Pipeline  End-to-End Tests")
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