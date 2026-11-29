"""
AgentBruce — Celery Worker Tasks

Background tasks executed by Celery workers outside the FastAPI
async event loop.  All database access uses synchronous psycopg2
connections since Celery workers are sync processes.
"""

from __future__ import annotations

import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from celery.signals import worker_process_init

from app.core.celery_app import celery_app
from app.core.execution_log import emit_sync
from app.workers.extractors import process_file

logger = logging.getLogger(__name__)

QDRANT_COLLECTION = "investigation_evidence"
EMBEDDING_DIM = 384


@worker_process_init.connect
def _prewarm_models(**kwargs):
    """Load heavy ML models once at worker startup instead of on first task."""
    logger.info("Pre-warming ML models at worker startup…")
    try:
        _get_embedding_model()
        logger.info("SentenceTransformer ready.")
    except Exception as exc:
        logger.warning("SentenceTransformer pre-warm failed: %s", exc)
    try:
        from app.workers.extractors import get_vision_extractor
        ve = get_vision_extractor()
        _ = ve.yolo_model
        logger.info("YOLO model ready.")
    except Exception as exc:
        logger.warning("YOLO pre-warm failed: %s", exc)
    try:
        from app.workers.extractors import get_vision_extractor
        ve = get_vision_extractor()
        _ = ve.ocr_reader
        logger.info("EasyOCR reader ready.")
    except Exception as exc:
        logger.warning("EasyOCR pre-warm failed: %s", exc)
    logger.info("Model pre-warm complete.")


def _get_sync_dsn() -> str:
    """
    Convert the async DATABASE_URL to a synchronous psycopg2 DSN.

    The env var uses ``postgresql+asyncpg://…`` for SQLAlchemy async,
    but Celery workers need plain ``postgresql://…`` for psycopg2.
    Falls back to localhost:5435 when running outside the docker network.
    """
    url = os.getenv("DATABASE_URL", "postgresql://bruce:bruceforensics@localhost:5435/agentbruce")
    url = url.replace("postgresql+asyncpg://", "postgresql://")
    if "@postgres:5432" in url or "@postgres:" in url:
        url = url.replace("@postgres:5432", "@localhost:5435").replace("@postgres:", "@localhost:5435")
    return url


def _get_neo4j_endpoint() -> tuple[str, str, str]:
    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    if "neo4j:7687" in uri:
        uri = "bolt://localhost:7687"
    user = os.getenv("NEO4J_USER", "neo4j")
    password = os.getenv("NEO4J_PASSWORD", "bruceforensics")
    return uri, user, password


def _get_qdrant_endpoint() -> tuple[str, int]:
    host = os.getenv("QDRANT_HOST", "localhost")
    if host == "qdrant":
        host = "localhost"
    port = int(os.getenv("QDRANT_PORT", "6333"))
    return host, port


_embedding_model = None
_qdrant_client = None
_qdrant_collection_ready = False


def _get_embedding_model():
    global _embedding_model
    if _embedding_model is None:
        from sentence_transformers import SentenceTransformer
        logger.info("Loading sentence-transformers all-MiniLM-L6-v2 model...")
        _embedding_model = SentenceTransformer("all-MiniLM-L6-v2")
    return _embedding_model


def _get_qdrant_client():
    global _qdrant_client, _qdrant_collection_ready
    if _qdrant_client is not None:
        return _qdrant_client

    host, port = _get_qdrant_endpoint()
    try:
        from qdrant_client import QdrantClient
        _qdrant_client = QdrantClient(host=host, port=port, timeout=30)
    except Exception as exc:
        logger.warning("Qdrant connection failed at %s:%s — %s", host, port, exc)
        return None

    if not _qdrant_collection_ready:
        try:
            from qdrant_client.http.models import Distance, VectorParams
            existing = {c.name for c in _qdrant_client.get_collections().collections}
            if QDRANT_COLLECTION not in existing:
                _qdrant_client.create_collection(
                    collection_name=QDRANT_COLLECTION,
                    vectors_config=VectorParams(size=EMBEDDING_DIM, distance=Distance.COSINE),
                )
                logger.info("Created Qdrant collection '%s'", QDRANT_COLLECTION)
            _qdrant_collection_ready = True
        except Exception as exc:
            logger.warning("Failed to ensure Qdrant collection: %s", exc)
            _qdrant_client = None
            return None

    return _qdrant_client


def _chunk_text(text: str, max_chars: int = 400) -> List[str]:
    """Split text into roughly sentence-sized chunks for embedding."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    for sentence in text.replace("\n", " ").split(". "):
        sentence = sentence.strip()
        if not sentence:
            continue
        if current_len + len(sentence) > max_chars and current:
            chunks.append(". ".join(current).strip())
            current = [sentence]
            current_len = len(sentence)
        else:
            current.append(sentence)
            current_len += len(sentence) + 2
    if current:
        chunks.append(". ".join(current).strip())
    return chunks


def _index_to_qdrant(
    evidence_id: str,
    case_id: str,
    file_name: str,
    text_content: str,
    ocr_snippets: List[str],
) -> int:
    """Embed extracted text and upsert into Qdrant. Returns number of points written."""
    try:
        from qdrant_client.http.models import PointStruct
    except Exception as exc:
        logger.warning("qdrant_client unavailable: %s", exc)
        return 0

    client = _get_qdrant_client()
    if client is None:
        return 0

    chunks: List[tuple[str, str]] = []
    for ch in _chunk_text(text_content):
        chunks.append((ch, "OCR Text" if ocr_snippets else "Extracted Text"))
    for snippet in ocr_snippets:
        snippet = snippet.strip()
        if snippet and len(snippet) > 2:
            chunks.append((snippet, "OCR Snippet"))

    if not chunks:
        return 0

    model = _get_embedding_model()
    texts = [c[0] for c in chunks]
    try:
        vectors = model.encode(texts, show_progress_bar=False).tolist()
    except Exception as exc:
        logger.error("Embedding failed: %s", exc)
        return 0

    points = []
    for idx, ((text, source), vec) in enumerate(zip(chunks, vectors)):
        point_id_hex = hashlib.md5(f"{evidence_id}:{idx}:{text}".encode()).hexdigest()
        point_id = int(point_id_hex[:15], 16)
        points.append(
            PointStruct(
                id=point_id,
                vector=vec,
                payload={
                    "evidence_id": evidence_id,
                    "case_id": case_id,
                    "file_name": file_name,
                    "text": text,
                    "source": source,
                },
            )
        )

    try:
        client.upsert(collection_name=QDRANT_COLLECTION, points=points, wait=True)
        logger.info("Qdrant upsert: %d points for evidence %s", len(points), evidence_id)
        return len(points)
    except Exception as exc:
        logger.error("Qdrant upsert failed: %s", exc)
        return 0


def _write_graph_entities(
    evidence_id: str,
    case_id: str,
    file_name: str,
    sha256: str,
    file_type: Optional[str],
    artifact: Dict[str, Any],
) -> int:
    """
    Write extracted entities into Neo4j, linked to the Case + Evidence node.

    Creates:
      - :Evidence node (with filename, sha256, type)
      - :Case–[:HAS_EVIDENCE]–>:Evidence
      - :DetectedObject nodes (deduped per label) for each YOLO label with conf ≥ 0.35
      - :Location node when EXIF GPS present
      - :TextSnippet nodes for salient OCR phrases
    """
    uri, user, password = _get_neo4j_endpoint()

    try:
        from neo4j import GraphDatabase
    except Exception as exc:
        logger.warning("neo4j driver not importable: %s", exc)
        return 0

    try:
        driver = GraphDatabase.driver(uri, auth=(user, password))
    except Exception as exc:
        logger.warning("Neo4j connection failed at %s — %s", uri, exc)
        return 0

    entity_count = 0
    try:
        with driver.session() as session:
            # Ensure Case + Evidence nodes exist
            session.run(
                """
                MERGE (c:Case {id: $case_id})
                MERGE (e:Evidence {id: $ev_id})
                SET e.filename = $filename,
                    e.sha256 = $sha256,
                    e.file_type = $file_type
                MERGE (c)-[:HAS_EVIDENCE]->(e)
                """,
                case_id=case_id,
                ev_id=evidence_id,
                filename=file_name,
                sha256=sha256,
                file_type=file_type or "binary",
            )
            entity_count += 1

            # Detected objects — batch with UNWIND
            objects = artifact.get("objects", []) or []
            best_by_label: Dict[str, float] = {}
            for obj in objects:
                label = (obj.get("label") or "").strip()
                conf = float(obj.get("confidence", 0.0))
                if not label or conf < 0.35:
                    continue
                if conf > best_by_label.get(label, 0.0):
                    best_by_label[label] = conf

            if best_by_label:
                obj_rows = [{"label": l, "conf": round(c, 3)} for l, c in best_by_label.items()]
                session.run(
                    """
                    UNWIND $rows AS row
                    MATCH (e:Evidence {id: $ev_id})
                    MERGE (o:DetectedObject {label: row.label})
                    ON CREATE SET o.confidence = row.conf
                    ON MATCH SET o.confidence = CASE WHEN row.conf > o.confidence THEN row.conf ELSE o.confidence END
                    MERGE (e)-[:DEPICTS]->(o)
                    """,
                    rows=obj_rows,
                    ev_id=evidence_id,
                )
                entity_count += len(obj_rows)

            # GPS location from EXIF metadata
            metadata = artifact.get("metadata", {}) or {}
            exif = metadata.get("exif", {}) or {}
            gps = exif.get("gps") if isinstance(exif, dict) else None
            if isinstance(gps, dict) and "latitude" in gps and "longitude" in gps:
                lat = float(gps["latitude"])
                lon = float(gps["longitude"])
                loc_id = f"loc-{lat:.5f}-{lon:.5f}"
                session.run(
                    """
                    MATCH (e:Evidence {id: $ev_id})
                    MERGE (l:Location {id: $loc_id})
                    SET l.latitude = $lat, l.longitude = $lon, l.name = $name
                    MERGE (e)-[:CAPTURED_AT]->(l)
                    """,
                    ev_id=evidence_id,
                    loc_id=loc_id,
                    lat=lat,
                    lon=lon,
                    name=f"{lat:.4f}, {lon:.4f}",
                )
                entity_count += 1

            # Salient OCR text snippets — batch with UNWIND
            text_content = artifact.get("text_content", "") or ""
            snippets = [
                s.strip() for s in text_content.replace("\n", " ").split()
                if len(s.strip()) >= 4
            ]
            seen: set[str] = set()
            unique_snips: List[str] = []
            for s in snippets:
                low = s.lower()
                if low in seen:
                    continue
                seen.add(low)
                unique_snips.append(s)
                if len(unique_snips) >= 10:
                    break

            if unique_snips:
                snip_rows = [
                    {
                        "snip_id": hashlib.md5(s.lower().encode()).hexdigest(),
                        "text": s,
                    }
                    for s in unique_snips
                ]
                session.run(
                    """
                    UNWIND $rows AS row
                    MATCH (e:Evidence {id: $ev_id})
                    MERGE (t:TextSnippet {id: row.snip_id})
                    SET t.text = row.text
                    MERGE (e)-[:MENTIONS]->(t)
                    """,
                    rows=snip_rows,
                    ev_id=evidence_id,
                )
                entity_count += len(snip_rows)

    except Exception as exc:
        logger.error("Neo4j write failed: %s", exc)
    finally:
        try:
            driver.close()
        except Exception:
            pass

    logger.info("Neo4j entities written: %d for evidence %s", entity_count, evidence_id)
    return entity_count


@celery_app.task(name="route_evidence", bind=True, max_retries=3)
def route_evidence(self, evidence_id: str) -> dict:
    """
    Transition evidence status to 'processing', execute ML extraction pipeline,
    persist structured JSON results to PostgreSQL, embed text into Qdrant,
    and materialize entities into Neo4j.
    """
    dsn = _get_sync_dsn()

    logger.info("route_evidence started: evidence_id=%s", evidence_id)

    conn = None
    try:
        conn = psycopg2.connect(dsn)
        conn.autocommit = False

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE evidence
                   SET processed_status = 'processing'
                  WHERE id = %s
                    AND processed_status IN ('pending', 'failed')
              RETURNING id, case_id, file_path, file_type, sha256_hash
                """,
                (evidence_id,),
            )
            row = cur.fetchone()

            if row is None:
                conn.rollback()
                logger.warning("Evidence %s not found or already processing.", evidence_id)
                return {
                    "evidence_id": evidence_id,
                    "status": "skipped",
                    "detail": "Record not found or not in 'pending' state.",
                }
            conn.commit()

        file_path = row["file_path"]
        file_type = row.get("file_type")
        case_id = str(row["case_id"])
        sha256 = row["sha256_hash"]
        file_name = os.path.basename(file_path)

        logger.info(
            "Evidence %s transitioned to 'processing'. Executing process_file: path=%s, type=%s",
            evidence_id,
            file_path,
            file_type,
        )

        emit_sync(
            case_id,
            f"Processing started — {file_name} ({file_type or 'binary'})",
            level="info",
            source="worker",
            evidence_id=evidence_id,
        )

        # 1. Run ML extraction pipeline
        emit_sync(
            case_id,
            f"Running extractor pipeline (OCR / YOLO / EXIF) on {file_name}",
            level="info",
            source="extractor",
            evidence_id=evidence_id,
        )
        artifact = process_file(file_path=file_path, file_type=file_type)

        try:
            objects_n = len(artifact.get("objects", []) or [])
            text_len = len((artifact.get("text_content") or "").strip())
            has_exif = bool((artifact.get("metadata") or {}).get("exif"))
            emit_sync(
                case_id,
                f"Extractor finished — objects={objects_n}, text_chars={text_len}, exif={'yes' if has_exif else 'no'}",
                level="success",
                source="extractor",
                evidence_id=evidence_id,
                extra={"objects": objects_n, "text_chars": text_len, "exif": has_exif},
            )
        except Exception:
            pass

        # 2 + 3. Index into Qdrant and Neo4j in parallel
        ocr_snippets: List[str] = []
        try:
            raw_text = artifact.get("text_content", "") or ""
            if raw_text:
                ocr_snippets = [
                    line.strip() for line in raw_text.split()
                    if len(line.strip()) >= 3
                ][:40]
        except Exception:
            pass

        qdrant_points = 0
        neo4j_entities = 0

        def _run_qdrant():
            return _index_to_qdrant(
                evidence_id=evidence_id,
                case_id=case_id,
                file_name=file_name,
                text_content=artifact.get("text_content", "") or "",
                ocr_snippets=ocr_snippets,
            )

        def _run_neo4j():
            return _write_graph_entities(
                evidence_id=evidence_id,
                case_id=case_id,
                file_name=file_name,
                sha256=sha256,
                file_type=file_type,
                artifact=artifact,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_qdrant = pool.submit(_run_qdrant)
            fut_neo4j = pool.submit(_run_neo4j)

            try:
                qdrant_points = fut_qdrant.result()
                emit_sync(
                    case_id,
                    f"Qdrant upsert complete — {qdrant_points} vectors indexed",
                    level="success" if qdrant_points else "info",
                    source="qdrant",
                    evidence_id=evidence_id,
                    extra={"vectors": qdrant_points},
                )
            except Exception as exc:
                logger.error("Qdrant indexing failed for %s: %s", evidence_id, exc)
                emit_sync(
                    case_id,
                    f"Qdrant indexing failed: {exc}",
                    level="error",
                    source="qdrant",
                    evidence_id=evidence_id,
                )

            try:
                neo4j_entities = fut_neo4j.result()
                emit_sync(
                    case_id,
                    f"Neo4j graph updated — {neo4j_entities} entities materialized",
                    level="success" if neo4j_entities else "info",
                    source="neo4j",
                    evidence_id=evidence_id,
                    extra={"entities": neo4j_entities},
                )
            except Exception as exc:
                logger.error("Neo4j entity write failed for %s: %s", evidence_id, exc)
                emit_sync(
                    case_id,
                    f"Neo4j write failed: {exc}",
                    level="error",
                    source="neo4j",
                    evidence_id=evidence_id,
                )

        # 4. Enrich artifact with downstream counts, then persist
        artifact["pipeline"] = {
            "qdrant_vectors_indexed": qdrant_points,
            "neo4j_entities_created": neo4j_entities,
        }

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE evidence
                   SET processed_status = 'completed',
                       extracted_data = %s
                  WHERE id = %s
                """,
                (Json(artifact), evidence_id),
            )
            conn.commit()

        logger.info(
            "Evidence %s completed: %d qdrant points, %d neo4j entities.",
            evidence_id,
            qdrant_points,
            neo4j_entities,
        )

        emit_sync(
            case_id,
            f"Evidence pipeline complete — {file_name} (qdrant={qdrant_points}, neo4j={neo4j_entities})",
            level="success",
            source="worker",
            evidence_id=evidence_id,
            extra={"qdrant": qdrant_points, "neo4j": neo4j_entities},
        )

        return {
            "evidence_id": evidence_id,
            "file_path": file_path,
            "status": "completed",
            "qdrant_vectors": qdrant_points,
            "neo4j_entities": neo4j_entities,
        }

    except Exception as exc:
        logger.error("route_evidence failed for %s: %s", evidence_id, exc, exc_info=True)
        case_id_for_log: Optional[str] = None
        if conn is not None:
            try:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        """
                        UPDATE evidence
                           SET processed_status = 'failed'
                         WHERE id = %s
                     RETURNING case_id
                        """,
                        (evidence_id,),
                    )
                    r = cur.fetchone()
                    if r and r.get("case_id"):
                        case_id_for_log = str(r["case_id"])
                    conn.commit()
            except Exception as update_err:
                logger.error("Failed to set status to 'failed' for %s: %s", evidence_id, update_err)

        if case_id_for_log:
            try:
                emit_sync(
                    case_id_for_log,
                    f"Pipeline failed for evidence {evidence_id}: {exc}",
                    level="error",
                    source="worker",
                    evidence_id=evidence_id,
                )
            except Exception:
                pass

        raise self.retry(exc=exc, countdown=5)

    finally:
        if conn is not None:
            conn.close()
