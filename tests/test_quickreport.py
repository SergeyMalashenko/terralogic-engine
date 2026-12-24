"""Тесты quickreport: yaml-активы, стаб-скоринг, сборка QuickReportContext."""

from __future__ import annotations

import hashlib
import io
import sys
from datetime import UTC, date, datetime

import pytest

from terralogic_engine.acquisition.pipeline import AcquisitionPipeline
from terralogic_engine.analytics.models import IntersectionSummary, NearestObject
from terralogic_engine.analytics.pipeline import AnalysisPipeline
from terralogic_engine.domain.models import CollectionRequest
from terralogic_engine.quickreport import (
    ConfigurationOutcome,
    ScoredFactor,
    build_quick_context_from_report,
    compute_verdict,
    evaluate_configuration,
    load_scoring_rules,
    load_zone_guidance,
    render_quickreport,
    render_service_report,
)
from terralogic_engine.reporting.models import (
    DocumentReportContext,
    DocumentVriItemContext,
    DocumentVriZoneContext,
    ParcelPlanningZoneReportContext,
    ParcelReportContext,
    PermittedUseReportContext,
    PzzDocumentContext,
    PzzZoneCardReportContext,
    ReportContext,
    SearchAreaReportContext,
    SourceEvidenceContext,
    UrbanPlanningReportContext,
    VriReportContext,
    ZouitReportContext,
)
from terralogic_engine.reporting.service import ReportingService
from terralogic_engine.store.local import LocalCaseStore

from .fakes import FakeDgisClient, FakeNspdClient, FakeOsmClient


def _fake_tile(z: int, x: int, y: int, timeout: float) -> bytes:
    """Однотонный тайл подложки вместо сетевого OSM."""
    from PIL import Image

    image = Image.new("RGB", (256, 256), (238, 240, 233))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture()
def rules():
    return load_scoring_rules()


@pytest.fixture()
def guidance():
    return load_zone_guidance()


# ---------------------------------------------------------------------------
# yaml-активы
# ---------------------------------------------------------------------------


def test_package_assets_load_and_keys_are_consistent(rules, guidance):
    assert rules.methodology_version == "6.6"
    assert rules.base_score == 100
    assert rules.group_cap == 40
    assert sum(rules.comm_weights.values()) == rules.comm_max == 10
    # у всех основных типов зон есть текст для таблицы факторов
    for key in ("water_protection", "coastal_strip", "airport_subzone"):
        assert key in guidance.zones
    assert "communications" in guidance.misc


def test_coverage_words_thresholds(rules):
    assert rules.coverage_word(100) == "практически весь участок"
    assert rules.coverage_word(80) == "практически весь участок"
    assert rules.coverage_word(50) == "часть участка"
    assert rules.coverage_word(5) == "край участка"


def test_classify_groups_and_bands(rules):
    matched = rules.classify("Охранная зона", "Водоохранная зона р. Банка")
    assert matched is not None
    group, factor = matched
    assert group.key == "water" and factor.id == "water_protection_zone"
    assert factor.deduction_for(100.0) == 25
    assert factor.deduction_for(75.0) == 15
    assert factor.deduction_for(40.0) == 15
    assert factor.deduction_for(10.0) == 5
    matched = rules.classify(None, "Шестая подзона приаэродромной территории")
    assert matched is not None
    group, factor = matched
    assert factor.id == "airport_subzone_no_height"
    assert factor.deduction_for(100.0) == 5
    matched = rules.classify(None, "Третья подзона приаэродромной территории")
    assert matched is not None and matched[1].id == "airport_subzone_height"
    assert matched[1].deduction_for(5.0) == 15
    matched = rules.classify(None, "Охранная зона ЛЭП 750 кВ")
    assert matched is not None and matched[1].deduction_for(1.0) == 20
    assert rules.classify("проезды", "ул. Ленина") is None


def test_compute_verdict_arithmetic(rules):
    # водоохранная 100% (25) + прибрежная (10) → группа 35; U = 10; G = 0
    scored = [
        ScoredFactor("water", "Водные", "Водоохранная зона", "ВЗ", "nspd", 100.0, 25.0),
        ScoredFactor("water", "Водные", "Прибрежная", "Полоса", "nspd", 40.0, 10.0),
    ]
    verdict = compute_verdict(
        rules, scored, u=10.0, a=0.0, c=0.0,
        stop_reasons=[], suspend_reasons=[], preliminary_flags=[],
    )
    assert verdict.score == 55
    assert verdict.status.key == "attention"  # вычет группы ≥ 15
    assert verdict.preliminary is True  # U > 0

    # потолок группы 40: две ЛЭП по 20 → 40, не 40+
    leps = [
        ScoredFactor("power_line", "Инфраструктура", "ЛЭП", "ЛЭП-1", "nspd", 5.0, 20.0),
        ScoredFactor("power_line", "Инфраструктура", "ЛЭП", "ЛЭП-2", "nspd", 5.0, 20.0),
        ScoredFactor("power_line", "Инфраструктура", "ЛЭП", "ЛЭП-3", "nspd", 5.0, 20.0),
    ]
    verdict = compute_verdict(
        rules, leps, u=0.0, a=0.0, c=0.0,
        stop_reasons=[], suspend_reasons=[], preliminary_flags=[],
    )
    assert verdict.groups[0].deduction == 40
    assert verdict.score == 60
    assert verdict.preliminary is False

    # stop и insufficient — без балла
    verdict = compute_verdict(
        rules, [], u=10.0, a=0.0, c=0.0,
        stop_reasons=["стоп"], suspend_reasons=[], preliminary_flags=[],
    )
    assert verdict.score is None and verdict.status.key == "stop"
    verdict = compute_verdict(
        rules, [], u=10.0, a=0.0, c=0.0,
        stop_reasons=[], suspend_reasons=["нет сведений"], preliminary_flags=[],
    )
    assert verdict.score is None and verdict.status.key == "insufficient"

    # ok: 95 ≥ 85, групп ≥ 15 нет
    verdict = compute_verdict(
        rules, [ScoredFactor("water", "Водные", "Водоохранная", "ВЗ", "nspd", 10.0, 5.0)],
        u=0.0, a=0.0, c=0.0, stop_reasons=[], suspend_reasons=[], preliminary_flags=[],
    )
    assert verdict.score == 95 and verdict.status.key == "ok"


# ---------------------------------------------------------------------------
# Контекст
# ---------------------------------------------------------------------------


def _zouit(
    name: str,
    zone_type: str | None,
    coverage: float,
    *,
    source: str = "nspd",
    registry_number: str | None = None,
) -> ZouitReportContext:
    return ZouitReportContext(
        feature_id=f"f-{name}",
        source=source,
        name=name,
        registry_number=registry_number,
        zone_type=zone_type,
        relation="intersects",
        intersection_area_m2=coverage * 10,
        parcel_coverage_percent=coverage,
        zone_coverage_percent=10.0,
    )


def _base_context() -> ReportContext:
    now = datetime(2026, 10, 6, tzinfo=UTC)
    return ReportContext(
        case_id="case-quick",
        collection_run_id="run-1",
        analysis_id="analysis-1",
        analytics_version="1.0",
        collection_status="complete",
        collected_at=now,
        analyzed_at=now,
        parcel=ParcelReportContext(
            cadastral_number="50:11:0020310:49",
            address="Московская область, Красногорск",
            status="Учтённый",
            declared_area_m2=1000.0,
            calculated_area_m2=1005.0,
            land_category="Земли населённых пунктов",
            permitted_use="ИЖС",
            cadastral_value_rub=5_000_000.0,
            geometry_type="MultiPolygon",
        ),
        search_area=SearchAreaReportContext(
            parcel_minimum_radius_m=20.0,
            margin_m=100,
            search_radius_m=500.0,
        ),
        zouit_summary=IntersectionSummary(
            key="zouit", name="ЗОУИТ", candidate_count=2, intersecting_count=2
        ),
        zouit=[
            _zouit("Водоохранная зона р. Банка", "Водоохранная зона", 100.0),
            _zouit("Прибрежная защитная полоса", "Прибрежная полоса", 40.0),
        ],
        natural_nearest=[
            NearestObject(
                group="natural",
                group_name="Природные объекты",
                category="water",
                category_name="Водные объекты",
                source="osm",
                status="found",
                candidate_count=1,
                object_name="пруд Круглый",
                distance_m=42.0,
            )
        ],
        urban_planning=UrbanPlanningReportContext(
            collected=True,
            parcel_zones=[
                ParcelPlanningZoneReportContext(
                    feature_id="pz-1", zone="Ж-2", name="Зона застройки ИЖС"
                )
            ],
        ),
        sources=[
            SourceEvidenceContext(
                source="nspd",
                snapshot_id="nspd-1",
                retrieved_at=now,
                adapter_version="test",
                content_sha256="0" * 64,
            ),
            SourceEvidenceContext(
                source="rgis",
                snapshot_id="rgis-1",
                retrieved_at=now,
                adapter_version="test",
                content_sha256="0" * 64,
            ),
        ],
        warnings=["исходное предупреждение"],
    )


_CONFIG_OK = ConfigurationOutcome(c=0, detail="тест: 12×12 размещается")


def test_build_quick_context_from_report(rules, guidance):
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert quick.methodology_version == "6.6"
    # водоохранная 100% (25) + прибрежная 40% (10) = 35; U = 10; G = 0 → 55
    assert quick.verdict.score == 55
    assert quick.verdict.status_key == "attention"
    assert quick.verdict.preliminary is True  # U > 0
    assert any("Водные ограничения" in reason for reason in quick.verdict.reasons)

    zone_factors = [f for f in quick.factors if not f.informational]
    assert [f.rule_id for f in zone_factors] == ["water_protection", "coastal_strip"]
    assert zone_factors[0].coverage_word == "практически весь участок"
    assert zone_factors[1].coverage_word == "часть участка"
    assert "водоём" in zone_factors[0].guidance
    # информационный блок коммуникаций — последним
    assert quick.factors[-1].rule_id == "communications_unknown"
    assert quick.factors[-1].informational is True

    assert quick.parcel.cadastral_number == "50:11:0020310:49"
    assert quick.parcel.territorial_zone == "Ж-2, Зона застройки ИЖС"
    assert quick.parcel.area_m2 == 1000.0

    assert quick.surroundings.lines == ["Водные объекты: пруд Круглый ~42 м"]
    assert quick.surroundings.communications_note is not None
    assert "исходное предупреждение" in quick.warnings


def test_surroundings_include_transport_stop(rules, guidance):
    base = _base_context()
    base.transport_nearest.append(
        NearestObject(
            group="transport",
            group_name="Транспортная доступность",
            category="transport",
            category_name="Остановка общественного транспорта",
            source="osm",
            status="found",
            candidate_count=2,
            object_name="Тестовая",
            distance_m=350.0,
        )
    )

    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert quick.surroundings.lines == [
        "Водные объекты: пруд Круглый ~42 м",
        "Остановка общественного транспорта: Тестовая ~350 м",
    ]


def test_unmatched_zone_suspends_score(rules, guidance):
    base = _base_context()
    base.zouit.append(_zouit("Проезд общего пользования", "проезды", 15.0))
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert any("Проезд общего пользования" in w for w in quick.warnings)
    # фактор без правила → приостановка выдачи (п. 3.3)
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "insufficient"
    assert any("Проезд общего пользования" in r for r in quick.verdict.reasons)


def test_no_zones_gives_max_score(rules, guidance):
    base = _base_context()
    base.zouit = []
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    # ограничений нет, но все коммуникации неизвестны: 100 − U(10) = 90
    assert quick.verdict.score == 90
    assert quick.verdict.status_key == "ok"
    assert quick.verdict.preliminary is True
    assert [f.rule_id for f in quick.factors] == ["communications_unknown"]


def test_factors_collapse_duplicate_zone_names(rules, guidance):
    """Краткая и полная версии одной зоны + дубли слоёв — одна строка таблицы."""
    base = _base_context()
    base.zouit = [
        _zouit("Водоохранная зона", "Водоохранная зона", 100.0),
        _zouit("Водоохранная зона реки Оки в округах Серпухов и Ступино", None, 95.0),
        _zouit("Водоохранная зона", None, 100.0),
        _zouit("Приаэродромная территория", None, 100.0),
        _zouit(
            "Шестая подзона приаэродромной территории аэродрома Москва (Шереметьево)",
            None,
            100.0,
        ),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    zone_factors = [f for f in quick.factors if not f.informational]
    # одна строка на тип зоны, короткое каноническое имя, максимальный охват
    assert [f.zone_name for f in zone_factors] == [
        "Водоохранная зона",
        "Приаэродромная территория",
    ]
    assert zone_factors[0].coverage_percent == 100.0
    # причины вердикта без дублей и без «Группа: Группа»
    assert "Водные ограничения водного объекта: Водоохранная зона" in (
        quick.verdict.reasons
    )
    assert "Приаэродромная территория" in quick.verdict.reasons
    assert not any("Шереметьево" in reason for reason in quick.verdict.reasons)
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "| 1 | Водоохранная зона | Практически весь участок |" in markdown
    assert "| 2 | Приаэродромная территория | Практически весь участок |" in markdown
    assert "| 3 |" not in markdown
    assert "Шереметьево" not in markdown


def test_scoring_merges_short_and_full_zone_names(rules, guidance):
    """Краткое наименование-префикс полного — одна зона, двойного вычета нет."""
    base = _base_context()
    base.zouit = [
        _zouit(
            "Водоохранная зона р. Пахра",
            "Водоохранная зона",
            100.0,
            registry_number="50:00-6.2054",
        ),
        _zouit("Водоохранная зона", None, 82.4, source="rgis"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    protocol = quick.protocol
    assert protocol is not None
    assert len(protocol.factors) == 1
    assert protocol.factors[0].zone_name == "Водоохранная зона р. Пахра"
    assert protocol.factors[0].coverage_percent == 100.0
    # один фактор 25, а не 25 + 25 с усечением потолком
    assert protocol.groups[0].raw_deduction == 25
    # 100 − 25 (водные) − 10 (U) − 0 (G)
    assert quick.verdict.score == 65
    assert any(
        "слияние краткого и полного наименования" in note
        for note in protocol.classify_notes
    )


def test_scoring_keeps_distinct_zones_with_equal_coverage(rules, guidance):
    """Равный охват — не основание для слияния: разные зоны не поглощаются.

    Слой-витрина, повторяющий тип первичной записи реестра («Охранная зона
    транспорта» = zone_type подзоны аэродрома), — краткое наименование той же
    зоны и отбрасывается. Методика 6.2: «Зоны и территории ОКН» больше не
    unmatched — класс ОКН каталога ст. 105 даёт Q30 (режим неизвестен),
    оценка выдаётся как предварительная с «повышенным вниманием».
    """
    base = _base_context()
    base.zouit = [
        _zouit(
            "Шестая подзона приаэродромной территории аэродрома Москва (Шереметьево)",
            "Охранная зона транспорта",
            100.0,
            registry_number="50:00-6.2819",
        ),
        _zouit("Охранная зона транспорта", None, 90.3, source="rgis"),
        _zouit("Зоны и территории ОКН", None, 90.3, source="rgis"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    protocol = quick.protocol
    assert protocol is not None
    # подзона — спецправило 6.1; классовая витрина ОКН — Q30 (6.2 §5 п. 1)
    assert len(protocol.factors) == 2
    groups = {f.group_key for f in protocol.factors}
    assert groups == {"airport", "cultural_heritage"}
    okn = next(f for f in protocol.factors if f.group_key == "cultural_heritage")
    assert okn.effect_code == "Q30" and okn.deduction_kind == "q"
    assert protocol.unmatched_zones == []
    # 100 − 5 (шестая подзона) − 30 (Q ОКН) − 10 (U) = 55
    assert quick.verdict.score == 55
    assert quick.verdict.status_key == "attention"
    assert quick.verdict.preliminary is True
    assert any(
        "совпадает с типом первичной записи реестра" in note
        for note in protocol.classify_notes
    )


def test_scoring_ambiguous_short_name_stays_separate(rules, guidance):
    """Краткое наименование — префикс двух полных: слияние неоднозначно."""
    base = _base_context()
    base.zouit = [
        _zouit("Водоохранная зона р. Пахра", None, 100.0, registry_number="50:00-6.2054"),
        _zouit("Водоохранная зона р. Москва", None, 100.0, registry_number="50:00-6.3000"),
        _zouit("Водоохранная зона", None, 50.0, source="rgis"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    protocol = quick.protocol
    assert protocol is not None
    # три записи остаются: две полные + неоднозначная краткая
    assert len(protocol.factors) == 3
    # 25 + 25 + 15 = 65, усечено потолком группы 40
    assert protocol.groups[0].raw_deduction == 65
    assert protocol.groups[0].deduction == 40
    assert any("нескольким зонам" in note for note in protocol.classify_notes)


def test_passport_shows_canonical_vri(rules, guidance):
    """Канонический ВРИ классификатора — рядом с исходным текстом источника."""
    base = _base_context()
    base.parcel.permitted_use = "для индивидуального жилищного строительства"
    base.parcel.permitted_use_vri = VriReportContext(
        code="2.1",
        name="Для индивидуального жилищного строительства",
        description="",
        act_number="П/0412",
        revision_date="2026-06-02",
    )
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert quick.parcel.vri is not None and quick.parcel.vri.code == "2.1"
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    # исходный текст источника сохранён, рядом — каноническая ссылка
    assert "для индивидуального жилищного строительства" in markdown
    assert "ВРИ 2.1" in markdown
    assert "П/0412" in markdown
    service_markdown = render_service_report(quick, today=date(2026, 10, 7))
    assert "ВРИ (классификатор П/0412)" in service_markdown


def test_unknown_configuration_suspends_score(rules, guidance):
    """Без геометрической проверки числовая оценка не выдаётся (п. 4.4)."""
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=None
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "insufficient"
    assert any("конфигурация" in r for r in quick.verdict.reasons)


def test_protocol_and_service_report(rules, guidance):
    """Протокол скоринга: внутренние цифры расчёта + рендер сервисного отчёта."""
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    protocol = quick.protocol
    assert protocol is not None
    # водная группа 35 (сырая = после потолка), U = 10, G = 0 → 55
    assert protocol.score == 55 and protocol.raw_score == 55
    assert protocol.restrictions_total == 35
    assert protocol.u_total == 10
    assert [group.key for group in protocol.groups] == ["water"]
    assert protocol.groups[0].raw_deduction == 35
    assert protocol.groups[0].deduction == 35
    assert len(protocol.factors) == 2  # водоохранная + прибрежная после слияния
    assert protocol.area is not None and protocol.area.status == "no_regulations"
    assert protocol.geometry is not None and protocol.geometry.c == 0
    assert protocol.g == 0
    assert "правило 3" in protocol.status_rule
    assert {source.source for source in protocol.sources} == {"nspd", "rgis"}
    checks = {check.name: check.result for check in protocol.checks}
    assert "пересечение выявлено" in checks["Водоохранные зоны и прибрежные защитные полосы"]
    assert checks["Приаэродромная территория"] == "пересечений не выявлено"

    markdown = render_service_report(quick, today=date(2026, 10, 7))
    assert markdown.startswith("# Сервисный отчёт скоринга — 50:11:0020310:49\n")
    assert "Методика 6.6 · sha256 активов:" in markdown
    assert "**Оценка = max(0; 100 − 35 (ограничения) − 10 (U) − 0 (G)) = 55/100**" in markdown
    assert "правило 3" in markdown
    # протокольная таблица зон хранит сырые наименования представителей
    assert "Водоохранная зона р. Банка" in markdown
    assert "| Электроснабжение | неизвестно | 4 |" in markdown
    assert "**U = 10**" in markdown
    assert "Сформирован 07.10.2026" in markdown


def test_service_report_without_score_and_protocol(rules, guidance):
    """Нерассчитанная оценка и контекст без протокола — читаемая заглушка."""
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=None
    )
    markdown = render_service_report(quick, today=date(2026, 10, 7))
    assert "**Оценка не рассчитана**" in markdown
    assert "конфигурация участка не проверена" in markdown
    assert "правило 2" in markdown

    quick.protocol = None
    markdown = render_service_report(quick, today=date(2026, 10, 7))
    assert "Протокол недоступен" in markdown


# ---------------------------------------------------------------------------
# Методика 6.2: A (минимальная площадь), стоп-фактор, геометрия
# ---------------------------------------------------------------------------


def test_area_at_minimum_deducts_five(rules, guidance):
    """S == Smin по регламенту → A = 5 (п. 4.3)."""
    base = _with_pzz(_base_context())  # Ж-2, ИЖС 2.1*: min 500 м², отступ 3 м
    base.parcel.declared_area_m2 = 500.0
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    # водная группа 35 + U 10 + G 5 → 50
    assert quick.verdict.score == 50
    assert any("минимальной границе" in r for r in quick.verdict.reasons)


def test_area_below_minimum_suspends(rules, guidance):
    """S < Smin → ручная проверка, оценка не выдаётся (п. 4.3)."""
    base = _with_pzz(_base_context())
    base.parcel.declared_area_m2 = 400.0
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "insufficient"
    assert any("ниже минимальной" in r for r in quick.verdict.reasons)


def test_stop_factor_without_housing_use(rules, guidance):
    """В таблице зоны нет жилищных ВРИ → стоп-фактор, без балла (раздел 5)."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items = [_vri_item("4.2", "Торговые центры")]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "stop"
    assert any("отсутствует в регламенте" in r for r in quick.verdict.reasons)


def test_stop_verdict_omits_missing_section(rules, guidance):
    """Стоп-вердикт: «Что ещё нужно проверить» в отчёт не включается
    (решение 2026-11-04)."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items = [_vri_item("4.2", "Торговые центры")]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.status_key == "stop"
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert (
        "## Оценка не рассчитана — Не соответствует заявленной цели" in markdown
    )
    assert "## Что ещё нужно проверить" not in markdown


def test_insufficient_verdict_keeps_missing_section(rules, guidance):
    """«Недостаточно данных»: раздел проверок остаётся в отчёте."""
    base = _zone_only(_base_context(), "Ж-2", "Зона застройки ИЖС")
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=None
    )
    assert quick.verdict.status_key == "insufficient"
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "## Что ещё нужно проверить" in markdown


def test_stop_factor_garages_are_not_target_use(rules, guidance):
    """Гаражи/автостоянки (2.7.*) — жилищная группа, но не цель «жилой дом»:
    зона только с ними — стоп-фактор (6.3, кейс зоны П Волоколамска)."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items = [
        _vri_item("2.7.1", "Хранение автотранспорта"),
        _vri_item("2.7.2", "Размещение гаражей для собственных нужд"),
        _vri_item("6.2", "Тяжелая промышленность"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "stop"
    assert any("отсутствует в регламенте" in r for r in quick.verdict.reasons)


def _zone_only(base: ReportContext, code: str, name: str) -> ReportContext:
    """Зона карточки РГИС без перечня ВРИ и без документа ПЗЗ."""
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(feature_id="pz-1", zone=code, name=name)
    ]
    return base


def test_stop_non_housing_zone_without_regulations(rules, guidance):
    """Зона П/СХ без регламента — «не соответствует цели», а не
    «недостаточно данных» (6.3, non_housing_zones)."""
    for code, name in (
        ("П(НП)", "Производственная зона (в границах населенного пункта)"),
        ("Т", "Зона транспортной инфраструктуры"),
        ("К(НП)", "Коммунальная зона"),
        ("СХ-3", "Зона сельскохозяйственного производства"),
    ):
        base = _zone_only(_base_context(), code, name)
        quick = build_quick_context_from_report(
            base, rules=rules, guidance=guidance, configuration=None
        )
        assert quick.verdict.score is None, code
        assert quick.verdict.status_key == "stop", code
        assert any("не предусмотрено" in r for r in quick.verdict.reasons), code


def test_non_housing_zone_rule_keeps_residential_insufficient(rules, guidance):
    """Ж-2 без регламента — по-прежнему insufficient, список её не касается."""
    base = _zone_only(_base_context(), "Ж-2", "Зона застройки ИЖС")
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=None
    )
    assert quick.verdict.status_key == "insufficient"


def test_non_housing_zone_rule_respects_document(rules, guidance):
    """Регламент документа авторитетен: жилищные ВРИ в зоне — стопа нет,
    даже если код зоны входит в non_housing_zones."""
    base = _with_pzz(_base_context())
    # документ даёт Ж-2 с жильём; карточку метим той же зоной
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.zone_regulations is not None
    assert quick.zone_regulations.housing_uses
    assert quick.verdict.status_key != "stop"


def _rectangle(width: float, depth: float) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [[(0, 0), (width, 0), (width, depth), (0, depth), (0, 0)]],
    }


def _square(side: float) -> dict:
    return _rectangle(side, side)


def _eval_config(geometry: dict, margin: float) -> int:
    outcome = evaluate_configuration(
        geometry,
        margin,
        source_crs="EPSG:32637",
        metric_crs="EPSG:32637",
        test_m=10,
        control_m=12,
        grid_step_m=1.0,
        fine_grid_step_m=0.5,
        tight_c=5,
        no_fit_c=10,
    )
    assert outcome is not None
    return outcome.c


def test_evaluate_configuration_variants():
    # 100×100 с отступом 3 м — контрольный квадрат размещается
    assert _eval_config(_square(100), 3) == 0
    # 16×16 с отступом 3 м → область 10×10: 12×12 не входит, 10×10 входит
    assert _eval_config(_square(16), 3) == 5
    # полоса 26×4 с отступом 3 м → область после отступов пуста
    assert _eval_config(_rectangle(26, 4), 3) == 10


def _eval_config_blocking(
    geometry: dict, margin: float, blocking: list[dict]
) -> ConfigurationOutcome:
    outcome = evaluate_configuration(
        geometry,
        margin,
        source_crs="EPSG:32637",
        metric_crs="EPSG:32637",
        test_m=10,
        control_m=12,
        grid_step_m=1.0,
        fine_grid_step_m=0.5,
        tight_c=5,
        no_fit_c=10,
        blocking=blocking,
    )
    assert outcome is not None
    return outcome


def _polygon(coords: list[tuple[float, float]]) -> dict:
    return {"type": "Polygon", "coordinates": [[*coords, coords[0]]]}


def test_configuration_blocking_zone_splits_into_pockets():
    """Запретная полоса посередине 40×20: два кармана по 15×20,
    контрольный квадрат размещается, метрики свободной области заполнены."""
    strip = _polygon([(15, -5), (25, -5), (25, 25), (15, 25)])
    outcome = _eval_config_blocking(_rectangle(40, 20), 0, [strip])
    assert outcome.c == 0
    assert outcome.buildable_parts == 2
    assert outcome.buildable_area_m2 == pytest.approx(600.0)
    assert outcome.buildable_share == pytest.approx(0.75)
    assert "карманов 2" in outcome.detail


def test_configuration_blocking_zone_can_block_placement():
    """16×16 с отступом 3 м: запрет на левую половину — свободная полоса
    5×10. 6.6: C = min(C с вычетом = 10; C только с отступами = 5) = 5 —
    штраф зоны остаётся вычетом группы, двойного штрафа нет."""
    half = _polygon([(-5, -5), (8, -5), (8, 25), (-5, 25)])
    outcome = _eval_config_blocking(_square(16), 3, [half])
    assert outcome.c == 5
    assert "C снижён с 10 до 5" in outcome.detail
    assert outcome.buildable_area_m2 == pytest.approx(50.0)
    assert outcome.buildable_share == pytest.approx(50.0 / 256.0)


def test_configuration_blocking_outside_parcel_keeps_area():
    """Зона вне участка не меняет область размещения."""
    far = _polygon([(200, 200), (260, 200), (260, 260), (200, 260)])
    outcome = _eval_config_blocking(_square(100), 3, [far])
    assert outcome.c == 0
    assert outcome.buildable_area_m2 == pytest.approx(94.0 * 94.0)
    assert outcome.buildable_parts == 1


def test_configuration_blocking_covering_everything_gives_no_fit():
    """Зона над всем участком: свободная область пуста; 6.6: C=0
    (штраф зоны — вычетом группы), метрики области по-прежнему нули."""
    cover = _polygon([(-5, -5), (105, -5), (105, 105), (-5, 105)])
    outcome = _eval_config_blocking(_square(100), 3, [cover])
    assert outcome.c == 0
    assert "C снижён с 10 до 0" in outcome.detail
    assert outcome.buildable_parts == 0
    assert outcome.buildable_area_m2 == pytest.approx(0.0)


_FOOTPRINT_CANDIDATES = [
    (15.0, 15.0),
    (12.0, 15.0),
    (15.0, 10.0),
    (12.0, 12.0),
    (10.0, 12.0),
    (10.0, 10.0),
    (8.0, 10.0),
]


def _eval_config_footprint(
    geometry: dict, margin: float, blocking: list[dict] | None = None
) -> ConfigurationOutcome:
    outcome = evaluate_configuration(
        geometry,
        margin,
        source_crs="EPSG:32637",
        metric_crs="EPSG:32637",
        test_m=10,
        control_m=12,
        grid_step_m=1.0,
        fine_grid_step_m=0.5,
        tight_c=5,
        no_fit_c=10,
        blocking=blocking,
        footprint_candidates=_FOOTPRINT_CANDIDATES,
    )
    assert outcome is not None
    return outcome


def test_configuration_polylabel_rejects_narrow_strip():
    """Полоса 30×8 без отступа: вписанный круг R≈4 < 5 — быстрый отсев
    квадрата 10×10; повёрнутое пятно 8×10 при этом размещается."""
    outcome = _eval_config_footprint(_rectangle(30, 8), 0)
    assert outcome.c == 10
    assert outcome.inscribed_radius_m == pytest.approx(4.0, abs=0.3)
    assert outcome.max_footprint_m == (8.0, 10.0)
    assert "отсев polylabel" in outcome.detail


def test_configuration_max_footprint_rectangular_house():
    """40×11: 15×15 и 12×15 не входят, 15×10 входит — наибольшее пятно 15×10."""
    outcome = _eval_config_footprint(_rectangle(40, 11), 0)
    assert outcome.max_footprint_m == (15.0, 10.0)
    assert outcome.c == 5  # 12×12 не входит, 10×10 — впритык
    assert "размещается пятно до 15×10 м" in outcome.detail


def test_configuration_max_footprint_in_blocking_pocket():
    """Запретная полоса посередине 40×20: карманы 15×20, наибольшее пятно 15×15."""
    strip = _polygon([(15, -5), (25, -5), (25, 25), (15, 25)])
    outcome = _eval_config_footprint(_rectangle(40, 20), 0, [strip])
    assert outcome.max_footprint_m == (15.0, 15.0)
    assert outcome.buildable_parts == 2


def test_configuration_tight_but_rectangular_fits():
    """12×12 не входит, 10×10 — нет, но 8×10 входит: полоса 12×8,
    C=10, протокол показывает 8×10."""
    outcome = _eval_config_footprint(_rectangle(12, 8), 0)
    assert outcome.c == 10
    assert outcome.max_footprint_m == (8.0, 10.0)


def test_configuration_uses_goal_item_margin_when_use_row_empty(rules):
    """Строка ВРИ участка без параметров → отступы целевого вида зоны.

    Кейс Жуковки (50:20:0010516:1457): классификатор дал префикс «2.2»
    (ЛПХ), строка 2.2 в регламенте Ж-2 без отступов, а целевой вид 2.1
    имеет отступ 3 м — проверка берёт margin целевого вида вместо
    отказа «нет применимых отступов».
    """
    from types import SimpleNamespace

    from terralogic_engine.quickreport.context import _configuration_from_store
    from terralogic_engine.quickreport.models import (
        QuickZoneRegulations,
        QuickZoneUse,
    )

    base = _base_context()
    base.parcel = base.parcel.model_copy(
        update={
            "permitted_use": (
                "Для индивидуального жилищного строительства "
                "и ведения личного подсобного хозяйства"
            ),
            "permitted_use_vri": VriReportContext(
                code="2.2",
                name="ЛПХ",
                act_number="П/0412",
                revision_date="2026-01-01",
            ),
        }
    )
    regulations = QuickZoneRegulations(
        zone_code="Ж-2",
        housing_uses=[
            QuickZoneUse(code="2.1*", name="ИЖС", margin="3", area_min="600"),
            QuickZoneUse(code="2.2", name="ЛПХ", margin=None, area_min=None),
            QuickZoneUse(
                code="13.2*", name="Садоводство", margin="3", area_min="600"
            ),
            QuickZoneUse(
                code="2.3", name="Блокированная", margin=None, area_min="200"
            ),
        ],
    )
    store = SimpleNamespace(
        list_collection_receipts=lambda case_id: [
            SimpleNamespace(run_id=base.collection_run_id, aoi_id="aoi-1")
        ],
        get_area_of_interest=lambda case_id, aoi_id: SimpleNamespace(
            parcel_geometry=_square(100),
            source_crs="EPSG:32637",
            metric_crs="EPSG:32637",
        ),
    )
    warnings: list[str] = []

    outcome = _configuration_from_store(store, base, rules, regulations, warnings)

    assert outcome is not None
    assert outcome.c == 0
    assert any("целевому виду" in warning for warning in warnings)


def test_configuration_subtracts_blocking_zones(rules):
    """6.4: водоохранная зона над всем участком вычитается из области
    размещения (метрики и геометрия области — нули). 6.6: C = min
    (C с вычетом = 10; C только с отступами = 0) = 0 — двойной штраф
    зоны снят, её вычет остаётся в группе водных."""
    from types import SimpleNamespace

    from terralogic_engine.domain.models import GeoFeature
    from terralogic_engine.quickreport import load_zouit_catalog
    from terralogic_engine.quickreport.context import (
        _configuration_from_store,
        _zone_regulations,
    )

    base = _with_pzz(_base_context())  # Ж-2, 2.1*: margin 3
    blocking_zone_id = "f-Водоохранная зона р. Банка"  # есть в base.zouit
    cover = _polygon([(-5, -5), (105, -5), (105, 105), (-5, 105)])

    def _load_features(case_id, *, snapshot_id=None, feature_classes=None):
        return [
            GeoFeature(
                id=blocking_zone_id,
                case_id=case_id,
                snapshot_id=snapshot_id or "snap-1",
                source="nspd",
                feature_class="restriction_zone",
                geometry=cover,
            )
        ]

    store = SimpleNamespace(
        list_collection_receipts=lambda case_id: [
            SimpleNamespace(
                run_id=base.collection_run_id,
                aoi_id="aoi-1",
                nspd_snapshot_id="snap-1",
                rgis_snapshot_id=None,
            )
        ],
        get_area_of_interest=lambda case_id, aoi_id: SimpleNamespace(
            parcel_geometry=_square(100),
            source_crs="EPSG:32637",
            metric_crs="EPSG:32637",
        ),
        load_features=_load_features,
    )
    regulations = _zone_regulations(base)
    warnings: list[str] = []

    without_catalog = _configuration_from_store(
        store, base, rules, regulations, warnings
    )
    assert without_catalog is not None and without_catalog.c == 0

    outcome = _configuration_from_store(
        store, base, rules, regulations, warnings, load_zouit_catalog()
    )
    assert outcome is not None
    assert outcome.c == 0
    assert "C снижён с 10 до 0" in outcome.detail
    assert outcome.buildable_parts == 0
    assert outcome.buildable_area_m2 == pytest.approx(0.0)


def test_configuration_still_none_when_no_margin_anywhere(rules):
    """Отступов нет ни у ВРИ участка, ни у целевых видов — честный отказ."""
    from types import SimpleNamespace

    from terralogic_engine.quickreport.context import _configuration_from_store
    from terralogic_engine.quickreport.models import (
        QuickZoneRegulations,
        QuickZoneUse,
    )

    base = _base_context()
    base.parcel = base.parcel.model_copy(
        update={
            "permitted_use_vri": VriReportContext(
                code="2.2",
                name="ЛПХ",
                act_number="П/0412",
                revision_date="2026-01-01",
            ),
        }
    )
    regulations = QuickZoneRegulations(
        zone_code="Ж-2",
        housing_uses=[
            QuickZoneUse(code="2.1*", name="ИЖС", margin=None, area_min="600"),
            QuickZoneUse(code="2.2", name="ЛПХ", margin=None, area_min=None),
        ],
    )
    warnings: list[str] = []

    outcome = _configuration_from_store(
        SimpleNamespace(), base, rules, regulations, warnings
    )

    assert outcome is None
    assert "конфигурация: нет применимых отступов из регламента ПЗЗ" in warnings


# ---------------------------------------------------------------------------
# Рендер
# ---------------------------------------------------------------------------


def test_render_quickreport_structure(rules, guidance):
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    markdown = render_quickreport(quick, today=date(2026, 10, 7))

    assert markdown.startswith("# Экспресс-оценка земельного участка\n")
    assert (
        "Отчёт от 07.10.2026 · Данные от 06.10.2026 · Методика оценки — версия 6.6"
    ) in markdown
    assert "**Кадастровый номер 50:11:0020310:49**" in markdown
    # балл + статус + отметка «предварительная» (U > 0) + причины + пояснение
    assert (
        "## Оценка участка — 55/100 (Требует повышенного внимания, предварительная)"
        in markdown
    )
    assert "Возможность реализовать ваш замысел требует подробного анализа." in markdown
    assert "Основные причины:" in markdown
    assert "Водные ограничения водного объекта" in markdown
    assert "Чем выше балл, тем меньше выявленных ограничений" in markdown
    # таблица факторов: заголовок и обе зоны (короткие канонические имена),
    # informational-строки нет
    assert "| № | Ограничение | Охват участка | Практическое значение |" in markdown
    assert "| 1 | Водоохранная зона | Практически весь участок |" in markdown
    assert "| 2 | Прибрежная защитная полоса | Часть участка |" in markdown
    assert "| 3 |" not in markdown
    assert "Коммуникации не проверены |" not in markdown
    # паспорт участка — компактная таблица
    assert "## Паспорт участка" in markdown
    assert "| Параметр | Значение |" in markdown
    assert "| Адрес | Московская область, Красногорск |" in markdown
    assert "| Статус / площадь | Учтённый · 1 000 м² |" in markdown
    assert "| Категория земель | Земли населённых пунктов |" in markdown
    assert "| Разрешённое использование | ИЖС |" in markdown
    assert "| Территориальная зона | Ж-2, Зона застройки ИЖС |" in markdown
    assert (
        "| Кадастровая стоимость | 5 000 000 руб. (не является рыночной ценой) |"
        in markdown
    )
    # окружение + блок коммуникаций
    assert "## Окружение" in markdown
    assert "- Водные объекты: пруд Круглый ~42 м" in markdown
    assert "### Коммуникации" in markdown
    assert "электричеству" in markdown
    # заглушка карты и дисклеймер
    assert "Схема расположения зон приводится в подробном заключении." in markdown
    assert "## Ограничения отчёта" in markdown
    assert (
        "не заменяет юридическое, кадастровое или градостроительное заключение"
        in markdown
    )
    assert markdown.endswith("\n")
    # маркетинговых блоков без MarketingConfig нет
    assert "Заключение»" not in markdown
    assert "## Следующий шаг" not in markdown
    # продуктовые секции (§23 ТЗ): краткая сводка и пробелы данных
    assert "## Что уже удалось установить" in markdown
    assert (
        "- По кадастровым сведениям: площадь 1 000 м²; "
        "разрешённое использование — ИЖС." in markdown
    )
    assert (
        "- Пространственный анализ выполнен: факторов, требующих внимания, — 2."
        in markdown
    )
    assert "## Что ещё нужно проверить" in markdown
    assert "Сведения об электроснабжении участка не установлены" in markdown
    assert "Фактический подъезд к участку не проверен" in markdown


def test_render_quickreport_without_zones(rules, guidance):
    base = _base_context()
    base.zouit = []
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    markdown = render_quickreport(quick, today=date(2026, 10, 7))

    assert (
        "## Оценка участка — 90/100 (Можно продолжить рассмотрение, предварительная)"
        in markdown
    )
    assert "| 1 |" not in markdown
    assert "на участок не попадают" in markdown


def test_render_quickreport_defaults_today(rules, guidance):
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    markdown = render_quickreport(quick)
    assert f"Отчёт от {datetime.now(UTC):%d.%m.%Y}" in markdown


# ---------------------------------------------------------------------------
# Территориальная зона и ВРИ из ПЗЗ
# ---------------------------------------------------------------------------


def _vri_item(code: str, name: str, **limits) -> DocumentVriItemContext:
    return DocumentVriItemContext(code=code, name=name, **limits)


def _with_pzz(base: ReportContext) -> ReportContext:
    items = [
        _vri_item(
            "2.1*",
            "Для индивидуального жилищного строительства",
            area_min=500,
            area_max=500000,
            building_percentage="40%",
            margin=3,
        ),
        _vri_item("2.2*", "Для ведения личного подсобного хозяйства"),
        # дубль той же строки из пересекающейся таблицы документа
        _vri_item("2.1*", "Для индивидуального жилищного строительства"),
        # нежилищные коды в жилищный блок не попадают
        _vri_item("4.2", "Торговые центры"),
    ]
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="1986/8",
            version_date="2026-08-06",
            files=["reglament.pdf"],
            zones=[
                DocumentVriZoneContext(zone_code="Ж-2", found=True, items=items),
                DocumentVriZoneContext(zone_code="СХ-1", found=False),
            ],
        )
    )
    return base


def test_zone_regulations_from_pzz(rules, guidance):
    base = _with_pzz(_base_context())
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.zone_code == "Ж-2"
    assert regulations.doc_number == "1986/8"
    assert regulations.doc_version_date == "2026-08-06"
    assert regulations.total_uses == 4
    # дубль 2.1* схлопнут, 4.2 отфильтрован
    assert [use.code for use in regulations.housing_uses] == ["2.1*", "2.2*"]

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "## Территориальная зона и разрешённое использование" in markdown
    assert "Зона Ж-2 — по данным ПЗЗ № 1986/8, редакция от 2026-08-06." in markdown
    assert (
        "- **2.1* Для индивидуального жилищного строительства** — участок "
        "500–500 000 м², застройка до 40%, отступ от границ 3 м"
    ) in markdown
    assert markdown.count("2.1* Для индивидуального") == 1
    assert "4.2" not in markdown


def test_zone_use_line_one_sided_area_limits(rules, guidance):
    """Односторонний предел площади: «от/до X м²», без «–—»."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items = [
        _vri_item(
            "2.1", "Для индивидуального жилищного строительства", area_min=30000
        ),
        _vri_item(
            "2.2", "Для ведения личного подсобного хозяйства", area_max=4000
        ),
    ]
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    markdown = render_quickreport(quick, today=date(2026, 10, 7))

    assert "участок от 30 000 м²" in markdown
    assert "участок до 4 000 м²" in markdown
    assert "–—" not in markdown


def test_zone_regulations_absent_without_documents(rules, guidance):
    quick = build_quick_context_from_report(
        _base_context(), rules=rules, guidance=guidance
    )
    assert quick.zone_regulations is None
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "Сведения о территориальной зоне из документа ПЗЗ не получены" in markdown


def test_dacha_use_matches_gardening_row(rules, guidance):
    """«Дачное строительство» (вне классификатора П/0412) = садоводство:
    целевая строка «13.2*», A и C считаются, оценка не приостанавливается."""
    base = _with_pzz(_base_context())
    base.parcel.permitted_use = "для ведения дачного строительства"
    base.parcel.permitted_use_vri = None
    base.documents.pzz.zones[0].items = [
        _vri_item(
            "13.2*",
            "Ведение садоводства",
            area_min=600,
            area_max=500000,
            building_percentage="40%",
            margin=3,
        ),
        _vri_item("13.1**", "Ведение огородничества", area_min=200, area_max=490),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    regulations = quick.zone_regulations
    assert regulations is not None
    # «13.2*» — жилищный код со звёздочкой; «13.1» без дома — нет
    assert [use.code for use in regulations.housing_uses] == ["13.2*"]
    area = quick.protocol.area
    assert area.status in {"computed", "min_not_set"}
    assert area.target_code == "13.2*"
    assert quick.verdict.score is not None
    assert all(
        "применимость регламента" not in reason
        for reason in quick.verdict.reasons
    )


def test_gardening_use_prefers_classifier_code(rules, guidance):
    """Разрешённый ВРИ по классификатору («13.2») матчится точно к строке
    «13.2*» зоны, а не к «1.5»."""
    base = _with_pzz(_base_context())
    base.parcel.permitted_use = "Ведение садоводства"
    base.parcel.permitted_use_vri = VriReportContext(
        code="13.2",
        name="Ведение садоводства",
        act_number="П/0412",
        revision_date="2026-06-02",
    )
    base.documents.pzz.zones[0].items = [
        _vri_item("1.5", "Садоводство", area_min=10000, margin=5),
        _vri_item(
            "13.2*",
            "Ведение садоводства",
            area_min=600,
            area_max=500000,
            building_percentage="40%",
            margin=3,
        ),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    area = quick.protocol.area
    assert area.target_code == "13.2*"
    assert area.s_min_m2 == 600


def test_unstarred_gardening_row_is_not_housing(rules, guidance):
    """«13.2» без звёздочки дом не разрешает — в жилищный блок не попадает."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items = [
        _vri_item("13.2", "Ведение садоводства", area_min=600),
        _vri_item("2.1*", "Для индивидуального жилищного строительства"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    regulations = quick.zone_regulations
    assert regulations is not None
    assert [use.code for use in regulations.housing_uses] == ["2.1*"]


# ---------------------------------------------------------------------------
# 6.3 §6: ВРИ участка вне регламента зоны → оценка по целевому виду зоны
# ---------------------------------------------------------------------------


def _shop_parcel(base: ReportContext) -> ReportContext:
    """Участок с нецелевым ВРИ «Магазины» (4.4) — кейс 50:41:0030201:82."""
    base.parcel.permitted_use = "Магазины"
    base.parcel.permitted_use_vri = VriReportContext(
        code="4.4",
        name="Магазины",
        act_number="П/0412",
        revision_date="2026-06-02",
    )
    return base


def test_vri_fallback_scores_against_zone_goal_use(rules, guidance):
    """ВРИ участка нет в регламенте зоны, зона содержит целевой вид →
    A и C считаются по целевому виду (2.1*), оценка выдаётся с причиной
    о смене ВРИ, а не «применимость регламента не установлена»."""
    base = _shop_parcel(_with_pzz(_base_context()))
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert quick.verdict.score == 55  # 100 − 35 (водные) − 10 (U) − 0 (G)
    assert all(
        "применимость регламента" not in reason for reason in quick.verdict.reasons
    )
    # причина о смене ВРИ — первая в списке (условие применимости оценки)
    assert quick.verdict.reasons[0].startswith(
        "Текущий вид разрешённого использования участка (Магазины)"
    )
    assert "2.1*" in quick.verdict.reasons[0]
    area = quick.protocol.area
    assert area.status == "computed"
    assert area.target_code == "2.1*"
    assert "изменение вида разрешённого использования" in (area.note or "")
    assert any(
        "изменение вида разрешённого использования" in warning
        for warning in quick.warnings
    )
    assert any(item.key == "vri_change" for item in quick.missing)


def test_vri_fallback_renders_reason_and_missing(rules, guidance):
    """Клиентский отчёт: причина в блоке оценки и пункт в «Что ещё нужно
    проверить»; оценка помечена предварительной."""
    base = _shop_parcel(_with_pzz(_base_context()))
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "предварительная" in markdown
    assert "Основные причины:" in markdown
    assert "не предполагает строительство жилого дома" in markdown
    assert "изменение ВРИ на целевой вид территориальной зоны" in markdown


def test_vri_fallback_below_minimum_still_suspends(rules, guidance):
    """Целевой вид зоны с Smin выше площади участка (КРТ-3-63, 2.1: 30 000 м²)
    — приостановка «ниже минимальной», а не «применимость не установлена»."""
    base = _shop_parcel(_with_pzz(_base_context()))
    base.documents.pzz.zones[0].items = [
        _vri_item("2.1", "Для индивидуального жилищного строительства", area_min=30000),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "insufficient"
    assert any("ниже минимальной" in reason for reason in quick.verdict.reasons)
    assert all(
        "применимость регламента" not in reason for reason in quick.verdict.reasons
    )
    assert quick.protocol.area.target_code == "2.1"


def test_vri_fallback_not_used_when_parcel_vri_matches(rules, guidance):
    """ВРИ участка найден в регламенте — fallback не срабатывает: ни причины
    о смене ВРИ, ни пункта в «Что ещё нужно проверить»."""
    base = _with_pzz(_base_context())  # ИЖС → 2.1* совпадает с регламентом
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score == 55
    assert all(
        "не предполагает строительство жилого дома" not in reason
        for reason in quick.verdict.reasons
    )
    assert all(item.key != "vri_change" for item in quick.missing)


def test_vri_fallback_not_used_without_goal_use(rules, guidance):
    """Зона без целевого вида (только 2.7.*) — стоп-фактор, fallback
    не подменяет отсутствие целевого использования."""
    base = _shop_parcel(_with_pzz(_base_context()))
    base.documents.pzz.zones[0].items = [
        _vri_item("2.7.1", "Хранение автотранспорта"),
        _vri_item("2.7.2", "Размещение гаражей для собственных нужд"),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    assert quick.verdict.score is None
    assert quick.verdict.status_key == "stop"
    assert any("отсутствует в регламенте" in reason for reason in quick.verdict.reasons)


def test_informational_showcase_layers_are_not_blockers(rules, guidance):
    """Витринные информационные слои (проекты планировки/межевания, зоны
    запрета продажи алкоголя) — не ЗОУИТ ст. 105: исключаются из скоринга
    с протокольной пометкой, а не блокируют оценку (кейсы группы 3)."""
    base = _with_pzz(_base_context())
    base.zouit = [
        _zouit("Проекты планировки территории", None, 91.5),
        _zouit("Проекты межевания территории", None, 91.5),
        _zouit("Зоны запрета продажи алкогольной продукции", None, 9.9),
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )
    # без групп ограничений: 100 − 10 (U) − 0 (G)
    assert quick.verdict.score == 90
    assert all(
        "без надёжной классификации" not in reason for reason in quick.verdict.reasons
    )
    assert quick.protocol.unmatched_zones == []
    assert sum("не является ЗОУИТ" in note for note in quick.protocol.classify_notes) == 3


def _with_card_usages(base: ReportContext) -> ReportContext:
    """Карточка РГИС (parcel_usage) со списком ВРИ и параметрами зоны."""
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(
            feature_id="pz-1",
            zone="Ж-2",
            name="Зона застройки ИЖС",
            parcel_coverage_percent=100.0,
            permitted_uses=[
                PermittedUseReportContext(
                    code="2.1",
                    name="Для индивидуального жилищного строительства",
                    area_min="500",
                    area_max="500000",
                    building_percentage="40%",
                    margin="3",
                ),
                PermittedUseReportContext(
                    code="2.2",
                    name="Для ведения личного подсобного хозяйства",
                ),
                # дубль той же строки и нежилищный код — как в документе
                PermittedUseReportContext(
                    code="2.1",
                    name="Для индивидуального жилищного строительства",
                ),
                PermittedUseReportContext(code="4.2", name="Торговые центры"),
            ],
        )
    ]
    return base


def test_zone_regulations_card_fallback_full_params(rules, guidance):
    """Документ ПЗЗ не получен, карточка РГИС содержит параметры зоны:
    регламент строится из карточки, A и C считаются, источник помечен."""
    quick = build_quick_context_from_report(
        _with_card_usages(_base_context()),
        rules=rules,
        guidance=guidance,
        configuration=_CONFIG_OK,
    )

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.source == "rgis_card"
    assert regulations.zone_code == "Ж-2"
    assert regulations.doc_number is None
    assert regulations.total_uses == 4
    # дубль схлопнут, 4.2 отфильтрован
    assert [use.code for use in regulations.housing_uses] == ["2.1", "2.2"]

    # скоринг по параметрам карточки: A вычислен (S=1000 > Smin=500)
    area = quick.protocol.area
    assert area.status == "computed"
    assert area.deduction == 0.0
    assert "источник: карточка РГИС" in (area.note or "")
    assert quick.verdict.score == 55  # как в базовом сценарии с документом

    zoning = next(
        check
        for check in quick.protocol.checks
        if check.name == "Территориальное зонирование (ПЗЗ)"
    )
    assert "параметры из карточки РГИС" in zoning.result
    assert "документ ПЗЗ не получен" in zoning.result
    assert "pzz_card_unverified" in [item.key for item in quick.missing]

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "Зона Ж-2 — по данным карточки РГИС (документ ПЗЗ не получен)" in markdown


def test_zone_regulations_document_preferred_over_card(rules, guidance):
    """Документ совпадает с зоной карточки — карточка не используется."""
    quick = build_quick_context_from_report(
        _with_card_usages(_with_pzz(_base_context())), rules=rules, guidance=guidance
    )
    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.source == "document"
    assert regulations.doc_number == "1986/8"
    assert "pzz_card_unverified" not in [item.key for item in quick.missing]


def test_zone_regulations_document_zone_mismatch_uses_card(rules, guidance):
    """Зона участка отсутствует в документе: fallback на карточку,
    чужая зона документа не показывается."""
    base = _with_card_usages(_base_context())
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="1986/8",
            version_date="2026-08-06",
            zones=[DocumentVriZoneContext(zone_code="СХ-1", found=True, items=[
                _vri_item("1.1", "Выращивание сельхозкультур"),
            ])],
        )
    )
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.source == "rgis_card"
    assert regulations.zone_code == "Ж-2"
    assert regulations.doc_number == "1986/8"
    assert all("СХ-1" not in use.name for use in regulations.housing_uses)
    assert any("не найдена в документе ПЗЗ" in note for note in quick.warnings)

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "в документе ПЗЗ № 1986/8 не найдена" in markdown
    assert "СХ-1" not in markdown


def test_zone_regulations_document_zone_regulation_suffix_matches(rules, guidance):
    """Регламент РГИС маркирует зону суффиксом «-Р»: СХ-2-Р ≡ СХ-2 карточки."""
    base = _base_context()
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(
            feature_id="pz-1", zone="СХ-2", name="Зона ведения садоводства"
        )
    ]
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="2547/7",
            version_date="2026-07-03",
            zones=[DocumentVriZoneContext(zone_code="СХ-2-Р", found=True, items=[
                _vri_item("1.1", "Выращивание сельхозкультур"),
            ])],
        )
    )
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.zone_code == "СХ-2-Р"
    assert regulations.doc_number == "2547/7"
    assert not any("не найдена в документе ПЗЗ" in note for note in quick.warnings)

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "не найдена" not in markdown


def test_zone_regulations_suffix_match_requires_same_base(rules, guidance):
    """Суффикс «-Р» не склеивает разные зоны: СХ-1-Р ≠ СХ-2."""
    base = _base_context()
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(
            feature_id="pz-1", zone="СХ-2", name="Зона ведения садоводства"
        )
    ]
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="2547/7",
            version_date="2026-07-03",
            zones=[DocumentVriZoneContext(zone_code="СХ-1-Р", found=True, items=[
                _vri_item("1.1", "Выращивание сельхозкультур"),
            ])],
        )
    )
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is None


def test_zone_regulations_card_zone_with_zrz_suffix_matches(rules, guidance):
    """Карточка «Ж-2 (ЗРЗ-3)» ≡ документ «Ж-2»: уточнение ЗРЗ отбрасывается."""
    base = _with_pzz(_base_context())
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(
            feature_id="pz-1", zone="Ж-2 (ЗРЗ-3)", name="Зона застройки ИЖС"
        )
    ]
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.zone_code == "Ж-2"
    assert regulations.doc_number == "1986/8"
    assert not any("не найдена в документе ПЗЗ" in note for note in quick.warnings)


def test_zone_regulations_zone_card_fallback(rules, guidance):
    """Карточка участка без ВРИ (uses=0), документ не получен: состав ВРИ
    берётся из карточки зоны РГИС (terZone), источник помечается карточкой."""
    base = _base_context()
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(
            feature_id="pz-1",
            zone="Ж-2.2",
            name="Зона застройки индивидуальными и блокированными жилыми домами",
        )
    ]
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2.2",
            zone_name="Зона застройки индивидуальными и блокированными жилыми домами",
            description="Зона Ж-2.2 установлена для жилых районов.",
            usages_main=[
                PermittedUseReportContext(
                    code="2.1", name="Для индивидуального жилищного строительства"
                ),
                PermittedUseReportContext(code="6.8", name="Связь"),
            ],
            usages_aux=[PermittedUseReportContext(code="3.1", name="Коммунальное обслуживание")],
        )
    ]
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.source == "rgis_card"
    assert regulations.zone_code == "Ж-2.2"
    assert regulations.zone_description == "Зона Ж-2.2 установлена для жилых районов."
    assert regulations.total_uses == 3
    assert [use.code for use in regulations.housing_uses] == ["2.1"]
    assert regulations.housing_uses[0].kind == "main"

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "Зона Ж-2.2" in markdown
    assert "2.1 Для индивидуального жилищного строительства" in markdown


def test_zone_card_conditional_only_housing_not_a_stop(rules, guidance):
    """Жильё только в условно разрешённых видах карточки зоны — не стоп:
    ранее в скоринг передавался лишь usages_main, и такая зона ошибочно
    уходила в «не соответствует цели»."""
    base = _base_context()
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2",
            zone_name="Зона застройки ИЖС",
            usages_main=[PermittedUseReportContext(code="4.2", name="Торговля")],
            usages_conditional=[
                PermittedUseReportContext(
                    code="2.1", name="Для индивидуального жилищного строительства"
                ),
            ],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    regulations = quick.zone_regulations
    assert regulations is not None
    assert [use.code for use in regulations.housing_uses] == ["2.1"]
    assert regulations.housing_uses[0].kind == "conditional"
    assert quick.verdict.status_key != "stop"
    assert quick.verdict.score is not None

    # 6.5 (25b): целевой ВРИ только условно разрешённый — вычет V=12
    # и пометка предварительности; 100 − 35 (водные) − 10 (U) − 12 (V) = 43
    protocol = quick.protocol
    assert protocol is not None
    assert protocol.zone_use_state == "conditional_only"
    assert protocol.zone_use_deduction == 12
    assert quick.verdict.score == 43
    assert quick.verdict.preliminary is True
    assert any("условно разрешённый" in reason for reason in quick.verdict.reasons)

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "условно разрешённый вид" in markdown


def test_zone_card_aux_only_housing_annotated(rules, guidance):
    """Жильё только во вспомогательных видах — не стоп, строка помечается
    вспомогательной."""
    base = _base_context()
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2",
            zone_name="Зона застройки ИЖС",
            usages_main=[PermittedUseReportContext(code="4.2", name="Торговля")],
            usages_aux=[
                PermittedUseReportContext(
                    code="13.2", name="Ведение садоводства"
                ),
            ],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    regulations = quick.zone_regulations
    assert regulations is not None
    assert [use.code for use in regulations.housing_uses] == ["13.2"]
    assert regulations.housing_uses[0].kind == "aux"
    assert quick.verdict.status_key != "stop"

    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "вспомогательный вид" in markdown


def test_zone_use_aux_only_deduction_25c(rules, guidance):
    """6.5 (25c): целевой ВРИ только во вспомогательных — вычет V=35;
    100 − 10 (U) − 35 (V) = 55, причина и предварительная на месте."""
    base = _base_context()
    base.parcel.permitted_use = "Садоводство"
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2",
            zone_name="Зона застройки ИЖС",
            usages_main=[PermittedUseReportContext(code="4.2", name="Торговля")],
            usages_aux=[
                PermittedUseReportContext(code="13.2", name="Ведение садоводства"),
            ],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    protocol = quick.protocol
    assert protocol is not None
    assert protocol.zone_use_state == "aux_only"
    assert protocol.zone_use_deduction == 35
    assert quick.verdict.score == 20
    assert quick.verdict.preliminary is True
    assert any("вспомогательных" in reason for reason in quick.verdict.reasons)


def test_zone_use_main_no_deduction(rules, guidance):
    """6.5: целевой ВРИ в основных видах — состояние main, вычета нет."""
    base = _base_context()
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2",
            zone_name="Зона застройки ИЖС",
            usages_main=[
                PermittedUseReportContext(
                    code="2.1", name="Для индивидуального жилищного строительства"
                ),
            ],
            usages_conditional=[
                PermittedUseReportContext(code="4.2", name="Торговля"),
            ],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    protocol = quick.protocol
    assert protocol is not None
    assert protocol.zone_use_state == "main"
    assert protocol.zone_use_deduction == 0
    assert quick.verdict.score == 55


def test_zone_use_unknown_and_mixed_kinds_no_deduction(rules):
    """6.5: вид неизвестен (таблица документа) или смешан с неизвестным —
    вычета нет: штрафовать за недоказанное «только условный» нельзя."""
    from terralogic_engine.quickreport.context import _zone_use_v
    from terralogic_engine.quickreport.models import (
        QuickZoneRegulations,
        QuickZoneUse,
    )

    regulations = QuickZoneRegulations(
        zone_code="Ж-2",
        housing_uses=[
            QuickZoneUse(code="2.1", name="ИЖС", kind=None),
        ],
    )
    v, state, reason, flag = _zone_use_v(regulations, ["2.1"], rules)
    assert (v, state, reason, flag) == (0.0, "unknown", None, None)

    regulations = QuickZoneRegulations(
        zone_code="Ж-2",
        housing_uses=[
            QuickZoneUse(code="2.1", name="ИЖС", kind="conditional"),
            QuickZoneUse(code="2.1", name="ИЖС", kind=None),
        ],
    )
    v, state, _, _ = _zone_use_v(regulations, ["2.1"], rules)
    assert (v, state) == (0.0, "mixed")


def test_compute_verdict_subtracts_v(rules):
    """V входит в формулу: базовый балл снижается на величину вычета."""
    verdict = compute_verdict(
        rules,
        [],
        u=10,
        a=None,
        c=0,
        stop_reasons=[],
        suspend_reasons=[],
        preliminary_flags=[],
        v=12,
        zone_use_reason="причина вида ВРИ",
    )
    assert verdict.score == 78
    assert verdict.v == 12
    assert verdict.reasons[0] == "причина вида ВРИ"

    stopped = compute_verdict(
        rules,
        [],
        u=10,
        a=None,
        c=0,
        stop_reasons=["стоп"],
        suspend_reasons=[],
        preliminary_flags=[],
        v=12,
    )
    assert stopped.score is None
    assert stopped.v == 12


def test_zone_card_kind_dedupe_prefers_main(rules, guidance):
    """Один код в main и conditional: остаётся основная запись."""
    base = _base_context()
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2",
            usages_main=[
                PermittedUseReportContext(
                    code="2.1", name="Для индивидуального жилищного строительства"
                ),
            ],
            usages_conditional=[
                PermittedUseReportContext(
                    code="2.1", name="Для индивидуального жилищного строительства"
                ),
            ],
        )
    ]
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert [use.code for use in regulations.housing_uses] == ["2.1"]
    assert regulations.housing_uses[0].kind == "main"


def test_zone_use_line_renders_max_floors(rules, guidance):
    """Предельная этажность из документа ПЗЗ выводится в строке ВРИ."""
    base = _with_pzz(_base_context())
    base.documents.pzz.zones[0].items[0] = _vri_item(
        "2.1*",
        "Для индивидуального жилищного строительства",
        area_min=500,
        area_max=500000,
        building_percentage="25%",
        max_floors=2,
        margin=3,
    )
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    use = quick.zone_regulations.housing_uses[0]
    assert use.max_floors == 2
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "до 2 эт." in markdown
    assert "застройка до 25%" in markdown


def test_zone_regulations_zone_card_mismatch_not_substituted(rules, guidance):
    """Карточка чужой зоны молча не подставляется."""
    base = _base_context()
    base.urban_planning.parcel_zones = [
        ParcelPlanningZoneReportContext(feature_id="pz-1", zone="Ж-2.2")
    ]
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="СХ-1",
            usages_main=[PermittedUseReportContext(code="1.1", name="Сельхоз")],
        )
    ]
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    assert quick.zone_regulations is None


def test_zone_regulations_mismatch_without_card_returns_none(rules, guidance):
    """Нет карточной зоны, в документе несколько зон — неоднозначность,
    первая зона документа молча не подставляется."""
    base = _base_context()
    base.urban_planning.parcel_zones = []
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="1986/8",
            zones=[
                DocumentVriZoneContext(zone_code="Ж-1", found=True, items=[
                    _vri_item("2.1", "Для индивидуального жилищного строительства"),
                ]),
                DocumentVriZoneContext(zone_code="СХ-1", found=True, items=[
                    _vri_item("1.1", "Выращивание сельхозкультур"),
                ]),
            ],
        )
    )
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    assert quick.zone_regulations is None
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "Сведения о территориальной зоне из документа ПЗЗ не получены" in markdown
    assert "Ж-1" not in markdown


def test_zone_regulations_single_document_zone_without_card(rules, guidance):
    """Нет карточной зоны, в документе ровно одна зона — однозначна, берём её."""
    base = _base_context()
    base.urban_planning.parcel_zones = []
    base.documents = DocumentReportContext(
        pzz=PzzDocumentContext(
            number="1986/8",
            zones=[
                DocumentVriZoneContext(zone_code="Ж-2", found=True, items=[
                    _vri_item("2.1", "Для индивидуального жилищного строительства"),
                ]),
                DocumentVriZoneContext(zone_code="СХ-1", found=False),
            ],
        )
    )
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    regulations = quick.zone_regulations
    assert regulations is not None
    assert regulations.source == "document"
    assert regulations.zone_code == "Ж-2"


def test_zone_regulations_card_without_usages_returns_none(rules, guidance):
    """Карточная зона есть, но usages пусты (сценарий 50:09:0080502:21) —
    заглушка, карточный fallback не срабатывает."""
    base = _base_context()  # parcel_zones без permitted_uses
    quick = build_quick_context_from_report(base, rules=rules, guidance=guidance)

    assert quick.zone_regulations is None
    markdown = render_quickreport(quick, today=date(2026, 10, 7))
    assert "Сведения о территориальной зоне из документа ПЗЗ не получены" in markdown


# ---------------------------------------------------------------------------
# prepare_quickreport end-to-end
# ---------------------------------------------------------------------------


async def test_prepare_quickreport_persists_markdown(tmp_path) -> None:
    store = LocalCaseStore(tmp_path / "store")
    acquisition = AcquisitionPipeline(
        store=store,
        nspd=FakeNspdClient(),
        osm=FakeOsmClient(),
        dgis=FakeDgisClient(),
    )
    receipt = await acquisition.collect(
        CollectionRequest(
            case_id="case-quickreport",
            cadastral_number="52:26:0040002:3823",
            refresh_policy="always",
        )
    )
    analysis = AnalysisPipeline(store=store).analyze("case-quickreport")
    service = ReportingService(
        store=store, acquisition=acquisition, tile_fetcher=_fake_tile
    )

    result = service.prepare_quickreport("case-quickreport")

    assert result.case_id == "case-quickreport"
    assert result.collection_run_id == receipt.run_id
    assert result.analysis_id == analysis.id
    assert result.methodology_version == "6.6"
    assert result.markdown.startswith("# Экспресс-оценка земельного участка\n")
    assert "52:26:0040002:3823" in result.markdown
    persisted = store.get_latest_generated_report("case-quickreport", receipt.run_id)
    assert persisted is not None
    assert persisted.id == result.report_id
    assert persisted.template_id == "quick_report"
    assert persisted.template_version == result.methodology_version
    assert len(persisted.template_sha256) == 64
    assert persisted.markdown == result.markdown
    assert persisted.content_sha256 == result.content_sha256
    assert (
        result.content_sha256
        == hashlib.sha256(result.markdown.encode("utf-8")).hexdigest()
    )
    report_file = (
        tmp_path / "store" / "cases" / "case-quickreport" / result.relative_path
    )
    assert report_file.read_text("utf-8") == result.markdown


async def test_prepare_quickreport_builds_map_artifact(tmp_path) -> None:
    store = LocalCaseStore(tmp_path / "store")
    acquisition = AcquisitionPipeline(
        store=store,
        nspd=FakeNspdClient(),
        osm=FakeOsmClient(),
        dgis=FakeDgisClient(),
    )
    await acquisition.collect(
        CollectionRequest(
            case_id="case-quickreport",
            cadastral_number="52:26:0040002:3823",
            refresh_policy="always",
        )
    )
    AnalysisPipeline(store=store).analyze("case-quickreport")
    service = ReportingService(
        store=store, acquisition=acquisition, tile_fetcher=_fake_tile
    )

    result = service.prepare_quickreport("case-quickreport")

    assert result.map_relative_path is not None
    assert result.map_relative_path.startswith("maps/quickreport-")
    map_file = (
        tmp_path / "store" / "cases" / "case-quickreport" / result.map_relative_path
    )
    assert map_file.read_bytes().startswith(b"\x89PNG")
    assert (
        f"![Схема участка и зон (предварительная)](../{result.map_relative_path})"
        in (result.markdown)
    )
    assert "© OpenStreetMap contributors" in result.markdown


async def test_prepare_quickreport_builds_pdf_artifact(tmp_path) -> None:
    pytest.importorskip("weasyprint", reason="extra 'pdf' не установлен")
    store = LocalCaseStore(tmp_path / "store")
    acquisition = AcquisitionPipeline(
        store=store,
        nspd=FakeNspdClient(),
        osm=FakeOsmClient(),
        dgis=FakeDgisClient(),
    )
    await acquisition.collect(
        CollectionRequest(
            case_id="case-quickreport",
            cadastral_number="52:26:0040002:3823",
            refresh_policy="always",
        )
    )
    AnalysisPipeline(store=store).analyze("case-quickreport")
    service = ReportingService(
        store=store, acquisition=acquisition, tile_fetcher=_fake_tile
    )

    result = service.prepare_quickreport("case-quickreport")

    assert result.pdf_relative_path is not None
    assert result.pdf_relative_path.startswith("reports/quickreport-")
    pdf_file = (
        tmp_path / "store" / "cases" / "case-quickreport" / result.pdf_relative_path
    )
    assert pdf_file.read_bytes().startswith(b"%PDF")
    assert not any("pdf не построен" in w for w in result.warnings)


async def test_prepare_quickreport_without_pdf_extra_degrades(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalCaseStore(tmp_path / "store")
    acquisition = AcquisitionPipeline(
        store=store,
        nspd=FakeNspdClient(),
        osm=FakeOsmClient(),
        dgis=FakeDgisClient(),
    )
    await acquisition.collect(
        CollectionRequest(
            case_id="case-quickreport",
            cadastral_number="52:26:0040002:3823",
            refresh_policy="always",
        )
    )
    AnalysisPipeline(store=store).analyze("case-quickreport")
    service = ReportingService(
        store=store, acquisition=acquisition, tile_fetcher=_fake_tile
    )
    monkeypatch.setitem(sys.modules, "weasyprint", None)  # import → ImportError

    result = service.prepare_quickreport("case-quickreport")

    assert result.pdf_relative_path is None
    assert result.markdown.startswith("# Экспресс-оценка")
    assert any("pdf не построен" in w for w in result.warnings)


async def test_prepare_quickreport_offline_still_builds_map(tmp_path) -> None:
    store = LocalCaseStore(tmp_path / "store")
    acquisition = AcquisitionPipeline(
        store=store,
        nspd=FakeNspdClient(),
        osm=FakeOsmClient(),
        dgis=FakeDgisClient(),
    )
    await acquisition.collect(
        CollectionRequest(
            case_id="case-quickreport",
            cadastral_number="52:26:0040002:3823",
            refresh_policy="always",
        )
    )
    AnalysisPipeline(store=store).analyze("case-quickreport")
    service = ReportingService(
        store=store,
        acquisition=acquisition,
        tile_fetcher=lambda z, x, y, timeout: None,
    )

    result = service.prepare_quickreport("case-quickreport")

    assert result.map_relative_path is not None
    assert "Подложка карты недоступна" in result.markdown
    assert any("подложка" in warning for warning in result.warnings)


def _shape_metrics(**kw):
    from terralogic_engine.quickreport import ParcelShape

    base = {
        "area_m2": 1000.0,
        "perimeter_m": 130.0,
        "rectangularity": 0.95,
        "mrr_length_m": 40.0,
        "mrr_width_m": 25.0,
        "mrr_angle_deg": 0.0,
        "parts": 1,
        "largest_part_share": 1.0,
        "holes": 0,
        "holes_area_m2": 0.0,
        "integrity": 1.0,
        "detail": "",
    }
    base.update(kw)
    return ParcelShape(**base)


def test_classify_shape_labels():
    from terralogic_engine.quickreport import classify_shape

    assert classify_shape(_shape_metrics()) == "rectangular"
    # вытянутость старше прямоугольности: длинная полоса даже при R≈1
    assert (
        classify_shape(_shape_metrics(mrr_length_m=90.0, rectangularity=0.98))
        == "elongated"
    )
    assert classify_shape(_shape_metrics(rectangularity=0.7)) == "irregular"
    assert classify_shape(_shape_metrics(parts=2, largest_part_share=0.8)) == (
        "multipart"
    )
    # граница aspect ровно 3.0 — ещё прямоугольный/нестандартный, не вытянутый
    assert (
        classify_shape(_shape_metrics(mrr_length_m=75.0, rectangularity=0.95))
        == "rectangular"
    )


def test_configuration_exports_buildable_geometry():
    """Свободная область экспортируется в source_crs — слой карты отчёта."""
    from shapely.geometry import shape as _to_shape

    strip = _polygon([(15, -5), (25, -5), (25, 25), (15, 25)])
    outcome = _eval_config_blocking(_rectangle(40, 20), 0, [strip])
    assert outcome.buildable_geometry is not None
    exported = _to_shape(outcome.buildable_geometry)
    # source_crs == metric_crs в тестовом стенде: координаты метрические
    assert exported.area == pytest.approx(outcome.buildable_area_m2)
    minx, miny, maxx, maxy = exported.bounds
    assert (minx, miny, maxx, maxy) == (
        pytest.approx(0.0),
        pytest.approx(0.0),
        pytest.approx(40.0),
        pytest.approx(20.0),
    )

    # без блокирующих зон область = участок − отступы
    outcome = evaluate_configuration(
        _rectangle(40, 20),
        3,
        source_crs="EPSG:32637",
        metric_crs="EPSG:32637",
        test_m=10,
        control_m=12,
        grid_step_m=1.0,
        fine_grid_step_m=0.5,
        tight_c=5,
        no_fit_c=10,
    )
    assert outcome.buildable_geometry is not None
    exported = _to_shape(outcome.buildable_geometry)
    assert exported.area == pytest.approx(34 * 14)


def test_configuration_implausible_margin_falls_back_to_default(rules):
    """Аудит 2026-12-24: сбой колонки ПЗЗ «30 000 ()» в margin — принимается
    типовой отступ 3 м с предупреждением, а не пустая область (C=10)."""
    from types import SimpleNamespace

    from terralogic_engine.quickreport.context import _configuration_from_store
    from terralogic_engine.quickreport.models import (
        QuickZoneRegulations,
        QuickZoneUse,
    )

    base = _base_context()  # permitted_use «ИЖС» → префикс 2.1
    regulations = QuickZoneRegulations(
        zone_code="Ж-2",
        housing_uses=[
            QuickZoneUse(
                code="2.1*",
                name="Для индивидуального жилищного строительства",
                margin="30 000 ()",
                area_min="500",
            ),
        ],
    )
    store = SimpleNamespace(
        list_collection_receipts=lambda case_id: [
            SimpleNamespace(run_id=base.collection_run_id, aoi_id="aoi-1")
        ],
        get_area_of_interest=lambda case_id, aoi_id: SimpleNamespace(
            parcel_geometry=_square(100),
            source_crs="EPSG:32637",
            metric_crs="EPSG:32637",
        ),
    )
    warnings: list[str] = []

    outcome = _configuration_from_store(store, base, rules, regulations, warnings)

    assert outcome is not None
    assert outcome.c == 0  # с отступом 3 м, а не «область пуста» от 30 км
    assert "отступ 3 м" in outcome.detail
    assert any("неправдоподобен" in warning for warning in warnings)


def test_stop_by_card_notes_evidence_base(rules, guidance):
    """Стоп по карточке РГИС: в причины добавляется пометка о доказательной
    базе (первичный документ ПЗЗ не получен)."""
    base = _zone_only(
        _base_context(), "П(НП)", "Производственная зона (в границах н.п.)"
    )
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="П(НП)",
            zone_name="Производственная зона (в границах н.п.)",
            usages_main=[PermittedUseReportContext(code="4.2", name="Торговля")],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert quick.verdict.status_key == "stop"
    assert any(
        "карточка зоны РГИС" in reason and "ПЗЗ не получен" in reason
        for reason in quick.verdict.reasons
    )


def test_housing_zone_card_without_housing_uses_flagged(rules, guidance):
    """Жилой код зоны + карточка без жилищных видов → предупреждение о
    противоречии источника (кейс Ж-2.1 из аудита)."""
    base = _zone_only(_base_context(), "Ж-2.1", "Специализированная зона")
    base.urban_planning.pzz_zone_cards = [
        PzzZoneCardReportContext(
            feature_id="zc-1",
            zone_code="Ж-2.1",
            zone_name="Специализированная зона",
            usages_main=[PermittedUseReportContext(code="4.2", name="Торговля")],
            usages_aux=[PermittedUseReportContext(code="4.6", name="Общепит")],
        )
    ]
    quick = build_quick_context_from_report(
        base, rules=rules, guidance=guidance, configuration=_CONFIG_OK
    )

    assert any(
        "жилой код" in warning and "противоречие" in warning
        for warning in quick.warnings
    )
