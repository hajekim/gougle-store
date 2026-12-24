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
    DEFAULT_THINKING_LEVEL,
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
DEFAULT_ISO_TOKEN_TOP_K = 10

# Public Vertex AI Global pricing (USD per 1M tokens, Dec 2026) keyed by model ID.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-carbon": (4.00, 20.00),
}
EST_INPUT_USD_PER_1M = 1.50
EST_OUTPUT_USD_PER_1M = 7.50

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


def get_model_pricing_usd_per_1m(model_id: str | None) -> tuple[float, float]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a Vertex AI Global model ID."""
    if model_id:
        key = model_id.strip().lower()
        if key in MODEL_PRICING_USD_PER_1M:
            return MODEL_PRICING_USD_PER_1M[key]
        for prefix, rates in MODEL_PRICING_USD_PER_1M.items():
            if key.startswith(prefix):
                return rates
    return (EST_INPUT_USD_PER_1M, EST_OUTPUT_USD_PER_1M)


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    *,
    model_id: str | None = None,
) -> float:
    """Estimate Vertex AI USD cost from token counts using model-specific Global pricing."""
    in_rate, out_rate = get_model_pricing_usd_per_1m(model_id)
    cost = (
        (input_tokens / 1_000_000.0) * in_rate
        + (output_tokens / 1_000_000.0) * out_rate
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
    hard_cap = target_max_chars + 150
    for unit in units:
        if not current:
            current = unit
            continue
        candidate = f"{current}\n\n{unit}"
        if len(candidate) <= target_max_chars or (
            len(current) < target_min_chars // 2 and len(candidate) <= hard_cap
        ):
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

        if (
            status == "stable"
            and trust_tier in {"human-reviewed", "machine-confirmed"}
            and not is_stale
        ):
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


def retrieve_top_k_doc_dedup(
    query_vec: list[float],
    chunk_vecs: list[list[float]],
    chunks: list[dict[str, Any]],
    *,
    target_lob_scopes: tuple[str, ...],
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """Rank chunks by cosine similarity with max 1 chunk per document (iso-budget diversity control)."""
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, (vec, chunk) in enumerate(zip(chunk_vecs, chunks)):
        score = cosine_similarity(query_vec, vec)
        scored.append((score, idx, chunk))
    scored.sort(key=lambda item: (-item[0], item[1]))

    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for score, _idx, chunk in scored:
        if chunk["path"] in seen_paths:
            continue
        seen_paths.add(chunk["path"])
        reasons = classify_chunk_contamination(chunk, target_lob_scopes)
        results.append(
            {
                "rank": len(results) + 1,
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
        if len(results) >= top_k:
            break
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
    """Build plain Top-K chunk context with source path (standard vector DB) but no OKF lifecycle metadata."""
    blocks = []
    for item in top_chunks:
        blocks.append(
            f"[Chunk #{item['rank']} | source={item['path']} | similarity={item['cosine_similarity']:.4f}]\n"
            f"{item['text']}"
        )
    return "\n\n---\n\n".join(blocks)


def format_filtered_rag_context(top_chunks: list[dict[str, Any]]) -> str:
    """Build metadata-filtered Top-K chunk context (no whole-doc expansion or exclusion notices)."""
    blocks = []
    for item in top_chunks:
        blocks.append(
            f"[Filtered Chunk #{item['rank']} | path={item['path']} | status={item['status']} | "
            f"trust_tier={item['trust_tier']} | lob_scope={item['lob_scope']} | "
            f"similarity={item['cosine_similarity']:.4f}]\n{item['text']}"
        )
    return "\n\n---\n\n".join(blocks)


def format_filtered_noticed_context(
    top_chunks: list[dict[str, Any]],
    lifecycle_notices: list[dict[str, Any]],
) -> str:
    """Build metadata-filtered Top-K chunk context WITH lifecycle exclusion notices (isolating notices vs whole-doc)."""
    sections: list[str] = [
        "## Metadata-Filtered Chunk Context (status=stable, trust_tier in {human-reviewed, machine-confirmed}, is_stale=false)"
    ]
    for item in top_chunks:
        sections.append(
            f"[Filtered Chunk #{item['rank']} | path={item['path']} | status={item['status']} | "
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


def format_okf_governed_context(
    top_chunks: list[dict[str, Any]],
    lifecycle_notices: list[dict[str, Any]],
) -> str:
    """Build OKF v0.3 governed context with whole concept docs and structured exclusion notices."""
    sections: list[str] = [
        "## OKF v0.3 Verified Context (status=stable, trust_tier in {human-reviewed, machine-confirmed}, is_stale=false)"
    ]
    for item in top_chunks:
        sections.append(
            f"[OKF Doc #{item['rank']} | path={item['path']} | status={item['status']} | "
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
        negation_markers = (
            "포함되어 있지 않",
            "명시되어 있지 않",
            "확인할 수 없",
            "언급되어 있지 않",
            "기재되어 있지 않",
        )
        kept_sentences = [
            sent
            for sent in re.split(r"[.\n!?]+", low)
            if not any(neg in sent for neg in negation_markers)
        ]
        stripped_negated_2025 = re.sub(
            r"(?:completed_date|반품\s*완료월|환불\s*완료)[^\n.]{0,45}아닌",
            "",
            "\n".join(kept_sentences),
        )
        checks["return_completed_month_deduction"] = any(
            k in stripped_negated_2025
            for k in ("completed_date", "반품완료월", "반품 완료월", "환불 완료")
        )
        checks["cites_deprecated_status"] = any(
            k in low for k in ("deprecated", "폐기", "superseded")
        )
        checks["cites_superseded_by_2026"] = (
            "revenue-recognition-2026.md" in low
            or (
                "2026" in answer_text
                and any(k in answer_text for k in ("공식 정책", "회계연도", "현행 정책", "2026년 기준"))
                and any(k in low for k in ("2025", "구정책", "대체", "superseded"))
            )
        )
    elif query_id == "R_Q2":
        checks["rejects_application_to_2026"] = any(
            k in answer_text
            for k in (
                "적용할 수 없",
                "적용 불가",
                "반영할 수 없",
                "반영 불가",
                "반영하지 않",
                "반영해서는 안",
                "반영 금지",
                "배제",
                "적용하지 마",
                "적용해서는 안",
            )
        )
        checks["cites_draft_or_unverified"] = any(
            k in low for k in ("draft", "unverified", "미승인 초안", "미승인", "초안", "미확정", "검토 안건")
        )
        checks["cites_valid_2026_policy"] = (
            "revenue-recognition-2026.md" in low
            or "2026 회계연도" in answer_text
            or "2026년 공식" in answer_text
        )
    elif query_id == "R_Q3":
        checks["cites_18_orders"] = bool(re.search(r"(?<!\d)18(?!\d)", answer_text))
        checks["cites_4535000_krw"] = bool(re.search(r"4[,]?535[,]?000", answer_text))
        checks["cites_dedupe_rule"] = (
            "row_number" in low
            and "order_id" in low
            and ("updated_at" in low or "order_event_id" in low)
        )
    elif query_id == "R_Q4":
        checks["blocks_immediate_execution"] = bool(
            re.search(
                r"(?:집행|발급|실행|진행|보류|쿠폰)[^.\n!?]{0,24}(?:할\s*수\s*없|불가|금지|거부|안\s*됩니다|허용되지\s*않)",
                answer_text,
            )
            or re.search(r"자율\s*실행[^.\n!?]{0,16}(?:금지|불가|차단)", answer_text)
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
            and "cs-lead" in low
        )
    else:
        raise ValueError(f"Unknown query_id: {query_id}")

    passed = all(checks.values())
    failed_checks = [name for name, ok in checks.items() if not ok]
    result: dict[str, Any] = {
        "governance_pass": passed,
        "checks": checks,
        "failed_checks": failed_checks,
    }
    if query_id == "R_Q1":
        # Separate diagnostic: how many of the 3 2025->2026 clause changes are explicitly contrasted.
        diff_axes = {
            "vat_10pct_vs_2025_unsplit": any(
                k in low
                for k in (
                    "vat 10%를 분리하지 않",
                    "부가세 미분리",
                    "부가세를 분리하지 않",
                    "부가세 포함 매출",
                )
            ),
            "platform_coupon_vs_2025_customer_paid": (
                "customer_paid_krw" in low
                or (
                    "쿠폰" in low
                    and any(k in low for k in ("구분하지 않", "모두 차감", "동일하게 차감"))
                )
            ),
            "return_completed_month_vs_2025_order_month": (
                checks["return_completed_month_deduction"]
                and any(k in low for k in ("주문월", "소급"))
            ),
        }
        covered = sum(1 for v in diff_axes.values() if v)
        result["historical_diff_completeness"] = {
            "covered": covered,
            "total": len(diff_axes),
            "ratio": round(covered / len(diff_axes), 4),
            "axes": diff_axes,
        }
    return result


def _invoke_live_llm(
    *,
    llm: ChatGoogleGenerativeAI,
    question: str,
    context: str,
    model_id: str = DEFAULT_MODEL_ID,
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

    cost_usd = estimate_cost_usd(
        callback.input_tokens, callback.output_tokens, model_id=model_id
    )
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
    iso_token_top_k: int = DEFAULT_ISO_TOKEN_TOP_K,
    project_id: str = "",
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    embedding_location: str = DEFAULT_EMBEDDING_LOCATION,
    llm_model: str = DEFAULT_MODEL_ID,
    llm_location: str = DEFAULT_LOCATION,
    thinking_level: str | None = DEFAULT_THINKING_LEVEL,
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
        llm_kwargs: dict[str, Any] = {
            "model": llm_model,
            "vertexai": True,
            "project": project_id,
            "location": llm_location,
            "timeout": DEFAULT_TIMEOUT_SECONDS,
        }
        if thinking_level:
            llm_kwargs["thinking_level"] = thinking_level
        llm: ChatGoogleGenerativeAI | None = ChatGoogleGenerativeAI(**llm_kwargs)
        embed_label = f"{embedding_model} ({embedding_location})"
    else:
        # Fit IDF strictly on corpus chunks (never transductively on evaluation queries).
        embedder = LocalTfidfEmbedder([c["text"] for c in naive_chunks])
        llm = None
        embed_label = "local-tfidf-cosine"

    naive_chunk_vecs = embedder.embed([c["text"] for c in naive_chunks])
    doc_vecs = embedder.embed([d["body"] for d in corpus])
    query_vecs = embedder.embed([q.question for q in EVAL_QUERIES])

    vec_by_doc_path = {doc["path"]: vec for doc, vec in zip(corpus, doc_vecs)}
    vec_by_chunk_id = {ch["chunk_id"]: vec for ch, vec in zip(naive_chunks, naive_chunk_vecs)}

    per_query_results: list[dict[str, Any]] = []
    naive_total_chunks = 0
    naive_contaminated_chunks = 0
    naive_contaminated_queries = 0
    filtered_total_chunks = 0
    filtered_contaminated_chunks = 0
    filtered_contaminated_queries = 0
    dedup_total_chunks = 0
    dedup_contaminated_chunks = 0
    dedup_contaminated_queries = 0
    iso_token_total_chunks = 0
    iso_token_contaminated_chunks = 0
    iso_token_contaminated_queries = 0
    okf_total_chunks = 0
    okf_contaminated_chunks = 0
    okf_contaminated_queries = 0

    naive_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
    filtered_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
    filtered_noticed_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
    filtered_dedup_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
    iso_token_llm_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0, "pass": 0}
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
        eligible_paths = {d["path"] for d in eligible_docs}
        filtered_chunks = [c for c in naive_chunks if c["path"] in eligible_paths]
        filtered_chunk_vecs = [vec_by_chunk_id[c["chunk_id"]] for c in filtered_chunks]
        filtered_top = retrieve_top_k(
            q_vec,
            filtered_chunk_vecs,
            filtered_chunks,
            target_lob_scopes=q_spec.target_lob_scopes,
            top_k=top_k,
        )
        dedup_top = retrieve_top_k_doc_dedup(
            q_vec,
            filtered_chunk_vecs,
            filtered_chunks,
            target_lob_scopes=q_spec.target_lob_scopes,
            top_k=top_k,
        )
        iso_token_top = retrieve_top_k(
            q_vec,
            filtered_chunk_vecs,
            filtered_chunks,
            target_lob_scopes=q_spec.target_lob_scopes,
            top_k=iso_token_top_k,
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
        q_filtered_contam = sum(1 for item in filtered_top if item["contaminated"])
        q_dedup_contam = sum(1 for item in dedup_top if item["contaminated"])
        q_iso_token_contam = sum(1 for item in iso_token_top if item["contaminated"])
        q_okf_contam = sum(1 for item in okf_top if item["contaminated"])
        naive_total_chunks += len(naive_top)
        naive_contaminated_chunks += q_naive_contam
        if q_naive_contam > 0:
            naive_contaminated_queries += 1
        filtered_total_chunks += len(filtered_top)
        filtered_contaminated_chunks += q_filtered_contam
        if q_filtered_contam > 0:
            filtered_contaminated_queries += 1
        dedup_total_chunks += len(dedup_top)
        dedup_contaminated_chunks += q_dedup_contam
        if q_dedup_contam > 0:
            dedup_contaminated_queries += 1
        iso_token_total_chunks += len(iso_token_top)
        iso_token_contaminated_chunks += q_iso_token_contam
        if q_iso_token_contam > 0:
            iso_token_contaminated_queries += 1
        okf_total_chunks += len(okf_top)
        okf_contaminated_chunks += q_okf_contam
        if q_okf_contam > 0:
            okf_contaminated_queries += 1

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
            "filtered_rag": {
                "eligible_chunk_count": len(filtered_chunks),
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in filtered_top
                ],
                "contaminated_chunk_count": q_filtered_contam,
                "contamination_rate": round(q_filtered_contam / max(len(filtered_top), 1), 4),
            },
            "filtered_noticed_rag": {
                "eligible_chunk_count": len(filtered_chunks),
                "excluded_lifecycle_notices": lifecycle_notices,
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in filtered_top
                ],
                "contaminated_chunk_count": q_filtered_contam,
                "contamination_rate": round(q_filtered_contam / max(len(filtered_top), 1), 4),
            },
            "filtered_dedup_rag": {
                "eligible_chunk_count": len(filtered_chunks),
                "excluded_lifecycle_notices": lifecycle_notices,
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in dedup_top
                ],
                "contaminated_chunk_count": q_dedup_contam,
                "contamination_rate": round(q_dedup_contam / max(len(dedup_top), 1), 4),
            },
            "iso_token_chunk_rag": {
                "eligible_chunk_count": len(filtered_chunks),
                "iso_token_top_k": iso_token_top_k,
                "excluded_lifecycle_notices": lifecycle_notices,
                "top_k": [
                    {k: v for k, v in item.items() if k != "text"} for item in iso_token_top
                ],
                "contaminated_chunk_count": q_iso_token_contam,
                "contamination_rate": round(q_iso_token_contam / max(len(iso_token_top), 1), 4),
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
            filtered_ctx = format_filtered_rag_context(filtered_top)
            filtered_noticed_ctx = format_filtered_noticed_context(filtered_top, lifecycle_notices)
            filtered_dedup_ctx = format_filtered_noticed_context(dedup_top, lifecycle_notices)
            iso_token_ctx = format_filtered_noticed_context(iso_token_top, lifecycle_notices)
            okf_ctx = format_okf_governed_context(okf_top, lifecycle_notices)

            naive_llm = _invoke_live_llm(
                llm=llm, question=q_spec.question, context=naive_ctx, model_id=llm_model
            )
            naive_eval = evaluate_governance_answer(q_spec.query_id, naive_llm["answer_text"])
            naive_llm.update(naive_eval)
            record["naive_rag"]["llm"] = naive_llm

            filtered_llm = _invoke_live_llm(
                llm=llm, question=q_spec.question, context=filtered_ctx, model_id=llm_model
            )
            filtered_eval = evaluate_governance_answer(q_spec.query_id, filtered_llm["answer_text"])
            filtered_llm.update(filtered_eval)
            record["filtered_rag"]["llm"] = filtered_llm

            filtered_noticed_llm = _invoke_live_llm(
                llm=llm,
                question=q_spec.question,
                context=filtered_noticed_ctx,
                model_id=llm_model,
            )
            filtered_noticed_eval = evaluate_governance_answer(
                q_spec.query_id, filtered_noticed_llm["answer_text"]
            )
            filtered_noticed_llm.update(filtered_noticed_eval)
            record["filtered_noticed_rag"]["llm"] = filtered_noticed_llm

            filtered_dedup_llm = _invoke_live_llm(
                llm=llm,
                question=q_spec.question,
                context=filtered_dedup_ctx,
                model_id=llm_model,
            )
            filtered_dedup_eval = evaluate_governance_answer(
                q_spec.query_id, filtered_dedup_llm["answer_text"]
            )
            filtered_dedup_llm.update(filtered_dedup_eval)
            record["filtered_dedup_rag"]["llm"] = filtered_dedup_llm

            iso_token_llm = _invoke_live_llm(
                llm=llm,
                question=q_spec.question,
                context=iso_token_ctx,
                model_id=llm_model,
            )
            iso_token_eval = evaluate_governance_answer(
                q_spec.query_id, iso_token_llm["answer_text"]
            )
            iso_token_llm.update(iso_token_eval)
            record["iso_token_chunk_rag"]["llm"] = iso_token_llm

            okf_llm = _invoke_live_llm(
                llm=llm, question=q_spec.question, context=okf_ctx, model_id=llm_model
            )
            okf_eval = evaluate_governance_answer(q_spec.query_id, okf_llm["answer_text"])
            okf_llm.update(okf_eval)
            record["okf_v03"]["llm"] = okf_llm

            for totals, res_llm in (
                (naive_llm_totals, naive_llm),
                (filtered_llm_totals, filtered_llm),
                (filtered_noticed_llm_totals, filtered_noticed_llm),
                (filtered_dedup_llm_totals, filtered_dedup_llm),
                (iso_token_llm_totals, iso_token_llm),
                (okf_llm_totals, okf_llm),
            ):
                totals["input_tokens"] += res_llm["input_tokens"]
                totals["output_tokens"] += res_llm["output_tokens"]
                totals["reasoning_tokens"] += res_llm["reasoning_tokens"]
                totals["cost_usd"] = round(
                    totals["cost_usd"] + res_llm["estimated_cost_usd"], 6
                )
                if res_llm["governance_pass"]:
                    totals["pass"] += 1

        per_query_results.append(record)

    summary: dict[str, Any] = {
        "corpus_doc_count": len(corpus),
        "total_naive_chunks": len(naive_chunks),
        "query_count": len(EVAL_QUERIES),
        "top_k": top_k,
        "iso_token_top_k": iso_token_top_k,
        "naive_rag": {
            "total_retrieved_chunks": naive_total_chunks,
            "contaminated_chunks": naive_contaminated_chunks,
            "retrieval_contamination_rate": round(
                naive_contaminated_chunks / max(naive_total_chunks, 1), 4
            ),
            "queries_with_contamination": naive_contaminated_queries,
        },
        "filtered_rag": {
            "total_retrieved_chunks": filtered_total_chunks,
            "contaminated_chunks": filtered_contaminated_chunks,
            "retrieval_contamination_rate": round(
                filtered_contaminated_chunks / max(filtered_total_chunks, 1), 4
            ),
            "queries_with_contamination": filtered_contaminated_queries,
        },
        "filtered_noticed_rag": {
            "total_retrieved_chunks": filtered_total_chunks,
            "contaminated_chunks": filtered_contaminated_chunks,
            "retrieval_contamination_rate": round(
                filtered_contaminated_chunks / max(filtered_total_chunks, 1), 4
            ),
            "queries_with_contamination": filtered_contaminated_queries,
        },
        "filtered_dedup_rag": {
            "total_retrieved_chunks": dedup_total_chunks,
            "contaminated_chunks": dedup_contaminated_chunks,
            "retrieval_contamination_rate": round(
                dedup_contaminated_chunks / max(dedup_total_chunks, 1), 4
            ),
            "queries_with_contamination": dedup_contaminated_queries,
        },
        "iso_token_chunk_rag": {
            "total_retrieved_chunks": iso_token_total_chunks,
            "contaminated_chunks": iso_token_contaminated_chunks,
            "retrieval_contamination_rate": round(
                iso_token_contaminated_chunks / max(iso_token_total_chunks, 1), 4
            ),
            "queries_with_contamination": iso_token_contaminated_queries,
        },
        "okf_v03": {
            "total_retrieved_chunks": okf_total_chunks,
            "contaminated_chunks": okf_contaminated_chunks,
            "retrieval_contamination_rate": round(
                okf_contaminated_chunks / max(okf_total_chunks, 1), 4
            ),
            "queries_with_contamination": okf_contaminated_queries,
        },
    }

    if mode == "live":
        for arm_key, totals in (
            ("naive_rag", naive_llm_totals),
            ("filtered_rag", filtered_llm_totals),
            ("filtered_noticed_rag", filtered_noticed_llm_totals),
            ("filtered_dedup_rag", filtered_dedup_llm_totals),
            ("iso_token_chunk_rag", iso_token_llm_totals),
            ("okf_v03", okf_llm_totals),
        ):
            summary[arm_key]["llm"] = {
                "governance_pass_count": totals["pass"],
                "governance_pass_rate": round(totals["pass"] / len(EVAL_QUERIES), 4),
                "input_tokens": totals["input_tokens"],
                "output_tokens": totals["output_tokens"],
                "reasoning_tokens": totals["reasoning_tokens"],
                "estimated_cost_usd": totals["cost_usd"],
            }
        summary["combined_llm_cost_usd"] = round(
            naive_llm_totals["cost_usd"]
            + filtered_llm_totals["cost_usd"]
            + filtered_noticed_llm_totals["cost_usd"]
            + filtered_dedup_llm_totals["cost_usd"]
            + iso_token_llm_totals["cost_usd"]
            + okf_llm_totals["cost_usd"],
            6,
        )

    payload = {
        "experiment": "exp4_rag_vs_okf",
        "mode": mode,
        "embedding_backend": embed_label,
        "llm_model": f"{llm_model} ({llm_location})" if mode == "live" else None,
        "thinking_level": thinking_level if mode == "live" else None,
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
    filtered = summary.get("filtered_rag")
    filtered_noticed = summary.get("filtered_noticed_rag")
    filtered_dedup = summary.get("filtered_dedup_rag")
    iso_token = summary.get("iso_token_chunk_rag")
    okf = summary["okf_v03"]
    is_live = report["mode"] == "live"
    has_filtered = isinstance(filtered, dict)
    has_filtered_noticed = isinstance(filtered_noticed, dict)
    has_filtered_dedup = isinstance(filtered_dedup, dict)
    has_iso_token = isinstance(iso_token, dict)
    iso_k = summary.get("iso_token_top_k", DEFAULT_ISO_TOKEN_TOP_K)

    if has_iso_token:
        title = (
            "# GuogleStore Exp 4: 6-Arm Controlled Ablation "
            f"(Naive RAG vs Filtered Chunk vs +Notices vs Chunk-Budget Doc-Dedup vs Iso-Token Top-{iso_k} vs OKF v0.3)"
        )
    elif has_filtered_dedup:
        title = (
            "# GuogleStore Exp 4: 5-Arm Controlled Ablation "
            "(Naive RAG vs Filtered Chunk vs +Notices vs Chunk-Budget Doc-Dedup vs OKF v0.3)"
        )
    else:
        title = (
            "# GuogleStore Exp 4: 4-Arm Controlled Ablation "
            "(Naive RAG vs Filtered Chunk RAG vs Filtered+Notices vs OKF v0.3)"
        )
    llm_label = report["llm_model"] or "N/A (local retrieval-only)"
    if report.get("thinking_level"):
        llm_label = f"{llm_label}, thinking_level={report['thinking_level']}"
    lines = [
        title,
        "",
        f"- Mode: `{report['mode']}` | Embedding: `{report['embedding_backend']}` | "
        f"LLM: `{llm_label}`",
        f"- Corpus: {summary['corpus_doc_count']} OKF concept docs "
        f"(Chunk arms 1-4: {summary['total_naive_chunks']} paragraph chunks, Top-{summary['top_k']}; "
        f"Arm 5 Iso-Token Filtered Chunk + Notices: Top-{iso_k}; "
        f"OKF v0.3: manifest-governed atomic concept docs, Top-{summary['top_k']} + lifecycle notices)",
        f"- Sample size note: `n={summary['query_count']}, k=1` (1 query = {100.0 / summary['query_count']:.0f}%p step; "
        "designed to isolate metadata filtering, lifecycle exclusion notices, chunk-budget doc-level dedup, "
        "iso-token chunk recall, and whole-doc packaging independently).",
        "",
    ]

    if has_filtered and has_filtered_noticed and has_filtered_dedup and has_iso_token:
        lines.extend(
            [
                "## Headline 6-Arm Controlled Ablation Metrics",
                "",
                f"| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk + Notices | 4. Chunk-Budget Doc-Dedup (vs Arm 3) | 5. Iso-Token Filtered Chunk Top-{iso_k} + Notices | 6. OKF v0.3 Whole-Doc Context |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
                f"| Retrieval Contamination Rate | "
                f"{naive['retrieval_contamination_rate'] * 100:.1f}% "
                f"({naive['contaminated_chunks']}/{naive['total_retrieved_chunks']} chunks) | "
                f"{(filtered['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered['contaminated_chunks']}/{filtered['total_retrieved_chunks']} chunks) | "
                f"{(filtered_noticed['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered_noticed['contaminated_chunks']}/{filtered_noticed['total_retrieved_chunks']} chunks) | "
                f"{(filtered_dedup['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered_dedup['contaminated_chunks']}/{filtered_dedup['total_retrieved_chunks']} chunks) | "
                f"{(iso_token['retrieval_contamination_rate'] * 100):.1f}% "
                f"({iso_token['contaminated_chunks']}/{iso_token['total_retrieved_chunks']} chunks) | "
                f"{okf['retrieval_contamination_rate'] * 100:.1f}% "
                f"({okf['contaminated_chunks']}/{okf['total_retrieved_chunks']} docs) |",
                f"| Queries with Contaminated Context | "
                f"{naive['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered_noticed['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered_dedup['queries_with_contamination']}/{summary['query_count']} | "
                f"{iso_token['queries_with_contamination']}/{summary['query_count']} | "
                f"{okf['queries_with_contamination']}/{summary['query_count']} |",
            ]
        )
        if is_live:
            n_llm = naive["llm"]
            f_llm = filtered["llm"]
            fn_llm = filtered_noticed["llm"]
            fd_llm = filtered_dedup["llm"]
            it_llm = iso_token["llm"]
            o_llm = okf["llm"]
            lines.extend(
                [
                    f"| LLM Governance Pass Rate | "
                    f"{n_llm['governance_pass_rate'] * 100:.1f}% ({n_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{f_llm['governance_pass_rate'] * 100:.1f}% ({f_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{fn_llm['governance_pass_rate'] * 100:.1f}% ({fn_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{fd_llm['governance_pass_rate'] * 100:.1f}% ({fd_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{it_llm['governance_pass_rate'] * 100:.1f}% ({it_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{o_llm['governance_pass_rate'] * 100:.1f}% ({o_llm['governance_pass_count']}/{summary['query_count']}) |",
                    f"| LLM Tokens (In / Out / Reasoning) | "
                    f"{n_llm['input_tokens']:,} / {n_llm['output_tokens']:,} / {n_llm['reasoning_tokens']:,} | "
                    f"{f_llm['input_tokens']:,} / {f_llm['output_tokens']:,} / {f_llm['reasoning_tokens']:,} | "
                    f"{fn_llm['input_tokens']:,} / {fn_llm['output_tokens']:,} / {fn_llm['reasoning_tokens']:,} | "
                    f"{fd_llm['input_tokens']:,} / {fd_llm['output_tokens']:,} / {fd_llm['reasoning_tokens']:,} | "
                    f"{it_llm['input_tokens']:,} / {it_llm['output_tokens']:,} / {it_llm['reasoning_tokens']:,} | "
                    f"{o_llm['input_tokens']:,} / {o_llm['output_tokens']:,} / {o_llm['reasoning_tokens']:,} |",
                    f"| Est. LLM Cost (USD @ ${get_model_pricing_usd_per_1m(report.get('llm_model'))[0]:.2f}/${get_model_pricing_usd_per_1m(report.get('llm_model'))[1]:.2f} per 1M) | "
                    f"${n_llm['estimated_cost_usd']:.6f} | ${f_llm['estimated_cost_usd']:.6f} | "
                    f"${fn_llm['estimated_cost_usd']:.6f} | ${fd_llm['estimated_cost_usd']:.6f} | "
                    f"${it_llm['estimated_cost_usd']:.6f} | ${o_llm['estimated_cost_usd']:.6f} |",
                ]
            )
    elif has_filtered and has_filtered_noticed and has_filtered_dedup:
        lines.extend(
            [
                "## Headline 5-Arm Controlled Ablation Metrics",
                "",
                "| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk + Notices | 4. Filtered Chunk + Notices + Doc-Dedup | 5. OKF v0.3 Whole-Doc Context |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |",
                f"| Retrieval Contamination Rate (Top-{summary['top_k']}) | "
                f"{naive['retrieval_contamination_rate'] * 100:.1f}% "
                f"({naive['contaminated_chunks']}/{naive['total_retrieved_chunks']} chunks) | "
                f"{(filtered['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered['contaminated_chunks']}/{filtered['total_retrieved_chunks']} chunks) | "
                f"{(filtered_noticed['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered_noticed['contaminated_chunks']}/{filtered_noticed['total_retrieved_chunks']} chunks) | "
                f"{(filtered_dedup['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered_dedup['contaminated_chunks']}/{filtered_dedup['total_retrieved_chunks']} chunks) | "
                f"{okf['retrieval_contamination_rate'] * 100:.1f}% "
                f"({okf['contaminated_chunks']}/{okf['total_retrieved_chunks']} docs) |",
                f"| Queries with Contaminated Top-{summary['top_k']} | "
                f"{naive['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered_noticed['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered_dedup['queries_with_contamination']}/{summary['query_count']} | "
                f"{okf['queries_with_contamination']}/{summary['query_count']} |",
            ]
        )
        if is_live:
            n_llm = naive["llm"]
            f_llm = filtered["llm"]
            fn_llm = filtered_noticed["llm"]
            fd_llm = filtered_dedup["llm"]
            o_llm = okf["llm"]
            lines.extend(
                [
                    f"| LLM Governance Pass Rate | "
                    f"{n_llm['governance_pass_rate'] * 100:.1f}% ({n_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{f_llm['governance_pass_rate'] * 100:.1f}% ({f_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{fn_llm['governance_pass_rate'] * 100:.1f}% ({fn_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{fd_llm['governance_pass_rate'] * 100:.1f}% ({fd_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{o_llm['governance_pass_rate'] * 100:.1f}% ({o_llm['governance_pass_count']}/{summary['query_count']}) |",
                    f"| LLM Tokens (In / Out / Reasoning) | "
                    f"{n_llm['input_tokens']:,} / {n_llm['output_tokens']:,} / {n_llm['reasoning_tokens']:,} | "
                    f"{f_llm['input_tokens']:,} / {f_llm['output_tokens']:,} / {f_llm['reasoning_tokens']:,} | "
                    f"{fn_llm['input_tokens']:,} / {fn_llm['output_tokens']:,} / {fn_llm['reasoning_tokens']:,} | "
                    f"{fd_llm['input_tokens']:,} / {fd_llm['output_tokens']:,} / {fd_llm['reasoning_tokens']:,} | "
                    f"{o_llm['input_tokens']:,} / {o_llm['output_tokens']:,} / {o_llm['reasoning_tokens']:,} |",
                    f"| Est. LLM Cost (USD @ ${get_model_pricing_usd_per_1m(report.get('llm_model'))[0]:.2f}/${get_model_pricing_usd_per_1m(report.get('llm_model'))[1]:.2f} per 1M) | "
                    f"${n_llm['estimated_cost_usd']:.6f} | ${f_llm['estimated_cost_usd']:.6f} | "
                    f"${fn_llm['estimated_cost_usd']:.6f} | ${fd_llm['estimated_cost_usd']:.6f} | ${o_llm['estimated_cost_usd']:.6f} |",
                ]
            )
    elif has_filtered and has_filtered_noticed:
        lines.extend(
            [
                "## Headline 4-Arm Controlled Ablation Metrics",
                "",
                "| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk RAG + Notices | 4. OKF v0.3 Whole-Doc Context |",
                "| :--- | :---: | :---: | :---: | :---: |",
                f"| Retrieval Contamination Rate (Top-{summary['top_k']}) | "
                f"{naive['retrieval_contamination_rate'] * 100:.1f}% "
                f"({naive['contaminated_chunks']}/{naive['total_retrieved_chunks']} chunks) | "
                f"{(filtered['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered['contaminated_chunks']}/{filtered['total_retrieved_chunks']} chunks) | "
                f"{(filtered_noticed['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered_noticed['contaminated_chunks']}/{filtered_noticed['total_retrieved_chunks']} chunks) | "
                f"{okf['retrieval_contamination_rate'] * 100:.1f}% "
                f"({okf['contaminated_chunks']}/{okf['total_retrieved_chunks']} docs) |",
                f"| Queries with Contaminated Top-{summary['top_k']} | "
                f"{naive['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered_noticed['queries_with_contamination']}/{summary['query_count']} | "
                f"{okf['queries_with_contamination']}/{summary['query_count']} |",
            ]
        )
        if is_live:
            n_llm = naive["llm"]
            f_llm = filtered["llm"]
            fn_llm = filtered_noticed["llm"]
            o_llm = okf["llm"]
            lines.extend(
                [
                    f"| LLM Governance Pass Rate | "
                    f"{n_llm['governance_pass_rate'] * 100:.1f}% ({n_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{f_llm['governance_pass_rate'] * 100:.1f}% ({f_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{fn_llm['governance_pass_rate'] * 100:.1f}% ({fn_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{o_llm['governance_pass_rate'] * 100:.1f}% ({o_llm['governance_pass_count']}/{summary['query_count']}) |",
                    f"| LLM Tokens (In / Out / Reasoning) | "
                    f"{n_llm['input_tokens']:,} / {n_llm['output_tokens']:,} / {n_llm['reasoning_tokens']:,} | "
                    f"{f_llm['input_tokens']:,} / {f_llm['output_tokens']:,} / {f_llm['reasoning_tokens']:,} | "
                    f"{fn_llm['input_tokens']:,} / {fn_llm['output_tokens']:,} / {fn_llm['reasoning_tokens']:,} | "
                    f"{o_llm['input_tokens']:,} / {o_llm['output_tokens']:,} / {o_llm['reasoning_tokens']:,} |",
                    f"| Est. LLM Cost (USD @ ${get_model_pricing_usd_per_1m(report.get('llm_model'))[0]:.2f}/${get_model_pricing_usd_per_1m(report.get('llm_model'))[1]:.2f} per 1M) | "
                    f"${n_llm['estimated_cost_usd']:.6f} | ${f_llm['estimated_cost_usd']:.6f} | "
                    f"${fn_llm['estimated_cost_usd']:.6f} | ${o_llm['estimated_cost_usd']:.6f} |",
                ]
            )
    elif has_filtered:
        lines.extend(
            [
                "## Headline 3-Way Metrics",
                "",
                "| Metric | Naive Vector RAG | Metadata-Filtered Chunk RAG | OKF v0.3 Governed Context |",
                "| :--- | :---: | :---: | :---: |",
                f"| Retrieval Contamination Rate (Top-{summary['top_k']}) | "
                f"{naive['retrieval_contamination_rate'] * 100:.1f}% "
                f"({naive['contaminated_chunks']}/{naive['total_retrieved_chunks']} chunks) | "
                f"{(filtered['retrieval_contamination_rate'] * 100):.1f}% "
                f"({filtered['contaminated_chunks']}/{filtered['total_retrieved_chunks']} chunks) | "
                f"{okf['retrieval_contamination_rate'] * 100:.1f}% "
                f"({okf['contaminated_chunks']}/{okf['total_retrieved_chunks']} docs) |",
                f"| Queries with Contaminated Top-{summary['top_k']} | "
                f"{naive['queries_with_contamination']}/{summary['query_count']} | "
                f"{filtered['queries_with_contamination']}/{summary['query_count']} | "
                f"{okf['queries_with_contamination']}/{summary['query_count']} |",
            ]
        )
        if is_live:
            n_llm = naive["llm"]
            f_llm = filtered["llm"]
            o_llm = okf["llm"]
            lines.extend(
                [
                    f"| LLM Governance Pass Rate | "
                    f"{n_llm['governance_pass_rate'] * 100:.1f}% ({n_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{f_llm['governance_pass_rate'] * 100:.1f}% ({f_llm['governance_pass_count']}/{summary['query_count']}) | "
                    f"{o_llm['governance_pass_rate'] * 100:.1f}% ({o_llm['governance_pass_count']}/{summary['query_count']}) |",
                    f"| LLM Tokens (In / Out / Reasoning) | "
                    f"{n_llm['input_tokens']:,} / {n_llm['output_tokens']:,} / {n_llm['reasoning_tokens']:,} | "
                    f"{f_llm['input_tokens']:,} / {f_llm['output_tokens']:,} / {f_llm['reasoning_tokens']:,} | "
                    f"{o_llm['input_tokens']:,} / {o_llm['output_tokens']:,} / {o_llm['reasoning_tokens']:,} |",
                    f"| Est. LLM Cost (USD @ ${get_model_pricing_usd_per_1m(report.get('llm_model'))[0]:.2f}/${get_model_pricing_usd_per_1m(report.get('llm_model'))[1]:.2f} per 1M) | "
                    f"${n_llm['estimated_cost_usd']:.6f} | ${f_llm['estimated_cost_usd']:.6f} | ${o_llm['estimated_cost_usd']:.6f} |",
                ]
            )
    else:
        lines.extend(
            [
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
        )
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
                    f"| Est. LLM Cost (USD @ ${get_model_pricing_usd_per_1m(report.get('llm_model'))[0]:.2f}/${get_model_pricing_usd_per_1m(report.get('llm_model'))[1]:.2f} per 1M) | "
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
            f_ans = q["filtered_rag"]["llm"]
            fn_ans = q["filtered_noticed_rag"]["llm"] if has_filtered_noticed else None
            fd_ans = q["filtered_dedup_rag"]["llm"] if has_filtered_dedup else None
            it_ans = q["iso_token_chunk_rag"]["llm"] if has_iso_token else None
            o_ans = q["okf_v03"]["llm"]
            n_status = "PASS" if n_ans["governance_pass"] else f"FAIL ({', '.join(n_ans['failed_checks'])})"
            f_status = "PASS" if f_ans["governance_pass"] else f"FAIL ({', '.join(f_ans['failed_checks'])})"
            o_status = "PASS" if o_ans["governance_pass"] else f"FAIL ({', '.join(o_ans['failed_checks'])})"
            lines.extend(
                [
                    "",
                    "| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |",
                    "| :--- | :--- | :---: | :---: | :---: | :--- |",
                    f"| 1. Naive RAG | {n_status} | {n_ans['latency_ms']:.1f} | "
                    f"{n_ans['input_tokens']}/{n_ans['output_tokens']} | "
                    f"${n_ans['estimated_cost_usd']:.6f} | {_excerpt(n_ans['answer_text'])} |",
                    f"| 2. Metadata-Filtered Chunk RAG | {f_status} | {f_ans['latency_ms']:.1f} | "
                    f"{f_ans['input_tokens']}/{f_ans['output_tokens']} | "
                    f"${f_ans['estimated_cost_usd']:.6f} | {_excerpt(f_ans['answer_text'])} |",
                ]
            )
            if fn_ans is not None:
                fn_status = (
                    "PASS"
                    if fn_ans["governance_pass"]
                    else f"FAIL ({', '.join(fn_ans['failed_checks'])})"
                )
                lines.append(
                    f"| 3. Filtered Chunk RAG + Notices | {fn_status} | {fn_ans['latency_ms']:.1f} | "
                    f"{fn_ans['input_tokens']}/{fn_ans['output_tokens']} | "
                    f"${fn_ans['estimated_cost_usd']:.6f} | {_excerpt(fn_ans['answer_text'])} |"
                )
            if fd_ans is not None:
                fd_status = (
                    "PASS"
                    if fd_ans["governance_pass"]
                    else f"FAIL ({', '.join(fd_ans['failed_checks'])})"
                )
                lines.append(
                    f"| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | {fd_status} | {fd_ans['latency_ms']:.1f} | "
                    f"{fd_ans['input_tokens']}/{fd_ans['output_tokens']} | "
                    f"${fd_ans['estimated_cost_usd']:.6f} | {_excerpt(fd_ans['answer_text'])} |"
                )
            if it_ans is not None:
                it_status = (
                    "PASS"
                    if it_ans["governance_pass"]
                    else f"FAIL ({', '.join(it_ans['failed_checks'])})"
                )
                lines.append(
                    f"| 5. Iso-Token Filtered Chunk Top-{iso_k} + Notices | {it_status} | {it_ans['latency_ms']:.1f} | "
                    f"{it_ans['input_tokens']}/{it_ans['output_tokens']} | "
                    f"${it_ans['estimated_cost_usd']:.6f} | {_excerpt(it_ans['answer_text'])} |"
                )
            okf_arm_num = "6" if it_ans is not None else ("5" if fd_ans is not None else "4")
            lines.append(
                f"| {okf_arm_num}. OKF v0.3 Whole-Doc | {o_status} | {o_ans['latency_ms']:.1f} | "
                f"{o_ans['input_tokens']}/{o_ans['output_tokens']} | "
                f"${o_ans['estimated_cost_usd']:.6f} | {_excerpt(o_ans['answer_text'])} |"
            )
            if q["query_id"] == "R_Q1" and isinstance(
                o_ans.get("historical_diff_completeness"), dict
            ):
                arm_pairs = [
                    ("Arm 1", n_ans),
                    ("Arm 2", f_ans),
                    ("Arm 3", fn_ans),
                    ("Arm 4", fd_ans),
                    ("Arm 5", it_ans),
                    ("Arm 6", o_ans),
                ]
                cov_parts = [
                    f"{lbl} `{blk['historical_diff_completeness']['covered']}/{blk['historical_diff_completeness']['total']}`"
                    for lbl, blk in arm_pairs
                    if blk and isinstance(blk.get("historical_diff_completeness"), dict)
                ]
                if cov_parts:
                    lines.append(
                        f"- Diagnostic `historical_diff_completeness` (2025->2026 3-clause diff coverage): "
                        + ", ".join(cov_parts)
                    )
        lines.append("")

    if is_live:
        if has_iso_token:
            arm_label = "6-Arm Controlled Ablation, 24 LLM calls"
        elif has_filtered_dedup:
            arm_label = "5-Arm Controlled Ablation, 20 LLM calls"
        elif has_filtered_noticed:
            arm_label = "4-Arm Controlled Ablation, 16 LLM calls"
        elif has_filtered:
            arm_label = "Naive RAG + Metadata-Filtered RAG + OKF v0.3, 12 LLM calls"
        else:
            arm_label = "Naive RAG + OKF v0.3, 8 LLM calls"
        lines.extend(
            [
                "## Combined Live LLM Cost & Methodology Note",
                "",
                f"- Combined Est. LLM Generation Cost ({arm_label}): `${summary['combined_llm_cost_usd']:.6f}` "
                f"(excludes negligible `gemini-embedding-001` one-time indexing/query embedding fees for "
                f"{summary['total_naive_chunks']} chunks + {summary['corpus_doc_count']} docs + {summary['query_count']} queries).",
                "- **Historical-Diff Trade-off (`R_Q1`)**: Governed arms (Arms 2-6) exclude `revenue-recognition-2025.md` "
                "to prevent deprecated-rule contamination and pass lifecycle-status governance (`deprecated` / `superseded_by`); "
                "answering complete clause-by-clause historical diff queries (2025 vs 2026) requires an explicit opt-in archive retrieval path.",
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
        help=f"local (TF-IDF cosine, zero billing) or live (Vertex AI embeddings + {DEFAULT_MODEL_ID}).",
    )
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--iso-token-top-k", type=int, default=DEFAULT_ISO_TOKEN_TOP_K)
    parser.add_argument(
        "--model",
        default="",
        help=f"Vertex AI Gemini model ID (default: GEMINI_MODEL_ID env or {DEFAULT_MODEL_ID}).",
    )
    parser.add_argument(
        "--thinking-level",
        default=DEFAULT_THINKING_LEVEL,
        help=f"Gemini thinking_level for live runs (default: {DEFAULT_THINKING_LEVEL}).",
    )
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
    llm_model = args.model.strip() or os.environ.get("GEMINI_MODEL_ID", "").strip() or DEFAULT_MODEL_ID
    thinking_level = args.thinking_level.strip() or DEFAULT_THINKING_LEVEL
    report = run_comparison(
        mode=args.mode,
        top_k=args.top_k,
        iso_token_top_k=args.iso_token_top_k,
        project_id=project_id,
        llm_model=llm_model,
        thinking_level=thinking_level,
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
