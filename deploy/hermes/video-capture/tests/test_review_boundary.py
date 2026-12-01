"""Substituted second-brain evidence checks using actual tool response shapes."""

import importlib.util
import json
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "review_boundary.py"
spec = importlib.util.spec_from_file_location("review_boundary", SCRIPT)
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)


class ReviewBoundaryTests(unittest.TestCase):
    def test_tool_evidence_keeps_file_links_text_search_and_semantic_index_separate(self):
        digest = "a" * 64
        state = review.empty_review_state(digest)
        state = review.record_tool_evidence(state, "prepare", "brain_prepare_save", {
            "structuredContent": {"result": json.dumps({
                "proposal_id": "proposal-17", "title": "Reusable method",
                "summary": "A concise summary.", "body": "## Method\n\nUse the method.",
                "connections": [{"relation": "supports", "target": "Reference"}],
                "destination": "Tech/Notes/Reusable method.md",
                "note_type": "knowledge", "domain": "Engineering", "tags": ["capture"],
                "aliases": ["Video method"], "maps": ["Media"],
                "source_kind": "youtube", "source_url": "https://youtu.be/abc",
                "source_creator": "Creator", "source_destination": "Sources/source-1.md",
                "is_revision": False, "review_note": "Exact prepared request",
                "approval_required": True, "blocking_problems": [],
                "commit_would_succeed": True,
            })},
        }, proposal_hash=digest)
        self.assertEqual(state["prepare_status"], "proposal_and_note_request_recorded")
        self.assertEqual(len(state["prepared_note_sha256"]), 64)
        self.assertEqual(state["prepared_note_request"]["note_type"], "knowledge")
        self.assertEqual(state["prepared_note_request"]["source_url"], "https://youtu.be/abc")
        self.assertEqual(state["prepared_note_request"]["review_note"], "Exact prepared request")
        self.assertNotIn("commit_would_succeed", state["prepared_note_request"])
        state = review.record_tool_evidence(state, "save", "brain_commit_save", {
            "proposal_id": "proposal-17", "status": "approved",
            "note_path": "Tech/Notes/Reusable method.md",
            "source_path": "Sources/source-1.md", "obsidian_uri": "obsidian://open?vault=x",
            "index": {"indexed_notes": 1, "embedded_chunks": 0, "deleted_notes": 0,
                      "embedding_model": "test-model", "warnings": ["Connection refused"]},
        }, proposal_hash=digest)
        self.assertEqual(state["save_status"], "saved_by_brain_commit_save")
        self.assertEqual(state["semantic_index_status"], "embedding_backend_failed")
        self.assertEqual(state["approval_status"], "approved_by_brain_commit_save")
        self.assertIsNone(state["note_id"])  # The commit response has no stable note ID.

        state = review.record_tool_evidence(state, "text_search", "brain_find", {
            "query": "Reusable method", "results": [{
                "id": "note-9", "title": "Reusable method",
                "path": "Tech/Notes/Reusable method.md", "summary": "A concise summary.",
            }], "warnings": [],
        }, proposal_hash=digest)
        self.assertEqual(state["note_id"], "note-9")
        self.assertEqual(state["text_search_status"], "found_by_exact_saved_path")
        self.assertEqual(state["summary_status"], "verified")

        state = review.record_tool_evidence(state, "file_readback", "brain_read", {
            "note_id": "note-9", "title": "Reusable method", "path": "Tech/Notes/Reusable method.md",
            "section": None,
            "body": "# Reusable method\n\n## Summary\n\nA concise summary.\n\n## Details\n\n## Method\n\nUse the method.",
            "truncated": False,
            "omitted_characters": 0, "omitted_sections": [], "provenance": [],
        }, proposal_hash=digest)
        self.assertEqual(state["file_status"], "body_and_title_verified")
        self.assertEqual(state["summary_status"], "verified")

        state = review.record_tool_evidence(state, "links", "brain_neighbors", {
            "note_id": "note-9", "neighbors": [{
                "relation": "supports", "source_id": "note-9",
                "target_id": "note-3", "target_title": "Reference", "target_path": "Tech/Notes/Reference.md",
            }],
        }, proposal_hash=digest)
        self.assertEqual(state["links_status"], "verified")

    def test_mixed_brain_ask_results_do_not_claim_semantic_index_health(self):
        digest = "b" * 64
        state = review.empty_review_state(digest)
        with self.assertRaisesRegex(ValueError, "tool name"):
            review.record_tool_evidence(state, "semantic_index", "brain_ask", {
                "query": "method", "sources": [{"id": "note-1"}], "warnings": [],
            }, proposal_hash=digest)
        self.assertEqual(state["semantic_index_status"], "not_reported")

    def test_tool_evidence_cannot_cross_review_proposals_or_fabricate_approval(self):
        state = review.empty_review_state("c" * 64)
        with self.assertRaisesRegex(ValueError, "different review proposal"):
            review.record_tool_evidence(state, "save", "brain_commit_save", {
                "status": "approved", "note_path": "Tech/Notes/Other.md",
            }, proposal_hash="d" * 64)
        self.assertEqual(state["approval_status"], "not_recorded_by_analysis_job")
        self.assertEqual(state["save_status"], "not_saved")

    def test_save_result_must_match_the_prepared_proposal_id(self):
        digest = "e" * 64
        state = review.empty_review_state(digest)
        state = review.record_tool_evidence(state, "prepare", "brain_prepare_save", {
            "proposal_id": "proposal-right", "title": "T", "summary": "S", "body": "B",
            "destination": "T.md",
        }, proposal_hash=digest)
        state = review.record_tool_evidence(state, "save", "brain_commit_save", {
            "proposal_id": "proposal-wrong", "status": "approved", "note_path": "T.md",
            "index": {"embedded_chunks": 2, "warnings": []},
        }, proposal_hash=digest)
        self.assertEqual(state["save_status"], "proposal_mismatch_or_save_result_needs_review")
        self.assertEqual(state["approval_status"], "not_recorded_by_analysis_job")
        self.assertIsNone(state["note_path"])

    def test_json_error_envelope_cannot_record_approval(self):
        digest = "1" * 64
        state = review.empty_review_state(digest)
        state = review.record_tool_evidence(state, "prepare", "brain_prepare_save", {
            "isError": True,
            "structuredContent": {"result": json.dumps({
                "proposal_id": "proposal-one", "title": "T", "summary": "S", "body": "B",
                "destination": "T.md",
            })},
        }, proposal_hash=digest)
        self.assertEqual(state["prepare_status"], "proposal_or_note_request_incomplete")
        state = review.record_tool_evidence(state, "save", "brain_commit_save", {
            "proposal_id": "proposal-one", "status": "approved", "note_path": "T.md",
            "index": {"embedded_chunks": 1, "warnings": []},
        }, proposal_hash=digest)
        self.assertEqual(state["save_status"], "proposal_mismatch_or_save_result_needs_review")

    def test_readback_rejects_appended_summary_or_details_text(self):
        cases = (
            "# T\n\n## Summary\n\nS plus extra.\n\n## Details\n\nB",
            "# T\n\n## Summary\n\nS\n\n## Details\n\nB plus extra.",
        )
        for index, body in enumerate(cases):
            with self.subTest(body=body):
                digest = "2" * 64
                state = review.empty_review_state(digest)
                state = review.record_tool_evidence(state, "prepare", "brain_prepare_save", {
                    "proposal_id": "proposal-one", "title": "T", "summary": "S", "body": "B",
                    "destination": "T.md",
                }, proposal_hash=digest)
                state = review.record_tool_evidence(state, "save", "brain_commit_save", {
                    "proposal_id": "proposal-one", "status": "approved", "note_path": "T.md",
                    "index": {"embedded_chunks": 1, "warnings": []},
                }, proposal_hash=digest)
                state = review.record_tool_evidence(state, "text_search", "brain_find", {
                    "results": [{"id": "note-one", "path": "T.md", "summary": "S"}],
                }, proposal_hash=digest)
                state = review.record_tool_evidence(state, "file_readback", "brain_read", {
                    "note_id": "note-one", "path": "T.md", "title": "T", "body": body,
                    "truncated": False,
                }, proposal_hash=digest)
                if index == 0:
                    self.assertEqual(state["file_status"], "body_and_title_verified")
                    self.assertEqual(state["summary_status"], "not_verified")
                else:
                    self.assertEqual(state["file_status"], "failed_or_incomplete")
                    self.assertEqual(state["summary_status"], "verified")

    def test_positive_global_embedding_count_does_not_claim_note_retrieval(self):
        digest = "f" * 64
        state = review.empty_review_state(digest)
        state = review.record_tool_evidence(state, "prepare", "brain_prepare_save", {
            "proposal_id": "proposal-one", "title": "T", "summary": "S", "body": "B",
            "destination": "T.md",
        }, proposal_hash=digest)
        state = review.record_tool_evidence(state, "save", "brain_commit_save", {
            "proposal_id": "proposal-one", "status": "approved", "note_path": "T.md",
            "index": {"embedded_chunks": 42, "warnings": []},
        }, proposal_hash=digest)
        self.assertEqual(state["semantic_index_status"], "backend_reported_embeddings")


if __name__ == "__main__":
    unittest.main()
