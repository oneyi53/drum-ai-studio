from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import sys
import sqlite3
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from .drum_events import DrumEvent, DrumInstrument, DrumPerformance
from .engine_adapter import DrumScriptEngine
from .midi_adapter import performance_to_midi
from .musicxml_adapter import performance_to_musicxml
from .pdf_adapter import performance_to_pdf
from .project_file import (
    ProjectFile,
    ProjectFileAnnotation,
    ProjectFileExportRequest,
    annotation_csv_text,
    build_project_file,
)
from .quantization_api import router as quantization_router
from .tempo_api import router as tempo_router

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DRUMAI_DATA_DIR", APP_DIR.parent.parent / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
ANALYSIS_DIR = DATA_DIR / "analysis"
DB_PATH = DATA_DIR / "drumai.sqlite3"
MAX_UPLOAD_BYTES = int(os.getenv("DRUMAI_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024)))
ALLOWED_EXTENSIONS = {".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac"}
ENGINE_LOCK = Lock()

# Undo depth (theDAW parity): the newest 100 history revisions are kept;
# older ones are pruned when a new revision is saved, so a long proofing
# session cannot grow the revisions table without bound.
MAX_HISTORY_REVISIONS = 100


def _filter_performance_instrument(
    performance: DrumPerformance, instrument: DrumInstrument | None
) -> DrumPerformance:
    """Return all events or just the selected drum voice."""
    if instrument is None:
        return performance
    return DrumPerformance(
        duration_seconds=performance.duration_seconds,
        events=[event for event in performance.events if event.instrument == instrument],
        tempo_map=performance.tempo_map,
    )


def _instrument_export_suffix(instrument: DrumInstrument | None) -> str:
    return instrument.value if instrument is not None else "drums"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@contextmanager
def connect_db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


app = FastAPI(
    title="DrumAI Studio API",
    version="0.2.0",
    description="Audio upload and asynchronous DrumScript analysis API.",
)

app.include_router(quantization_router)
app.include_router(tempo_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv(
        "DRUMAI_CORS_ORIGINS", "http://127.0.0.1:5173,http://localhost:5173"
    ).split(","),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["*"],
)


class HealthResponse(BaseModel):
    status: str
    service: str
    transcription_engine: str
    pdf_engraving: str = "unknown"


class EventCreateRequest(BaseModel):
    time_seconds: float = Field(ge=0)
    instrument: DrumInstrument
    velocity: int = Field(default=96, ge=1, le=127)
    articulation: Literal["accent","ghost","flam","roll","rimshot","cross_stick","choke","bell","half_open"] | None = None


class EventUpdateRequest(BaseModel):
    time_seconds: float | None = Field(default=None, ge=0)
    instrument: DrumInstrument | None = None
    velocity: int | None = Field(default=None, ge=1, le=127)
    articulation: Literal["accent","ghost","flam","roll","rimshot","cross_stick","choke","bell","half_open"] | None = None
    clear_articulation: bool = False


class EventBatchRequest(BaseModel):
    event_ids: list[str] = Field(min_length=1, max_length=5000)
    time_offset_seconds: float | None = None
    instrument: DrumInstrument | None = None


class EventDuplicateRequest(BaseModel):
    event_ids: list[str] = Field(min_length=1, max_length=5000)
    repeat_count: int = Field(default=1, ge=1, le=16)
    interval_seconds: float = Field(gt=0)


class EventBarCopyRequest(BaseModel):
    source_start_seconds: float = Field(ge=0)
    source_end_seconds: float = Field(gt=0)
    target_start_seconds: float = Field(ge=0)
    target_end_seconds: float = Field(gt=0)


class EventCommitChange(BaseModel):
    """One existing event changed inside a roll/staff commit."""

    event_id: str
    time_seconds: float | None = Field(default=None, ge=0)
    instrument: DrumInstrument | None = None
    velocity: int | None = Field(default=None, ge=1, le=127)
    articulation: Literal["accent","ghost","flam","roll","rimshot","cross_stick","choke","bell","half_open"] | None = None
    clear_articulation: bool = False


class EventCommitRequest(BaseModel):
    """One piano-roll / staff gesture: adds + changes + removals applied
    atomically as a single history revision, so one gesture is one Ctrl+Z
    step (the roll used to persist a gesture as several calls, and undo
    only undid the last sub-call)."""

    added: list[EventCreateRequest] = Field(default_factory=list, max_length=5000)
    changed: list[EventCommitChange] = Field(default_factory=list, max_length=5000)
    removed: list[str] = Field(default_factory=list, max_length=5000)



def initialize_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    with connect_db() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                original_filename TEXT NOT NULL,
                stored_filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS analysis_jobs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id),
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error_message TEXT,
                midi_filename TEXT,
                performance_json TEXT
            )
            """
        )
        cols={r[1] for r in connection.execute("PRAGMA table_info(analysis_jobs)")}
        if "stage" not in cols:
            connection.execute("ALTER TABLE analysis_jobs ADD COLUMN stage TEXT NOT NULL DEFAULT 'queued'")
        if "progress" not in cols:
            connection.execute("ALTER TABLE analysis_jobs ADD COLUMN progress INTEGER NOT NULL DEFAULT 0")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_analysis_jobs_project ON analysis_jobs(project_id, created_at)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS performance_revisions (
                project_id TEXT NOT NULL REFERENCES projects(id),
                revision INTEGER NOT NULL,
                performance_json TEXT NOT NULL,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (project_id, revision)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS performance_history_state (
                project_id TEXT PRIMARY KEY REFERENCES projects(id),
                current_revision INTEGER NOT NULL
            )
            """
        )
        now = utc_now()
        connection.execute(
            """
            UPDATE analysis_jobs
            SET status='failed', updated_at=?,
                error_message='API worker restarted before analysis completed'
            WHERE status IN ('queued', 'running')
            """,
            (now,),
        )
        connection.execute(
            "UPDATE projects SET status='failed' WHERE status='processing'"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_analysis_jobs_single_active
            ON analysis_jobs(project_id)
            WHERE status IN ('queued', 'running')
            """
        )


@app.on_event("startup")
def startup() -> None:
    initialize_storage()


@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    try:
        engine_installed = importlib.util.find_spec("drumscript") is not None
    except (ImportError, ValueError):
        engine_installed = False
    try:
        import resvg_py  # noqa: F401
        import verovio  # noqa: F401

        engraving = "available"
    except Exception as exc:  # noqa: BLE001 - diagnostic surface
        engraving = f"unavailable: {type(exc).__name__}: {exc}"
    return HealthResponse(
        status="ok",
        service="drumai-studio-api",
        transcription_engine="available" if engine_installed else "not_installed",
        pdf_engraving=engraving,
    )


@app.get("/api/projects")
def list_projects(limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    """List recent local projects and the latest analysis state for each."""
    bounded_limit = max(1, min(limit, 100))
    with connect_db() as connection:
        rows = connection.execute(
            """
            SELECT
                projects.id,
                projects.original_filename,
                projects.size_bytes,
                projects.created_at,
                projects.status,
                jobs.id AS latest_job_id,
                jobs.status AS latest_job_status
            FROM projects
            LEFT JOIN analysis_jobs AS jobs
              ON jobs.id = (
                  SELECT id FROM analysis_jobs
                  WHERE project_id=projects.id
                  ORDER BY created_at DESC LIMIT 1
              )
            ORDER BY projects.created_at DESC
            LIMIT ?
            """,
            (bounded_limit,),
        ).fetchall()
    return {"projects": [dict(row) for row in rows]}


@app.delete("/api/projects/{project_id}")
def delete_project(project_id: str) -> dict[str, str]:
    """Delete a local project, its job/history records, and generated files."""
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        project = connection.execute(
            "SELECT stored_filename FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        active = connection.execute(
            "SELECT 1 FROM analysis_jobs WHERE project_id=? "
            "AND status IN ('queued', 'running') LIMIT 1",
            (project_id,),
        ).fetchone()
        if active:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete a project while its analysis job is active.",
            )
        job_ids = [
            row["id"] for row in connection.execute(
                "SELECT id FROM analysis_jobs WHERE project_id=?", (project_id,)
            ).fetchall()
        ]
        connection.execute(
            "DELETE FROM performance_revisions WHERE project_id=?", (project_id,)
        )
        connection.execute(
            "DELETE FROM performance_history_state WHERE project_id=?", (project_id,)
        )
        connection.execute("DELETE FROM analysis_jobs WHERE project_id=?", (project_id,))
        connection.execute("DELETE FROM projects WHERE id=?", (project_id,))

    # Filesystem cleanup happens after the database transaction commits. Only
    # server-generated names from the database are used to build these paths.
    upload_path = (UPLOAD_DIR / project["stored_filename"]).resolve()
    if upload_path.parent == UPLOAD_DIR.resolve():
        upload_path.unlink(missing_ok=True)
    analysis_root = ANALYSIS_DIR.resolve()
    for job_id in job_ids:
        job_path = (analysis_root / job_id).resolve()
        if job_path.parent == analysis_root:
            shutil.rmtree(job_path, ignore_errors=True)
    return {"project_id": project_id, "status": "deleted"}


@app.post("/api/projects", status_code=status.HTTP_201_CREATED)
async def create_project(audio: UploadFile = File(...)) -> dict[str, str | int]:  # noqa: B008
    suffix = Path(audio.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported audio extension. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    project_id = str(uuid.uuid4())
    stored_filename = f"{project_id}{suffix}"
    destination = UPLOAD_DIR / stored_filename
    size = 0
    try:
        with destination.open("wb") as output:
            while chunk := await audio.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Audio file exceeds upload limit.")
                output.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

        with connect_db() as connection:
            connection.execute(
                """
                INSERT INTO projects
                (id, original_filename, stored_filename, size_bytes, created_at, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (project_id, audio.filename or "audio", stored_filename, size, utc_now(), "uploaded"),
            )
        return {
            "id": project_id,
            "filename": audio.filename or "audio",
            "size_bytes": size,
            "status": "uploaded",
        }
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await audio.close()


def _set_job_progress(job_id: str, stage: str, progress: int) -> None:
    with connect_db() as connection:
        connection.execute(
            "UPDATE analysis_jobs SET stage=?, progress=?, updated_at=? WHERE id=?",
            (stage, max(0, min(100, progress)), utc_now(), job_id),
        )


def run_analysis_job(job_id: str) -> None:
    """Execute one job and persist the canonical performance or a failure."""
    with connect_db() as connection:
        job = connection.execute(
            """
            SELECT jobs.id, jobs.project_id, projects.stored_filename
            FROM analysis_jobs AS jobs
            JOIN projects ON projects.id = jobs.project_id
            WHERE jobs.id=?
            """,
            (job_id,),
        ).fetchone()
        if job is None:
            return
        connection.execute(
            "UPDATE analysis_jobs SET status='running', stage='starting', progress=10, updated_at=? WHERE id=?",
            (utc_now(), job_id),
        )
        connection.execute(
            "UPDATE projects SET status='processing' WHERE id=?",
            (job["project_id"],),
        )

    try:
        audio_path = UPLOAD_DIR / job["stored_filename"]
        output_dir = ANALYSIS_DIR / job_id
        # Keep one in-process model inference active to avoid duplicate model
        # loads and unbounded CPU/RAM contention in the single-worker setup.
        _set_job_progress(job_id, 'transcribing', 35)
        with ENGINE_LOCK:
            performance, midi_path = DrumScriptEngine().analyze(audio_path, output_dir)
        _set_job_progress(job_id, 'saving', 90)
        with connect_db() as connection:
            connection.execute(
                """
                UPDATE analysis_jobs
                SET status='completed', stage='completed', progress=100, updated_at=?, error_message=NULL,
                    midi_filename=?, performance_json=?
                WHERE id=?
                """,
                (utc_now(), midi_path.name, performance.model_dump_json(), job_id),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO performance_revisions
                (project_id, revision, performance_json, action, created_at)
                VALUES (?, 0, ?, 'analysis', ?)
                """,
                (job["project_id"], performance.model_dump_json(), utc_now()),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO performance_history_state (project_id, current_revision)
                VALUES (?, 0)
                """,
                (job["project_id"],),
            )
            connection.execute(
                "UPDATE projects SET status='analyzed' WHERE id=?",
                (job["project_id"],),
            )
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {str(exc)[:500]}"
        with connect_db() as connection:
            connection.execute(
                "UPDATE analysis_jobs SET status='failed', stage='failed', updated_at=?, error_message=? WHERE id=?",
                (utc_now(), message, job_id),
            )
            connection.execute(
                "UPDATE projects SET status='failed' WHERE id=?",
                (job["project_id"],),
            )


@app.post("/api/projects/{project_id}/analyze", status_code=status.HTTP_202_ACCEPTED)
def analyze_project(
    project_id: str, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        project = connection.execute(
            "SELECT id FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        active = connection.execute(
            """
            SELECT id FROM analysis_jobs
            WHERE project_id=? AND status IN ('queued', 'running')
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if active:
            raise HTTPException(
                status_code=409,
                detail={"message": "An analysis job is already active.", "job_id": active["id"]},
            )
        job_id = str(uuid.uuid4())
        now = utc_now()
        connection.execute(
            """
            INSERT INTO analysis_jobs (id, project_id, status, created_at, updated_at, stage, progress)
            VALUES (?, ?, 'queued', ?, ?, 'queued', 0)
            """,
            (job_id, project_id, now, now),
        )
        connection.execute("UPDATE projects SET status='queued' WHERE id=?", (project_id,))

    background_tasks.add_task(run_analysis_job, job_id)
    return {"job_id": job_id, "project_id": project_id, "status": "queued", "stage": "queued", "progress": 0}


@app.get("/api/diagnostics/export")
def export_diagnostics() -> PlainTextResponse:
    """Desensitized diagnostic log: no filenames, paths, or audio content."""
    lines = [
        "DrumAI Studio diagnostic log",
        f"generated_at={utc_now()}",
        f"python={sys.version.split()[0]} platform={platform.system()} {platform.machine()}",
    ]
    h = health()
    lines += [f"engine={h.transcription_engine}", f"pdf_engraving={h.pdf_engraving}"]
    with connect_db() as connection:
        for row in connection.execute(
            "SELECT status, COUNT(*) c FROM projects GROUP BY status"):
            lines.append(f"projects.{row['status']}={row['c']}")
        for row in connection.execute(
            "SELECT status, stage, progress, error_message, updated_at "
            "FROM analysis_jobs ORDER BY created_at DESC LIMIT 20"):
            err = (row["error_message"] or "")[:200]
            lines.append(
                f"job status={row['status']} stage={row['stage']} "
                f"progress={row['progress']} updated={row['updated_at']} error={err}")
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        headers={"Content-Disposition": "attachment; filename=drumai-diagnostics.txt"},
    )


@app.get("/api/analysis-jobs/{job_id}")
def get_analysis_job(job_id: str) -> dict[str, Any]:
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT id, project_id, status, created_at, updated_at, error_message, stage, progress
            FROM analysis_jobs WHERE id=?
            """,
            (job_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Analysis job not found.")
    return dict(row)


@app.get("/api/projects/{project_id}/audio")
def get_project_audio(project_id: str) -> FileResponse:
    """Stream the original uploaded audio for playback and timeline synchronization."""
    with connect_db() as connection:
        project = connection.execute(
            "SELECT stored_filename, original_filename FROM projects WHERE id=?",
            (project_id,),
        ).fetchone()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    stored_filename = project["stored_filename"]
    # Only use the server-generated basename stored in SQLite.
    audio_path = (UPLOAD_DIR / stored_filename).resolve()
    if audio_path.parent != UPLOAD_DIR.resolve() or not audio_path.is_file():
        raise HTTPException(status_code=404, detail="Uploaded audio file is missing.")
    import mimetypes

    media_type = mimetypes.guess_type(project["original_filename"])[0] or "application/octet-stream"
    return FileResponse(
        audio_path,
        media_type=media_type,
        filename=Path(project["original_filename"]).name,
        content_disposition_type="inline",
    )


@app.get("/api/projects/{project_id}/performance")
def get_project_performance(project_id: str) -> dict[str, Any]:
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT id, status, performance_json, midi_filename
            FROM analysis_jobs
            WHERE project_id=?
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None or row["status"] != "completed" or not row["performance_json"]:
        raise HTTPException(status_code=404, detail="No completed performance is available.")
    return {
        "job_id": row["id"],
        "status": row["status"],
        "performance": json.loads(row["performance_json"]),
        "midi_filename": row["midi_filename"],
    }


def _load_editable_performance(connection: sqlite3.Connection, project_id: str):
    row = connection.execute(
        """
        SELECT id, performance_json, midi_filename
        FROM analysis_jobs
        WHERE project_id=? AND status='completed' AND performance_json IS NOT NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No completed performance is available.")
    # A row without a recorded MIDI name (e.g. a performance seeded
    # straight into the DB) defaults to the engine's standard name; the
    # save step regenerates the file from the performance JSON, so an
    # edit never fails on a missing derived artifact.
    editable = dict(row)
    editable["midi_filename"] = row["midi_filename"] or "performance.mid"
    return editable, DrumPerformance.model_validate_json(row["performance_json"])


def _save_edited_performance(
    connection: sqlite3.Connection,
    job_id: str,
    midi_filename: str,
    performance: DrumPerformance,
) -> None:
    midi_path = ANALYSIS_DIR / job_id / midi_filename
    # A missing derived MIDI (e.g. a project whose analysis files were
    # cleaned) is regenerated from the performance instead of failing the
    # edit: the performance JSON is the source of truth.
    midi_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = midi_path.with_suffix(".tmp.mid")
    try:
        performance_to_midi(performance, temporary_path)
        temporary_path.replace(midi_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    project = connection.execute(
        "SELECT project_id, performance_json FROM analysis_jobs WHERE id=?", (job_id,)
    ).fetchone()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    project_id = project["project_id"]
    current = connection.execute(
        "SELECT current_revision FROM performance_history_state WHERE project_id=?",
        (project_id,),
    ).fetchone()
    if current is None:
        connection.execute(
            """
            INSERT INTO performance_revisions
            (project_id, revision, performance_json, action, created_at)
            VALUES (?, 0, ?, 'analysis', ?)
            """,
            (project_id, project["performance_json"] or performance.model_dump_json(), utc_now()),
        )
        connection.execute(
            "INSERT INTO performance_history_state (project_id, current_revision) VALUES (?, 0)",
            (project_id,),
        )
        current_revision = 0
    else:
        current_revision = current["current_revision"]
    next_revision = current_revision + 1
    connection.execute(
        "DELETE FROM performance_revisions WHERE project_id=? AND revision>?",
        (project_id, current_revision),
    )
    connection.execute(
        """
        INSERT INTO performance_revisions
        (project_id, revision, performance_json, action, created_at)
        VALUES (?, ?, ?, 'edit', ?)
        """,
        (project_id, next_revision, performance.model_dump_json(), utc_now()),
    )
    connection.execute(
        "UPDATE performance_history_state SET current_revision=? WHERE project_id=?",
        (next_revision, project_id),
    )
    # Cap the history at the newest MAX_HISTORY_REVISIONS revisions:
    # older snapshots are pruned so a long proofing session cannot grow
    # the table without bound. _history_status derives can_undo / can_redo
    # from the surviving MIN/MAX, so pruning needs no other change.
    connection.execute(
        "DELETE FROM performance_revisions WHERE project_id=? AND revision<=?",
        (project_id, next_revision - MAX_HISTORY_REVISIONS),
    )
    connection.execute(
        "UPDATE analysis_jobs SET performance_json=?, updated_at=? WHERE id=?",
        (performance.model_dump_json(), utc_now(), job_id),
    )


@app.post("/api/projects/{project_id}/events", status_code=status.HTTP_201_CREATED)
def add_manual_event(project_id: str, payload: EventCreateRequest) -> dict[str, Any]:
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        event = DrumEvent(
            time_seconds=payload.time_seconds,
            instrument=payload.instrument,
            velocity=payload.velocity,
            source="manual",
            manually_corrected=True,
        )
        try:
            updated = DrumPerformance.model_validate(
                {**performance.model_dump(), "events": [*performance.events, event]}
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {"event": event.model_dump(), "performance": updated.model_dump()}



@app.post("/api/projects/{project_id}/events/copy-bar")
def copy_event_bar(project_id: str, payload: EventBarCopyRequest) -> dict[str, Any]:
    if payload.source_end_seconds <= payload.source_start_seconds:
        raise HTTPException(status_code=422, detail="Source bar end must be after its start.")
    if payload.target_end_seconds <= payload.target_start_seconds:
        raise HTTPException(status_code=422, detail="Target bar end must be after its start.")
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        if payload.source_end_seconds > performance.duration_seconds:
            raise HTTPException(status_code=422, detail="Source bar must be within the song duration.")
        if payload.target_end_seconds > performance.duration_seconds:
            raise HTTPException(status_code=422, detail="Target bar must be within the song duration.")
        originals = [
            event for event in performance.events
            if payload.source_start_seconds <= event.time_seconds < payload.source_end_seconds
        ]
        if not originals:
            raise HTTPException(status_code=422, detail="The source bar contains no drum events.")
        clones: list[DrumEvent] = []
        for event in originals:
            clone_data = event.model_dump()
            clone_data.update({
                "id": str(uuid.uuid4()),
                "time_seconds": payload.target_start_seconds
                + (event.time_seconds - payload.source_start_seconds)
                / (payload.source_end_seconds - payload.source_start_seconds)
                * (payload.target_end_seconds - payload.target_start_seconds),
                "source": "manual",
                "manually_corrected": True,
            })
            clones.append(DrumEvent.model_validate(clone_data))
        if any(event.time_seconds > performance.duration_seconds for event in clones):
            raise HTTPException(status_code=422, detail="Pasted bar would exceed the song duration.")
        try:
            updated = DrumPerformance.model_validate({
                **performance.model_dump(),
                "events": [*performance.events, *clones],
            })
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {
        "copied_count": len(originals),
        "pasted_count": len(clones),
        "events": [event.model_dump() for event in clones],
        "performance": updated.model_dump(),
    }


@app.post("/api/projects/{project_id}/events/duplicate")
def duplicate_events(project_id: str, payload: EventDuplicateRequest) -> dict[str, Any]:
    if len(set(payload.event_ids)) != len(payload.event_ids):
        raise HTTPException(status_code=422, detail="event_ids must be unique.")
    selected = set(payload.event_ids)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        originals = [event for event in performance.events if event.id in selected]
        if len(originals) != len(selected):
            raise HTTPException(status_code=404, detail="One or more drum events were not found.")
        duplicates: list[DrumEvent] = []
        for repeat in range(1, payload.repeat_count + 1):
            offset = payload.interval_seconds * repeat
            for event in originals:
                clone_data = event.model_dump()
                clone_data.update({
                    "id": str(uuid.uuid4()),
                    "time_seconds": event.time_seconds + offset,
                    "source": "manual",
                    "manually_corrected": True,
                })
                duplicates.append(DrumEvent.model_validate(clone_data))
        if any(event.time_seconds > performance.duration_seconds for event in duplicates):
            raise HTTPException(
                status_code=422,
                detail="Duplicated events must remain within the song duration.",
            )
        try:
            updated = DrumPerformance.model_validate({
                **performance.model_dump(),
                "events": [*performance.events, *duplicates],
            })
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {
        "duplicated_count": len(duplicates),
        "events": [event.model_dump() for event in duplicates],
        "performance": updated.model_dump(),
    }


@app.patch("/api/projects/{project_id}/events/batch")
def batch_update_events(project_id: str, payload: EventBatchRequest) -> dict[str, Any]:
    if payload.time_offset_seconds is None and payload.instrument is None:
        raise HTTPException(
            status_code=422,
            detail="At least one of time_offset_seconds or instrument must be provided.",
        )
    if len(set(payload.event_ids)) != len(payload.event_ids):
        raise HTTPException(status_code=422, detail="event_ids must be unique.")
    selected = set(payload.event_ids)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        found = {event.id for event in performance.events if event.id in selected}
        if found != selected:
            raise HTTPException(status_code=404, detail="One or more drum events were not found.")
        events = [
            event.model_copy(update={
                **(
                    {"time_seconds": event.time_seconds + payload.time_offset_seconds}
                    if payload.time_offset_seconds is not None else {}
                ),
                **({"instrument": payload.instrument} if payload.instrument is not None else {}),
                "source": "manual",
                "manually_corrected": True,
            }) if event.id in selected else event
            for event in performance.events
        ]
        if any(event.time_seconds < 0 for event in events):
            raise HTTPException(
                status_code=422,
                detail="A batch time shift cannot move drum events before time zero.",
            )
        try:
            updated = DrumPerformance.model_validate({**performance.model_dump(), "events": events})
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {"updated_event_ids": payload.event_ids, "performance": updated.model_dump()}


@app.delete("/api/projects/{project_id}/events/batch")
def batch_delete_events(project_id: str, payload: EventBatchRequest) -> dict[str, Any]:
    if len(set(payload.event_ids)) != len(payload.event_ids):
        raise HTTPException(status_code=422, detail="event_ids must be unique.")
    selected = set(payload.event_ids)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        found = {event.id for event in performance.events if event.id in selected}
        if found != selected:
            raise HTTPException(status_code=404, detail="One or more drum events were not found.")
        updated = DrumPerformance.model_validate({
            **performance.model_dump(),
            "events": [event for event in performance.events if event.id not in selected],
        })
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {"deleted_event_ids": payload.event_ids, "performance": updated.model_dump()}


@app.post("/api/projects/{project_id}/events/commit")
def commit_roll_events(project_id: str, payload: EventCommitRequest) -> dict[str, Any]:
    """Apply one piano-roll / staff gesture atomically as ONE history revision.

    A roll gesture used to reach the backend as several calls (adds, batch
    moves, velocity patches, deletes), so one Ctrl+Z only undid the last
    sub-call. A commit applies added + changed + removed in one transaction
    and saves a single revision, so one gesture is one undo step. Nothing
    is persisted when any part fails validation (the transaction rolls
    back), matching the other batch endpoints.
    """
    if not payload.added and not payload.changed and not payload.removed:
        raise HTTPException(
            status_code=422,
            detail="A commit must add, change or remove at least one drum event.",
        )
    if len(set(payload.removed)) != len(payload.removed):
        raise HTTPException(status_code=422, detail="Removed event ids must be unique.")
    change_ids = [change.event_id for change in payload.changed]
    if len(set(change_ids)) != len(change_ids):
        raise HTTPException(status_code=422, detail="Changed event ids must be unique.")
    if any(
        change.time_seconds is None and change.instrument is None and change.velocity is None and change.articulation is None and not change.clear_articulation
        for change in payload.changed
    ):
        raise HTTPException(
            status_code=422, detail="Each changed event must set at least one field."
        )
    if set(change_ids) & set(payload.removed):
        raise HTTPException(
            status_code=422,
            detail="An event cannot be both changed and removed in one commit.",
        )
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        known = {event.id for event in performance.events}
        missing = [
            event_id
            for event_id in [*change_ids, *payload.removed]
            if event_id not in known
        ]
        if missing:
            raise HTTPException(
                status_code=404, detail="One or more drum events were not found."
            )
        removed = set(payload.removed)
        changes_by_id = {change.event_id: change for change in payload.changed}
        updated_events: list[DrumEvent] = []
        for event in performance.events:
            if event.id in removed:
                continue
            change = changes_by_id.get(event.id)
            if change is None:
                updated_events.append(event)
                continue
            updated_events.append(
                event.model_copy(
                    update={
                        **(
                            {"time_seconds": change.time_seconds}
                            if change.time_seconds is not None
                            else {}
                        ),
                        **(
                            {"instrument": change.instrument}
                            if change.instrument is not None
                            else {}
                        ),
                        **(
                            {"velocity": change.velocity}
                            if change.velocity is not None
                            else {}
                        ),
                        **({"articulation": None} if change.clear_articulation else {"articulation": change.articulation} if change.articulation is not None else {}),
                        "source": "manual",
                        "manually_corrected": True,
                    }
                )
            )
        for new in payload.added:
            updated_events.append(
                DrumEvent(
                    time_seconds=new.time_seconds,
                    instrument=new.instrument,
                    velocity=new.velocity, articulation=new.articulation,
                    source="manual",
                    manually_corrected=True,
                )
            )
        try:
            updated = DrumPerformance.model_validate(
                {**performance.model_dump(), "events": updated_events}
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {
        "added_count": len(payload.added),
        "changed_count": len(payload.changed),
        "removed_count": len(payload.removed),
        "performance": updated.model_dump(),
    }



@app.patch("/api/projects/{project_id}/events/{event_id}")
def update_manual_event(
    project_id: str, event_id: str, payload: EventUpdateRequest
) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if changes.pop("clear_articulation", False):
        changes["articulation"] = None
    if not changes:
        raise HTTPException(status_code=422, detail="At least one event field must be provided.")
    if any(value is None for k, value in changes.items() if k != "articulation"):
        raise HTTPException(status_code=422, detail="Event fields cannot be null.")
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        events = []
        found = False
        for event in performance.events:
            if event.id == event_id:
                found = True
                events.append(
                    event.model_copy(
                        update={**changes, "source": "manual", "manually_corrected": True}
                    )
                )
            else:
                events.append(event)
        if not found:
            raise HTTPException(status_code=404, detail="Drum event not found.")
        try:
            updated = DrumPerformance.model_validate(
                {**performance.model_dump(), "events": events}
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {
        "event": next(event.model_dump() for event in updated.events if event.id == event_id),
        "performance": updated.model_dump(),
    }


@app.delete("/api/projects/{project_id}/events/{event_id}")
def delete_manual_event(project_id: str, event_id: str) -> dict[str, Any]:
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, performance = _load_editable_performance(connection, project_id)
        events = [event for event in performance.events if event.id != event_id]
        if len(events) == len(performance.events):
            raise HTTPException(status_code=404, detail="Drum event not found.")
        updated = DrumPerformance.model_validate(
            {**performance.model_dump(), "events": events}
        )
        _save_edited_performance(connection, row["id"], row["midi_filename"], updated)
    return {"deleted_event_id": event_id, "performance": updated.model_dump()}




def _history_status(connection: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    state = connection.execute(
        "SELECT current_revision FROM performance_history_state WHERE project_id=?",
        (project_id,),
    ).fetchone()
    if state is None:
        return {"current_revision": 0, "can_undo": False, "can_redo": False}
    current = state["current_revision"]
    bounds = connection.execute(
        "SELECT MIN(revision) AS first_revision, MAX(revision) AS last_revision "
        "FROM performance_revisions WHERE project_id=?",
        (project_id,),
    ).fetchone()
    return {
        "current_revision": current,
        "can_undo": bounds["first_revision"] is not None and current > bounds["first_revision"],
        "can_redo": bounds["last_revision"] is not None and current < bounds["last_revision"],
    }


@app.get("/api/projects/{project_id}/history")
def get_project_history(project_id: str) -> dict[str, Any]:
    with connect_db() as connection:
        exists = connection.execute("SELECT id FROM projects WHERE id=?", (project_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        return _history_status(connection, project_id)


def _save_edited_performance_without_history(
    connection: sqlite3.Connection,
    job_id: str,
    midi_filename: str,
    performance: DrumPerformance,
) -> None:
    midi_path = ANALYSIS_DIR / job_id / midi_filename
    midi_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = midi_path.with_suffix(".tmp.mid")
    try:
        performance_to_midi(performance, temporary_path)
        temporary_path.replace(midi_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    connection.execute(
        "UPDATE analysis_jobs SET performance_json=?, updated_at=? WHERE id=?",
        (performance.model_dump_json(), utc_now(), job_id),
    )


def _move_history(project_id: str, direction: int) -> dict[str, Any]:
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row, _ = _load_editable_performance(connection, project_id)
        state = connection.execute(
            "SELECT current_revision FROM performance_history_state WHERE project_id=?",
            (project_id,),
        ).fetchone()
        if state is None:
            raise HTTPException(status_code=409, detail="No edit history is available.")
        target = state["current_revision"] + direction
        revision = connection.execute(
            "SELECT performance_json FROM performance_revisions WHERE project_id=? AND revision=?",
            (project_id, target),
        ).fetchone()
        if revision is None:
            raise HTTPException(status_code=409, detail="No further undo/redo action is available.")
        restored = DrumPerformance.model_validate_json(revision["performance_json"])
        _save_edited_performance_without_history(
            connection, row["id"], row["midi_filename"], restored
        )
        connection.execute(
            "UPDATE performance_history_state SET current_revision=? WHERE project_id=?",
            (target, project_id),
        )
        history = _history_status(connection, project_id)
    return {"performance": restored.model_dump(), **history}


@app.post("/api/projects/{project_id}/undo")
def undo_project_edit(project_id: str) -> dict[str, Any]:
    return _move_history(project_id, -1)


@app.post("/api/projects/{project_id}/redo")
def redo_project_edit(project_id: str) -> dict[str, Any]:
    return _move_history(project_id, 1)


@app.get("/api/projects/{project_id}/musicxml")
def download_project_musicxml(
    project_id: str, instrument: DrumInstrument | None = None
) -> Response:
    """Export MusicXML, optionally filtered to one drum voice."""
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT performance_json, projects.original_filename
            FROM analysis_jobs
            JOIN projects ON projects.id = analysis_jobs.project_id
            WHERE analysis_jobs.project_id=? AND analysis_jobs.status='completed' AND performance_json IS NOT NULL
            ORDER BY analysis_jobs.created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No completed performance is available.")
    performance = _filter_performance_instrument(
        DrumPerformance.model_validate_json(row["performance_json"]), instrument
    )
    try:
        musicxml = performance_to_musicxml(performance)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    suffix = _instrument_export_suffix(instrument)
    return Response(
        content=musicxml,
        media_type="application/vnd.recordare.musicxml+xml",
        headers={
            "Content-Disposition": f'attachment; filename="{project_id}-{suffix}.musicxml"'
        },
    )


@app.get("/api/projects/{project_id}/pdf")
def download_project_pdf(
    project_id: str, measures_per_system: int = 4,
    instrument: DrumInstrument | None = None,
) -> Response:
    """Export a printable PDF, optionally filtered to one drum voice."""
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT performance_json, projects.original_filename
            FROM analysis_jobs
            JOIN projects ON projects.id = analysis_jobs.project_id
            WHERE analysis_jobs.project_id=? AND analysis_jobs.status='completed'
              AND performance_json IS NOT NULL
            ORDER BY analysis_jobs.created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No completed performance is available.")
    if measures_per_system not in {4, 5}:
        raise HTTPException(status_code=422, detail="measures_per_system must be 4 or 5.")
    performance = _filter_performance_instrument(
        DrumPerformance.model_validate_json(row["performance_json"]), instrument
    )
    suffix = _instrument_export_suffix(instrument)
    try:
        pdf = performance_to_pdf(
            performance, title=f"{Path(row['original_filename']).stem} — {suffix} Drum Score",
            measures_per_system=measures_per_system,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{project_id}-{suffix}.pdf"'},
    )


@app.get("/api/projects/{project_id}/bundle")
def download_project_bundle(project_id: str, measures_per_system: int = 4) -> Response:
    """Download a portable archive of the source audio and latest editable outputs."""
    if measures_per_system not in {4, 5}:
        raise HTTPException(status_code=422, detail="measures_per_system must be 4 or 5.")
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT projects.original_filename, projects.stored_filename,
                   jobs.id AS job_id, jobs.performance_json, jobs.midi_filename
            FROM projects
            JOIN analysis_jobs AS jobs ON jobs.project_id = projects.id
            WHERE projects.id=? AND jobs.status='completed'
              AND jobs.performance_json IS NOT NULL
            ORDER BY jobs.created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No completed performance is available.")

    source_name = row["stored_filename"]
    midi_name = row["midi_filename"]
    if Path(source_name).name != source_name or not midi_name or Path(midi_name).name != midi_name:
        raise HTTPException(status_code=500, detail="Stored project artifact filename is invalid.")
    source_path = UPLOAD_DIR / source_name
    midi_path = ANALYSIS_DIR / row["job_id"] / midi_name
    if not source_path.is_file():
        raise HTTPException(status_code=404, detail="Original uploaded audio is missing.")
    if not midi_path.is_file():
        raise HTTPException(status_code=404, detail="Generated MIDI file is missing.")

    performance = DrumPerformance.model_validate_json(row["performance_json"])
    try:
        musicxml = performance_to_musicxml(performance)
        pdf = performance_to_pdf(
            performance, title=f"{Path(row['original_filename']).stem} - Drum Score",
            measures_per_system=measures_per_system,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    archive = BytesIO()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr("performance.json", performance.model_dump_json(indent=2))
        bundle.writestr("score.musicxml", musicxml)
        bundle.writestr("score.pdf", pdf)
        bundle.write(midi_path, arcname="performance.mid")
        bundle.write(source_path, arcname=f"source/{Path(row['original_filename']).name}")
        bundle.writestr("README.txt", "DrumAI Studio project archive\nperformance.json: canonical events and tempo map\nperformance.mid: GM percussion MIDI\nscore.musicxml: editable notation interchange\nscore.pdf: printable score\nsource/: original uploaded audio\n")

    return Response(
        content=archive.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{project_id}-drumai-project.zip"',},
    )

@app.post("/api/projects/{project_id}/project-file")
def export_project_file(
    project_id: str, payload: ProjectFileExportRequest | None = None
) -> Response:
    """Export the re-editable .drumai.json project file: audio reference,
    full canonical event list, tempo map, the history revision it came
    from, and the annotation state. Contains no audio bytes."""
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT projects.original_filename, jobs.performance_json
            FROM projects
            JOIN analysis_jobs AS jobs ON jobs.project_id = projects.id
            WHERE projects.id=? AND jobs.status='completed'
              AND jobs.performance_json IS NOT NULL
            ORDER BY jobs.created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404, detail="No completed performance is available."
            )
        history = _history_status(connection, project_id)
    performance = DrumPerformance.model_validate_json(row["performance_json"])
    annotation = payload.annotation if payload else ProjectFileAnnotation()
    project_file = build_project_file(
        project_id,
        row["original_filename"],
        performance,
        history["current_revision"],
        annotation,
    )
    return Response(
        content=project_file.model_dump_json(indent=2),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{project_id}.drumai.json"'
        },
    )


@app.post("/api/projects/{project_id}/project-file/import")
async def import_project_file(
    project_id: str, project_file: UploadFile = File(...)  # noqa: B008
) -> dict[str, Any]:
    """Restore a project from a .drumai.json file. The file's audio must
    match this project (same project id and original filename); if the
    audio differs, upload it as a new project, run one analysis, then
    import the file there. The import replaces the current performance
    as a new history revision, so undo still reaches the pre-import
    state. Event ids, sources and manually_corrected flags are kept
    verbatim, so a round-trip is lossless."""
    raw = await project_file.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=422, detail="Project file is not valid JSON."
        ) from exc
    try:
        parsed = ProjectFile.model_validate(data)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"Project file failed validation: {exc}"
        ) from exc
    if parsed.audio.project_id != project_id:
        raise HTTPException(
            status_code=422,
            detail=f"Project file belongs to project {parsed.audio.project_id}, "
            f"not {project_id}. Import it into its own project, or upload "
            "the audio as a new project and import the file there.",
        )
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        project = connection.execute(
            "SELECT original_filename FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        if parsed.audio.original_filename != project["original_filename"]:
            raise HTTPException(
                status_code=422,
                detail=f"Project file audio is {parsed.audio.original_filename}, "
                f"but this project holds {project['original_filename']}. "
                "Import the file into the project that holds that audio.",
            )
        row, _ = _load_editable_performance(connection, project_id)
        try:
            performance = parsed.to_performance()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_edited_performance(connection, row["id"], row["midi_filename"], performance)
        history = _history_status(connection, project_id)
    return {
        "project_id": project_id,
        "imported_event_count": len(performance.events),
        "history_revision": history["current_revision"],
        "annotation": parsed.annotation.model_dump(),
    }


@app.get("/api/projects/{project_id}/annotation.csv")
def download_annotation_csv(
    project_id: str, instrument: DrumInstrument | None = None
) -> Response:
    """Export the current (corrected) events as a reference CSV in the
    format scripts/evaluate_midi.py accepts: onset_seconds,instrument.
    Whatever the editor currently holds is the reference, so correct in
    annotation mode first, then export."""
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT performance_json
            FROM analysis_jobs
            WHERE project_id=? AND status='completed' AND performance_json IS NOT NULL
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404, detail="No completed performance is available."
        )
    performance = _filter_performance_instrument(
        DrumPerformance.model_validate_json(row["performance_json"]), instrument
    )
    suffix = _instrument_export_suffix(instrument)
    return Response(
        content=annotation_csv_text(performance),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{project_id}-{suffix}-reference.csv"'
        },
    )


@app.get("/api/projects/{project_id}/midi")
def download_project_midi(
    project_id: str, instrument: DrumInstrument | None = None
) -> Response:
    """Generate MIDI from canonical events, optionally for one drum voice."""
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT performance_json
            FROM analysis_jobs
            WHERE project_id=? AND status='completed' AND performance_json IS NOT NULL
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No completed performance is available.")
    performance = _filter_performance_instrument(
        DrumPerformance.model_validate_json(row["performance_json"]), instrument
    )
    suffix = _instrument_export_suffix(instrument)
    try:
        with tempfile.TemporaryDirectory() as temporary_directory:
            midi_path = Path(temporary_directory) / f"{suffix}.mid"
            performance_to_midi(performance, midi_path)
            midi_content = midi_path.read_bytes()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"MIDI export failed: {exc}") from exc
    return Response(
        content=midi_content,
        media_type="audio/midi",
        headers={"Content-Disposition": f'attachment; filename="{project_id}-{suffix}.mid"'},
    )


# Mac app: serve the built frontend same-origin when the launcher points
# DRUMAI_FRONTEND_DIST at the bundled dist. Unset in dev (Vite serves UI).
_frontend_dist = os.environ.get("DRUMAI_FRONTEND_DIST")
if _frontend_dist and Path(_frontend_dist).is_dir():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=_frontend_dist, html=True), name="frontend")
