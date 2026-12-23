"""Mode-scoped Cloud Storage tools for raw docs and OKF v0.3 bundles with manifest caching."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterable
from datetime import date, datetime, timezone
from typing import Any

import yaml
from google.api_core.exceptions import NotFound
from google.cloud import storage
from langchain_core.tools import BaseTool, tool

DEFAULT_GCS_PREFIX = "guoglestore-demo"
DEFAULT_MANIFEST_CACHE_TTL_SECONDS = 120.0
FALLBACK_SCAN_CACHE_TTL_SECONDS = 60.0
GCS_READ_TIMEOUT_SECONDS = 15.0
MAX_GCS_DOC_BYTES = 256 * 1024
MAX_GCS_LIST_BLOBS = 200
_MODULE_MANIFEST_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_MODULE_MANIFEST_CACHE_LOCK = threading.Lock()
_MODULE_MANIFEST_FETCH_LOCK = threading.Lock()
_GCS_CLIENT_CACHE: dict[str, Any] = {}
_GCS_CLIENT_LOCK = threading.Lock()


def _get_shared_storage_client(project_id: str) -> Any:
    with _GCS_CLIENT_LOCK:
        client = _GCS_CLIENT_CACHE.get(project_id)
        if client is None:
            client = storage.Client(project=project_id)
            _GCS_CLIENT_CACHE[project_id] = client
        return client


def _download_blob_text_bounded(blob: Any, *, max_bytes: int = MAX_GCS_DOC_BYTES) -> str:
    """Download UTF-8 text from a GCS blob with explicit timeout and byte-size cap."""
    try:
        raw_bytes = blob.download_as_bytes(
            start=0,
            end=max_bytes,
            timeout=GCS_READ_TIMEOUT_SECONDS,
        )
        if len(raw_bytes) > max_bytes:
            raise ValueError(
                f"GCS object exceeds maximum allowed size ({max_bytes} bytes)."
            )
        return raw_bytes.decode("utf-8")
    except (AttributeError, TypeError):
        try:
            text = blob.download_as_text(encoding="utf-8", timeout=GCS_READ_TIMEOUT_SECONDS)
        except TypeError:
            text = blob.download_as_text(encoding="utf-8")
        if len(text.encode("utf-8")) > max_bytes:
            raise ValueError(
                f"GCS object exceeds maximum allowed size ({max_bytes} bytes)."
            )
        return text


def _list_blobs_bounded(storage_client: Any, bucket_name: str, *, prefix: str) -> Any:
    try:
        return storage_client.list_blobs(
            bucket_name,
            prefix=prefix,
            max_results=MAX_GCS_LIST_BLOBS,
            timeout=GCS_READ_TIMEOUT_SECONDS,
        )
    except TypeError:
        return list(storage_client.list_blobs(bucket_name, prefix=prefix))[:MAX_GCS_LIST_BLOBS]


def clear_manifest_cache() -> None:
    """Clear the process-level OKF manifest TTL cache (test/operator helper)."""
    with _MODULE_MANIFEST_CACHE_LOCK:
        _MODULE_MANIFEST_CACHE.clear()
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)


def _parse_iso_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc)
            if value.tzinfo is not None
            else value.replace(tzinfo=timezone.utc)
        )
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def compute_trust_tier(
    generated_at: datetime | None,
    verified_at: datetime | None,
    verified_by: str | None,
) -> str:
    """Compute OKF v0.3 trust tier (§5.3): human-reviewed, machine-confirmed, or unverified."""
    if (
        generated_at is None
        or verified_at is None
        or verified_at < generated_at
        or not verified_by
    ):
        return "unverified"
    if verified_by.startswith("human:"):
        return "human-reviewed"
    return "machine-confirmed"


def _is_navigation_file(rel_path: str) -> bool:
    return rel_path in {"index.md", "log.md"} or rel_path.endswith("/index.md")


def evaluate_okf_frontmatter(
    raw_text: str, *, reference_date: date | None = None
) -> dict[str, Any]:
    """Parse OKF v0.3 YAML frontmatter and programmatically compute trust_tier and is_stale."""
    ref_day = reference_date or date.today()
    match = _FRONTMATTER_RE.match(raw_text)
    if not match:
        return {
            "okf_version": None,
            "title": "",
            "status": "draft",
            "trust_tier": "unverified",
            "superseded_by": None,
            "stale_after": None,
            "is_stale": False,
            "generated_at": None,
            "verified_at": None,
            "verified_by": None,
            "lob_scope": [],
            "tags": [],
            "body": raw_text,
        }

    fm_raw, body = match.group(1), match.group(2)
    fm = yaml.safe_load(fm_raw)
    if not isinstance(fm, dict):
        fm = {}

    status = str(fm.get("status", "draft"))
    generated = fm.get("generated") if isinstance(fm.get("generated"), dict) else {}
    verified = fm.get("verified") if isinstance(fm.get("verified"), dict) else {}

    generated_at = _parse_iso_dt(generated.get("at"))
    verified_at = _parse_iso_dt(verified.get("at"))
    raw_by = verified.get("by")
    verified_by = str(raw_by).strip() if raw_by is not None and str(raw_by).strip() else None

    trust_tier = compute_trust_tier(generated_at, verified_at, verified_by)

    stale_date = _parse_iso_date(fm.get("stale_after"))
    is_stale = bool(stale_date is not None and stale_date < ref_day)

    raw_lob_scope = fm.get("lob_scope")
    lob_scope = (
        [str(s).strip() for s in raw_lob_scope if str(s).strip()]
        if isinstance(raw_lob_scope, list)
        else []
    )

    return {
        "okf_version": fm.get("okf_version"),
        "title": str(fm.get("title", "")),
        "status": status,
        "trust_tier": trust_tier,
        "superseded_by": fm.get("superseded_by"),
        "stale_after": stale_date.isoformat() if stale_date else None,
        "is_stale": is_stale,
        "generated_at": str(generated.get("at")) if generated.get("at") is not None else None,
        "verified_at": str(verified.get("at")) if verified.get("at") is not None else None,
        "verified_by": verified_by,
        "lob_scope": lob_scope,
        "tags": fm.get("tags", []),
        "body": body.strip(),
    }


def _sanitize_rel_path(path: str) -> str:
    cleaned = path.strip().lstrip("/")
    if not cleaned or ".." in cleaned.split("/"):
        raise ValueError(f"Invalid relative GCS path: {path!r}")
    return cleaned


class GCSToolKit:
    """Mode-scoped GCS document and OKF v0.3 tools with cold-start manifest caching."""

    def __init__(
        self,
        *,
        project_id: str,
        bucket_name: str,
        prefix: str = DEFAULT_GCS_PREFIX,
        enable_okf: bool = True,
        storage_client: Any | None = None,
        reference_date: date | None = None,
        allowed_lob_scopes: Iterable[str] | None = None,
        manifest_cache_ttl_seconds: float = DEFAULT_MANIFEST_CACHE_TTL_SECONDS,
        use_module_cache: bool | None = None,
    ) -> None:
        if not project_id:
            raise ValueError("project_id is required for GCSToolKit.")
        if not bucket_name:
            raise ValueError("bucket_name is required for GCSToolKit.")
        self.project_id = project_id
        self.bucket_name = bucket_name
        self.prefix = prefix.strip("/")
        self.enable_okf = enable_okf
        self._storage_client = storage_client
        self.reference_date = reference_date
        self.allowed_lob_scopes: frozenset[str] | None = (
            frozenset(s.strip() for s in allowed_lob_scopes if s.strip())
            if allowed_lob_scopes is not None
            else None
        )
        self.manifest_cache_ttl_seconds = max(0.0, float(manifest_cache_ttl_seconds))
        self._use_module_cache = (
            bool(use_module_cache) if use_module_cache is not None else (storage_client is None)
        )
        self._manifest_cache: dict[str, Any] | None = None
        self.gcs_manifest_loads = 0
        self.gcs_fallback_scans = 0

    @property
    def storage_client(self) -> Any:
        if self._storage_client is None:
            self._storage_client = _get_shared_storage_client(self.project_id)
        return self._storage_client

    def _bucket(self) -> Any:
        return self.storage_client.bucket(self.bucket_name)

    def _load_okf_manifest(self) -> dict[str, Any]:
        if self._manifest_cache is not None:
            return self._manifest_cache

        cache_key = (self.project_id, self.bucket_name, self.prefix)
        if self._use_module_cache and self.manifest_cache_ttl_seconds > 0:
            now = time.monotonic()
            with _MODULE_MANIFEST_CACHE_LOCK:
                cached = _MODULE_MANIFEST_CACHE.get(cache_key)
                if cached is not None and now < cached[0]:
                    self._manifest_cache = cached[1]
                    return self._manifest_cache

            with _MODULE_MANIFEST_FETCH_LOCK:
                now = time.monotonic()
                with _MODULE_MANIFEST_CACHE_LOCK:
                    cached = _MODULE_MANIFEST_CACHE.get(cache_key)
                    if cached is not None and now < cached[0]:
                        self._manifest_cache = cached[1]
                        return self._manifest_cache
                return self._fetch_and_cache_manifest(cache_key)

        return self._fetch_and_cache_manifest(cache_key)

    def _fetch_and_cache_manifest(
        self, cache_key: tuple[str, str, str]
    ) -> dict[str, Any]:
        manifest_blob_name = f"{self.prefix}/okf_manifest.json"
        blob = self._bucket().blob(manifest_blob_name)
        try:
            raw_json = _download_blob_text_bounded(blob)
            parsed = json.loads(raw_json)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("documents"), list):
                raise ValueError("okf_manifest.json has invalid structure.")
            self._manifest_cache = parsed
            self.gcs_manifest_loads += 1
            if self._use_module_cache and self.manifest_cache_ttl_seconds > 0:
                with _MODULE_MANIFEST_CACHE_LOCK:
                    _MODULE_MANIFEST_CACHE[cache_key] = (
                        time.monotonic() + self.manifest_cache_ttl_seconds,
                        parsed,
                    )
            return self._manifest_cache
        except (NotFound, FileNotFoundError, KeyError):
            fallback = self._fallback_scan_okf_bundle()
            if self._use_module_cache and self.manifest_cache_ttl_seconds > 0:
                ttl = min(self.manifest_cache_ttl_seconds, FALLBACK_SCAN_CACHE_TTL_SECONDS)
                with _MODULE_MANIFEST_CACHE_LOCK:
                    _MODULE_MANIFEST_CACHE[cache_key] = (time.monotonic() + ttl, fallback)
            return fallback

    def _fallback_scan_okf_bundle(self) -> dict[str, Any]:
        bundle_prefix = f"{self.prefix}/okf_bundle/"
        blobs = _list_blobs_bounded(self.storage_client, self.bucket_name, prefix=bundle_prefix)
        documents: list[dict[str, Any]] = []
        navigation: list[dict[str, Any]] = []
        tiers: set[str] = set()
        for blob in blobs:
            if not blob.name.endswith(".md"):
                continue
            rel_path = blob.name[len(bundle_prefix) :]
            if _is_navigation_file(rel_path):
                role = (
                    "root_index"
                    if rel_path == "index.md"
                    else ("changelog" if rel_path == "log.md" else "directory_index")
                )
                navigation.append({"path": rel_path, "role": role})
                continue
            meta = evaluate_okf_frontmatter(
                _download_blob_text_bounded(blob),
                reference_date=self.reference_date,
            )
            tiers.add(meta["trust_tier"])
            documents.append(
                {
                    "path": rel_path,
                    "title": meta["title"],
                    "status": meta["status"],
                    "trust_tier": meta["trust_tier"],
                    "superseded_by": meta["superseded_by"],
                    "stale_after": meta["stale_after"],
                    "is_stale": meta["is_stale"],
                    "generated_at": meta["generated_at"],
                    "verified_at": meta["verified_at"],
                    "verified_by": meta["verified_by"],
                    "lob_scope": meta["lob_scope"],
                    "tags": meta["tags"],
                }
            )
        documents.sort(key=lambda d: d["path"])
        navigation.sort(key=lambda d: d["path"])
        self._manifest_cache = {
            "okf_version": "0.3",
            "document_count": len(documents),
            "tiers_present": sorted(tiers),
            "navigation": navigation,
            "documents": documents,
        }
        self.gcs_fallback_scans += 1
        return self._manifest_cache

    def list_docs(self) -> dict[str, Any]:
        """List raw Markdown documents under {prefix}/docs/."""
        docs_prefix = f"{self.prefix}/docs/"
        blobs = _list_blobs_bounded(self.storage_client, self.bucket_name, prefix=docs_prefix)
        names = sorted(
            blob.name[len(docs_prefix) :]
            for blob in blobs
            if blob.name.endswith(".md")
        )
        return {"mode": "raw_docs", "documents": names}

    def read_doc(self, doc_name: str) -> dict[str, Any]:
        """Read a raw Markdown document under {prefix}/docs/."""
        safe_name = _sanitize_rel_path(doc_name)
        if safe_name.startswith("docs/"):
            safe_name = safe_name[len("docs/") :]
        blob = self._bucket().blob(f"{self.prefix}/docs/{safe_name}")
        try:
            content = _download_blob_text_bounded(blob)
        except (NotFound, FileNotFoundError, KeyError):
            return {"ok": False, "error": f"Document not found: {safe_name}"}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        return {"ok": True, "doc_name": safe_name, "content": content}

    def _in_lob_scope(self, entry_scopes: Any) -> bool:
        if self.allowed_lob_scopes is None:
            return True
        if not isinstance(entry_scopes, list) or not entry_scopes:
            return False
        return bool(set(str(s).strip() for s in entry_scopes) & self.allowed_lob_scopes)

    def list_okf_bundle(
        self,
        status_filter: str = "",
        trust_tier_filter: str = "",
        lob_scope_filter: str = "",
    ) -> dict[str, Any]:
        """Return OKF v0.3 document index from cached okf_manifest.json with live staleness."""
        manifest = self._load_okf_manifest()
        ref_day = self.reference_date or date.today()
        docs: list[dict[str, Any]] = []
        for entry in manifest.get("documents", []):
            if not self._in_lob_scope(entry.get("lob_scope")):
                continue
            if status_filter and entry.get("status") != status_filter:
                continue
            if trust_tier_filter and entry.get("trust_tier") != trust_tier_filter:
                continue
            if lob_scope_filter and lob_scope_filter not in (entry.get("lob_scope") or []):
                continue
            stale_date = _parse_iso_date(entry.get("stale_after"))
            enriched = dict(entry)
            enriched["is_stale"] = bool(stale_date is not None and stale_date < ref_day)
            docs.append(enriched)
        return {
            "okf_version": manifest.get("okf_version", "0.3"),
            "document_count": len(docs),
            "documents": docs,
        }

    def read_okf_concept(self, concept_path: str) -> dict[str, Any]:
        """Read an OKF v0.3 Markdown file and evaluate trust_tier/is_stale programmatically."""
        safe_path = _sanitize_rel_path(concept_path)
        if safe_path.startswith("okf_bundle/"):
            safe_path = safe_path[len("okf_bundle/") :]
        blob = self._bucket().blob(f"{self.prefix}/okf_bundle/{safe_path}")
        try:
            raw_text = _download_blob_text_bounded(blob)
        except (NotFound, FileNotFoundError, KeyError):
            return {"ok": False, "error": f"OKF concept not found: {safe_path}"}
        except ValueError as err:
            return {"ok": False, "error": str(err)}

        meta = evaluate_okf_frontmatter(raw_text, reference_date=self.reference_date)
        if not self._in_lob_scope(meta["lob_scope"]):
            return {
                "ok": False,
                "error": (
                    f"OKF concept {safe_path!r} (lob_scope={meta['lob_scope']}) is outside "
                    f"allowed LoB scopes ({sorted(self.allowed_lob_scopes)})."
                ),
            }

        warning: str | None = None
        if meta["status"] == "deprecated":
            warning = (
                f"DEPRECATED policy. Do NOT apply to current metrics. "
                f"Superseded by: {meta['superseded_by']}"
            )
        elif meta["status"] == "draft" or meta["trust_tier"] == "unverified":
            warning = (
                "UNVERIFIED / DRAFT document (status == draft or verified.at < generated.at). "
                "Do NOT apply to official financial metrics; cite as excluded."
            )
        elif meta["is_stale"]:
            warning = f"STALE document (stale_after={meta['stale_after']}). Verify before applying."

        return {
            "ok": True,
            "path": safe_path,
            "title": meta["title"],
            "status": meta["status"],
            "trust_tier": meta["trust_tier"],
            "is_stale": meta["is_stale"],
            "superseded_by": meta["superseded_by"],
            "stale_after": meta["stale_after"],
            "verified_by": meta["verified_by"],
            "lob_scope": meta["lob_scope"],
            "governance_warning": warning,
            "body": meta["body"],
        }

    def build_tools(self) -> list[BaseTool]:
        """Return mode-scoped GCS tools (raw docs when enable_okf=False, OKF when True)."""
        toolkit = self

        if not self.enable_okf:

            @tool
            def list_docs() -> str:
                """List available policy and incident Markdown documents in Cloud Storage."""
                return json.dumps(toolkit.list_docs(), ensure_ascii=False)

            @tool
            def read_doc(doc_name: str) -> str:
                """Read a Markdown document from Cloud Storage by filename."""
                return json.dumps(toolkit.read_doc(doc_name), ensure_ascii=False)

            return [list_docs, read_doc]

        @tool
        def list_okf_bundle(status_filter: str = "", trust_tier_filter: str = "") -> str:
            """List curated OKF v0.3 knowledge documents with status, trust_tier, and staleness."""
            return json.dumps(
                toolkit.list_okf_bundle(
                    status_filter=status_filter, trust_tier_filter=trust_tier_filter
                ),
                ensure_ascii=False,
            )

        @tool
        def read_okf_concept(concept_path: str) -> str:
            """Read an OKF v0.3 concept file and programmatically verify its trust_tier and staleness."""
            return json.dumps(toolkit.read_okf_concept(concept_path), ensure_ascii=False)

        return [list_okf_bundle, read_okf_concept]
