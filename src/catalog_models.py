"""Additive archaeology catalogue. The report/OCR tables remain authoritative."""
from sqlalchemy import ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models import Base, _new_uuid


class CatalogRecord(Base):
    __tablename__ = "catalog_records"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    label: Mapped[str] = mapped_column(String(255), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    fields: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="draft", index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    legacy_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), unique=True)
    source_work_id: Mapped[str | None] = mapped_column(
        ForeignKey("works.id", ondelete="SET NULL"), unique=True)


class CatalogIdentifier(Base):
    __tablename__ = "catalog_identifiers"
    __table_args__ = (UniqueConstraint("scheme", "scope", "key", name="uq_catalog_identifier"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    record_id: Mapped[str] = mapped_column(ForeignKey("catalog_records.id", ondelete="CASCADE"))
    scheme: Mapped[str] = mapped_column(String(32))
    scope: Mapped[str] = mapped_column(String(160))
    value: Mapped[str] = mapped_column(String(160))
    key: Mapped[str] = mapped_column(String(160))
    evidence: Mapped[str] = mapped_column(Text, default="")


class CatalogRelation(Base):
    __tablename__ = "catalog_relations"
    __table_args__ = (UniqueConstraint("subject_id", "relation", "object_id", name="uq_catalog_relation"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    subject_id: Mapped[str] = mapped_column(ForeignKey("catalog_records.id", ondelete="CASCADE"))
    relation: Mapped[str] = mapped_column(String(32))
    object_id: Mapped[str] = mapped_column(ForeignKey("catalog_records.id", ondelete="CASCADE"))
    evidence: Mapped[str] = mapped_column(Text, default="")


class CatalogEvidence(Base):
    __tablename__ = "catalog_evidence"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    record_id: Mapped[str] = mapped_column(ForeignKey("catalog_records.id", ondelete="CASCADE"))
    canvas_id: Mapped[str | None] = mapped_column(ForeignKey("canvases.id", ondelete="SET NULL"))
    region_id: Mapped[str | None] = mapped_column(ForeignKey("artifact_image_regions.id", ondelete="SET NULL"))
    citation: Mapped[str] = mapped_column(Text, default="")
    xywh: Mapped[list | None] = mapped_column(JSON, nullable=True)

