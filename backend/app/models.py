import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String,
    UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class _Common:
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),  # distinct per insert, even within one transaction
    )


class Organization(_Common, Base):
    __tablename__ = "organizations"
    __table_args__ = (UniqueConstraint("name", name="uq_organizations_name"),)

    name: Mapped[str] = mapped_column(String(255))

    def __init__(self, **kw):
        kw.setdefault("id", uuid.uuid4())
        kw.setdefault("organization_id", kw["id"])
        super().__init__(**kw)


class Project(_Common, Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("privacy_mode in ('full_ai','tools_only')", name="ck_projects_privacy_mode"),
        CheckConstraint("source_type in ('github','zip')", name="ck_projects_source_type"),
    )

    name: Mapped[str] = mapped_column(String(255))
    source_type: Mapped[str] = mapped_column(String(16))
    github_repo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    privacy_mode: Mapped[str] = mapped_column(
        String(16), default="full_ai", server_default="full_ai"
    )

    snapshots: Mapped[list["Snapshot"]] = relationship(back_populates="project")


class Snapshot(_Common, Base):
    __tablename__ = "snapshots"
    __table_args__ = (
        CheckConstraint("status in ('ready','failed')", name="ck_snapshots_status"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    source_ref: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16))
    stack: Mapped[dict] = mapped_column(JSON, default=dict)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)

    project: Mapped[Project] = relationship(back_populates="snapshots")
    files: Mapped[list["SnapshotFile"]] = relationship(
        back_populates="snapshot", order_by="SnapshotFile.path"
    )


class SnapshotFile(_Common, Base):
    __tablename__ = "snapshot_files"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "path", name="uq_snapshot_files_snapshot_id_path"),
    )

    snapshot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("snapshots.id"), index=True)
    path: Mapped[str] = mapped_column(String(1024))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    is_binary: Mapped[bool] = mapped_column(Boolean, default=False)

    snapshot: Mapped[Snapshot] = relationship(back_populates="files")
