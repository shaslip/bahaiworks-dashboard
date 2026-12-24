from datetime import datetime
from typing import Optional
from sqlalchemy import create_engine, String, Integer, BigInteger, Float, Boolean, Text, DateTime, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session
from src.config import DB_PATH

# 1. Setup the Database Engine (SQLAlchemy 2.0 style)
engine = create_engine(f"sqlite:///{DB_PATH}", echo=False, connect_args={'timeout': 15})

# Enable WAL mode for better SQLite concurrency
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()

# 2. Define the Base Class
class Base(DeclarativeBase):
    pass

# 3. Define the Document Table
class Document(Base):
    __tablename__ = "documents"

    # Identity
    id: Mapped[int] = mapped_column(primary_key=True)
    file_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    file_path: Mapped[str] = mapped_column(String(500))  # Full local path
    
    # Metadata
    filename: Mapped[str] = mapped_column(String(255))
    language: Mapped[Optional[str]] = mapped_column(String(10), nullable=True) # 'DE' or 'EN'
    
    # AI Evaluation (Populated by Gemini)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    priority_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True) # 1-10
    ai_justification: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    
    # Workflow Status
    status: Mapped[str] = mapped_column(String(20), default="PENDING") 
    # Options: PENDING, PROCESSED, DIGITIZED, IGNORED
    
    last_updated: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    def __repr__(self):
        return f"<Document(filename='{self.filename}', status='{self.status}')>"


class TranscriptionJob(Base):
    __tablename__ = "transcription_jobs"

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_group_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    model_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)

    # Media source info
    input_url: Mapped[str] = mapped_column(Text)
    source_site: Mapped[str] = mapped_column(String(20), default="bahaimedia")
    media_filename: Mapped[str] = mapped_column(Text, index=True)
    media_direct_url: Mapped[str] = mapped_column(Text)
    media_mime: Mapped[str] = mapped_column(String(80), default="")
    media_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    media_duration_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    language_code: Mapped[str] = mapped_column(String(16), default="en", index=True)

    # Targets & options
    target_transcript_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    target_timedtext_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    generate_transcript: Mapped[bool] = mapped_column(Boolean, default=True)
    generate_subtitles: Mapped[bool] = mapped_column(Boolean, default=True)
    header_meta_json: Mapped[str] = mapped_column(Text, default="{}")

    # Existing wiki snapshots at job creation time
    existing_transcript_rev_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    existing_transcript_ts_level: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    existing_transcript_wikitext: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    existing_timedtext_rev_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    existing_timedtext_srt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Execution & progress
    status: Mapped[str] = mapped_column(String(24), default="PENDING", index=True)
    progress_pct: Mapped[int] = mapped_column(Integer, default=0)
    progress_stage: Mapped[str] = mapped_column(Text, default="Queued")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    chunks_completed: Mapped[int] = mapped_column(Integer, default=0)

    # Usage & cost
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    candidate_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)

    # Generated / editable drafts
    transcript_wikitext: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    subtitles_srt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Publish tracking
    published_transcript_rev_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    published_transcript_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    published_timedtext_rev_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    published_timedtext_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    file_backlink_added: Mapped[bool] = mapped_column(Boolean, default=False)

    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<TranscriptionJob(job_id='{self.job_id}', media='{self.media_filename}', status='{self.status}')>"


# 4. Initialization Function
def init_db():
    """Creates the tables if they don't exist."""
    Base.metadata.create_all(engine)
    print(f"Database initialized at: {DB_PATH}")

if __name__ == "__main__":
    init_db()
