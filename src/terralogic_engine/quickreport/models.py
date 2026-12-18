"""Типизированные контракты QuickReport: контекст, факторы, вердикт."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from terralogic_engine.reporting.models import VriReportContext

# Происхождение значения (§41 ТЗ): лёгкая разметка, без тяжёлой системы типов.
FactOrigin = Literal["SOURCE", "DERIVED", "DOCUMENT", "LEGAL", "STATIC"]
# Семантическое состояние данных и выводов QuickReport (§21 ТЗ).
FactState = Literal["KNOWN", "DERIVED", "TO_VERIFY"]


class QuickFactor(BaseModel):
    """Строка таблицы «Факторы, требующие внимания»."""

    rule_id: str
    title: str
    zone_name: str
    coverage_percent: float = Field(ge=0, le=100)
    coverage_word: str
    guidance: str
    action: str | None = None
    informational: bool = False
    # Происхождение колонок (§28–31 ТЗ): наименование ограничения — факт
    # источника, охват — вычисленный GIS-факт, смысл — статический справочник.
    restriction_origin: FactOrigin = "SOURCE"
    coverage_origin: FactOrigin = "DERIVED"
    meaning_origin: FactOrigin = "STATIC"


class QuickVerdict(BaseModel):
    """Вердикт методики 6.2: балл (None — не рассчитан), статус, причины."""

    score: int | None
    status_key: str
    status_title: str
    status_summary: str
    preliminary: bool = False
    reasons: list[str] = Field(default_factory=list)
    explanation: str = ""
    geometry_note: str | None = None


class QuickPassport(BaseModel):
    """Паспорт участка для QuickReport."""

    cadastral_number: str
    address: str | None = None
    status: str | None = None
    area_m2: float | None = None
    land_category: str | None = None
    permitted_use: str | None = None
    vri: VriReportContext | None = None  # канонический ВРИ (П/0412)
    # LEGAL — ВРИ обогащён классификатором; SOURCE — только текст источника.
    vri_origin: FactOrigin | None = None
    territorial_zone: str | None = None
    cadastral_value_rub: float | None = None


class QuickSurroundings(BaseModel):
    """Окружение: ближайшие объекты + информационный блок коммуникаций."""

    lines: list[str] = Field(default_factory=list)
    communications_note: str | None = None
    # Способ измерения расстояний (§33 ТЗ): маршрут не проверялся.
    distance_kind: str = "straight_line"


class QuickZoneUse(BaseModel):
    """Строка ВРИ из таблицы ПЗЗ для отчёта (без сырого текста)."""

    code: str | None = None
    name: str | None = None
    area_min: int | float | str | None = None
    area_max: int | float | str | None = None
    building_percentage: int | float | str | None = None
    max_floors: int | float | str | None = None
    margin: int | float | str | None = None
    # Вид разрешения по карточке зоны РГИС (слой 379): основной /
    # вспомогательный / условно разрешённый. None — вид не установлен
    # (таблица документа ПЗЗ, карточка участка).
    kind: Literal["main", "aux", "conditional"] | None = None


class QuickZoneRegulations(BaseModel):
    """Территориальная зона участка и её ВРИ по документу ПЗЗ или карточке РГИС."""

    zone_code: str
    zone_name: str | None = None
    zone_description: str | None = None
    doc_number: str | None = None
    doc_version_date: str | None = None
    # True — документ ПЗЗ обработан и зоны участка в нём нет;
    # False — документ известен, но таблица зон из него не извлечена.
    doc_zone_absent: bool = False
    # document — таблица из документа ПЗЗ; rgis_card — карточка РГИС (fallback,
    # когда документ не получен или не содержит зону участка).
    source: Literal["document", "rgis_card"] = "document"
    total_uses: int = 0
    housing_uses: list[QuickZoneUse] = Field(default_factory=list)


class QuickMissingItem(BaseModel):
    """Один пробел evidence (§34 ТЗ): что не установлено и требует проверки."""

    key: str
    text: str
    state: FactState = "TO_VERIFY"
    origin: FactOrigin = "DERIVED"


class QuickReportContext(BaseModel):
    """Полный контекст QuickReport: паспорт, вердикт, факторы, окружение."""

    case_id: str
    collection_run_id: str
    collected_at: datetime
    methodology_version: str
    parcel: QuickPassport
    verdict: QuickVerdict
    factors: list[QuickFactor] = Field(default_factory=list)
    zone_regulations: QuickZoneRegulations | None = None
    surroundings: QuickSurroundings
    missing: list[QuickMissingItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    protocol: QuickProtocol | None = None


class QuickProtocolFactor(BaseModel):
    """Протокольная запись о классифицированной зоне (после слияния дублей)."""

    group_key: str
    group_title: str
    factor_title: str
    zone_name: str  # сырое наименование представителя слияния
    display_name: str
    source: str
    coverage_percent: float
    deduction: float
    # --- методика 6.2 ---
    catalog_item: str = ""  # пункт ст. 105 ЗК РФ либо ключ внекаталожного фактора
    effect_code: str = ""  # E0..E4 | Q30 | special:<rule_id>
    deduction_kind: str = "d"  # d — подтверждённое влияние; q — неопределённость
    regime_state: str = "known"  # known | unknown
    act_number: str | None = None  # акт, устанавливающий зону
    act_date: str | None = None
    registry_number: str | None = None  # zone_id: реестровый номер зоны
    # --- методика 6.3 ---
    contributes_to_score: bool = True  # False — INFO_MELIORATION (вне суммы)
    decision_reason: str = ""  # обоснование маршрута фактора (§10)


class QuickProtocolClassState(BaseModel):
    """Состояние класса каталога ст. 105 в прогоне (полнота покрытия, 6.2 §5)."""

    item: str
    class_name: str
    state: str  # found — пересечение вычислено; none_found — записей не выявлено


class QuickProtocolGroup(BaseModel):
    """Вычет группы ограничений: сырая сумма и после потолка group_cap."""

    key: str
    title: str
    raw_deduction: float
    deduction: float
    zone_names: list[str] = Field(default_factory=list)
    q_part: float = 0.0  # часть суммы из компонентов q (неопределённость режима)


class QuickProtocolComm(BaseModel):
    """Один вопрос неопределённости коммуникаций (п. 4.2)."""

    question: str
    state: str
    weight: float


class QuickProtocolArea(BaseModel):
    """Проверка минимальной площади (п. 4.3): вход, сравнение, результат A."""

    status: str  # computed | min_not_set | no_regulations | applicability_unknown | below_minimum
    deduction: float | None
    parcel_area_m2: float | None
    s_min_m2: float | None = None
    target_code: str | None = None
    target_name: str | None = None
    note: str | None = None


class QuickProtocolGeometry(BaseModel):
    """Геометрическая проверка (п. 4.4): C и протокольная строка теста."""

    c: int
    detail: str
    # метрики свободной области (6.4): заполнены, когда вычитались
    # блокирующие зоны
    buildable_area_m2: float | None = None
    buildable_share: float | None = None
    buildable_parts: int | None = None
    # радиус максимального вписанного круга (polylabel) и наибольшее
    # разместившееся пятно из кандидатов «какой дом влезает»
    inscribed_radius_m: float | None = None
    max_footprint_m: tuple[float, float] | None = None
    # свободная область размещения в EPSG:4326 — слой на карте отчёта
    buildable_geometry: dict | None = None


class QuickProtocolShape(BaseModel):
    """Метрики и класс формы участка (информационный блок, не в балле)."""

    label: str  # rectangular | elongated | irregular | multipart
    area_m2: float
    perimeter_m: float
    rectangularity: float  # S_гросс / S_MRR: 1.0 — идеальный прямоугольник
    mrr_length_m: float
    mrr_width_m: float
    parts: int
    holes: int
    integrity: float
    detail: str


class QuickProtocolCheck(BaseModel):
    """Результат одной обязательной проверки ключевых зон (п. 4.1)."""

    name: str
    result: str


class QuickProtocolSource(BaseModel):
    """Происхождение одного снапшота источника."""

    source: str
    snapshot_id: str
    retrieved_at: datetime
    adapter_version: str
    content_sha256: str


class QuickProtocol(BaseModel):
    """Внутренний протокол расчёта методики 6.2 (сервисный отчёт разработчика)."""

    methodology_sha256: str
    formula: str
    base_score: int
    factors: list[QuickProtocolFactor] = Field(default_factory=list)
    unmatched_zones: list[str] = Field(default_factory=list)
    classify_notes: list[str] = Field(default_factory=list)
    conservative: bool = False
    groups: list[QuickProtocolGroup] = Field(default_factory=list)
    restrictions_total: float = 0.0
    q_total: float = 0.0  # часть restrictions_total из неопределённости режима (Q30)
    catalog_coverage: list[QuickProtocolClassState] = Field(default_factory=list)
    communications: list[QuickProtocolComm] = Field(default_factory=list)
    u_total: float = 0.0
    # V — вид разрешения целевого ВРИ (6.5: 25b/25c); unknown без вычета
    zone_use_state: str = ""
    zone_use_deduction: float = 0.0
    area: QuickProtocolArea | None = None
    geometry: QuickProtocolGeometry | None = None
    shape: QuickProtocolShape | None = None
    g: float | None = None
    raw_score: int | None = None
    score: int | None = None
    status_key: str
    status_rule: str
    preliminary: bool
    preliminary_flags: list[str] = Field(default_factory=list)
    stop_reasons: list[str] = Field(default_factory=list)
    suspend_reasons: list[str] = Field(default_factory=list)
    checks: list[QuickProtocolCheck] = Field(default_factory=list)
    sources: list[QuickProtocolSource] = Field(default_factory=list)
    target_use_prefix: str | None = None


class QuickReportResult(BaseModel):
    """Результат prepare_quickreport: Markdown и метаданные сохранённого отчёта."""

    report_id: str
    case_id: str
    collection_run_id: str
    analysis_id: str
    methodology_version: str
    title: str
    relative_path: str
    content_sha256: str
    generated_at: datetime
    markdown: str
    map_relative_path: str | None = None
    pdf_relative_path: str | None = None
    service_relative_path: str | None = None
    service_markdown: str | None = None
    qa_relative_path: str | None = None
    warnings: list[str] = Field(default_factory=list)


class QuickReportPdf(BaseModel):
    """PDF-артефакт quick-отчёта для выдачи delivery-интерфейсам (бот и т.п.)."""

    case_id: str
    collection_run_id: str
    filename: str
    payload: bytes
