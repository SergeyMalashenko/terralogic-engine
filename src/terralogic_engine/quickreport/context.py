"""Сборка контекста QuickReport из отчётного контекста кейса.

Источник данных — `reporting.build_report_context` (immutable run кейса);
здесь только производные: факторы с текстами guidance, скоринг методики 6.2
(каталог классов ст. 105 ЗК РФ, универсальная шкала E0–E4, Q30 при
неизвестном режиме, U коммуникаций, A площади, C конфигурации),
человекочитаемое окружение. Разделено на чистую часть
(`build_quick_context_from_report`, тестируется без store; геометрическая
проверка передаётся готовым `ConfigurationOutcome`) и store-обёртку
(`build_quick_context` — добывает контур участка и считает C).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Literal

from terralogic_engine.reporting.context import build_report_context
from terralogic_engine.reporting.models import (
    DocumentVriZoneContext,
    ParcelPlanningZoneReportContext,
    ParcelReportContext,
    ReclamationReportContext,
    ReportContext,
    ZouitRegimeDocumentContext,
    ZouitReportContext,
)
from terralogic_engine.store.base import CaseStore

from .geometry import (
    ConfigurationOutcome,
    ParcelShape,
    classify_shape,
    evaluate_configuration,
    evaluate_shape,
)
from .models import (
    QuickFactor,
    QuickMissingItem,
    QuickPassport,
    QuickProtocol,
    QuickProtocolArea,
    QuickProtocolCheck,
    QuickProtocolClassState,
    QuickProtocolComm,
    QuickProtocolFactor,
    QuickProtocolGeometry,
    QuickProtocolGroup,
    QuickProtocolShape,
    QuickProtocolSource,
    QuickReportContext,
    QuickSurroundings,
    QuickVerdict,
    QuickZoneRegulations,
    QuickZoneUse,
)
from .rules import (
    GroupDeduction,
    ScoredFactor,
    ScoringRules,
    VerdictResult,
    ZoneGuidance,
    ZouitCatalog,
    compute_verdict,
    load_missing_texts,
    load_scoring_rules,
    load_zone_guidance,
    load_zouit_catalog,
    match_guidance,
    methodology_sha256,
)

_MAX_SURROUNDING_LINES = 6
_HOUSING_CODE_PREFIXES = ("1", "2")
_NUMBER_RE = re.compile(r"\d[\d ]*(?:[.,]\d+)?")


def _is_housing_use(code: str | None, *, card_source: bool = False) -> bool:
    """Коды групп 1.* (садоводство/огородничество) и 2.* (жильё), а также
    «13.2*» — ведение садоводства со звёздочкой: в ПЗЗ Московской области
    сноска «*» у этого кода разрешает возведение одного жилого дома.

    Для карточек РГИС (card_source=True) сноска «*» документа в плоский
    перечень не переносится, поэтому «13.2»/«1.5» без звёздочки включаются:
    нюанс остаётся на подтверждении первичным документом, а ложный стоп
    садоводческой зоны хуже пометки о неполноте параметров.
    """
    if not code:
        return False
    stripped = code.lstrip()
    if stripped.rstrip().endswith("*") and stripped.rstrip("* ").startswith("13.2"):
        return True
    head = stripped.split(".", 1)[0].rstrip("*")
    if head in _HOUSING_CODE_PREFIXES:
        return True
    return card_source and stripped.rstrip("* ") in ("13.2", "1.5")


def _normalize_zone_code(code: str | None) -> str:
    """Код зоны для сравнения: верхний регистр, без пробелов, единый дефис.

    Хвост в скобках после пробела отбрасывается: «Ж-2 (ЗРЗ-3)» ≡ «Ж-2»
    (уточнение зоны регулирования застройки из карточки участка),
    а «П(НП)» сохраняется — там скобки без пробела, часть кода.
    """
    if not code:
        return ""
    stripped = re.sub(r"\s+\([^)]*\)$", "", code.strip())
    normalized = stripped.upper().replace("—", "-").replace("–", "-")
    return re.sub(r"\s+", "", normalized)


def _zone_codes_match(document_code: str, passport_code: str) -> bool:
    """Код зоны из документа ПЗЗ vs код из карточки участка.

    Регламенты РГИС маркируют зону суффиксом «-Р» (СХ-2-Р ≡ СХ-2);
    сравнение иначе строгое — «Ж-2Б» и «Ж-2.1» различны.
    """
    doc = _normalize_zone_code(document_code)
    passport = _normalize_zone_code(passport_code)
    if not doc or not passport:
        return False
    if doc == passport:
        return True
    return doc.removesuffix("-Р") == passport.removesuffix("-Р") and (
        doc.endswith("-Р") or passport.endswith("-Р")
    )


def _primary_parcel_zone(
    base: ReportContext,
) -> ParcelPlanningZoneReportContext | None:
    """Зона карточки РГИС с максимальной долей покрытия участка."""
    zones = base.urban_planning.parcel_zones
    if not zones:
        return None
    return max(zones, key=lambda zone: zone.parcel_coverage_percent or 0.0)


def _zone_code_head(
    regulations: QuickZoneRegulations | None,
    card_zone: ParcelPlanningZoneReportContext | None,
) -> str | None:
    """Базовый код зоны: «П(НП)» → «П», «СХ-3» → «СХ» (для non_housing_zones)."""
    code = (
        regulations.zone_code
        if regulations is not None
        else (card_zone.zone if card_zone is not None else None)
    )
    if not code:
        return None
    head = re.split(r"[-(]", code.strip(), maxsplit=1)[0].strip().upper()
    return head or None


def _housing_uses(
    items: list,
    kind: Literal["main", "aux", "conditional"] | None = None,
    *,
    card_source: bool = False,
) -> list[QuickZoneUse]:
    """Жилищные строки ВРИ без дублей (одна строка встречается в
    пересекающихся таблицах документа)."""
    housing = [
        QuickZoneUse(
            code=item.code,
            name=item.name,
            area_min=item.area_min,
            area_max=item.area_max,
            building_percentage=item.building_percentage,
            max_floors=getattr(item, "max_floors", None),
            margin=item.margin,
            kind=kind,
        )
        for item in items
        if _is_housing_use(item.code, card_source=card_source)
    ]
    seen: set[tuple[str | None, str | None]] = set()
    unique: list[QuickZoneUse] = []
    for use in housing:
        key = (use.code, use.name)
        if key in seen:
            continue
        seen.add(key)
        unique.append(use)
    return unique


def _document_regulations(
    zone: DocumentVriZoneContext,
    documents,
) -> QuickZoneRegulations:
    """Регламент зоны из документа ПЗЗ (авторитетный источник)."""
    return QuickZoneRegulations(
        zone_code=zone.zone_code,
        zone_name=zone.zone_name,
        zone_description=zone.zone_description,
        doc_number=documents.pzz.number,
        doc_version_date=documents.pzz.version_date,
        source="document",
        total_uses=len(zone.items),
        housing_uses=_housing_uses(zone.items),
    )


def _card_zone_regulations(
    card_zone: ParcelPlanningZoneReportContext | None,
    documents,
) -> QuickZoneRegulations | None:
    """Fallback: регламент из карточки РГИС (слой parcel_usage).

    Реквизиты документа сохраняются, если ПЗЗ получен, но зоны участка
    в нём нет — рендер различит «документ не получен» и «зона не найдена».
    """
    if card_zone is None or not card_zone.permitted_uses:
        return None
    pzz = documents.pzz if documents is not None else None
    return QuickZoneRegulations(
        zone_code=card_zone.zone or "",
        zone_name=card_zone.name,
        doc_number=pzz.number if pzz is not None else None,
        doc_version_date=pzz.version_date if pzz is not None else None,
        source="rgis_card",
        total_uses=len(card_zone.permitted_uses),
        housing_uses=_housing_uses(list(card_zone.permitted_uses), card_source=True),
    )


def _zone_card_regulations(
    base: ReportContext,
    passport_zone: str | None,
    documents,
) -> QuickZoneRegulations | None:
    """Fallback: официальный состав ВРИ из карточки зоны РГИС (слой 379).

    Параметров (площадь/отступы) в карточке зоны нет — только перечень ВРИ;
    используется, когда карточка участка (parcel_usage) перечня не содержит.
    Скорингу передаются все три вида разрешения: основные, условно
    разрешённые и вспомогательные (раньше терялись — зона с жильём только
    в условно разрешённых ошибочно уходила в стоп).
    """
    cards = base.urban_planning.pzz_zone_cards
    if not cards:
        return None
    match = None
    if passport_zone:
        match = next(
            (
                card
                for card in cards
                if card.zone_code and _zone_codes_match(card.zone_code, passport_zone)
            ),
            None,
        )
    elif len(cards) == 1:
        match = cards[0]
    if match is None or not (
        match.usages_main or match.usages_aux or match.usages_conditional
    ):
        return None
    pzz = documents.pzz if documents is not None else None
    # Приоритет вида: основной > условно разрешённый > вспомогательный —
    # дедупликация внутри _housing_uses сохраняет первое вхождение.
    housing = (
        _housing_uses(list(match.usages_main), kind="main", card_source=True)
        + _housing_uses(
            list(match.usages_conditional), kind="conditional", card_source=True
        )
        + _housing_uses(list(match.usages_aux), kind="aux", card_source=True)
    )
    seen: set[tuple[str | None, str | None]] = set()
    unique: list[QuickZoneUse] = []
    for use in housing:
        key = (use.code, use.name)
        if key in seen:
            continue
        seen.add(key)
        unique.append(use)
    return QuickZoneRegulations(
        zone_code=match.zone_code or "",
        zone_name=match.zone_name,
        zone_description=match.description,
        doc_number=pzz.number if pzz is not None else None,
        doc_version_date=pzz.version_date if pzz is not None else None,
        source="rgis_card",
        total_uses=(
            len(match.usages_main)
            + len(match.usages_aux)
            + len(match.usages_conditional)
        ),
        housing_uses=unique,
    )


def _zone_regulations(base: ReportContext) -> QuickZoneRegulations | None:
    """ВРИ территориальной зоны участка.

    Приоритет: таблица документа ПЗЗ, совпадающая с зоной карточки, →
    карточка участка РГИС (parcel_usage) → карточка зоны РГИС (слой 379,
    официальный состав ВРИ без параметров).
    Чужая зона документа никогда не подставляется молча: без карточки
    несколько найденных зон документа неоднозначны → None.
    """
    documents = base.documents
    found: list[DocumentVriZoneContext] = []
    if documents is not None and documents.pzz is not None:
        found = [zone for zone in documents.pzz.zones if zone.found]
    card_zone = _primary_parcel_zone(base)
    passport_zone = card_zone.zone if card_zone is not None else None
    if found and passport_zone:
        match = next(
            (
                zone
                for zone in found
                if _zone_codes_match(zone.zone_code, passport_zone)
            ),
            None,
        )
        if match is not None:
            return _document_regulations(match, documents)
        fallback = _card_zone_regulations(
            card_zone, documents
        ) or _zone_card_regulations(base, passport_zone, documents)
        if fallback is not None:
            fallback.doc_zone_absent = True
        return fallback
    if found and passport_zone is None and len(found) == 1:
        return _document_regulations(found[0], documents)
    if not found:
        return _card_zone_regulations(card_zone, documents) or _zone_card_regulations(
            base, passport_zone, documents
        )
    return None


# ---------------------------------------------------------------------------
# Факторы для таблицы отчёта (guidance-тексты; на балл влияет скоринг ниже)
# ---------------------------------------------------------------------------


def _factors(
    base: ReportContext,
    rules: ScoringRules,
    guidance: ZoneGuidance,
    warnings: list[str],
    *,
    unknown_regime: set[str],
    catalog: ZouitCatalog,
) -> list[QuickFactor]:
    """Строки таблицы факторов — по одной на тип зоны.

    Записи одной зоны под кратким и полным наименованием, дубли слоёв и
    источников схлопываются в одну строку с коротким каноническим
    названием (title из zone_guidance); охват — максимальный среди
    объединённых записей (консервативный показ). Для зон с неизвестным
    режимом (Q30) текст — вариант «неопределённость» (6.2 §8/§12), а не
    описание подтверждённого режима. Зона без записи guidance получает
    строку из класса каталога (универсальная шкала).
    """
    collapsed: dict[str, QuickFactor] = {}
    for zone in base.zouit:
        entry = match_guidance(guidance, zone_type=zone.zone_type, name=zone.name)
        catalog_entry = catalog.classify(zone.zone_type, zone.name)
        if catalog_entry is not None and catalog_entry.handling == "not_zouit":
            continue
        if (
            catalog_entry is not None
            and catalog_entry.handling == "melioration"
            and not base.reclamation
        ):
            # INFO_MELIORATION (6.3 §6.1): общий слой без подтверждённой
            # системы — информационная запись вне таблицы ограничений,
            # но видимая клиенту (рендерится отдельным абзацем).
            collapsed["info_melioration"] = QuickFactor(
                rule_id="info_melioration",
                title="Мелиорируемые земли",
                zone_name=zone.name,
                coverage_percent=zone.parcel_coverage_percent,
                coverage_word=rules.coverage_word(zone.parcel_coverage_percent),
                guidance=rules.texts.get("info_melioration", ""),
                informational=True,
            )
            continue
        if entry is None:
            if catalog_entry is None:
                warnings.append(f"зона без текста guidance: {zone.name}")
                continue
            key = f"catalog:{catalog_entry.item}"
            title = catalog_entry.class_name
        else:
            key = entry.key
            title = entry.title
        is_unknown_regime = key in unknown_regime or (
            catalog_entry is not None
            and f"catalog:{catalog_entry.item}" in unknown_regime
        )
        if is_unknown_regime:
            guidance_text = (
                entry.guidance_unknown_regime
                if entry is not None and entry.guidance_unknown_regime
                else rules.texts.get("q30_factor_guidance", "")
            )
            action = (
                entry.action if entry is not None else None
            ) or rules.texts.get("q30_factor_action")
        else:
            guidance_text = entry.guidance if entry is not None else ""
            action = entry.action if entry is not None else None
        coverage = zone.parcel_coverage_percent
        existing = collapsed.get(key)
        if existing is None or coverage > existing.coverage_percent:
            collapsed[key] = QuickFactor(
                rule_id=key,
                title=title,
                zone_name=title,
                coverage_percent=coverage,
                coverage_word=rules.coverage_word(coverage),
                guidance=guidance_text,
                action=action,
                informational=False,
            )
    valuable_rows = [
        row
        for row in base.reclamation
        if str(row.is_valuable or "").casefold() == "да"
    ]
    if valuable_rows:
        # Перечень особо ценных угодий — не зона из base.zouit, а вывод
        # маршрута §6.1.5 по reclamation; строка таблицы добавляется явно.
        valuable_entry = next(
            (item for item in guidance.zones.values() if item.key == "valuable_list"),
            None,
        )
        valuable_coverage = max(
            row.parcel_coverage_percent or 0.0 for row in valuable_rows
        )
        collapsed["valuable_list"] = QuickFactor(
            rule_id="valuable_list",
            title="Перечень особо ценных с/х угодий",
            zone_name="Перечень особо ценных с/х угодий",
            coverage_percent=valuable_coverage,
            coverage_word=rules.coverage_word(valuable_coverage),
            guidance=(
                valuable_entry.guidance if valuable_entry is not None else ""
            ),
            action=valuable_entry.action if valuable_entry is not None else None,
            informational=False,
        )
    factors = list(collapsed.values())
    comm_note = guidance.misc.get("communications")
    if comm_note:
        factors.append(
            QuickFactor(
                rule_id="communications_unknown",
                title="Коммуникации не проверены",
                zone_name="—",
                coverage_percent=0.0,
                coverage_word="—",
                guidance=comm_note,
                informational=True,
            )
        )
    factors.sort(key=lambda f: (f.informational, -f.coverage_percent))
    return factors


# ---------------------------------------------------------------------------
# Скоринг 6.2: классификация зон в группы, U, A, достаточность
# ---------------------------------------------------------------------------


def _zone_merge_key(zone: ZouitReportContext) -> str:
    """Ключ слияния: реестровый номер, иначе нормализованное название (п. 3.1)."""
    registry = (zone.registry_number or "").strip()
    if registry:
        return registry
    return " ".join(zone.name.casefold().split())


def _zone_tokens(name: str) -> tuple[str, ...]:
    """Нормализованные токены наименования зоны (casefold, одиночные пробелы)."""
    return tuple(" ".join(name.casefold().split()).split())


def _merge_short_full_names(
    parts: dict[str, dict[str, float]],
    representative: dict[str, ZouitReportContext],
    registry_of: dict[str, str | None],
    notes: list[str],
) -> None:
    """Слияние краткого и полного наименований одной зоны (п. 3.1).

    Краткое наименование — токен-префикс полного («Водоохранная зона» ⊂
    «Водоохранная зона р. Пахра»): записи описывают одну зону под кратким
    (витрина) и полным (реестр) описанием и объединяются, охват — максимум,
    представитель — полное наименование. Разные зоны одного типа («…р. Пахра»
    и «…р. Москва») префиксом не связаны и не объединяются. Конфликт
    реестровых номеров (оба есть и различаются) запрещает слияние; краткое
    наименование-префикс нескольких полных остаётся отдельной записью.
    """
    for short_key in sorted(
        parts, key=lambda key: len(_zone_tokens(representative[key].name))
    ):
        if short_key not in parts:
            continue
        short_tokens = _zone_tokens(representative[short_key].name)
        if len(short_tokens) < 2:
            continue
        candidates: list[str] = []
        for key, zone in representative.items():
            if key == short_key or key not in parts:
                continue
            tokens = _zone_tokens(zone.name)
            is_prefix = (
                len(tokens) > len(short_tokens)
                and tokens[: len(short_tokens)] == short_tokens
            )
            if not is_prefix:
                continue
            short_reg = registry_of.get(short_key)
            long_reg = registry_of.get(key)
            if short_reg and long_reg and short_reg != long_reg:
                continue
            candidates.append(key)
        if len(candidates) != 1:
            if len(candidates) > 1:
                notes.append(
                    f"краткое наименование {representative[short_key].name!r} "
                    "соответствует нескольким зонам — оставлено отдельной записью"
                )
            continue
        long_key = candidates[0]
        for source, coverage in parts.pop(short_key).items():
            slots = parts[long_key]
            slots[source] = max(slots.get(source, 0.0), coverage)
        notes.append(
            f"слияние краткого и полного наименования: "
            f"{representative[short_key].name!r} объединено с {representative[long_key].name!r}"
        )
        registry_of[long_key] = registry_of.get(long_key) or registry_of.get(short_key)


def _drop_category_echoes(
    parts: dict[str, dict[str, float]],
    representative: dict[str, ZouitReportContext],
    registry_of: dict[str, str | None],
    notes: list[str],
) -> None:
    """Слой-витрина, повторяющий тип первичной записи реестра, отбрасывается.

    Витрина (запись без реестрового номера) отдаёт пересечение под кратким
    наименованием категории («Охранная зона транспорта», «Зоны охраны
    объектов культурного наследия»), которое совпадает с типом zone_type
    первичной записи реестра ЗОУИТ. Это краткое описание того же объекта,
    а не самостоятельная зона: первичная запись важнее витрины (п. 3.1).
    Совпадение только по охвату без совпадения наименования основанием
    не является — разные зоны могут иметь равный охват.
    """
    registered_types = {
        " ".join(zone.zone_type.casefold().split())
        for key, zone in representative.items()
        if key in parts and registry_of.get(key) and (zone.zone_type or "").strip()
    }
    for key in list(parts):
        if registry_of.get(key):
            continue
        zone = representative[key]
        name_norm = " ".join(zone.name.casefold().split())
        if name_norm and name_norm in registered_types:
            coverage = max(parts.pop(key).values())
            notes.append(
                f"слой {zone.name!r} ({coverage:g}%) совпадает с типом первичной "
                "записи реестра — краткое наименование той же зоны, "
                "отдельным фактором не считается"
            )


def _regime_document(
    base: ReportContext, zone: ZouitReportContext
) -> ZouitRegimeDocumentContext | None:
    """Акт, устанавливающий зону: по реестровому номеру, иначе по имени."""
    documents = base.documents
    if documents is None:
        return None
    registry = (zone.registry_number or "").strip()
    if registry:
        for regime in documents.zouit_regimes:
            if (regime.registry_number or "").strip() == registry:
                return regime
    folded = " ".join(zone.name.casefold().split())
    for regime in documents.zouit_regimes:
        if regime.name and " ".join(regime.name.casefold().split()) == folded:
            return regime
    return None


_AIRPORT_ORDINALS = (
    ("перв", 1),
    ("втор", 2),
    ("трет", 3),
    ("четверт", 4),
    ("четвёрт", 4),
    ("пят", 5),
    ("шест", 6),
    ("седьм", 7),
    ("восьм", 8),
)


def _airport_ordinal(name: str) -> int | None:
    """Номер приаэродромной подзоны из наименования записи (None — не подзона)."""
    folded = name.casefold()
    marker = folded.find("подзон")
    if marker < 0:
        return None
    head = folded[:marker]
    for stem, number in _AIRPORT_ORDINALS:
        if stem in head:
            return number
    return None


def _special_factor(
    rules: ScoringRules,
    guidance: ZoneGuidance,
    *,
    catalog_item: str,
    zone: ZouitReportContext,
    coverage: float,
    factor_id: str,
    act: ZouitRegimeDocumentContext | None,
    notes: list[str],
) -> ScoredFactor | None:
    """Фактор сохранённого спецправила 6.1 (d — подтверждённое влияние)."""
    pair = rules.factor_by_id(factor_id)
    if pair is None:
        notes.append(f"каталог ссылается на отсутствующее спецправило {factor_id!r}")
        return None
    group, rule = pair
    entry = match_guidance(guidance, zone_type=zone.zone_type, name=zone.name)
    return ScoredFactor(
        group_key=group.key,
        group_title=group.title,
        factor_title=rule.title,
        zone_name=zone.name,
        source=str(getattr(zone.source, "value", zone.source)),
        coverage=coverage,
        deduction=rule.deduction_for(coverage),
        display_name=entry.title if entry is not None else rule.title,
        catalog_item=catalog_item,
        effect_code=f"special:{rule.id}",
        deduction_kind="d",
        regime_state="known",
        act_number=act.document_number if act else None,
        act_date=(act.registration_date if act else None),
        registry_number=zone.registry_number,
    )


def _q30_factor(
    rules: ScoringRules,
    guidance: ZoneGuidance,
    catalog: ZouitCatalog,
    *,
    catalog_item: str,
    zone: ZouitReportContext,
    coverage: float,
    act: ZouitRegimeDocumentContext | None,
) -> ScoredFactor:
    """Q30: пересечение подтверждено, существенный режим зоны неизвестен (§12)."""
    entry = match_guidance(guidance, zone_type=zone.zone_type, name=zone.name)
    group_key = _catalog_group_key(catalog, catalog_item)
    return ScoredFactor(
        group_key=group_key,
        group_title=catalog.groups.get(group_key, group_key),
        factor_title=_catalog_class_name(catalog, catalog_item),
        zone_name=zone.name,
        source=str(getattr(zone.source, "value", zone.source)),
        coverage=coverage,
        deduction=rules.q_regime_unknown,
        display_name=entry.title if entry is not None else zone.name,
        catalog_item=catalog_item,
        effect_code="Q30",
        deduction_kind="q",
        regime_state="unknown",
        act_number=act.document_number if act else None,
        act_date=(act.registration_date if act else None),
        registry_number=zone.registry_number,
    )


def _melioration_factors(
    rules: ScoringRules,
    guidance: ZoneGuidance,
    catalog: ZouitCatalog,
    *,
    entry: Any,
    zone: ZouitReportContext,
    coverage: float,
    reclamation: list[ReclamationReportContext],
    act: ZouitRegimeDocumentContext | None,
    notes: list[str],
) -> list[ScoredFactor]:
    """Мелиорация — специальный маршрут §6.1 методики 6.3.

    Только общий слой (reclamation-пересечений нет) → INFO_MELIORATION:
    информационная запись вне суммы вычетов. Подтверждённая система
    (тип Орошение/Осушение известен) при неизвестном режиме → Q30.
    Признак is_valuable=да → отдельный Q30 за перечень особо ценных угодий
    (нагрузка правовая, отлична от физической — §6.1.5); противоречие
    источников фиксируется, но не разрешается «в пользу клиента».
    """
    guidance_entry = match_guidance(guidance, zone_type=zone.zone_type, name=zone.name)
    common: dict[str, Any] = {
        "group_key": entry.group_key,
        "group_title": catalog.groups.get(entry.group_key, entry.group_key),
        "source": str(getattr(zone.source, "value", zone.source)),
        "coverage": coverage,
        "catalog_item": entry.item,
        "act_number": act.document_number if act else None,
        "act_date": (act.registration_date if act else None),
        "registry_number": zone.registry_number,
    }
    if not reclamation:
        return [
            ScoredFactor(
                **common,
                factor_title=entry.class_name,
                zone_name=zone.name,
                deduction=0.0,
                display_name=(
                    guidance_entry.title if guidance_entry else entry.class_name
                ),
                effect_code="INFO_MELIORATION",
                deduction_kind="info",
                regime_state="unknown",
                contributes_to_score=False,
                decision_reason=(
                    "общий информационный слой; reclamation-пересечений нет — "
                    "конкретная система не установлена; проверены: карточка "
                    "РГИС (agriculture/reclamation), документальный контур "
                    "(6.3 §6.1.2–6.1.3)"
                ),
            )
        ]
    types = sorted(
        {row.reclamation_type for row in reclamation if row.reclamation_type}
    )
    type_note = f" (тип: {', '.join(types)})" if types else ""
    factors = [
        ScoredFactor(
            **common,
            factor_title=f"{entry.class_name}{type_note}",
            zone_name=zone.name,
            deduction=rules.q_regime_unknown,
            display_name=guidance_entry.title if guidance_entry else entry.class_name,
            effect_code="Q30",
            deduction_kind="q",
            regime_state="unknown",
            decision_reason=(
                f"подтверждена мелиоративная система{type_note} "
                "(agriculture/reclamation РГИС); существенный режим для цели "
                "не установлен — Q30 (6.3 §6.1.3)"
            ),
        )
    ]
    marks = {
        str(row.is_valuable).casefold() for row in reclamation if row.is_valuable
    }
    if "да" in marks:
        factors.append(
            ScoredFactor(
                **common,
                factor_title="Перечень особо ценных с/х угодий",
                zone_name="Перечень особо ценных с/х угодий",
                deduction=rules.q_regime_unknown,
                display_name="Перечень особо ценных с/х угодий",
                effect_code="Q30",
                deduction_kind="q",
                regime_state="unknown",
                decision_reason=(
                    "is_valuable=да (agriculture/reclamation РГИС): участок "
                    "в перечне особо ценных угодий; применимость к текущему "
                    "зонированию не установлена — противоречие источников "
                    "зафиксировано, не разрешается в пользу клиента "
                    "(6.3 §6.1.3, §6.1.5)"
                ),
            )
        )
        notes.append(
            "противоречие источников: участок в перечне особо ценных с/х "
            "угодий (is_valuable=да) при текущем зонировании — проверить "
            "применимость и основания включения"
        )
    elif marks == {"нет"}:
        notes.append(
            "перечень особо ценных угодий: участок не входит "
            "(is_valuable=нет, agriculture/reclamation РГИС)"
        )
    else:
        notes.append(
            "перечень особо ценных угодий: признак is_valuable не получен"
        )
    return factors


def _catalog_group_key(catalog: ZouitCatalog, item: str) -> str:
    for entry in catalog.entries:
        if entry.item == item:
            return entry.group_key
    return ""


def _catalog_class_name(catalog: ZouitCatalog, item: str) -> str:
    for entry in catalog.entries:
        if entry.item == item:
            return entry.class_name
    return ""


def _classify_airport(
    airport_zones: list[tuple[ZouitReportContext, float]],
    rules: ScoringRules,
    guidance: ZoneGuidance,
    catalog: ZouitCatalog,
    base: ReportContext,
    notes: list[str],
) -> list[ScoredFactor]:
    """Приаэродромная территория (6.2 §3, §5 п. 8).

    «Шестая подзона» — спецправило 6.1 (бэнды 1/3/5); иная подзона с
    подтверждённым сектором — спецправило 15; подзона без сектора — Q30
    (режим в части сектора не установлен); общий контур без подзон — Q30.
    Записи секторов не дают отдельных факторов: сектор подтверждает режим
    своей подзоны. Общий контур отбрасывается при наличии записей подзон
    (первичный реестр важнее витрины).
    """
    factors: list[ScoredFactor] = []
    subzones = [
        (zone, coverage)
        for zone, coverage in airport_zones
        if _airport_ordinal(zone.name) is not None
    ]
    general = [
        (zone, coverage)
        for zone, coverage in airport_zones
        if _airport_ordinal(zone.name) is None
    ]
    pure_subzone_ordinals = {
        _airport_ordinal(zone.name)
        for zone, _ in subzones
        if "сектор" not in zone.name.casefold()
    }
    sector_ordinals = {
        _airport_ordinal(zone.name)
        for zone, _ in subzones
        if "сектор" in zone.name.casefold()
    }
    for zone, coverage in subzones:
        ordinal = _airport_ordinal(zone.name)
        is_sector = "сектор" in zone.name.casefold()
        if is_sector and ordinal in pure_subzone_ordinals:
            notes.append(
                f"сектор поглощён записью своей подзоны и отдельным фактором "
                f"не считается: {zone.name!r}"
            )
            continue
        act = _regime_document(base, zone)
        if ordinal == 6:
            factor = _special_factor(
                rules,
                guidance,
                catalog_item="8",
                zone=zone,
                coverage=coverage,
                factor_id="airport_subzone_no_height",
                act=act,
                notes=notes,
            )
        elif is_sector or ordinal in sector_ordinals:
            factor = _special_factor(
                rules,
                guidance,
                catalog_item="8",
                zone=zone,
                coverage=coverage,
                factor_id="airport_subzone_height",
                act=act,
                notes=notes,
            )
        else:
            factor = _q30_factor(
                rules, guidance, catalog, catalog_item="8", zone=zone,
                coverage=coverage, act=act,
            )
        if factor is not None:
            factors.append(factor)
    if general:
        if subzones:
            names = ", ".join(zone.name for zone, _ in general)
            notes.append(
                f"общий контур приаэродромной территории замещён подзоной: {names}"
            )
        else:
            for zone, coverage in general:
                factors.append(
                    _q30_factor(
                        rules, guidance, catalog, catalog_item="8", zone=zone,
                        coverage=coverage, act=_regime_document(base, zone),
                    )
                )
    return factors


# Префиксы наименований классовых слоёв-витрин (без конкретного объекта):
# «Зоны и территории ОКН», «Охранные зоны ООПТ» и т.п. Записи уровня объекта
# («Водоохранная зона р. Пахра») витринами не являются.
_CLASS_LAYER_PREFIXES = ("зоны и территории", "охранные зоны ")


def _is_class_layer_name(name: str) -> bool:
    """Наименование — классовый слой-витрина (общая форма без объекта)."""
    folded = " ".join(name.casefold().split())
    return folded.startswith(_CLASS_LAYER_PREFIXES)


def _merge_class_echoes(
    factors: list[ScoredFactor], notes: list[str]
) -> list[ScoredFactor]:
    """Классовая витрина не даёт второго вычета к реестровой записи (6.2 §7).

    Внутри одного класса каталога: запись-витрина (нет реестрового номера,
    общее наименование слоя — «Зоны и территории ОКН», «Охранные зоны ООПТ»)
    вливается в единственную реестровую запись класса (охват — максимум);
    если реестровых записей несколько, витрина отбрасывается с отметкой
    (приписать одному объекту нельзя); если реестровых нет, витрины класса
    сливаются в одну. Записи уровня объекта без номера (краткое наименование
    конкретной зоны) — не витрины и сохраняются отдельно (консервативно).
    Несколько реестровых записей (разные объекты) — самостоятельные факторы.
    """
    by_item: dict[str, list[ScoredFactor]] = {}
    for factor in factors:
        by_item.setdefault(factor.catalog_item, []).append(factor)
    result: list[ScoredFactor] = []
    for item, group_factors in by_item.items():
        echo_ids = {
            id(f)
            for f in group_factors
            if not f.registry_number and _is_class_layer_name(f.zone_name)
        }
        named = [f for f in group_factors if f.registry_number]
        if not echo_ids:
            result.extend(group_factors)
            continue
        echoes = [f for f in group_factors if id(f) in echo_ids]
        keepers = [f for f in group_factors if id(f) not in echo_ids]
        if len(named) == 1:
            keeper = named[0]
            coverage = max([keeper.coverage, *(f.coverage for f in echoes)])
            notes.append(
                f"слияние записей класса {item}: слой-витрина — тот же класс, "
                "вторым вычетом не считается"
            )
            result.extend(
                replace(keeper, coverage=coverage) if f is keeper else f
                for f in keepers
            )
            continue
        if not named:
            keeper = echoes[0]
            coverage = max(f.coverage for f in echoes)
            notes.append(
                f"слияние записей-витрин класса {item}: одна зона класса, "
                "один фактор"
            )
            result.append(replace(keeper, coverage=coverage))
            result.extend(keepers)
            continue
        names = ", ".join(f.zone_name for f in echoes)
        notes.append(
            f"витрина класса {item} без реестрового номера при нескольких "
            f"именных зонах отброшена (нельзя приписать одному объекту): {names}"
        )
        result.extend(keepers)
    return result


def _classify_zones(
    base: ReportContext,
    rules: ScoringRules,
    guidance: ZoneGuidance,
    catalog: ZouitCatalog,
) -> tuple[list[ScoredFactor], list[str], bool, list[str]]:
    """Группы ограничений по каталогу ст. 105 ЗК РФ (6.2 §5).

    Слияние: по реестровому номеру, иначе по нормализованному названию;
    затем — краткое наименование-префикс полного и слои-витрины, повторяющие
    тип первичной записи реестра (_merge_short_full_names,
    _drop_category_echoes). Внутри источника и между источниками — максимум
    охвата (дубли слоёв и версии границ неотличимы без геометрии; расхождение
    версий — отметка «предварительная»). Классификация: каталог задаёт класс
    и обработку — спецправило 6.1 (d), универсальная шкала E при
    подтверждённом режиме (курируемая таблица regime_effects), иначе Q30.
    Зона вне каталога — без надёжной классификации → BLOCKING_UNKNOWN.
    """
    parts: dict[str, dict[str, float]] = {}
    representative: dict[str, ZouitReportContext] = {}
    registry_of: dict[str, str | None] = {}
    for zone in base.zouit:
        key = _zone_merge_key(zone)
        source = str(getattr(zone.source, "value", zone.source))
        slots = parts.setdefault(key, {})
        slots[source] = max(slots.get(source, 0.0), zone.parcel_coverage_percent)
        representative.setdefault(key, zone)
        registry = (zone.registry_number or "").strip()
        registry_of.setdefault(key, registry or None)

    notes: list[str] = []
    _merge_short_full_names(parts, representative, registry_of, notes)
    _drop_category_echoes(parts, representative, registry_of, notes)

    conservative = False
    classified: list[ScoredFactor] = []
    still_unmatched: list[str] = []
    airport_zones: list[tuple[ZouitReportContext, float]] = []
    for key, by_source in parts.items():
        coverage = min(100.0, max(by_source.values()))
        spread = max(by_source.values()) - min(by_source.values())
        if len(by_source) > 1 and spread > 1.0:
            conservative = True
        zone = representative[key]
        entry = catalog.classify(zone.zone_type, zone.name)
        if entry is None:
            still_unmatched.append(zone.name)
            continue
        if entry.handling == "not_zouit":
            notes.append(
                f"не является ЗОУИТ по ст. 105 ЗК РФ — исключена из скоринга: "
                f"{zone.name!r}"
            )
            continue
        if entry.handling == "melioration":
            classified.extend(
                _melioration_factors(
                    rules,
                    guidance,
                    catalog,
                    entry=entry,
                    zone=zone,
                    coverage=coverage,
                    reclamation=base.reclamation,
                    act=_regime_document(base, zone),
                    notes=notes,
                )
            )
            continue
        if entry.handling == "airport":
            airport_zones.append((zone, coverage))
            continue
        if entry.obsolete:
            notes.append(
                f"класс ст. 105 п. {entry.item} утратил силу в проверенной "
                f"редакции — проверить актуальность основания: {zone.name!r}"
            )
        if entry.handling.startswith("special:"):
            factor = _special_factor(
                rules,
                guidance,
                catalog_item=entry.item,
                zone=zone,
                coverage=coverage,
                factor_id=entry.handling.removeprefix("special:"),
                act=_regime_document(base, zone),
                notes=notes,
            )
            if factor is not None:
                classified.append(factor)
            continue
        # universal: подтверждённый режим (курируемая таблица) → E, иначе Q30
        effect = catalog.regime_effect_for(
            registry_number=registry_of.get(key), name=zone.name
        )
        act = _regime_document(base, zone)
        if effect is not None:
            deduction = rules.universal_scale.get(effect.effect)
            if deduction is None:
                notes.append(f"неизвестный код влияния {effect.effect!r} — Q30")
                effect = None
        if effect is not None:
            guidance_entry = match_guidance(
                guidance, zone_type=zone.zone_type, name=zone.name
            )
            classified.append(
                ScoredFactor(
                    group_key=entry.group_key,
                    group_title=catalog.groups.get(entry.group_key, entry.group_key),
                    factor_title=entry.class_name,
                    zone_name=zone.name,
                    source=str(getattr(zone.source, "value", zone.source)),
                    coverage=coverage,
                    deduction=deduction,
                    display_name=(
                        guidance_entry.title if guidance_entry is not None else zone.name
                    ),
                    catalog_item=entry.item,
                    effect_code=effect.effect,
                    deduction_kind="d",
                    regime_state="known",
                    act_number=act.document_number if act else None,
                    act_date=(act.registration_date if act else None),
                    registry_number=zone.registry_number,
                )
            )
            notes.append(
                f"режим зоны подтверждён ({effect.effect}): {zone.name!r} — "
                f"{effect.evidence}"
            )
        else:
            classified.append(
                _q30_factor(
                    rules, guidance, catalog, catalog_item=entry.item, zone=zone,
                    coverage=coverage, act=act,
                )
            )

    classified.extend(
        _classify_airport(airport_zones, rules, guidance, catalog, base, notes)
    )
    classified = _merge_class_echoes(classified, notes)
    return classified, still_unmatched, conservative, notes


def _communications_u(rules: ScoringRules) -> float:
    """U: все три вопроса коммуникаций неизвестны (источников подключения нет)."""
    return min(rules.comm_max, sum(rules.comm_weights.values()))


def _target_use_prefixes(parcel: ParcelReportContext) -> list[str]:
    """Кандидаты кодов ВРИ цели «дом/хозяйство», приоритет — по порядку.

    Первичен код из классификатора П/0412 (permitted_use_vri); при его
    отсутствии — текстовые эвристики. «Дачное строительство» исключено из
    классификатора 217-ФЗ и приравнено к садоводству: кандидаты «13.2»
    (строка со звёздочкой, разрешающая жилой дом) и «1.5».
    """
    candidates: list[str] = []
    vri = parcel.permitted_use_vri
    if vri is not None and vri.code:
        candidates.append(vri.code.rstrip("*"))
    text = (parcel.permitted_use or "").casefold()
    if "дачн" in text or "садовод" in text:
        candidates.extend(["13.2", "1.5"])
    elif "личного подсобного" in text:
        candidates.append("2.2")
    elif "блокированн" in text:
        candidates.append("2.3")
    elif "ижс" in text or "жил" in text:
        candidates.append("2.1")
    return list(dict.fromkeys(candidates))


def _first_number(value: object) -> float | None:
    """Первое число из ячейки регламента («3 (0**)» → 3.0)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _NUMBER_RE.search(str(value))
    if match is None:
        return None
    return float(match.group(0).replace(" ", "").replace(",", "."))


def _target_use_item(
    regulations: QuickZoneRegulations, prefixes: list[str]
) -> QuickZoneUse | None:
    """Строка регламента для ВРИ участка: кандидаты пробуются по порядку;
    код с точкой («2.1», «13.2») — только точное совпадение (2.1.1 — другой
    ВРИ), групповой префикс без точки — любой код группы."""
    for prefix in prefixes:
        for use in regulations.housing_uses:
            code = (use.code or "").lstrip().rstrip("*")
            if "." in prefix:
                if code == prefix:
                    return use
            elif code == prefix or code.startswith(f"{prefix}."):
                return use
    return None


# Коды ВРИ, совместимые с целью методики «индивидуальный жилой дом»:
# ИЖС, ЛПХ, блокированная застройка, садоводство (13.2*/1.5). Гаражи и
# автостоянки (2.7.*) цели не совместимы, хотя входят в жилищную группу 2.
_TARGET_USE_CODES = ("2.1", "2.2", "2.3", "13.2", "1.5")

# Гард отступа (аудит 2026-12-24): при сбое колонки таблицы ПЗЗ в margin
# попадает предельная площадь («30 000 ()»); отступ жилого участка
# больше 20 м неправдоподобен — принимается типовой 3 м с предупреждением.
_MAX_PLAUSIBLE_MARGIN_M = 20.0
_DEFAULT_MARGIN_M = 3.0


def _has_target_use(regulations: QuickZoneRegulations) -> bool:
    """Есть ли в регламенте зоны ВРИ, совместимый с целью «жилой дом»."""
    for use in regulations.housing_uses:
        code = (use.code or "").lstrip().rstrip("*")
        if code in _TARGET_USE_CODES:
            return True
    return False


def _zone_use_v(
    regulations: QuickZoneRegulations | None,
    prefixes: list[str],
    rules: ScoringRules,
) -> tuple[float, str, str | None, str | None]:
    """V по 25b/25c (6.5): вид разрешения целевого ВРИ зоны.

    (вычет, состояние, причина вердикта, флаг предварительности).
    Вид известен только по карточке зоны РГИС; неизвестный вид и
    основной вид разрешения вычета не дают. Приоритет состояний:
    main > conditional > aux — «только условный»/«только вспомогательный»
    означают отсутствие целевого ВРИ в более сильных секциях.
    """
    if regulations is None:
        return 0.0, "unknown", None, None
    kinds: set[str] = set()
    matched = False
    for prefix in prefixes:
        for use in regulations.housing_uses:
            code = (use.code or "").lstrip().rstrip("*")
            if "." in prefix:
                hit = code == prefix
            else:
                hit = code == prefix or code.startswith(f"{prefix}.")
            if hit:
                matched = True
                kinds.add(use.kind or "unknown")
    if not matched:
        return 0.0, "unknown", None, None
    known = kinds - {"unknown"}
    if not known:
        return 0.0, "unknown", None, None
    if "unknown" in kinds:
        # известный вид соседствует с неизвестным: «только условный»/
        # «только вспомогательный» недоказуемы, вычета нет
        return 0.0, "mixed", None, None
    if "main" in kinds:
        return 0.0, "main", None, None
    if "conditional" in kinds:
        text = rules.texts.get("zone_use_conditional_only") or None
        return (
            rules.zone_use_conditional_only_deduction,
            "conditional_only",
            text,
            text,
        )
    if "aux" in kinds:
        text = rules.texts.get("zone_use_aux_only") or None
        return (
            rules.zone_use_aux_only_deduction,
            "aux_only",
            text,
            text,
        )
    return 0.0, "unknown", None, None


def _goal_target_item(regulations: QuickZoneRegulations) -> QuickZoneUse | None:
    """Лучший целевой ВРИ зоны по приоритету _TARGET_USE_CODES.

    Fallback для случая, когда ВРИ участка в регламенте зоны не найден
    (6.3 §6): несовместимость текущего ВРИ устранима его сменой, если зона
    содержит целевой вид — A и C оцениваются по целевому виду зоны.
    """
    for target_code in _TARGET_USE_CODES:
        for use in regulations.housing_uses:
            if (use.code or "").lstrip().rstrip("*") == target_code:
                return use
    return None


def _area_deduction(
    base: ReportContext,
    rules: ScoringRules,
    regulations: QuickZoneRegulations | None,
    target_item: QuickZoneUse | None,
) -> tuple[float | None, list[str], list[str], QuickProtocolArea]:
    """A по п. 4.3; (A, notes, suspend_reasons, протокольная запись)."""
    notes: list[str] = []
    suspend: list[str] = []
    area = base.parcel.declared_area_m2 or base.parcel.calculated_area_m2
    info = QuickProtocolArea(
        status="computed",
        deduction=None,
        parcel_area_m2=area,
        target_code=(target_item.code if target_item else None),
        target_name=(target_item.name if target_item else None),
    )
    if regulations is None:
        note = rules.texts.get("pzz_missing", "")
        return None, [note], suspend, info.model_copy(
            update={"status": "no_regulations", "note": note}
        )
    if target_item is None:
        note = "применимость регламента к ВРИ участка не установлена — ручная проверка"
        return None, notes, [note], info.model_copy(
            update={"status": "applicability_unknown", "note": note}
        )
    s_min = _first_number(target_item.area_min)
    info = info.model_copy(update={"s_min_m2": s_min})
    if s_min is None:
        note = rules.texts.get("area_min_not_set", "")
        notes.append(note)
        return 0.0, notes, suspend, info.model_copy(
            update={"status": "min_not_set", "deduction": 0.0, "note": note}
        )
    if area == s_min:
        deduction = rules.area_equal_deduction
        return deduction, notes, suspend, info.model_copy(
            update={"deduction": deduction, "note": "S = Smin"}
        )
    if area < s_min:
        note = rules.texts.get("area_below_minimum", "")
        return None, notes, [note], info.model_copy(
            update={"status": "below_minimum", "note": note}
        )
    return 0.0, notes, suspend, info.model_copy(
        update={"deduction": 0.0, "note": "S > Smin"}
    )


def _sufficiency_blockers(
    base: ReportContext, rules: ScoringRules, *, zoning_known: bool
) -> list[str]:
    """Третий уровень достаточности (раздел 4): нет ключевых сведений.

    Зонирование считается известным и по слою РГИС (parcel_zones), и по
    таблице ВРИ из документа ПЗЗ (документальный контур).
    """
    blockers: list[str] = []
    if not base.parcel.land_category:
        blockers.append(rules.texts.get("no_land_category", ""))
    if not base.parcel.permitted_use:
        blockers.append(rules.texts.get("no_permitted_use", ""))
    if not zoning_known:
        blockers.append(rules.texts.get("no_zoning", ""))
    sources = {str(getattr(item.source, "value", item.source)) for item in base.sources}
    if "nspd" not in sources:
        blockers.append(rules.texts.get("no_zone_checks", ""))
    return [blocker for blocker in blockers if blocker]


def _preliminary_flags(
    base: ReportContext, conservative: bool
) -> list[str]:
    """Некритичные пробелы и консервативные допущения (отметка «предварительная»)."""
    flags = [
        warning
        for warning in base.warnings
        if "partial" in warning.casefold() or "неполн" in warning.casefold()
    ]
    if base.documents is not None and base.documents.partial:
        flags.append("документальный контур неполон")
    if conservative:
        flags.append("консервативный сценарий: расхождение границ зоны между источниками")
    return flags


# ---------------------------------------------------------------------------
# Внутренний протокол расчёта (сервисный отчёт для разработчиков)
# ---------------------------------------------------------------------------

_MANDATORY_ZONE_CHECKS = (
    ("water", "Водоохранные зоны и прибрежные защитные полосы"),
    ("airport", "Приаэродромная территория"),
    ("power_line", "Охранные зоны объектов электросетевого хозяйства"),
    ("sanitary", "Санитарные зоны (ЗСО, СЗЗ)"),
    ("forest", "Лесные ограничения (ОЗУ, защитные леса)"),
)


def _protocol_checks(
    base: ReportContext,
    scored: list[ScoredFactor],
    regulations: QuickZoneRegulations | None,
) -> list[QuickProtocolCheck]:
    """Обязательные проверки ключевых зон (п. 4.1) и их результат для протокола."""
    checks: list[QuickProtocolCheck] = []
    if regulations is not None and regulations.source == "rgis_card":
        result = (
            f"зона {regulations.zone_code}: параметры из карточки РГИС"
        )
        if regulations.doc_number:
            result += f"; в документе ПЗЗ № {regulations.doc_number} зона не найдена"
        else:
            result += "; документ ПЗЗ не получен"
        result += " — не подтверждены первичным документом"
        checks.append(
            QuickProtocolCheck(name="Территориальное зонирование (ПЗЗ)", result=result)
        )
    elif regulations is not None:
        doc = "ПЗЗ"
        if regulations.doc_number:
            doc += f" № {regulations.doc_number}"
        if regulations.doc_version_date:
            doc += f", редакция от {regulations.doc_version_date}"
        checks.append(
            QuickProtocolCheck(
                name="Территориальное зонирование (ПЗЗ)",
                result=f"получен: {doc}; зона {regulations.zone_code}",
            )
        )
    elif base.urban_planning.parcel_zones:
        checks.append(
            QuickProtocolCheck(
                name="Территориальное зонирование (ПЗЗ)",
                result="зона из слоя РГИС; документ ПЗЗ не получен",
            )
        )
    else:
        checks.append(
            QuickProtocolCheck(
                name="Территориальное зонирование (ПЗЗ)", result="не получено"
            )
        )
    sources = {str(getattr(item.source, "value", item.source)) for item in base.sources}
    nspd_ok = "nspd" in sources
    checks.append(
        QuickProtocolCheck(
            name="Реестр ЗОУИТ (пересечения с участком)",
            result=(
                f"выполнена; записей с пересечением: {len(base.zouit)}"
                if nspd_ok
                else "не выполнена (источник недоступен)"
            ),
        )
    )
    for group_key, name in _MANDATORY_ZONE_CHECKS:
        found = [item for item in scored if item.group_key == group_key]
        if found:
            names = ", ".join(
                dict.fromkeys(item.display_name or item.factor_title for item in found)
            )
            result = f"пересечение выявлено: {names}"
        elif nspd_ok:
            result = "пересечений не выявлено"
        else:
            result = "проверка не выполнена (источник недоступен)"
        checks.append(QuickProtocolCheck(name=name, result=result))
    return checks


def _status_rule(
    rules: ScoringRules,
    *,
    score: int | None,
    stop_reasons: list[str],
    suspend_reasons: list[str],
    groups: tuple[GroupDeduction, ...],
) -> str:
    """Какое правило раздела 5 методики определило статус (по приоритету)."""
    if stop_reasons:
        return "правило 1 — подтверждён стоп-фактор"
    if suspend_reasons:
        return "правило 2 — недостаточно данных для отбора"
    if any(group.q_part > 0 for group in groups):
        return "правило 3 — неизвестный режим подтверждённой зоны (Q)"
    if score is not None and score < rules.attention_score_below:
        return f"правило 3 — оценка ниже {rules.attention_score_below}"
    if any(group.deduction >= rules.attention_group_deduction for group in groups):
        return f"правило 3 — вычет группы ≥ {rules.attention_group_deduction:g}"
    return "правило 4 — можно продолжить рассмотрение"


def _protocol(
    base: ReportContext,
    rules: ScoringRules,
    *,
    catalog: ZouitCatalog,
    scored: list[ScoredFactor],
    unmatched: list[str],
    conservative: bool,
    classify_notes: list[str],
    stop_reasons: list[str],
    suspend_reasons: list[str],
    preliminary_flags: list[str],
    area_info: QuickProtocolArea,
    configuration: ConfigurationOutcome | None,
    regulations: QuickZoneRegulations | None,
    target_prefix: str | None,
    verdict_result: VerdictResult,
    zone_use_state: str = "",
    shape: ParcelShape | None = None,
) -> QuickProtocol:
    """Сводит внутренние структуры расчёта в протокол сервисного отчёта."""
    restrictions_total = sum(group.deduction for group in verdict_result.groups)
    g = verdict_result.g
    raw_score = None
    if verdict_result.score is not None:
        raw_score = round(
            rules.base_score
            - restrictions_total
            - verdict_result.u
            - (g or 0.0)
            - verdict_result.v
        )
    found_items = {factor.catalog_item for factor in scored if factor.catalog_item}
    return QuickProtocol(
        methodology_sha256=methodology_sha256(),
        formula=(
            "Оценка = max(0; base − Σ вычетов групп (потолок "
            f"{rules.group_cap:g}) − U − G − V), G = max(A; C), "
            "V — вид разрешения целевого ВРИ"
        ),
        base_score=rules.base_score,
        factors=[
            QuickProtocolFactor(
                group_key=item.group_key,
                group_title=item.group_title,
                factor_title=item.factor_title,
                zone_name=item.zone_name,
                display_name=item.display_name or item.factor_title,
                source=item.source,
                coverage_percent=item.coverage,
                deduction=item.deduction,
                catalog_item=item.catalog_item,
                effect_code=item.effect_code,
                deduction_kind=item.deduction_kind,
                regime_state=item.regime_state,
                act_number=item.act_number,
                act_date=item.act_date,
                registry_number=item.registry_number,
                contributes_to_score=item.contributes_to_score,
                decision_reason=item.decision_reason,
            )
            for item in scored
        ],
        unmatched_zones=list(unmatched),
        classify_notes=list(classify_notes),
        conservative=conservative,
        groups=[
            QuickProtocolGroup(
                key=group.key,
                title=group.title,
                raw_deduction=group.raw_deduction,
                deduction=group.deduction,
                zone_names=list(group.zone_names),
                q_part=group.q_part,
            )
            for group in verdict_result.groups
        ],
        restrictions_total=restrictions_total,
        q_total=verdict_result.q_total,
        catalog_coverage=[
            QuickProtocolClassState(
                item=entry.item,
                class_name=entry.class_name,
                state="found" if entry.item in found_items else "none_found",
            )
            for entry in catalog.entries
        ],
        communications=[
            QuickProtocolComm(question=key, state="неизвестно", weight=weight)
            for key, weight in rules.comm_weights.items()
        ],
        u_total=verdict_result.u,
        zone_use_state=zone_use_state,
        zone_use_deduction=verdict_result.v,
        area=area_info,
        geometry=(
            QuickProtocolGeometry(
                c=configuration.c,
                detail=configuration.detail,
                buildable_area_m2=configuration.buildable_area_m2,
                buildable_share=configuration.buildable_share,
                buildable_parts=configuration.buildable_parts,
                inscribed_radius_m=configuration.inscribed_radius_m,
                max_footprint_m=configuration.max_footprint_m,
                buildable_geometry=configuration.buildable_geometry,
            )
            if configuration is not None
            else None
        ),
        g=g,
        shape=(
            QuickProtocolShape(
                label=classify_shape(shape),
                area_m2=shape.area_m2,
                perimeter_m=shape.perimeter_m,
                rectangularity=shape.rectangularity,
                mrr_length_m=shape.mrr_length_m,
                mrr_width_m=shape.mrr_width_m,
                parts=shape.parts,
                holes=shape.holes,
                integrity=shape.integrity,
                detail=shape.detail,
            )
            if shape is not None
            else None
        ),
        raw_score=raw_score,
        score=verdict_result.score,
        status_key=verdict_result.status.key,
        status_rule=_status_rule(
            rules,
            score=verdict_result.score,
            stop_reasons=stop_reasons,
            suspend_reasons=suspend_reasons,
            groups=verdict_result.groups,
        ),
        preliminary=verdict_result.preliminary,
        preliminary_flags=list(preliminary_flags),
        stop_reasons=list(stop_reasons),
        suspend_reasons=list(suspend_reasons),
        checks=_protocol_checks(base, scored, regulations),
        sources=[
            QuickProtocolSource(
                source=str(getattr(item.source, "value", item.source)),
                snapshot_id=item.snapshot_id,
                retrieved_at=item.retrieved_at,
                adapter_version=item.adapter_version,
                content_sha256=item.content_sha256,
            )
            for item in base.sources
        ],
        target_use_prefix=target_prefix,
    )


# ---------------------------------------------------------------------------
# Сборка контекста
# ---------------------------------------------------------------------------


def _passport(base: ReportContext) -> QuickPassport:
    parcel = base.parcel
    territorial_zone = None
    primary_zone = _primary_parcel_zone(base)
    if primary_zone is not None:
        parts = [p for p in (primary_zone.zone, primary_zone.name) if p]
        territorial_zone = ", ".join(parts) or None
    return QuickPassport(
        cadastral_number=parcel.cadastral_number,
        address=parcel.address,
        status=parcel.status,
        area_m2=parcel.declared_area_m2 or parcel.calculated_area_m2,
        land_category=parcel.land_category,
        permitted_use=parcel.permitted_use,
        vri=parcel.permitted_use_vri,
        vri_origin=(
            "LEGAL"
            if parcel.permitted_use_vri is not None
            else ("SOURCE" if parcel.permitted_use else None)
        ),
        territorial_zone=territorial_zone,
        cadastral_value_rub=parcel.cadastral_value_rub,
    )


def _surroundings(base: ReportContext, guidance: ZoneGuidance) -> QuickSurroundings:
    lines: list[str] = []
    for item in [
        *base.natural_nearest,
        *base.transport_nearest,
        *base.social_nearest,
    ]:
        if item.distance_m is None:
            continue
        # object_name бывает числовым OSM-id (объект без имени) — тогда только категория
        name = item.object_name
        label = (
            f"{item.category_name}: {name}"
            if name and not name.isdigit()
            else item.category_name
        )
        lines.append(f"{label} ~{item.distance_m:.0f} м")
        if len(lines) >= _MAX_SURROUNDING_LINES:
            break
    return QuickSurroundings(
        lines=lines,
        communications_note=guidance.misc.get("communications"),
    )


_COMM_MISSING_KEYS = {
    "electricity": "comm_electricity",
    "water": "comm_water",
    "sewage": "comm_sewage",
}


def _missing_items(
    *,
    rules: ScoringRules,
    texts: dict[str, str],
    protocol_comms: list[QuickProtocolComm] | None,
    geometry_checked: bool,
    zoning_known: bool,
    area_status: str | None,
    regulations_source: str | None = None,
    melioration_present: bool = False,
    valuable_unchecked: bool = False,
    vri_change: bool = False,
) -> list[QuickMissingItem]:
    """Детерминированная сборка пробелов evidence (§34 ТЗ).

    Источник — отсутствие данных/проверок, а не LLM: неизвестные вопросы
    коммуникаций (п. 4.2), невыполненный геометрический тест, отсутствие
    сведений о зонировании и регламента ПЗЗ, непроверенный подъезд.
    """
    items: list[QuickMissingItem] = []

    def _add(key: str) -> None:
        text = texts.get(key)
        if text:
            items.append(QuickMissingItem(key=key, text=text))

    comm_states = (
        {comm.question: comm.state for comm in protocol_comms}
        if protocol_comms is not None
        else {question: "неизвестно" for question in rules.comm_weights}
    )
    for question in rules.comm_weights:
        if comm_states.get(question) == "неизвестно":
            _add(_COMM_MISSING_KEYS.get(question, f"comm_{question}"))
    if not geometry_checked:
        _add("geometry_unknown")
    if not zoning_known:
        _add("no_zoning")
    if area_status == "no_regulations":
        _add("pzz_missing")
    if regulations_source == "rgis_card":
        _add("pzz_card_unverified")
    if melioration_present:
        # 6.3 §6.1.2: расположение сооружений источники не локализуют.
        _add("melioration_structures_unknown")
    if valuable_unchecked:
        _add("valuable_list_unchecked")
    if vri_change:
        _add("vri_change")
    _add("access_unchecked")  # методика 6.2: подъезд — пробел без вычета
    return items


def _factor_guidance_keys(
    guidance: ZoneGuidance, catalog: ZouitCatalog, factor: ScoredFactor
) -> set[str]:
    """Ключи строк таблицы факторов, соответствующие фактору скоринга."""
    keys: set[str] = set()
    entry = match_guidance(guidance, zone_type=None, name=factor.zone_name)
    if entry is not None:
        keys.add(entry.key)
    if factor.catalog_item:
        keys.add(f"catalog:{factor.catalog_item}")
    return keys


def build_quick_context_from_report(
    base: ReportContext,
    *,
    rules: ScoringRules | None = None,
    guidance: ZoneGuidance | None = None,
    catalog: ZouitCatalog | None = None,
    configuration: ConfigurationOutcome | None = None,
    shape: ParcelShape | None = None,
) -> QuickReportContext:
    """Чистая сборка QuickReportContext из ReportContext (без store).

    ``configuration`` — результат геометрической проверки (считается на уровне
    store-обёртки); None — C неизвестен и числовая оценка не выдаётся
    (методика 6.2, п. 4.4). ``shape`` — метрики формы участка (там же);
    информационный блок протокола, на балл не влияет.
    """
    rules = rules or load_scoring_rules()
    guidance = guidance or load_zone_guidance()
    catalog = catalog or load_zouit_catalog()
    warnings = list(base.warnings)
    regulations = _zone_regulations(base)
    if (
        regulations is not None
        and regulations.source == "rgis_card"
        and base.documents is not None
        and base.documents.pzz is not None
        and any(zone.found for zone in base.documents.pzz.zones)
    ):
        warnings.append(
            f"зона {regulations.zone_code} не найдена в документе ПЗЗ "
            f"№ {regulations.doc_number or '—'}; использованы данные карточки РГИС"
        )
    if (
        regulations is not None
        and regulations.source == "rgis_card"
        and regulations.zone_code.upper().startswith("Ж")
        and not regulations.housing_uses
    ):
        # аудит 2026-12-24: жилой код зоны, но карточка без жилищных видов —
        # противоречие в данных источника (напр. «Специализированная зона»)
        warnings.append(
            f"зона {regulations.zone_code} имеет жилой код, но перечень "
            "карточки РГИС не содержит жилищных видов использования — "
            "противоречие в данных источника; рекомендуется проверка по "
            "документу ПЗЗ"
        )

    scored, unmatched, conservative, classify_notes = _classify_zones(
        base, rules, guidance, catalog
    )
    warnings.extend(classify_notes)
    unknown_regime: set[str] = set()
    for factor in scored:
        if factor.deduction_kind == "q":
            unknown_regime.update(_factor_guidance_keys(guidance, catalog, factor))
    factors = _factors(
        base, rules, guidance, warnings, unknown_regime=unknown_regime, catalog=catalog
    )
    stop_reasons: list[str] = []
    if regulations is not None and not _has_target_use(regulations):
        stop_reasons.append(rules.texts.get("stop_no_target_use", ""))
    elif regulations is None:
        # Регламента нет вовсе (карточка РГИС без перечня ВРИ, документ не
        # получен): для нецелевых зон (П/Т/К/СХ) это «не соответствует цели»,
        # а не «недостаточно данных» — методика 6.3, non_housing_zones.
        zone_head = _zone_code_head(
            regulations,
            _primary_parcel_zone(base),
        )
        if zone_head is not None and zone_head in rules.non_housing_zones:
            stop_reasons.append(
                rules.texts.get("stop_non_housing_zone", "").format(zone=zone_head)
            )
    zoning_known = bool(base.urban_planning.parcel_zones) or regulations is not None
    suspend_reasons = _sufficiency_blockers(base, rules, zoning_known=zoning_known)
    suspend_reasons.extend(
        f"{rules.texts.get('unruled_zone', '')}: {name}" for name in unmatched
    )

    prefixes = _target_use_prefixes(base.parcel)
    target_item = (
        _target_use_item(regulations, prefixes) if regulations is not None else None
    )
    goal_fallback: QuickZoneUse | None = None
    if target_item is None and regulations is not None:
        # Методика 6.3 §6: ВРИ участка не найден в регламенте зоны, но зона
        # содержит целевой вид — несовместимость текущего ВРИ устранима его
        # сменой, это не «недостаточно данных»: A и C оцениваются по целевому
        # виду зоны, а необходимость смены ВРИ отражается в отчёте.
        goal_fallback = _goal_target_item(regulations)
    a, area_notes, area_suspend, area_info = _area_deduction(
        base, rules, regulations, target_item or goal_fallback
    )
    if (
        regulations is not None
        and regulations.source == "rgis_card"
        and area_info.note
    ):
        area_info = area_info.model_copy(
            update={"note": f"{area_info.note}; источник: карточка РГИС"}
        )
    vri_change_note = ""
    if goal_fallback is not None:
        vri_change_note = rules.texts.get("vri_change_required", "").format(
            current=base.parcel.permitted_use or "не указан",
            goal=(
                f"{goal_fallback.name} (код {goal_fallback.code})"
                if goal_fallback.name
                else f"код {goal_fallback.code}"
            ),
        )
        if vri_change_note:
            warnings.append(vri_change_note)
            area_info = area_info.model_copy(
                update={
                    "note": "; ".join(
                        part for part in (area_info.note, vri_change_note) if part
                    )
                }
            )
    warnings.extend(note for note in area_notes if note)
    suspend_reasons.extend(area_suspend)

    c: float | None = None
    if configuration is not None:
        c = float(configuration.c)
        warnings.append(f"конфигурация: {configuration.detail}")
    elif not stop_reasons:
        suspend_reasons.append(rules.texts.get("geometry_unknown", ""))

    u = _communications_u(rules)
    preliminary_flags = _preliminary_flags(base, conservative)
    if any(factor.effect_code == "INFO_MELIORATION" for factor in scored):
        # 6.3 §6.1.6: информационная запись не меняет порог статуса,
        # но оценка маркируется предварительной.
        preliminary_flags.append(
            "информационная запись о мелиорируемых землях (6.3 §6.1)"
        )
    if goal_fallback is not None:
        flag = rules.texts.get("vri_change_preliminary", "")
        if flag:
            preliminary_flags.append(flag)
    zone_use_v, zone_use_state, zone_use_reason, zone_use_flag = _zone_use_v(
        regulations, prefixes, rules
    )
    if zone_use_flag:
        preliminary_flags.append(zone_use_flag)
    if stop_reasons and regulations is not None and regulations.source == "rgis_card":
        # аудит 2026-12-24: стоп по карточке — помечаем доказательную базу
        stop_reasons.append(
            "Основание вывода: официальная карточка зоны РГИС; первичный "
            "документ ПЗЗ не получен — рекомендуется его проверка."
        )
    verdict_result = compute_verdict(
        rules,
        scored,
        u=u,
        a=a,
        c=c,
        stop_reasons=stop_reasons,
        suspend_reasons=suspend_reasons,
        preliminary_flags=preliminary_flags,
        vri_change_reason=vri_change_note or None,
        v=zone_use_v,
        zone_use_reason=zone_use_reason,
    )
    warnings.extend(verdict_result.notes)
    protocol = _protocol(
        base,
        rules,
        catalog=catalog,
        scored=scored,
        unmatched=unmatched,
        conservative=conservative,
        classify_notes=classify_notes,
        stop_reasons=stop_reasons,
        suspend_reasons=suspend_reasons,
        preliminary_flags=preliminary_flags,
        area_info=area_info,
        configuration=configuration,
        regulations=regulations,
        target_prefix=", ".join(prefixes) if prefixes else None,
        verdict_result=verdict_result,
        zone_use_state=zone_use_state,
        shape=shape,
    )
    missing = _missing_items(
        rules=rules,
        texts=load_missing_texts(),
        protocol_comms=protocol.communications,
        geometry_checked=configuration is not None,
        zoning_known=zoning_known,
        area_status=area_info.status if area_info is not None else None,
        regulations_source=regulations.source if regulations is not None else None,
        melioration_present=any(
            factor.catalog_item == "melioration_lands" for factor in scored
        ),
        valuable_unchecked=any(
            factor.catalog_item == "melioration_lands" for factor in scored
        )
        and not base.reclamation,
        vri_change=goal_fallback is not None,
    )
    return QuickReportContext(
        case_id=base.case_id,
        collection_run_id=base.collection_run_id,
        collected_at=base.collected_at,
        methodology_version=rules.methodology_version,
        parcel=_passport(base),
        verdict=QuickVerdict(
            score=verdict_result.score,
            status_key=verdict_result.status.key,
            status_title=verdict_result.status.title,
            status_summary=verdict_result.status.summary,
            preliminary=verdict_result.preliminary,
            reasons=list(verdict_result.reasons),
            explanation=verdict_result.explanation,
            geometry_note=verdict_result.geometry_note,
        ),
        factors=factors,
        zone_regulations=regulations,
        surroundings=_surroundings(base, guidance),
        missing=missing,
        warnings=warnings,
        protocol=protocol,
    )


def _parcel_aoi(store: CaseStore, case_id: str, run_id: str):
    """AreaOfInterest прогона кейса; None — запись не найдена."""
    receipts = store.list_collection_receipts(case_id)
    receipt = next((item for item in receipts if item.run_id == run_id), None)
    aoi_id = receipt.aoi_id if receipt is not None else None
    if aoi_id is None:
        return None
    try:
        return store.get_area_of_interest(case_id, aoi_id)
    except KeyError:
        return None


def _shape_from_store(store: CaseStore, base: ReportContext) -> ParcelShape | None:
    """Метрики формы участка по контуру из case-store; None — контур
    недоступен или недостоверен."""
    aoi = _parcel_aoi(store, base.case_id, base.collection_run_id)
    if aoi is None or not aoi.parcel_geometry:
        return None
    return evaluate_shape(
        aoi.parcel_geometry, source_crs=aoi.source_crs, metric_crs=aoi.metric_crs
    )


def _configuration_from_store(
    store: CaseStore,
    base: ReportContext,
    rules: ScoringRules,
    regulations: QuickZoneRegulations | None,
    warnings: list[str],
    catalog: ZouitCatalog | None = None,
) -> ConfigurationOutcome | None:
    """Геометрическая проверка п. 4.4: контур участка + применимые отступы.

    Методика 6.4: из области размещения дополнительно вычитаются зоны
    с запретом строительства (rules.construction_blocking_factors) —
    спецфакторы каталога ст. 105 ЗК РФ, пересекающие участок.
    """
    if regulations is None:
        return None
    prefixes = _target_use_prefixes(base.parcel)
    target_item = _target_use_item(regulations, prefixes)
    if target_item is None:
        # Тот же fallback, что и в скоринге: ВРИ участка нет в регламенте
        # зоны — отступы берутся по целевому виду зоны (смена ВРИ).
        target_item = _goal_target_item(regulations)
    margin = _first_number(target_item.margin) if target_item is not None else None
    if margin is None:
        # Строка ВРИ участка в регламенте есть, но без параметров — отступы
        # берём по целевому виду зоны (смена ВРИ устраняет несовместимость,
        # тот же fallback, что и при отсутствии строки в регламенте).
        goal_item = _goal_target_item(regulations)
        if goal_item is not None and goal_item is not target_item:
            margin = _first_number(goal_item.margin)
            if margin is not None:
                warnings.append(
                    "конфигурация: отступы по целевому виду "
                    f"{(goal_item.code or '').rstrip('*')} "
                    "(у ВРИ участка параметры не заданы)"
                )
                target_item = goal_item
    if margin is None:
        warnings.append("конфигурация: нет применимых отступов из регламента ПЗЗ")
        return None
    if margin > _MAX_PLAUSIBLE_MARGIN_M:
        # сбой колонки таблицы ПЗЗ (area_max уехал в margin: «30 000 ()»);
        # километровый отступ для жилого участка абсурден — типовой 3 м
        warnings.append(
            f"конфигурация: отступ {margin:g} м из регламента неправдоподобен "
            f"(вероятно, сбой колонки таблицы ПЗЗ); принят типовой "
            f"{_DEFAULT_MARGIN_M:g} м"
        )
        margin = _DEFAULT_MARGIN_M
    receipts = store.list_collection_receipts(base.case_id)
    receipt = next(
        (item for item in receipts if item.run_id == base.collection_run_id), None
    )
    aoi_id = receipt.aoi_id if receipt is not None else None
    if aoi_id is None:
        return None
    try:
        aoi = store.get_area_of_interest(base.case_id, aoi_id)
    except KeyError:
        return None
    geometry: dict[str, Any] | None = aoi.parcel_geometry
    if not geometry:
        return None
    blocking = _blocking_geometries(store, base, rules, catalog, receipt, warnings)
    return evaluate_configuration(
        geometry,
        margin,
        source_crs=aoi.source_crs,
        metric_crs=aoi.metric_crs,
        test_m=rules.config_test_m,
        control_m=rules.config_control_m,
        grid_step_m=rules.config_grid_step_m,
        fine_grid_step_m=rules.config_fine_grid_step_m,
        tight_c=int(rules.config_tight_deduction),
        no_fit_c=int(rules.config_nofit_deduction),
        blocking=blocking,
        footprint_candidates=rules.config_footprint_candidates,
    )


def _blocking_geometries(
    store: CaseStore,
    base: ReportContext,
    rules: ScoringRules,
    catalog: ZouitCatalog | None,
    receipt: Any,
    warnings: list[str],
) -> list[dict[str, Any]] | None:
    """Геометрии пересекающих участок зон с запретом строительства (6.4).

    Классификация — по каталогу ст. 105 ЗК РФ; блокирующими считаются
    спецфакторы из rules.construction_blocking_factors. Сбой загрузки не
    роняет проверку конфигурации: возвращается None (поведение 6.3).
    """
    if catalog is None or not rules.construction_blocking_factors:
        return None
    blocking_ids: set[str] = set()
    for zone in base.zouit:
        entry = catalog.classify(zone.zone_type, zone.name)
        if entry is None or not entry.handling.startswith("special:"):
            continue
        factor_id = entry.handling.split(":", 1)[1]
        if factor_id in rules.construction_blocking_factors:
            blocking_ids.add(zone.feature_id)
    if not blocking_ids:
        return None
    snapshot_ids = [
        snapshot_id
        for snapshot_id in (
            getattr(receipt, "nspd_snapshot_id", None),
            getattr(receipt, "rgis_snapshot_id", None),
        )
        if snapshot_id is not None
    ]
    geometries: list[dict[str, Any]] = []
    try:
        for snapshot_id in snapshot_ids:
            for feature in store.load_features(
                base.case_id,
                snapshot_id=snapshot_id,
                feature_classes=["restriction_zone"],
            ):
                if feature.id in blocking_ids and feature.geometry:
                    geometries.append(feature.geometry)
    except Exception:  # noqa: BLE001 — нет геометрий зон: проверка без вычитания
        warnings.append(
            "конфигурация: геометрии блокирующих зон не загружены, "
            "проверка без их вычитания"
        )
        return None
    return geometries or None


def build_quick_context(
    store: CaseStore,
    case_id: str,
    *,
    collection_run_id: str | None = None,
    rules: ScoringRules | None = None,
    guidance: ZoneGuidance | None = None,
    catalog: ZouitCatalog | None = None,
) -> QuickReportContext:
    """Store-обёртка: контекст последнего (или явного) run кейса + проверка C."""
    rules = rules or load_scoring_rules()
    catalog = catalog or load_zouit_catalog()
    base = build_report_context(store, case_id, collection_run_id=collection_run_id)
    warnings: list[str] = []
    configuration = _configuration_from_store(
        store, base, rules, _zone_regulations(base), warnings, catalog
    )
    shape = _shape_from_store(store, base)
    context = build_quick_context_from_report(
        base,
        rules=rules,
        guidance=guidance,
        catalog=catalog,
        configuration=configuration,
        shape=shape,
    )
    context.warnings.extend(warnings)
    return context
