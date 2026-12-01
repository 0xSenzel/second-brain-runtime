"""Persist review and second-brain tool evidence without committing a note."""

from __future__ import annotations

import hashlib
import json
from typing import Any


TOOL_FOR_STAGE = {
    "prepare": "brain_prepare_save",
    "save": "brain_commit_save",
    "file_readback": "brain_read",
    "links": "brain_neighbors",
    "text_search": "brain_find",
}


def proposal_sha256(proposal: dict[str, Any]) -> str:
    canonical = json.dumps(proposal, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def empty_review_state(proposal_hash: str) -> dict[str, Any]:
    return {
        "status": "review_ready",
        "content_sha256": proposal_hash,
        "brain_proposal_id": None,
        "prepared_note_sha256": None,
        "prepared_note_request": None,
        "prepare_status": "not_prepared",
        "approval_status": "not_recorded_by_analysis_job",
        "note_id": None,
        "save_status": "not_saved",
        "note_path": None,
        "file_status": "not_checked",
        "summary_status": "not_checked",
        "links_status": "not_checked",
        "text_search_status": "not_checked",
        "semantic_index_status": "not_reported",
        "expected_note_title": None,
        "expected_note_summary": None,
        "expected_note_body": None,
        "expected_full_note_body": None,
        "expected_destination": None,
        "expected_connections": [],
        "evidence": {},
    }


def _tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Unwrap common MCP/Hermes envelopes without trusting wrapper labels."""
    value: Any = result
    for _ in range(4):
        if isinstance(value, str):
            try:
                value = json.loads(value)
                continue
            except json.JSONDecodeError:
                return {}
        if not isinstance(value, dict):
            break
        if value.get("isError") is True:
            return {}
        structured = value.get("structuredContent")
        if isinstance(structured, dict) and "result" in structured:
            value = structured["result"]
            continue
        nested = value.get("result")
        if isinstance(nested, (dict, str)):
            value = nested
            continue
        content = value.get("content")
        if isinstance(content, list):
            text_block = next((item.get("text") for item in content
                               if isinstance(item, dict) and isinstance(item.get("text"), str)), None)
            if text_block:
                try:
                    value = json.loads(text_block)
                    continue
                except json.JSONDecodeError:
                    pass
        break
    return value if isinstance(value, dict) else {}


def record_tool_evidence(
    state: dict[str, Any], stage: str, tool_name: str,
    result: dict[str, Any], *, proposal_hash: str,
) -> dict[str, Any]:
    """Record an actual tool response; never infer approval or start a commit."""
    if stage not in TOOL_FOR_STAGE or tool_name != TOOL_FOR_STAGE[stage]:
        raise ValueError("tool name does not match the review-evidence stage")
    if not isinstance(result, dict):
        raise TypeError("tool result must be a structured object")
    if state.get("content_sha256") != proposal_hash:
        raise ValueError("tool evidence belongs to a different review proposal")
    state = json.loads(json.dumps(state))
    payload = _tool_payload(result)
    state.setdefault("evidence", {})[stage] = {
        "tool": tool_name, "source": "operator-provided structured tool result", "result": result,
    }

    if stage == "prepare":
        proposal_id = payload.get("proposal_id") or payload.get("id")
        if proposal_id:
            state["brain_proposal_id"] = str(proposal_id)
        title, summary, body = payload.get("title"), payload.get("summary"), payload.get("body")
        connections = payload.get("connections") or []
        if proposal_id and all(isinstance(value, str) and value for value in (title, summary, body)):
            response_fields = {
                "id", "proposal_id", "status", "blocking_problems",
                "commit_would_succeed", "warnings",
            }
            request = {key: value for key, value in payload.items() if key not in response_fields}
            state["prepared_note_request"] = request
            state["expected_destination"] = payload.get("destination")
            state["prepared_note_sha256"] = hashlib.sha256(json.dumps(
                request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            state["prepare_status"] = "proposal_and_note_request_recorded"
            state["expected_note_title"] = title
            state["expected_note_summary"] = summary
            state["expected_note_body"] = body
            state["expected_full_note_body"] = payload.get("full_note_body")
            state["expected_connections"] = connections
        else:
            state["prepare_status"] = "proposal_or_note_request_incomplete"
    elif stage == "save":
        note_path = payload.get("note_path")
        proposal_matches = (state.get("brain_proposal_id") is not None
                            and str(payload.get("proposal_id") or "") == state["brain_proposal_id"]
                            and state.get("prepared_note_sha256") is not None)
        destination_matches = (state.get("expected_destination") is not None
                               and str(note_path or "") == str(state["expected_destination"]))
        if (payload.get("status") == "approved" and note_path
                and proposal_matches and destination_matches):
            state["note_path"] = str(note_path)
            state["save_status"] = "saved_by_brain_commit_save"
            state["approval_status"] = "approved_by_brain_commit_save"
            index = payload.get("index") or {}
            warnings = index.get("warnings") or []
            embedded = index.get("embedded_chunks")
            if isinstance(embedded, int) and embedded > 0 and not warnings:
                state["semantic_index_status"] = "backend_reported_embeddings"
            elif isinstance(embedded, int) and embedded == 0 and warnings:
                state["semantic_index_status"] = "embedding_backend_failed"
            elif isinstance(embedded, int) and embedded == 0:
                state["semantic_index_status"] = "no_embeddings_reported"
            else:
                state["semantic_index_status"] = "backend_status_unavailable"
        else:
            state["save_status"] = "proposal_mismatch_or_save_result_needs_review"
    elif stage == "file_readback":
        if not state.get("note_id"):
            state["file_status"] = "note_id_unresolved"
            return state
        same_note = bool(state.get("note_id")) and payload.get("note_id") == state.get("note_id")
        same_path = payload.get("path") == state.get("note_path")
        complete = payload.get("truncated") is False
        full_body = str(payload.get("body") or "").replace("\r\n", "\n")
        summary = str(state.get("expected_note_summary") or "").strip()
        expected_body = str(state.get("expected_note_body") or "").strip()
        title_matches = payload.get("title") == state.get("expected_note_title")
        canonical_prefix = f"# {state.get('expected_note_title')}\n\n## Summary\n\n"
        summary_start = full_body.find(canonical_prefix)
        summary_matches = False
        body_matches = False
        if summary_start == 0:
            summary_content_start = len(canonical_prefix)
            details_heading = "\n\n## Details\n\n"
            details_heading_at = full_body.find(details_heading, summary_content_start)
            if details_heading_at >= 0:
                actual_summary = full_body[summary_content_start:details_heading_at].strip()
                actual_details_start = details_heading_at + len(details_heading)
                actual_details = full_body[actual_details_start:]
                summary_matches = bool(summary) and actual_summary == summary
                if expected_body and actual_details.startswith(expected_body):
                    tail = actual_details[len(expected_body):].strip()
                    body_matches = (not tail or tail.splitlines()[0] in
                                    {"## Connections", "## Maps", "## Source"})
        expected_full = state.get("expected_full_note_body")
        if expected_full is not None:
            body_matches = full_body == str(expected_full).replace("\r\n", "\n")
        state["summary_status"] = (
            "verified" if same_note and same_path and complete and summary_matches
            else "not_verified"
        )
        if same_note and same_path and complete and body_matches and title_matches:
            state["file_status"] = "body_and_title_verified"
        else:
            state["file_status"] = "failed_or_incomplete"
    elif stage == "links":
        same_note = bool(state.get("note_id")) and payload.get("note_id") == state.get("note_id")
        neighbors = payload.get("neighbors") or []
        expected = state.get("expected_connections") or []
        def target_aliases(item):
            if isinstance(item, str):
                return {item}
            if not isinstance(item, dict):
                return set()
            return {str(item.get(key)) for key in
                    ("target_id", "target_title", "target_path", "target", "title", "path")
                    if item.get(key)}
        actual_neighbors = [item for item in neighbors if isinstance(item, dict)
                            and str(item.get("source_id") or "") == str(state.get("note_id"))]
        connections_match = all(
            any(item.get("relation") == wanted.get("relation")
                and target_aliases(item).intersection(target_aliases(wanted))
                for item in actual_neighbors)
            for wanted in expected if isinstance(wanted, dict)
        )
        state["links_status"] = "verified" if same_note and connections_match else "failed_or_incomplete"
    elif stage == "text_search":
        matches = [item for item in payload.get("results", []) if isinstance(item, dict)]
        found = next((item for item in matches if item.get("path") == state.get("note_path")), None)
        if found:
            state["note_id"] = str(found.get("id")) if found.get("id") else None
            state["text_search_status"] = "found_by_exact_saved_path"
            expected_summary = state.get("expected_note_summary")
            state["summary_status"] = (
                "verified" if expected_summary is not None and found.get("summary") == expected_summary
                else "not_verified"
            )
        else:
            state["text_search_status"] = "not_found"
    return state
