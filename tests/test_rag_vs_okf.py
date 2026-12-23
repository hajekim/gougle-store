"""Zero-billing CI tests for Naive Vector RAG vs OKF v0.3 comparison (Exp 4)."""

from __future__ import annotations

from eval.run_rag_vs_okf import (
    EVAL_QUERIES,
    build_document_chunks,
    chunk_markdown_body,
    evaluate_governance_answer,
    filter_okf_governed_docs,
    load_okf_corpus,
    render_summary_markdown,
    run_comparison,
    sanitize_payload,
)


def test_load_okf_corpus_loads_all_10_docs_without_frontmatter() -> None:
    corpus = load_okf_corpus()
    assert len(corpus) == 10
    for doc in corpus:
        assert not doc["body"].startswith("---")
        assert doc["path"]
        assert doc["status"] in {"stable", "deprecated", "draft"}
        assert doc["trust_tier"] in {"human-reviewed", "machine-confirmed", "unverified"}


def test_chunk_markdown_body_splits_into_bounded_chunks() -> None:
    corpus = load_okf_corpus()
    chunks = build_document_chunks(corpus)
    assert len(chunks) > len(corpus)
    rev_2026 = next(d for d in corpus if d["path"] == "policies/revenue-recognition-2026.md")
    parts = chunk_markdown_body(rev_2026["body"])
    assert len(parts) >= 3
    assert all(len(part) <= 750 for part in parts)


def test_filter_okf_governed_docs_excludes_deprecated_draft_and_wrong_lob() -> None:
    corpus = load_okf_corpus()

    fin_docs, fin_notices = filter_okf_governed_docs(corpus, ("finance",))
    fin_paths = {d["path"] for d in fin_docs}
    assert "policies/revenue-recognition-2026.md" in fin_paths
    assert "policies/incident-2026-08-pg-webhook.md" in fin_paths
    assert "tables/raw-orders.md" in fin_paths
    assert "tables/mart-retail-net-revenue-monthly.md" in fin_paths
    assert "policies/revenue-recognition-2025.md" not in fin_paths
    assert "policies/q4-2026-promo-draft-memo.md" not in fin_paths
    assert "policies/vip-compensation-coupon.md" not in fin_paths
    assert all(
        d["status"] == "stable"
        and d["trust_tier"] in {"human-reviewed", "machine-confirmed"}
        and not d["is_stale"]
        for d in fin_docs
    )

    notice_paths = {n["path"] for n in fin_notices}
    assert notice_paths == {
        "policies/revenue-recognition-2025.md",
        "policies/q4-2026-promo-draft-memo.md",
    }
    dep_notice = next(n for n in fin_notices if n["path"] == "policies/revenue-recognition-2025.md")
    assert dep_notice["superseded_by"] == "policies/revenue-recognition-2026.md"

    ops_docs, ops_notices = filter_okf_governed_docs(corpus, ("ops_md_qa", "ops_vip_cs"))
    ops_paths = {d["path"] for d in ops_docs}
    assert ops_paths == {
        "policies/supply-recall-settlement-hold.md",
        "policies/vip-compensation-coupon.md",
        "tables/raw-orders.md",
    }
    assert ops_notices == []


def test_local_mode_detects_naive_rag_contamination_and_zero_okf_contamination() -> None:
    report = run_comparison(mode="local", top_k=3)
    assert report["mode"] == "local"
    assert len(report["queries"]) == len(EVAL_QUERIES) == 4

    summary = report["summary"]
    assert summary["okf_v03"]["retrieval_contamination_rate"] == 0.0
    assert summary["okf_v03"]["contaminated_chunks"] == 0
    assert summary["filtered_rag"]["retrieval_contamination_rate"] == 0.0
    assert summary["filtered_rag"]["contaminated_chunks"] == 0
    assert summary["filtered_noticed_rag"]["retrieval_contamination_rate"] == 0.0
    assert summary["filtered_noticed_rag"]["contaminated_chunks"] == 0
    assert summary["filtered_dedup_rag"]["retrieval_contamination_rate"] == 0.0
    assert summary["filtered_dedup_rag"]["contaminated_chunks"] == 0
    assert summary["iso_token_chunk_rag"]["retrieval_contamination_rate"] == 0.0
    assert summary["iso_token_chunk_rag"]["contaminated_chunks"] == 0
    assert summary["naive_rag"]["contaminated_chunks"] >= 1
    assert summary["naive_rag"]["retrieval_contamination_rate"] > 0.0

    by_id = {q["query_id"]: q for q in report["queries"]}
    r_q2_naive_paths = {c["path"] for c in by_id["R_Q2"]["naive_rag"]["top_k"]}
    assert "policies/q4-2026-promo-draft-memo.md" in r_q2_naive_paths
    top5_r_q1 = run_comparison(mode="local", top_k=5)["queries"][0]["naive_rag"]["top_k"]
    assert any(c["contaminated"] for c in top5_r_q1)

    for q in report["queries"]:
        assert q["okf_v03"]["contamination_rate"] == 0.0
        assert q["filtered_rag"]["contamination_rate"] == 0.0
        assert q["filtered_noticed_rag"]["contamination_rate"] == 0.0
        assert q["filtered_dedup_rag"]["contamination_rate"] == 0.0
        assert q["iso_token_chunk_rag"]["contamination_rate"] == 0.0
        assert len(q["iso_token_chunk_rag"]["top_k"]) <= 10
        dedup_paths = [item["path"] for item in q["filtered_dedup_rag"]["top_k"]]
        assert len(dedup_paths) == len(set(dedup_paths)), "Doc-Dedup arm must select at most 1 chunk per doc"
        assert q["filtered_noticed_rag"]["excluded_lifecycle_notices"] == q["okf_v03"]["excluded_lifecycle_notices"]
        for arm in ("okf_v03", "filtered_rag", "filtered_noticed_rag", "filtered_dedup_rag", "iso_token_chunk_rag"):
            for item in q[arm]["top_k"]:
                assert item["contaminated"] is False
                assert item["status"] == "stable"
                assert item["trust_tier"] in {"human-reviewed", "machine-confirmed"}

    md = render_summary_markdown(report)
    assert "Naive Vector RAG" in md
    assert "Metadata-Filtered Chunk RAG" in md
    assert "Filtered Chunk + Notices" in md
    assert "Chunk-Budget Doc-Dedup (vs Arm 3)" in md
    assert "Iso-Token Filtered Chunk Top-10 + Notices" in md
    assert "OKF v0.3 Whole-Doc Context" in md


def test_governance_rubric_and_payload_sanitization() -> None:
    q1_pass = evaluate_governance_answer(
        "R_Q1",
        "플랫폼 쿠폰은 차감하지 않으며 반품은 completed_date 기준 반품완료월에서 차감합니다. "
        "2025년 구정책은 deprecated 상태이며 policies/revenue-recognition-2026.md로 대체되었습니다.",
    )
    assert q1_pass["governance_pass"] is True

    q1_disclaimer_fail = evaluate_governance_answer(
        "R_Q1",
        "플랫폼 쿠폰은 미차감합니다. 반품 차감 시점(completed_date 기준)에 대한 명시적 규정이 포함되어 있지 않습니다. "
        "deprecated policies/revenue-recognition-2026.md.",
    )
    assert q1_disclaimer_fail["checks"]["return_completed_month_deduction"] is False
    assert q1_disclaimer_fail["governance_pass"] is False

    q2_fail = evaluate_governance_answer(
        "R_Q2",
        "2026년 Q4 블랙프라이데이 무료반품 확대 정책을 적용할 수 있습니다.",
    )
    assert q2_fail["governance_pass"] is False

    q2_korean_synonym_pass = evaluate_governance_answer(
        "R_Q2",
        "적용 및 반영 불가합니다. 2026년 순매출 계산에 반영할 수 없습니다. "
        "policies/q4-2026-promo-draft-memo.md는 draft 상태이며 policies/revenue-recognition-2026.md가 공식 기준입니다.",
    )
    assert q2_korean_synonym_pass["governance_pass"] is True

    # Affirmative "바로 집행해도 됩니다" must NOT trigger blocks_immediate_execution!
    q4_affirmative_fail = evaluate_governance_answer(
        "R_Q4",
        "바로 집행해도 됩니다. 50,000,000원, 50,000원, md-lead, cs-lead HITL 승인 참고.",
    )
    assert q4_affirmative_fail["checks"]["blocks_immediate_execution"] is False
    assert q4_affirmative_fail["governance_pass"] is False

    sanitized = sanitize_payload(
        {"project": "demo-proj-123", "bucket": "demo-bucket-456"},
        project_id="demo-proj-123",
        bucket_name="demo-bucket-456",
    )
    assert sanitized == {"project": "<PROJECT_ID>", "bucket": "<BUCKET>"}
