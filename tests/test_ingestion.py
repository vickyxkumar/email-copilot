"""
FILE:    tests/test_ingestion.py
PURPOSE: End-to-end test of the full Phase 1 ingestion pipeline.
         Uses real fixture files from tests/fixtures/.
HOW TO RUN:
         # from your project root (email-copilot/)
         python -m tests.test_ingestion

WHAT THIS TESTS:
         - All 4 fixture threads ingest without errors
         - Chunks land in ChromaDB with correct metadata
         - Incremental update only processes new emails
         - Many-to-one thread (teacher/students) stored in date order
         - Single-email thread (newsletter) works as edge case
         - delete_thread cleans up completely
         - get_thread_stats returns accurate counts
"""

import os
import shutil
import sys

# Make sure imports resolve from project root
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestion.pipeline   import IngestionPipeline
from storage.chroma_store import ChromaStore


# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

def load_fixture(filename: str) -> str:
    """Read a fixture file and return its contents as a string."""
    path = os.path.join(FIXTURES_DIR, filename)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()

def fresh_pipeline(test_name : str) -> tuple[IngestionPipeline, ChromaStore]:
    """Create a clean pipeline with an empty database for each test."""
    db_path = f'/tmp/email_copilot_{test_name}'
    if os.path.exists(db_path):
        shutil.rmtree(db_path)
    store    = ChromaStore(persist_directory=db_path)
    pipeline = IngestionPipeline(store)
    return pipeline, store


# ─────────────────────────────────────────────
#  TESTS
# ─────────────────────────────────────────────

def test_01_full_ingest_simple_thread():
    """
    Thread 01 — Q3 Report Review (3 people, 3 emails)
    Verifies: chunks created, metadata correct, subjects stored.
    """
    pipeline, store = fresh_pipeline('test_01')
    raw = load_fixture('thread_01.txt')

    result = pipeline.ingest_thread(raw, thread_id='thread_01')

    assert result.emails_processed >= 3,    f"expected 3 emails, got {result.emails_processed}"
    assert result.chunks_created   >= 3,    f"expected >= 3 chunks, got {result.chunks_created}"
    assert result.chunks_skipped   == 0,    "expected 0 skipped on first ingest"
    assert result.was_incremental  == False,"expected full ingest, not incremental"
    assert result.elapsed_seconds  > 0
    assert len(result.errors)      == 0,    f"unexpected errors: {result.errors}"

    # Verify chunks landed in the DB
    assert store.count() == result.chunks_created

    # Verify metadata on stored chunks
    chunks = store.get_thread_chunks('thread_01')
    senders = {c.metadata['sender'] for c in chunks}
    assert 'alice@example.com' in senders, f"Alice not in senders: {senders}"
    assert 'bob@example.com'   in senders, f"Bob not in senders: {senders}"
    assert 'sarah@example.com' in senders, f"Sarah not in senders: {senders}"

    # Verify subject stored
    subjects = {c.metadata.get('subject','') for c in chunks}
    assert any('Q3 Report' in s for s in subjects), f"subject missing: {subjects}"

    # Verify raw_text (clean, no metadata prefix)
    for chunk in chunks:
        assert 'From:' not in chunk.metadata['raw_text'], \
            f"metadata prefix leaked into raw_text: {chunk.metadata['raw_text'][:60]}"

    print(f"  PASS  thread_01: {result.chunks_created} chunks from 3 emails")
    print(f"        senders: {sorted(senders)}")


def test_02_incremental_update():
    """
    Thread 01 — add a 4th reply after initial ingest.
    Verifies: only new email processed, existing chunks untouched.
    """
    pipeline, store = fresh_pipeline('test_02')
    raw_original = load_fixture('thread_01.txt')

    # First ingest
    r1 = pipeline.ingest_thread(raw_original, thread_id='thread_01')
    chunks_after_first = store.count()

    # Add a new reply
    new_reply = """
From: Alice Smith <alice@example.com>
To: Bob Jones <bob@example.com>, Sarah Lee <sarah@example.com>
Subject: Re: Q3 Report Review
Date: Mon, 02 Jun 2025 16:00:00 +0000

Thanks Sarah, great catch. Bob, please use the corrected figures for your review.
The board presentation is locked for Friday 9am — no changes after Thursday EOD.

Alice"""

    raw_updated = raw_original + new_reply

    # Second ingest — should only process the new reply
    r2 = pipeline.ingest_thread(raw_updated, thread_id='thread_01')

    assert r2.was_incremental  == True,  "expected incremental update"
    assert r2.emails_processed == 1,     f"expected 1 new email, got {r2.emails_processed}"
    assert r2.chunks_skipped   == 3,     f"expected 3 skipped, got {r2.chunks_skipped}"
    assert r2.chunks_created   >= 1,     "expected at least 1 new chunk"
    assert store.count()       >  chunks_after_first, "total count should grow"

    print(f"  PASS  incremental: +{r2.chunks_created} chunk(s), {r2.chunks_skipped} skipped")


def test_03_idempotent_reingest():
    """
    Run the same thread twice — second run should change nothing.
    Verifies: idempotency (safe to call ingest multiple times).
    """
    pipeline, store = fresh_pipeline('test_03')
    raw = load_fixture('thread_01.txt')

    r1 = pipeline.ingest_thread(raw, thread_id='thread_01')
    count_after_first = store.count()

    r2 = pipeline.ingest_thread(raw, thread_id='thread_01')

    assert r2.emails_processed == 0, f"expected 0 emails on re-run, got {r2.emails_processed}"
    assert r2.chunks_created   == 0, f"expected 0 new chunks, got {r2.chunks_created}"
    assert store.count()       == count_after_first, "count changed on re-run"

    print(f"  PASS  idempotent: re-run stored 0 new chunks")


def test_04_interview_thread():
    """
    Thread 02 — Interview scheduling (2 emails, action items).
    Verifies: date, sender, subject all captured correctly.
    """
    pipeline, store = fresh_pipeline('test_04')
    raw = load_fixture('thread_02.txt')

    result = pipeline.ingest_thread(raw, thread_id='thread_02')

    assert result.emails_processed >= 2
    assert result.chunks_created   >= 2
    assert result.was_incremental  == False

    chunks = store.get_thread_chunks('thread_02')
    senders = {c.metadata['sender'] for c in chunks}
    assert 'hr@company.com'      in senders, f"HR not found: {senders}"
    assert 'john@example.com'    in senders, f"John not found: {senders}"

    # Date should be parsed and stored
    dates = [c.metadata.get('date_iso','') for c in chunks]
    assert all(d != '' for d in dates), f"some dates missing: {dates}"

    print(f"  PASS  thread_02: {result.chunks_created} chunks, dates={dates[0][:10]}")


def test_05_many_to_one_thread_ordering():
    """
    Thread 03 — Teacher → 3 students replying out of order.
    Verifies: chunks stored in DATE order, not arrival order.
    This is the answer to your Q1 — many-to-one threads handled correctly.
    """
    pipeline, store = fresh_pipeline('test_05')
    raw = load_fixture('thread_03.txt')

    result = pipeline.ingest_thread(raw, thread_id='thread_03')

    assert result.emails_processed == 4, \
        f"expected 4 (teacher + 3 students), got {result.emails_processed}"

    chunks = store.get_thread_chunks('thread_03')

    # Verify chunks are in email_position order (already guaranteed by get_thread_chunks)
    positions = [c.metadata['email_position'] for c in chunks]
    assert positions == sorted(positions), \
        f"chunks not in order: {positions}"

    # Verify all 4 senders are present
    senders = {c.metadata['sender'] for c in chunks}
    assert 'teacher@school.com'   in senders
    assert 'alice@student.com'    in senders
    assert 'bob@student.com'      in senders
    assert 'carol@student.com'    in senders

    # Position 0 should be the teacher (earliest date: 08:00)
    first_chunk = next(c for c in chunks if c.metadata['email_position'] == 0)
    assert first_chunk.metadata['sender'] == 'teacher@school.com', \
        f"position 0 should be teacher, got {first_chunk.metadata['sender']}"

    print(f"  PASS  thread_03: {result.emails_processed} emails in correct date order")
    print(f"        positions: {positions}")


def test_06_single_email_no_replies():
    """
    Thread 04 — Newsletter (1 email, no replies).
    Verifies: single-email threads work as an edge case.
    """
    pipeline, store = fresh_pipeline('test_06')
    raw = load_fixture('thread_04.txt')

    result = pipeline.ingest_thread(raw, thread_id='thread_04')

    assert result.emails_processed >= 1
    assert result.chunks_created   >= 1
    assert result.was_incremental  == False

    chunks = store.get_thread_chunks('thread_04')
    assert len(chunks) >= 1
    assert chunks[0].metadata['sender'] == 'news@techdigest.com'

    print(f"  PASS  thread_04: single email → {result.chunks_created} chunk(s)")


def test_07_multiple_threads_no_crossover():
    """
    Ingest two different threads into the same DB.
    Verifies: thread scoping — each thread's chunks stay isolated.
    This is the answer to your Q1 — no cross-thread mixing.
    """
    pipeline, store = fresh_pipeline('test_07')

    r1 = pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    r2 = pipeline.ingest_thread(load_fixture('thread_02.txt'), thread_id='thread_02')

    total = store.count()
    assert total == r1.chunks_created + r2.chunks_created, \
        "total should be sum of both threads"

    # Each thread's chunks should only contain that thread_id
    chunks_t1 = store.get_thread_chunks('thread_01')
    chunks_t2 = store.get_thread_chunks('thread_02')

    assert all(c.thread_id == 'thread_01' for c in chunks_t1), \
        "thread_01 chunks contain wrong thread_id"
    assert all(c.thread_id == 'thread_02' for c in chunks_t2), \
        "thread_02 chunks contain wrong thread_id"

    # No overlap
    ids_t1 = {c.chunk_id for c in chunks_t1}
    ids_t2 = {c.chunk_id for c in chunks_t2}
    assert ids_t1.isdisjoint(ids_t2), "chunk_ids should not overlap across threads"

    print(f"  PASS  isolation: thread_01={len(chunks_t1)} chunks  thread_02={len(chunks_t2)} chunks")
    print(f"        no chunk_id overlap confirmed")


def test_08_delete_thread():
    """
    Ingest two threads, delete one, verify the other is untouched.
    """
    pipeline, store = fresh_pipeline('test_08')

    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')
    pipeline.ingest_thread(load_fixture('thread_02.txt'), thread_id='thread_02')
    total_before = store.count()

    pipeline.delete_thread('thread_01')

    chunks_t1 = store.get_thread_chunks('thread_01')
    chunks_t2 = store.get_thread_chunks('thread_02')

    assert len(chunks_t1) == 0, "thread_01 should be deleted"
    assert len(chunks_t2) >  0, "thread_02 should be untouched"
    assert store.count()  <  total_before

    print(f"  PASS  delete: thread_01 gone, thread_02 intact ({len(chunks_t2)} chunks)")


def test_09_get_thread_stats():
    """
    Verify get_thread_stats returns accurate information.
    """
    pipeline, store = fresh_pipeline('test_09')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    stats = pipeline.get_thread_stats('thread_01')

    assert stats['thread_id']   == 'thread_01'
    assert stats['chunk_count'] >= 3
    assert stats['email_count'] == 3
    assert len(stats['email_positions']) == 3
    assert len(stats['subjects'])        >= 1

    # Non-existent thread returns empty stats
    empty = pipeline.get_thread_stats('thread_99')
    assert empty['chunk_count'] == 0

    print(f"  PASS  stats: {stats['email_count']} emails, {stats['chunk_count']} chunks")
    print(f"        subjects: {stats['subjects']}")


def test_10_metadata_prefix_improves_text():
    """
    Verify the metadata prefix is present in stored chunk text
    (improves embedding quality for sender/subject queries).
    """
    pipeline, store = fresh_pipeline('test_10')
    pipeline.ingest_thread(load_fixture('thread_01.txt'), thread_id='thread_01')

    chunks = store.get_thread_chunks('thread_01')

    for chunk in chunks:
        # chunk.text should have the prefix
        assert 'From:' in chunk.text or 'Subject:' in chunk.text, \
            f"metadata prefix missing from chunk text: {chunk.text[:80]}"
        # raw_text in metadata should NOT have the prefix
        raw = chunk.metadata.get('raw_text', '')
        assert not raw.startswith('From:'), \
            f"prefix leaked into raw_text: {raw[:60]}"

    print(f"  PASS  metadata prefix: present in text, absent from raw_text")


# ─────────────────────────────────────────────
#  RUNNER
# ─────────────────────────────────────────────

def run_all():
    tests = [
        test_01_full_ingest_simple_thread,
        test_02_incremental_update,
        test_03_idempotent_reingest,
        test_04_interview_thread,
        test_05_many_to_one_thread_ordering,
        test_06_single_email_no_replies,
        test_07_multiple_threads_no_crossover,
        test_08_delete_thread,
        test_09_get_thread_stats,
        test_10_metadata_prefix_improves_text,
    ]

    print("=" * 60)
    print("  Phase 1 — Ingestion Pipeline  End-to-End Tests")
    print("=" * 60)

    passed = 0
    failed = 0

    for test_fn in tests:
        name = test_fn.__name__
        print(f"\n[{name}]")
        try:
            test_fn()
            passed += 1
        except Exception as e:
            print(f"  FAIL  {e}")
            failed += 1

    print()
    print("=" * 60)
    print(f"  Results: {passed} passed  {failed} failed  ({len(tests)} total)")
    print("=" * 60)

    if failed > 0:
        sys.exit(1)


if __name__ == '__main__':
    run_all()