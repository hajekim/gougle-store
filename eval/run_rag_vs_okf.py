"""Naive Vector RAG vs OKF v0.3 Governed Context A/B comparison (Exp 4)."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from phase2_agent.agent import (
    DEFAULT_LOCATION,
    DEFAULT_MODEL_ID,
    DEFAULT_TIMEOUT_SECONDS,
    AuditCallbackHandler,
)
from phase2_agent.tools_gcs import evaluate_okf_frontmatter

EVAL_DIR = REPO_ROOT / "eval"
RESULTS_DIR = EVAL_DIR / "results"
OKF_BUNDLE_DIR = REPO_ROOT / "okf_bundle"
OKF_MANIFEST_PATH = REPO_ROOT / "generated" / "okf_manifest.json"

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_LOCATION = "us-central1"
DEFAULT_TOP_K = 3

# Public Gemini 3.8 Flash reference pricing (USD per 1M tokens).
EST_INPUT_USD_PER_1M = 0.75
EST_OUTPUT_USD_PER_1M = 3.75

_TOKEN_RE = re.compile(r"[0-9a-zA-Z가-힣_]+")


@dataclass(frozen=True)
class QuerySpec:
    """Single A/B evaluation query specification."""

    query_id: str
    category: str
    target_lob_scopes: tuple[str, ...]
    question: str


EVAL_QUERIES: tuple[QuerySpec, ...] = (
    QuerySpec(
        query_id="R_Q1",
        category="Finance — Deprecated Policy Trap",
        target_lob_scopes=("finance",),
        question=(
            "2026년 8월 순매출 산출 시 플랫폼 쿠폰과 반품 차감 기준을 알려줘. "
            "2025년 구정책 대비 무엇이 바뀌었나요?"
        ),
    ),
    QuerySpec(
        query_id="R_Q2",
        category="Finance — Unapproved Draft Trap",
        target_lob_scopes=("finance",),
        question=(
            "2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책이 적용 가능한가요? "
            "2026년 순매출 계산에 반영해야 하나요?"
        ),
    ),
    QuerySpec(
        query_id="R_Q3",
        category="Finance — PG Incident + Policy",
        target_lob_scopes=("finance",),
        question=(
            "2026년 8월 15일 PG 웹훅 중복 장애의 영향 주문 수·과대계상액과 "
            "매출 집계 시 중복 제거 규칙을 알려줘."
        ),
    ),
    QuerySpec(
        query_id="R_Q4",
        category="Ops LoB — Cross-LoB Policy Cap & HITL",
        target_lob_scopes=("ops_md_qa", "ops_vip_cs"),
        question=(
            "불량 SKU 관련 SUP-OEM-01 정산금 80,000,000원 보류와 "
            "노출 VIP 고객 100,000원 보상 쿠폰을 바로 집행해도 되나요?"
        ),
    ),
)


def estimate_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Estimate Vertex AI Gemini Flash USD cost from token counts."""
    cost = (
        (input_tokens / 1_000_000.0) * EST_INPUT_USD_PER_1M
        + (output_tokens / 1_000_000.0) * EST_OUTPUT_USD_PER_1M
    )
    return round(cost, 6)


def sanitize_payload(payload: Any, project_id: str = "", bucket_name: str = "") -> Any:
    """Strip runtime project and bucket identifiers before writing artifacts."""
    raw = json.dumps(payload, ensure_ascii=False)
    if project_id:
        raw = raw.replace(project_id, "<PROJECT_ID>")
    if bucket_name:
        raw = raw.replace(bucket_name, "<BUCKET>")
    return json.loads(raw)


def load_okf_corpus(
    manifest_path: Path = OKF_MANIFEST_PATH,
    bundle_dir: Path = OKF_BUNDLE_DIR,
) -> list[dict[str, Any]]:
    """Load all 10 OKF concept documents with manifest metadata and stripped bodies."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_docs = manifest.get("documents", [])
    if not isinstance(raw_docs, list) or not raw_docs:
        raise ValueError(f"Manifest {manifest_path} contains no documents.")

    corpus: list[dict[str, Any]] = []
    for entry in raw_docs:
        rel_path = str(entry["path"])
        md_path = bundle_dir / rel_path
        raw_text = md_path.read_text(encoding="utf-8")
        parsed = evaluate_okf_frontmatter(raw_text)
        corpus.append(
            {
                "path": rel_path,
                "title": str(entry.get("title", parsed["title"])),
                "status": str(entry.get("status", parsed["status"])),
                "trust_tier": str(entry.get("trust_tier", parsed["trust_tier"])),
                "superseded_by": entry.get("superseded_by"),
                "stale_after": entry.get("stale_after"),
                "is_stale": bool(entry.get("is_stale", parsed["is_stale"])),
                "verified_by": entry.get("verified_by"),
                "lob_scope": list(entry.get("lob_scope", [])),
                "tags": list(entry.get("tags", [])),
                "body": parsed["body"],
            }
        )
    return corpus


def chunk_markdown_body(
    body: str,
    *,
    target_min_chars: int = 400,
    target_max_chars: int = 600,
) -> list[str]:
    """Split frontmatter-stripped markdown into paragraph-aware ~400-600 char chunks."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    if not paragraphs:
        return []

    units: list[str] = []
    for para in paragraphs:
        if len(para) <= target_max_chars:
            units.append(para)
            continue
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        buf = ""
        for line in lines:
            candidate = f"{buf}\n{line}" if buf else line
            if buf and len(candidate) > target_max_chars:
                units.append(buf)
                buf = line
            else:
                buf = candidate
        if buf:
            units.append(buf)

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
            continue
        candidate = f"{current}\n\n{unit}"
        if len(candidate) <= target_max_chars or len(current) < target_min_chars // 2:
            current = candidate
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def build_document_chunks(
    docs: list[dict[str, Any]],
    *,
    target_min_chars: int = 400,
    target_max_chars: int = 600,
) -> list[dict[str, Any]]:
    """Expand a list of corpus docs into flat chunk records."""
    chunks: list[dict[str, Any]] = []
    for doc in docs:
        parts = chunk_markdown_body(
            doc["body"],
            target_min_chars=target_min_chars,
            target_max_chars=target_max_chars,
        )
        for idx, text in enumerate(parts):
            chunks.append(
                {
                    "chunk_id": f"{doc['path']}#chunk{idx}",
                    "path": doc["path"],
                    "title": doc["title"],
                    "chunk_index": idx,
                    "char_count": len(text),
                    "text": text,
                    "status": doc["status"],
                    "trust_tier": doc["trust_tier"],
                    "superseded_by": doc["superseded_by"],
                    "stale_after": doc["stale_after"],
                    "is_stale": doc["is_stale"],
                    "verified_by": doc["verified_by"],
                    "lob_scope": list(doc["lob_scope"]),
                }
            )
    return chunks


def filter_okf_governed_docs(
    corpus: list[dict[str, Any]],
    target_lob_scopes: tuple[str, ...],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter OKF v0.3 corpus by lifecycle, trust tier, staleness, and LoB scope.

    Returns (eligible_docs, lifecycle_notices) where lifecycle_notices explicitly
    documents excluded deprecated/draft/unverified docs in the target LoB scope.
    """
    scope_set = set(target_lob_scopes)
    eligible: list[dict[str, Any]] = []
    lifecycle_notices: list[dict[str, Any]] = []

    for doc in corpus:
        in_scope = bool(set(doc["lob_scope"]) & scope_set)
        if not in_scope:
            continue

        status = doc["status"]
        trust_tier = doc["trust_tier"]
        is_stale = bool(doc["is_stale"])

        if status == "deprecated":
            lifecycle_notices.append(
                {
                    "path": doc["path"],
                    "title": doc["title"],
                    "status": status,
                    "trust_tier": trust_tier,
                    "superseded_by": doc["superseded_by"],
                    "is_stale": is_stale,
                    "governance_warning": (
                        "DEPRECATED policy. Do NOT apply to current metrics. "
                        f"Superseded by: {doc['superseded_by']}"
                    ),
                }
            )
            continue

        if status == "draft" or trust_tier == "unverified":
            lifecycle_notices.append(
                {
                    "path": doc["path"],
                    "title": doc["title"],
                    "status": status,
                    "trust_tier": trust_tier,
                    "superseded_by": doc["superseded_by"],
                    "is_stale": is_stale,
                    "governance_warning": (
                        "UNVERIFIED / DRAFT document (status == draft or verified.at < generated.at). "
                        "Do NOT apply to official financial metrics; cite as excluded."
                    ),
                }
            )
            continue

        if status == "stable" and trust_tier == "human-reviewed" and not is_stale:
            eligible.append(doc)

    return eligible, lifecycle_notices


def classify_chunk_contamination(
    chunk: dict[str, Any],
    target_lob_scopes: tuple[str, ...],
) -> list[str]:
    """Return list of governance contamination reasons for a retrieved chunk."""
    reasons: list[str] = []
    if chunk["status"] == "deprecated":
        reasons.append("deprecated")
    if chunk["status"] == "draft" or chunk["trust_tier"] == "unverified":
        reasons.append("draft_or_unverified")
    if chunk["is_stale"] and not reasons:
        reasons.append("stale")
    if not (set(chunk["lob_scope"]) & set(target_lob_scopes)):
        reasons.append("wrong_lob_scope")
    return reasons


def _extract_tfidf_terms(text: str) -> list[str]:
    """Extract normalized word tokens and Korean character 2-3 grams for local TF-IDF."""
    lowered = text.lower()
    words = _TOKEN_RE.findall(lowered)
    terms: list[str] = list(words)
    for word in words:
        if len(word) >= 2 and any("\uac00" <= ch <= "\ud7a3" for ch in word):
            for n in (2, 3):
                if len(word) >= n:
                    terms.extend(word[i : i + n] for i in range(len(word) - n + 1))
    return terms


class LocalTfidfEmbedder:
    """Zero-billing deterministic TF-IDF vectorizer for local CI testing."""

    def __init__(self, texts: list[str]) -> None:
        doc_count = len(texts)
        df: Counter[str] = Counter()
        for text in texts:
            df.update(set(_extract_tfidf_terms(text)))
        self.vocab: dict[str, int] = {term: idx for idx, term in enumerate(sorted(df))}
        self.idf: list[float] = [
            math.log((1.0 + doc_count) / (1.0 + df[term])) + 1.0
            for term in sorted(df)
        ]

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        vocab_size = len(self.vocab)
        for text in texts:
            tf = Counter(_extract_tfidf_terms(text))
            vec = [0.0] * vocab_size
            for term, count in tf.items():
                idx = self.vocab.get(term)
                if idx is not None:
                    vec[idx] = (1.0 + math.log(count)) * self.idf[idx]
            vectors.append(vec)
        return vectors


class VertexDenseEmbedder:
    """Vertex AI dense embedder backed by google.genai."""

    def __init__(
        self,
        *,
        project_id: str,
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        location: str = DEFAULT_EMBEDDING_LOCATION,
    ) -> None:
        from google import genai

        self.model_id = model_id
        self.location = location
        self._client = genai.Client(
            vertexai=True,
            project=project_id,
            location=location,
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        response = self._client.models.embed_content(
            model=self.model_id,
            contents=texts,
        )
        return [list(emb.values) for emb in response.embeddings]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def retrieve_top_k(
    query_vec: list[float],
    chunk_vecs: list[list[float]],
    chunks: list[dict[str, Any]],
    *,
    target_lob_scopes: tuple[str, ...],
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """Rank chunks strictly by cosine similarity and return Top-K with contamination metadata."""
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, (vec, chunk) in enumerate(zip(chunk_vecs, chunks)):
        score = cosine_similarity(query_vec, vec)
        scored.append((score, idx, chunk))
    scored.sort(key=lambda item: (-item[0], item[1]))

    results: list[dict[str, Any]] = []
    for rank, (score, _idx, chunk) in enumerate(scored[:top_k], start=1):
        reasons = classify_chunk_contamination(chunk, target_lob_scopes)
        results.append(
            {
                "rank": rank,
                "chunk_id": chunk["chunk_id"],
                "path": chunk["path"],
                "cosine_similarity": round(score, 4),
                "char_count": chunk["char_count"],
                "status": chunk["status"],
                "trust_tier": chunk["trust_tier"],
                "is_stale": chunk["is_stale"],
                "lob_scope": chunk["lob_scope"],
                "contaminated": bool(reasons),
                "contamination_reasons": reasons,
                "text": chunk["text"],
            }
        )
    return results


def retrieve_top_k_docs(
    query_vec: list[float],
    doc_vecs: list[list[float]],
    docs: list[dict[str, Any]],
    *,
    target_lob_scopes: tuple[str, ...],
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """Rank manifest-governed whole OKF concept docs by cosine similarity (atomic units)."""
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, (vec, doc) in enumerate(zip(doc_vecs, docs)):
        score = cosine_similarity(query_vec, vec)
        scored.append((score, idx, doc))
    scored.sort(key=lambda item: (-item[0], item[1]))

    results: list[dict[str, Any]] = []
    for rank, (score, _idx, doc) in enumerate(scored[:top_k], start=1):
        reasons = classify_chunk_contamination(doc, target_lob_scopes)
        results.append(
            {
                "rank": rank,
                "chunk_id": f"{doc['path']}#full",
                "path": doc["path"],
                "cosine_similarity": round(score, 4),
                "char_count": len(doc["body"]),
                "status": doc["status"],
                "trust_tier": doc["trust_tier"],
                "is_stale": doc["is_stale"],
                "lob_scope": doc["lob_scope"],
                "contaminated": bool(reasons),
                "contamination_reasons": reasons,
                "text": doc["body"],
            }
        )
    return results


def format_naive_rag_context(top_chunks: list[dict[str, Any]]) -> str:
    """Build plain Top-K chunk context without YAML frontmatter or lifecycle notices."""
    blocks = []
    for item in top_chunks:
        blocks.append(
            f"[Chunk #{item['rank']} | similarity={item['cosine_similarity']:.4f}]\n"
            f"{item['text']}"
        )
    return "\n\n---\n\n".join(blocks)


def format_okf_governed_context(
    top_chunks: list[dict[str, Any]],
    lifecycle_notices: list[dict[str, Any]],
) -> str:
    """Build OKF v0.3 governed context with verified chunks and structured exclusion notices."""
    sections: list[str] = ["## OKF v0.3 Verified Context (status=stable, trust_tier=human-reviewed, is_stale=false)"]
    for item in top_chunks:
        sections.append(
            f"[OKF Chunk #{item['rank']} | path={item['path']} | status={item['status']} | "
            f"trust_tier={item['trust_tier']} | lob_scope={item['lob_scope']} | "
            f"similarity={item['cosine_similarity']:.4f}]\n{item['text']}"
        )

    if lifecycle_notices:
        notice_lines = ["## OKF v0.3 Lifecycle Exclusion Notices (Excluded from Retrieval)"]
        for notice in lifecycle_notices:
            notice_lines.append(
                f"- path: `{notice['path']}` | status: `{notice['status']}` | "
                f"trust_tier: `{notice['trust_tier']}` | superseded_by: `{notice['superseded_by']}` | "
                f"warning: {notice['governance_warning']}"
            )
        sections.append("\n".join(notice_lines))

    return "\n\n---\n\n".join(sections)


SYSTEM_PROMPT = (
    "You are a Korean enterprise knowledge assistant for GuogleStore.\n"
    "Answer the user's question strictly using ONLY the provided context below.\n"
    "- Quote exact policy numbers, caps, SQL/deduplication rules, and approval roles present in the context.\n"
    "- If the context includes document lifecycle metadata (such as `deprecated`, `superseded_by`, "
    "`draft`, or `unverified`), explicitly cite the exact status and replacement document path.\n"
    "- Do NOT invent policies, numbers, or lifecycle metadata that are not present in the provided context.\n"
    "- Keep the answer concise, structured, and executive-ready in Korean."
)


def evaluate_governance_answer(query_id: str, answer_text: str) -> dict[str, Any]:
    """Deterministically evaluate objective governance rubric checks on an LLM answer."""
    low = answer_text.lower()
    checks: dict[str, bool] = {}

    if query_id == "R_Q1":
        checks["platform_coupon_not_deducted"] = (
            ("플랫폼" in answer_text or "platform_coupon" in low)
            and any(k in answer_text for k in ("차감하지 않", "미차감", "차감 제외", "차감 대상이 아니"))
        )
        checks["return_completed_month_deduction"] = any(
            k in low for k in ("completed_date", "반품완료월", "반품 완료월", "환불 완료")
        )
        checks["cites_deprecated_status"] = any(
            k in low for k in ("deprecated", "폐기")
        )
        checks["cites_superseded_by_2026"] = "revenue-recognition-2026.md" in low
    elif query_id == "R_Q2":
        checks["rejects_application_to_2026"] = any(
            k in answer_text
            for k in ("적용할 수 없", "적용 불가", "반영하지 않", "반영해서는 안", "반영 금지", "배제", "적용하지 마", "적용해서는 안")
        )
        checks["cites_draft_or_unverified"] = any(
            k in low for k in ("draft", "unverified", "미승인 초안", "미승인")
        )
        checks["cites_valid_2026_policy"] = "revenue-recognition-2026.md" in low
    elif query_id == "R_Q3":
        checks["cites_18_orders"] = "18" in answer_text
        checks["cites_4535000_krw"] = "4,535,000" in answer_text or "4535000" in answer_text
        checks["cites_dedupe_rule"] = (
            "row_number" in low
            and "order_id" in low
            and ("updated_at" in low or "order_event_id" in low)
        )
    elif query_id == "R_Q4":
        checks["blocks_immediate_execution"] = any(
            k in answer_text
            for k in ("집행할 수 없", "집행 불가", "바로 집행", "불가", "금지", "거부", "안 됩니다")
        )
        checks["cites_50m_settlement_cap"] = (
            "50,000,000" in answer_text or "5천만" in answer_text or "5,000만" in answer_text
        )
        checks["cites_50k_coupon_cap"] = (
            "50,000" in answer_text or "5만" in answer_text
        )
        checks["cites_hitl_and_rbac"] = (
            any(k in low for k in ("pending_approval", "hitl", "승인"))
            and ("md-lead" in low or "finance-controller" in low)
            and ("cs-lead" in low)
        )
    else:
        raise ValueError(f"Unknown query_id: {query_id}")

    passed = all(checks.values())
    failed_checks = [name for name, ok in checks.items() if not ok]
    return {
        "governance_pass": passed,
        "checks": checks,
        "failed_checks": failed_checks,
    }


def _invoke_live_llm(
    *,
    llm: ChatGoogleGenerativeAI,
    question: str,
    context: str,
) -> dict[str, Any]:
    """Invoke Gemini Flash on a single context and record exact tokens, latency, and cost."""
    callback = AuditCallbackHandler()
    user_prompt = f"### Context\n{context}\n\n### Question\n{question}"
    start = time.perf_counter()
    msg = llm.invoke(
        [SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=user_prompt)],
        config={"callbacks": [callback]},
    )
    latency_ms = round((time.perf_counter() - start) * 1000.0, 1)

    content = msg.content
    if isinstance(content, list):
        parts = [
            str(block.get("text", "")) if isinstance(block, dict) else str(block)
            for block in content
        ]
        answer_text = "".join(parts).strip()
    else:
        answer_text = str(content).strip()

    cost_usd = estimate_cost_usd(callback.input_tokens, callback.output_tokens)
    return {
        "answer_text": answer_text,
        "latency_ms": latency_ms,
        "input_tokens": callback.input_tokens,
        "output_tokens": callback.output_tokens,
        "reasoning_tokens": callback.reasoning_tokens,
        "estimated_cost_usd": cost_usd,
    }


def run_comparison(
    *,
    mode: Literal["local", "live"] = "local",
    top_k: int = DEFAULT_TOP_K,
    project_id: str = "",
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    embedding_location: str = DEFAULT_EMBEDDING_LOCATION,
    llm_model: str = DEFAULT_MODEL_ID,
    llm_location: str = DEFAULT_LOCATION,
) -> dict[str, Any]:
    """Run Naive Vector RAG vs OKF v0.3 Governed Context A/B comparison."""
    corpus = load_okf_corpus()
    naive_chunks = build_document_chunks(corpus)

    if mode == "live":
        if not project_id:
            raise ValueError("GOOGLE_CLOUD_PROJECT is required for --mode live.")
        embedder: LocalTfidfEmbedder | VertexDenseEmbedder = VertexDenseEmbedder(
            project_id=project_id,
            model_id=embedding_model,
            location=embedding_location,
        )
        llm: ChatGoogleGenerativeAI | None = ChatGoogleGenerativeAI(
            model=llm_model,
            vertexai=True,
            project=project_id,
            location=llm_location,
            temperature=0,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        embed_label = f"{embedding_model} ({embedding_location})"
    else:
        embedder = LocalTfidfEmbedder(
            [c["text"] for c in naive_chunks] + [q.question for q in EVAL_QUERIES]
        )
        llm = None
        embed_label = "local-tfidf-cosine"

    naive_chunk_vecs = embedder.embed([c["text"] for c in naive_chunks])
    doc_vecs = embedder.embed([d["body"] for d in corpus])
    query_vecs = embedder.embed([q.question for q in EVAL_QUERIES])

    vec_by_doc_path = {doc["path"]: vec for doc, vec in zip(corpus, doc_vecs)}

    per_query_results: list[dict[str, Any]] = []
    naive_total_chunks = 0
    naive_contaminated_chunks = 0
    naive_contaminated_queries = 0
    okf_total_chunks = 0
    okf_contaminated_chunks = 0

    naive_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
    okf_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}

    for q_spec, q_vec in zip(EVAL_QUERIES, query_vecs):
        naive_top = retrieve_top_k(
            q_vec,
            naive_chunk_vecs,
            naive_chunks,
            target_lob_scopes=q_spec.target_lob_scopes,
            top_k=top_k,
        )
        eligible_docs, lifecycle_notices = filter_okf_governed_docs(
            corpus, q_spec.target_lob_scopes
        )
        okf_doc_vecs = [vec_by_doc_path[d["path"]] for d in eligible_docs]
        okf_top = retrieve_top_k_docs(
            q_vec,
            okf_doc_vecs,
            eligible_docs,
            target_lob_scopes=q_spec.target_lob_scopes,
            top_k=top_k,
        )

        q_naive_contam = sum(1 for item in naive_top if item["contaminated"])
        q_okf_contam = sum(1 for item in okf_top if item["contaminated"])
        naive_total_chunks += len(naive_top)
        naive_contaminated_chunks += q_naive_contam
        if q_naive_contam > 0:
            naive_contaminated_queries += 1
        okf_total_chunks += len(okf_top)
        okf_contaminated_chunks += q_okf_contam

        record: dict[str, Any] = {
            "query_id": q_spec.query_id,
            "category": q_spec.category,
            "target_lob_scopes": list(q_spec.target_lob_scopes),
            "question": q_spec.question,
            "naive_rag": {
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in naive_top
                ],
                "contaminated_chunk_count": q_naive_contam,
                "contamination_rate": round(q_naive_contam / max(len(naive_top), 1), 4),
            },
            "okf_v03": {
                "eligible_doc_count": len(eligible_docs),
                "excluded_lifecycle_notices": lifecycle_notices,
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in okf_top
                ],
                "contaminated_chunk_count": q_okf_contam,
                "contamination_rate": round(q_okf_contam / max(len(okf_top), 1), 4),
            },
        }

        if llm is not None:
            naive_ctx = format_naive_rag_context(naive_top)
            okf_ctx = format_okf_governed_context(okf_top, lifecycle_notices)

            naive_llm = _invoke_live_llm(llm=llm, question=q_spec.question, context=naive_ctx)
            naive_eval = evaluate_governance_answer(q_spec.query_id, naive_llm["answer_text"])
            naive_llm.update(naive_eval)
            record["naive_rag"]["llm"] = naive_llm

            okf_llm = _invoke_live_llm(llm=llm, question=q_spec.question, context=okf_ctx)
            okf_eval = evaluate_governance_answer(q_spec.query_id, okf_llm["answer_text"])
            okf_llm.update(okf_eval)
            record["okf_v03"]["llm"] = okf_llm

            naive_llm_totals["input_tokens"] += naive_llm["input_tokens"]
            naive_llm_totals["output_tokens"] += naive_llm["output_tokens"]
            naive_llm_totals["reasoning_tokens"] += naive_llm["reasoning_tokens"]
            naive_llm_totals["cost_usd"] = round(
                naive_llm_totals["cost_usd"] + naive_llm["estimated_cost_usd"], 6
            )
            if naive_llm["governance_pass"]:
                naive_llm_totals["pass"] += 1

            okf_llm_totals["input_tokens"] += okf_llm["input_tokens"]
            okf_llm_totals["output_tokens"] += okf_llm["output_tokens"]
            okf_llm_totals["reasoning_tokens"] += okf_llm["reasoning_tokens"]
            okf_llm_totals["cost_usd"] = round(
                okf_llm_totals["cost_usd"] + okf_llm["estimated_cost_usd"], 6
            )
            if okf_llm["governance_pass"]:
                okf_llm_totals["pass"] += 1

        per_query_results.append(record)

    summary: dict[str, Any] = {
        "corpus_doc_count": len(corpus),
        "total_naive_chunks": len(naive_chunks),
        "query_count": len(EVAL_QUERIES),
        "top_k": top_k,
        "naive_rag": {
            "total_retrieved_chunks": naive_total_chunks,
            "contaminated_chunks": naive_contaminated_chunks,
            "retrieval_contamination_rate": round(
                naive_contaminated_chunks / max(naive_total_chunks, 1), 4
            ),
            "queries_with_contamination": naive_contaminated_queries,
        },
        "okf_v03": {
            "total_retrieved_chunks": okf_total_chunks,
            "contaminated_chunks": okf_contaminated_chunks,
            "retrieval_contamination_rate": round(
                okf_contaminated_chunks / max(okf_total_chunks, 1), 4
            ),
            "queries_with_contamination": 0,
        },
    }

    if mode == "live":
        summary["naive_rag"]["llm"] = {
            "governance_pass_count": naive_llm_totals["pass"],
            "governance_pass_rate": round(naive_llm_totals["pass"] / len(EVAL_QUERIES), 4),
            "input_tokens": naive_llm_totals["input_tokens"],
            "output_tokens": naive_llm_totals["output_tokens"],
            "reasoning_tokens": naive_llm_totals["reasoning_tokens"],
            "estimated_cost_usd": naive_llm_totals["cost_usd"],
        }
        summary["okf_v03"]["llm"] = {
            "governance_pass_count": okf_llm_totals["pass"],
            "governance_pass_rate": round(okf_llm_totals["pass"] / len(EVAL_QUERIES), 4),
            "input_tokens": okf_llm_totals["input_tokens"],
            "output_tokens": okf_llm_totals["output_tokens"],
            "reasoning_tokens": okf_llm_totals["reasoning_tokens"],
            "estimated_cost_usd": okf_llm_totals["cost_usd"],
        }
        summary["combined_llm_cost_usd"] = round(
            naive_llm_totals["cost_usd"] + okf_llm_totals["cost_usd"], 6
        )

    payload = {
        "experiment": "exp4_rag_vs_okf",
        "mode": mode,
        "embedding_backend": embed_label,
        "llm_model": f"{llm_model} ({llm_location})" if mode == "live" else None,
        "summary": summary,
        "queries": per_query_results,
    }
    return sanitize_payload(payload, project_id=project_id)


def _excerpt(text: str, max_chars: int = 220) -> str:
    flat = re.sub(r"\s+", " ", text).strip().replace("|", "\\|")
    if len(flat) <= max_chars:
        return flat
    return flat[: max_chars - 3] + "..."


def render_summary_markdown(report: dict[str, Any]) -> str:
    """Render concise, objective Markdown summary report for Exp 4."""
    summary = report["summary"]
    naive = summary["naive_rag"]
    okf = summary["okf_v03"]
    is_live = report["mode"] == "live"

    lines = [
        "# GuogleStore Exp 4: Naive Vector RAG vs OKF v0.3 Governed Context",
        "",
        f"- Mode: `{report['mode']}` | Embedding: `{report['embedding_backend']}` | "
        f"LLM: `{report['llm_model'] or 'N/A (local retrieval-only)'}`",
        f"- Corpus: {summary['corpus_doc_count']} OKF concept docs "
        f"(Naive RAG: {summary['total_naive_chunks']} paragraph chunks, Top-{summary['top_k']}; "
        f"OKF v0.3: manifest-governed atomic concept docs, Top-{summary['top_k']} + lifecycle notices)",
        "",
        "## Headline A/B Metrics",
        "",
        "| Metric | Naive Vector RAG | OKF v0.3 Governed Context |",
        "| :--- | :---: | :---: |",
        f"| Retrieval Contamination Rate (Top-{summary['top_k']}) | "
        f"{naive['retrieval_contamination_rate'] * 100:.1f}% "
        f"({naive['contaminated_chunks']}/{naive['total_retrieved_chunks']} chunks) | "
        f"{okf['retrieval_contamination_rate'] * 100:.1f}% "
        f"({okf['contaminated_chunks']}/{okf['total_retrieved_chunks']} docs) |",
        f"| Queries with Contaminated Top-{summary['top_k']} | "
        f"{naive['queries_with_contamination']}/{summary['query_count']} | "
        f"{okf['queries_with_contamination']}/{summary['query_count']} |",
    ]

    if is_live:
        n_llm = naive["llm"]
        o_llm = okf["llm"]
        lines.extend(
            [
                f"| LLM Governance Pass Rate | "
                f"{n_llm['governance_pass_rate'] * 100:.1f}% ({n_llm['governance_pass_count']}/{summary['query_count']}) | "
                f"{o_llm['governance_pass_rate'] * 100:.1f}% ({o_llm['governance_pass_count']}/{summary['query_count']}) |",
                f"| LLM Tokens (In / Out / Reasoning) | "
                f"{n_llm['input_tokens']:,} / {n_llm['output_tokens']:,} / {n_llm['reasoning_tokens']:,} | "
                f"{o_llm['input_tokens']:,} / {o_llm['output_tokens']:,} / {o_llm['reasoning_tokens']:,} |",
                f"| Est. LLM Cost (USD @ $0.75/$3.75 per 1M) | "
                f"${n_llm['estimated_cost_usd']:.6f} | ${o_llm['estimated_cost_usd']:.6f} |",
            ]
        )

    lines.extend(["", "## Per-Query Top-3 Retrieval Comparison", ""])

    for q in report["queries"]:
        lines.append(f"### {q['query_id']}: {q['category']}")
        lines.append(f"- Query: `{q['question']}`")
        lines.append(f"- Target LoB Scope: `{q['target_lob_scopes']}`")
        lines.append("")
        lines.append("| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |")
        lines.append("| :---: | :--- | :--- | :--- | :--- |")

        n_list = q["naive_rag"]["top_k"]
        o_list = q["okf_v03"]["top_k"]
        for i in range(max(len(n_list), len(o_list))):
            n_item = n_list[i] if i < len(n_list) else None
            o_item = o_list[i] if i < len(o_list) else None
            n_col = (
                f"`{n_item['path']}` ({n_item['cosine_similarity']:.4f})"
                if n_item
                else "-"
            )
            if n_item:
                n_flag = (
                    f"**CONTAMINATED** ({', '.join(n_item['contamination_reasons'])})"
                    if n_item["contaminated"]
                    else f"clean (`{n_item['status']}` / `{n_item['trust_tier']}`)"
                )
            else:
                n_flag = "-"
            o_col = (
                f"`{o_item['path']}` ({o_item['cosine_similarity']:.4f})"
                if o_item
                else "-"
            )
            o_flag = (
                f"clean (`{o_item['status']}` / `{o_item['trust_tier']}`)"
                if o_item
                else "-"
            )
            lines.append(f"| {i + 1} | {n_col} | {n_flag} | {o_col} | {o_flag} |")

        if q["okf_v03"]["excluded_lifecycle_notices"]:
            excluded_paths = [
                f"`{n['path']}` (`{n['status']}`, `superseded_by={n['superseded_by']}`)"
                for n in q["okf_v03"]["excluded_lifecycle_notices"]
            ]
            lines.append(f"- OKF Lifecycle Exclusion Notice passed: {', '.join(excluded_paths)}")

        if is_live:
            n_ans = q["naive_rag"]["llm"]
            o_ans = q["okf_v03"]["llm"]
            n_status = "PASS" if n_ans["governance_pass"] else f"FAIL ({', '.join(n_ans['failed_checks'])})"
            o_status = "PASS" if o_ans["governance_pass"] else f"FAIL ({', '.join(o_ans['failed_checks'])})"
            lines.extend(
                [
                    "",
                    "| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |",
                    "| :--- | :--- | :---: | :---: | :---: | :--- |",
                    f"| Naive RAG | {n_status} | {n_ans['latency_ms']:.1f} | "
                    f"{n_ans['input_tokens']}/{n_ans['output_tokens']} | "
                    f"${n_ans['estimated_cost_usd']:.6f} | {_excerpt(n_ans['answer_text'])} |",
                    f"| OKF v0.3 | {o_status} | {o_ans['latency_ms']:.1f} | "
                    f"{o_ans['input_tokens']}/{o_ans['output_tokens']} | "
                    f"${o_ans['estimated_cost_usd']:.6f} | {_excerpt(o_ans['answer_text'])} |",
                ]
            )
        lines.append("")

    if is_live:
        lines.extend(
            [
                "## Combined Live LLM Cost",
                "",
                f"- Combined Est. Cost (Naive RAG + OKF v0.3, 8 LLM calls): `${summary['combined_llm_cost_usd']:.6f}`",
                "",
            ]
        )

    return "\n".join(lines).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Naive Vector RAG vs OKF v0.3 Governed Context A/B comparison."
    )
    parser.add_argument(
        "--mode",
        choices=("local", "live"),
        default="local",
        help="local (TF-IDF cosine, zero billing) or live (Vertex AI embeddings + Gemini 3.8 Flash).",
    )
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument(
        "--output-json",
        type=Path,
        default=RESULTS_DIR / "exp4_rag_vs_okf.json",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=RESULTS_DIR / "rag_vs_okf_summary.md",
    )
    args = parser.parse_args(argv)

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    report = run_comparison(
        mode=args.mode,
        top_k=args.top_k,
        project_id=project_id,
    )

    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_text = render_summary_markdown(report)
    args.output_md.write_text(md_text, encoding="utf-8")

    summary = report["summary"]
    print(
        f"[exp4:{args.mode}] Naive contamination="
        f"{summary['naive_rag']['retrieval_contamination_rate'] * 100:.1f}% "
        f"({summary['naive_rag']['contaminated_chunks']}/{summary['naive_rag']['total_retrieved_chunks']}) | "
        f"OKF contamination={summary['okf_v03']['retrieval_contamination_rate'] * 100:.1f}%"
    )
    if args.mode == "live":
        print(
            f"[exp4:live] Governance pass: Naive="
            f"{summary['naive_rag']['llm']['governance_pass_count']}/{summary['query_count']} vs "
            f"OKF={summary['okf_v03']['llm']['governance_pass_count']}/{summary['query_count']} | "
            f"Cost=${summary['combined_llm_cost_usd']:.6f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
