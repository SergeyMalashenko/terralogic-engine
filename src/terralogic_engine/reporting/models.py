"""Typed contracts for report generation and persisted Markdown artifacts."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from terralogic_engine.analytics.models import (
    IntersectionSummary,
    NearestObject,
    SpatialRelation,
)
from terralogic_engine.domain.models import ReceiptStatus, SourceName


class VriReportContext(BaseModel):
    """ВРИ, разрешённый по классификатору П/0412 (обогащение source fact)."""

    code: str
    name: str
    description: str = ""
    act_number: str
    revision_date: str  # ISO


class ParcelReportContext(BaseModel):
    """Compact federal parcel passport without its heavy GeoJSON contour."""

    cadastral_number: str
    address: str | None = None
    status: str | None = None
    declared_area_m2: float | None = None
    calculated_area_m2: float
    land_category: str | None = None
    permitted_use: str | None = None
    permitted_use_vri: VriReportContext | None = None
    cadastral_value_rub: float | None = None
    geometry_type: str


class SearchAreaReportContext(BaseModel):
    """Search-area parameters shared by OSM and 2GIS."""

    parcel_minimum_radius_m: float
    margin_m: int
    search_radius_m: float


class LegalActReportContext(BaseModel):
    """Published legal-act attributes attached to one NSPD zone."""

    name: str | None = None
    number: str | None = None
    date: str | None = None
    issuer: str | None = None


class ZouitReportContext(BaseModel):
    """One ZOUIT with source attributes and deterministic intersection metrics."""

    feature_id: str
    source: SourceName
    name: str
    registry_number: str | None = None
    zone_type: str | None = None
    registration_date: str | None = None
    restrictions: str | None = None
    legal_act: LegalActReportContext | None = None
    relation: SpatialRelation
    intersection_area_m2: float
    parcel_coverage_percent: float
    zone_coverage_percent: float


class InfrastructureObjectContext(BaseModel):
    """A bounded example object retained for a transport category."""

    feature_id: str
    name: str
    distance_to_search_point_m: float | None = None


class TransportCategoryContext(BaseModel):
    """Collected 2GIS transport inventory; no parcel-distance claim is made."""

    group: str
    group_name: str
    category: str
    category_name: str
    object_count: int = Field(ge=0)
    examples: list[InfrastructureObjectContext] = Field(default_factory=list)
    distance_basis: Literal["search_point"] = "search_point"


class RoadClassContext(BaseModel):
    """Count and bounded names for one collected OSM highway class."""

    road_class: str
    road_class_name: str
    object_count: int = Field(ge=0)
    named_examples: list[str] = Field(default_factory=list)


class PermittedUseReportContext(BaseModel):
    """One permitted-use rule reported for an RGIS planning zone."""

    code: str | None = None
    name: str | None = None
    area_min: str | None = None
    area_max: str | None = None
    margin: str | None = None
    building_percentage: str | None = None


class PzzZoneCardReportContext(BaseModel):
    """Карточка территориальной зоны ПЗЗ (слой 379 РГИС, card/main + terZone).

    Официальный состав ВРИ без параметров: используется как fallback,
    когда карточка участка (parcel_usage) перечня ВРИ не содержит.
    """

    feature_id: str
    zone_code: str | None = None
    zone_name: str | None = None
    description: str | None = None
    common_requirements: str | None = None
    zone_class_rr: str | None = None
    regulation_article: str | None = None
    usages_main: list[PermittedUseReportContext] = Field(default_factory=list)
    usages_aux: list[PermittedUseReportContext] = Field(default_factory=list)
    usages_conditional: list[PermittedUseReportContext] = Field(default_factory=list)


class ParcelPlanningZoneReportContext(BaseModel):
    """RGIS planning zone assigned to the parcel with its permitted uses."""

    feature_id: str
    zone: str | None = None
    name: str | None = None
    area_m2: float | None = None
    parcel_coverage_percent: float | None = None
    account_number: str | None = None
    external_usage: str | None = None
    permitted_uses: list[PermittedUseReportContext] = Field(default_factory=list)


class UrbanPlanningObjectReportContext(BaseModel):
    """Bounded reference to one object from an RGIS planning layer."""

    feature_id: str
    source_id: str
    name: str
    relation: SpatialRelation | None = None


class UrbanPlanningReportContext(BaseModel):
    """Regional planning facts supplied to the reporting model without GeoJSON."""

    source: Literal["rgis"] = "rgis"
    collected: bool = False
    provider_completeness_known: bool = False
    parcel_zones: list[ParcelPlanningZoneReportContext] = Field(default_factory=list)
    pzz_territorial_zones: list[UrbanPlanningObjectReportContext] = Field(
        default_factory=list
    )
    pzz_zone_cards: list[PzzZoneCardReportContext] = Field(default_factory=list)
    gpzu: list[UrbanPlanningObjectReportContext] = Field(default_factory=list)
    planning_projects: list[UrbanPlanningObjectReportContext] = Field(
        default_factory=list
    )
    surveying_projects: list[UrbanPlanningObjectReportContext] = Field(
        default_factory=list
    )


# Ячейки вида «3 эт. – 40%» из старых извлечений geodocs несут два
# параметра: предельную этажность и процент застройки. Встречаются и
# серии «1 эт. - 59,0%2 эт. - 50,8%...» — доля застройки по этажности;
# скаляры тогда снимаются по максимальной этажности (самый строгий
# процент). Точка после «эт» обязательна: «этажей» в описаниях не
# считается маркером. Логика зеркалит валидатор geodocs VriItem.
_FLOORS_PCT_RE = re.compile(
    r"(\d{1,2})\s*эт\.\s*[-–—]?\s*(\d{1,3}(?:[.,]\d+)?\s*%?)"
)
_FLOORS_MARKER_RE = re.compile(r"(\d{1,2})\s*эт\.")


class DocumentVriItemContext(BaseModel):
    """One bounded row of a permitted-use table extracted from a document."""

    row: str | None = None
    code: str | None = None
    name: str | None = None
    area_min: int | float | str | None = None
    area_max: int | float | str | None = None
    building_percentage: int | float | str | None = None
    max_floors: int | float | str | None = None
    margin: int | float | str | None = None

    @model_validator(mode="after")
    def _split_floors_from_percentage(self) -> DocumentVriItemContext:
        if self.max_floors is not None or not isinstance(
            self.building_percentage, str
        ):
            return self
        text = self.building_percentage
        pairs = [
            (int(floors), pct.strip())
            for floors, pct in _FLOORS_PCT_RE.findall(text)
        ]
        if pairs:
            top_floors, top_pct = max(pairs, key=lambda pair: pair[0])
            self.max_floors = top_floors
            self.building_percentage = top_pct or None
            return self
        marker = _FLOORS_MARKER_RE.search(text)
        if marker is None:
            return self
        self.max_floors = int(marker.group(1))
        self.building_percentage = None
        return self


class DocumentVriZoneContext(BaseModel):
    """Extraction result for one territorial zone code."""

    zone_code: str
    found: bool
    zone_name: str | None = None
    zone_description: str | None = None
    items: list[DocumentVriItemContext] = Field(default_factory=list)


class PzzDocumentContext(BaseModel):
    """Bounded PZZ document summary with its extracted zone tables."""

    number: str | None = None
    version_date: str | None = None
    files: list[str] = Field(default_factory=list)
    zones: list[DocumentVriZoneContext] = Field(default_factory=list)


class GeneralPlanDocumentContext(BaseModel):
    """Bounded general-plan document summary."""

    number: str | None = None
    version_date: str | None = None
    status: str | None = None
    files: list[str] = Field(default_factory=list)


class ZouitRegimeDocumentContext(BaseModel):
    """Regime of one ZOUIT zone sourced from its legal act document."""

    registry_number: str | None = None
    name: str | None = None
    zone_type: str | None = None
    registration_date: str | None = None
    restrictions: str | None = None
    document_number: str | None = None


class DocumentReportContext(BaseModel):
    """Document-contour facts: PZZ/ВРИ tables and ZOUIT regimes, no GeoJSON."""

    pzz: PzzDocumentContext | None = None
    general_plans: list[GeneralPlanDocumentContext] = Field(default_factory=list)
    zouit_regimes: list[ZouitRegimeDocumentContext] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    partial: bool = False


class SourceEvidenceContext(BaseModel):
    """Provenance for one immutable source snapshot."""

    source: SourceName
    snapshot_id: str
    retrieved_at: datetime
    adapter_version: str
    content_sha256: str


class ReportSectionTemplate(BaseModel):
    """One ordered section required by a report template."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    order: int = Field(ge=1)
    heading: str
    purpose: str
    required: bool = True


class ReportTemplate(BaseModel):
    """Independent, immutable, and versioned report-format entity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    template_id: str
    version: str
    name: str
    description: str
    language: Literal["ru"] = "ru"
    output_format: Literal["markdown"] = "markdown"
    sections: tuple[ReportSectionTemplate, ...]
    generation_rules: tuple[str, ...]
    markdown_skeleton: str
    content_sha256: str


class ReclamationReportContext(BaseModel):
    """Пересечение с мелиорируемыми землями (РГИС agriculture/reclamation).

    is_valuable — признак включения в перечень особо ценных продуктивных
    с/х угодий МО («да»/«нет»); None — признак не получен.
    """

    reclamation_type: str | None = None  # Орошение / Осушение
    area_m2: float | None = None
    parcel_coverage_percent: float | None = None
    is_valuable: str | None = None


class ReportContext(BaseModel):
    """Bounded factual context supplied to Hermes for narrative generation."""

    context_version: str = "1.3"
    case_id: str
    collection_run_id: str
    analysis_id: str
    analytics_version: str
    collection_status: ReceiptStatus
    collected_at: datetime
    analyzed_at: datetime
    parcel: ParcelReportContext
    search_area: SearchAreaReportContext
    zouit_summary: IntersectionSummary
    zouit: list[ZouitReportContext] = Field(default_factory=list)
    natural_intersections: list[IntersectionSummary] = Field(default_factory=list)
    natural_nearest: list[NearestObject] = Field(default_factory=list)
    social_nearest: list[NearestObject] = Field(default_factory=list)
    transport_nearest: list[NearestObject] = Field(default_factory=list)
    transport_inventory: list[TransportCategoryContext] = Field(default_factory=list)
    road_inventory: list[RoadClassContext] = Field(default_factory=list)
    urban_planning: UrbanPlanningReportContext = Field(
        default_factory=UrbanPlanningReportContext
    )
    documents: DocumentReportContext | None = None
    sources: list[SourceEvidenceContext] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # Методика 6.3: пересечения с мелиорируемыми землями из карточки РГИС
    # (agriculture/intersections/reclamation), обогащение зоны code 56.
    reclamation: list[ReclamationReportContext] = Field(default_factory=list)


class SourceStatusEntry(BaseModel):
    """Итоговый статус одного источника данных в collection run."""

    source: str
    status: Literal["ok", "partial", "failed", "skipped", "not_applicable"]
    detail: str | None = None


class DocumentStatusEntry(BaseModel):
    """Статус одного нормативного документа: найден → скачан → извлечён."""

    doc_type: str | None = None
    number: str | None = None
    version_date: str | None = None
    municipality: str | None = None
    status: Literal["extracted", "downloaded", "pending", "not_found", "failed"]
    reason: str | None = None


class CollectionSummary(BaseModel):
    """Постатусная сводка сбора: источники и документы одного run."""

    duration_s: float | None = None
    sources: list[SourceStatusEntry] = Field(default_factory=list)
    documents: list[DocumentStatusEntry] = Field(default_factory=list)


class PrepareCaseResult(BaseModel):
    """Compact result of collection plus deterministic analytics."""

    case_id: str
    collection_run_id: str
    collection_status: ReceiptStatus
    analysis_id: str
    report_context_ready: bool = True
    reused_collection: bool = False
    feature_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    collection: CollectionSummary | None = None


class ListingResolution(BaseModel):
    """Outcome of resolving a real-estate listing URL to a cadastral number."""

    source: str = "avito"
    url: str
    cadastral_number: str
    listing_id: int | None = None
    title: str | None = None
    address: str | None = None
    price: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    warnings: list[str] = Field(default_factory=list)


class PrepareCaseFromListingResult(BaseModel):
    """Case collection result extended with the listing resolution context."""

    resolution: ListingResolution
    case: PrepareCaseResult


class GeneratedReport(BaseModel):
    """One persisted Markdown report tied to source and analytics versions."""

    id: str
    case_id: str
    collection_run_id: str
    analysis_id: str
    title: str
    template_id: str
    template_version: str
    template_sha256: str
    generated_at: datetime
    model_name: str | None = None
    relative_path: str
    content_sha256: str
    markdown: str


class SavedReportResult(BaseModel):
    """Compact MCP response after a Markdown report is persisted."""

    report_id: str
    case_id: str
    collection_run_id: str
    analysis_id: str
    template_id: str
    template_version: str
    template_sha256: str
    relative_path: str
    content_sha256: str
    generated_at: datetime
