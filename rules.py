from __future__ import annotations

from datetime import date, timedelta
from pydantic import BaseModel

import i18n_content
from loader import CountryModule, MapPoint, RegistrationRule, UniversityModule, registry


class PlanStep(BaseModel):
    id: str
    title: str
    description: str
    deadline_date: str | None = None
    days_left: int | None = None
    urgency: str = "normal"  # done | urgent | soon | normal
    location: str = ""
    map_point_id: str = ""
    lat: float | None = None
    lon: float | None = None
    place_hours: str = ""
    action_url: str = ""
    action_label: str = ""
    source_title: str = ""
    source_url: str = ""
    verified_at: str = ""
    completed: bool = False
    origin: str = "system"  # system | user | ai | edited
    is_custom: bool = False


class PersonalPlan(BaseModel):
    citizenship: str
    destination: str
    destination_name: str
    university_id: str | None
    university_name: str | None
    purpose: str
    housing_type: str
    entry_via_rf: bool
    arrival_date: str
    steps: list[PlanStep]
    has_overrides: bool = False
    disclaimer: str = (
        "Справочный план рассчитан детерминированным алгоритмом по проверенной базе правил "
        "(без генерации ИИ). Окончательное решение принимают органы по гражданству и миграции."
    )


def _find_registration_rule(country: CountryModule, citizenship: str) -> RegistrationRule | None:
    cit = citizenship.upper()
    for rule in country.registration_rules:
        if rule.citizenship.upper() == cit:
            return rule
    for rule in country.registration_rules:
        if rule.citizenship == "*":
            return rule
    return None


def _parse_arrival(raw: str | None) -> date:
    if raw:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return date.today()


def _calc_urgency(days_left: int | None, completed: bool) -> str:
    if completed:
        return "done"
    if days_left is None:
        return "normal"
    if days_left <= 2:
        return "urgent"
    if days_left <= 5:
        return "soon"
    return "normal"


def _resolve_step_place(
    uni: UniversityModule | None,
    point_id: str = "",
    category: str = "",
) -> MapPoint | None:
    if not uni or not uni.map_points:
        return None
    if point_id:
        for pt in uni.map_points:
            if pt.id == point_id and pt.lat is not None and pt.lon is not None:
                return pt
    if category:
        for pt in uni.map_points:
            if pt.category == category and pt.lat is not None and pt.lon is not None:
                return pt
    return None


def _match_point_by_text(uni: UniversityModule | None, text: str) -> MapPoint | None:
    if not uni or not uni.map_points or not text:
        return None
    low = text.lower()
    pts = [p for p in uni.map_points if p.lat is not None and p.lon is not None]
    for pt in pts:
        name_low = pt.name.lower()
        addr_low = pt.address.lower()
        if (len(addr_low) >= 5 and addr_low in low) or (len(name_low) >= 5 and name_low in low):
            return pt

    keyword_rules: list[tuple[tuple[str, ...], str | None, str | None]] = [
        (("белтпп", "перевод паспорт", "бюро перевод"), "beltpp", "services"),
        (("нотариус", "нотариальн", "заверен"), "notary_1", "services"),
        (("белгосстрах", "страховк", "полис"), None, "services"),
        (("сим", "sim", "мтс", "a1", "связ", "тариф", "телефон"), None, "telecom"),
        (("банк", "беларусбанк", "карт", "валют", "обмен", "ерип", "оплат", "пошлин"), None, "bank"),
        (("поликлиник", "медосмотр", "врач", "справк о здоров"), None, "pharmacy"),
        (("аптек", "лекарств"), "pharmacy_127", "pharmacy"),
        (("огим", "миграц", "регистрац", "рвп"), None, "ogim"),
        (("общежит", "заселен", "студгород", "пропуск"), None, "dorm"),
        (("международн", "фоиг", "умс", "201б", "ленинградск", "деканат"), "bsu_ums", "university"),
        (("вокзал", "поезд", "автобус"), None, "services"),
        (("халяль", "halal", "кафе", "поесть"), None, "halal"),
    ]
    for keys, preferred_id, fallback_cat in keyword_rules:
        if any(k in low for k in keys):
            if preferred_id:
                found = _resolve_step_place(uni, preferred_id)
                if found:
                    return found
            if fallback_cat == "services" and any(k in low for k in ("белгосстрах", "страховк", "полис")):
                found = _resolve_step_place(uni, "belgosstrakh") or _resolve_step_place(uni, "minsk_belgosstrakh")
                if found:
                    return found
            if fallback_cat == "services" and any(k in low for k in ("вокзал", "поезд", "автобус")):
                found = _resolve_step_place(uni, "rail_station") or _resolve_step_place(uni, "minsk_rail_station")
                if found:
                    return found
            if fallback_cat == "pharmacy" and any(k in low for k in ("поликлиник", "медосмотр", "врач")):
                found = _resolve_step_place(uni, "polyclinic_3") or _resolve_step_place(uni, "minsk_33_clinic")
                if found:
                    return found
            if fallback_cat == "pharmacy" and any(k in low for k in ("аптек", "лекарств")):
                found = _resolve_step_place(uni, "pharmacy_127") or _resolve_step_place(uni, "minsk_pharmacy_24")
                if found:
                    return found
            if fallback_cat:
                found = _resolve_step_place(uni, category=fallback_cat)
                if found:
                    return found
    return None


def _step_priority(step_id: str) -> int:
    if step_id == "registration":
        return 0
    if any(k in step_id for k in ("international_office", "ums")):
        return 1
    if any(k in step_id for k in ("insurance", "medical", "clinic")):
        return 2
    if "dorm" in step_id:
        return 3
    if step_id == "daily_basics":
        return 4
    if step_id == "entry_docs":
        return 5
    return 6


def build_personal_plan(
    citizenship: str,
    destination: str,
    university_id: str | None,
    purpose: str,
    housing_type: str,
    entry_via_rf: bool,
    arrival_date: str | None,
    completed_map: dict[str, bool] | None = None,
    custom_items: list[dict] | None = None,
    lang: str = "ru",
) -> PersonalPlan:
    """
    Детерминированный движок расчёта формальностей (0% галлюцинаций ИИ).
    Учитывает страну въезда, гражданство, способ въезда (через РФ или напрямую),
    тип жилья, локальные шаги конкретного университета и выбранный язык интерфейса.
    """
    lcode = i18n_content.norm_lang(lang)
    completed_map = completed_map or {}
    dest_code = destination.upper()
    country = registry.countries.get(dest_code)
    uni: UniversityModule | None = (
        registry.universities.get(university_id) if university_id else None
    )
    if uni and uni.country_code.upper() != dest_code:
        uni = None

    uni_tr = i18n_content.get_university_tr(uni.id if uni else None, lcode)

    def _pt_loc(pt: MapPoint | None) -> tuple[str, str]:
        if not pt:
            return "", ""
        lp = i18n_content.localize_map_point_dict(pt.model_dump(), lcode)
        return f"{lp['name']}, {lp['address']}", lp.get("hours", "")

    arrival = _parse_arrival(arrival_date)
    today = date.today()
    steps: list[PlanStep] = []

    # Шаг 1: Въезд и базовая фиксация
    entry_tpl = i18n_content.get_plan_tpl("entry_docs", lcode)
    rail_pt = (
        _resolve_step_place(uni, "rail_station")
        or _resolve_step_place(uni, "minsk_rail_station")
    )
    rail_loc, rail_hours = _pt_loc(rail_pt)
    steps.append(
        PlanStep(
            id="entry_docs",
            title=entry_tpl.get("title") or "Въезд и сохранение подтверждения пересечения границы",
            description=(
                (entry_tpl.get("desc_by") or (
                    "Сохраните посадочный талон / билет и проверьте штамп о въезде в паспорте. "
                    "При въезде в РБ через границу с РФ штамп в паспорт не ставится — обязательно сохраните билет."
                ))
                if dest_code == "BY"
                else (entry_tpl.get("desc_other") or "Сохраните посадочный талон и проверьте штамп пограничного контроля в паспорте.")
            ),
            deadline_date=arrival.isoformat(),
            days_left=(arrival - today).days,
            urgency=_calc_urgency(None, completed_map.get("entry_docs", True)),
            location=rail_loc or entry_tpl.get("default_location") or "Пункт пересечения границы / вокзал прибытия",
            map_point_id=rail_pt.id if rail_pt else "",
            lat=rail_pt.lat if rail_pt else None,
            lon=rail_pt.lon if rail_pt else None,
            place_hours=rail_hours,
            completed=completed_map.get("entry_docs", True),
        )
    )

    # Шаг 2: Регистрация (детерминированный расчёт срока и канала подачи!)
    if country:
        rule = _find_registration_rule(country, citizenship)
        if rule:
            reg_tpl = i18n_content.get_plan_tpl("registration", lcode)
            rule_tr = i18n_content.get_rule_tr(dest_code, rule.citizenship, lcode)
            deadline = arrival + timedelta(days=rule.grace_days)
            days_left = (deadline - today).days
            step_done = completed_map.get("registration", False)
            reg_pt: MapPoint | None = None
            reg_hours = ""
            portal_name = rule.online_portal_name
            if lcode != "ru" and "ЕПЭУ" in portal_name:
                portal_name = "АПЭП (e-pasluga.by)" if lcode == "by" else "e-pasluga.by"
            uni_short_loc = uni_tr.get("short_name") or (uni.short_name if uni else "")
            office_name_loc = uni_tr.get("international_office_name") or (uni.international_office_name if uni else "")
            office_addr_loc = uni_tr.get("international_office_address") or (uni.international_office_address if uni else "")
            ogim_name_loc = uni_tr.get("ogim_name") or (uni.ogim_name if uni else "")
            ogim_addr_loc = uni_tr.get("ogim_address") or (uni.ogim_address if uni else "")
            proto_note = rule_tr["protocol_note"] if "protocol_note" in rule_tr else rule.protocol_note
            rule_summary = rule_tr.get("summary") or rule.summary
            rule_src_title = rule_tr.get("source_title") or rule.source_title

            if housing_type == "hotel" and rule.hotel_auto_registers:
                base_hotel = reg_tpl.get("desc_hotel") or (
                    "В гостинице/хостеле регистрацию оформляет администрация в день заселения. "
                    "Обязательно возьмите и сохраните отрывной талон/подтверждение регистрации до выезда."
                )
                reg_desc = f"{base_hotel} {proto_note}".strip()
                action_url = rule.online_portal_url
                if portal_name:
                    action_label = (reg_tpl.get("action_about_portal") or "О системе {portal}").format(portal=portal_name)
                else:
                    action_label = ""
                location = reg_tpl.get("location_hotel") or "Стойка регистрации отеля / хостела"
            elif dest_code == "BY" and entry_via_rf and rule.online_blocked_if_via_rf:
                ogim_info = (
                    f"{ogim_name_loc} ({ogim_addr_loc})"
                    if uni
                    else (reg_tpl.get("location_local_ogim") or "местный ОГиМ по месту проживания")
                )
                reg_pt = _resolve_step_place(uni, category="ogim")
                _, pt_hours = _pt_loc(reg_pt)
                reg_hours = i18n_content.localize_hours(uni.ogim_hours, lcode) if uni and uni.ogim_hours else pt_hours
                base_rf = (
                    reg_tpl.get("desc_via_rf")
                    or (
                        "Вы указали въезд в Беларусь через территорию РФ: бесплатная онлайн-регистрация "
                        "на {portal} в этом случае недоступна. "
                        "Необходимо лично обратиться в {ogim} (или через международный отдел вуза)."
                    )
                ).format(portal=portal_name, ogim=ogim_info)
                reg_desc = f"{base_rf} {proto_note}".strip()
                action_url = rule.source_url
                action_label = reg_tpl.get("action_ogim_guide") or "Памятка по ОГиМ"
                location = ogim_info
            elif housing_type == "dorm" and uni:
                reg_pt = _resolve_step_place(uni, "bsu_ums", category="university")
                _, reg_hours = _pt_loc(reg_pt)
                base_dorm = (
                    reg_tpl.get("desc_dorm")
                    or (
                        "Студентам в общежитии {uni} регистрацию оформляют централизованно через "
                        "{office}. Передайте паспорт и медстраховку специалисту вуза в первые 2 дня."
                    )
                ).format(uni=uni_short_loc, office=office_name_loc)
                reg_desc = f"{base_dorm} {proto_note}".strip()
                action_url = rule.online_portal_url
                action_label = portal_name
                location = f"{office_name_loc}, {office_addr_loc}"
            else:
                reg_pt = _resolve_step_place(uni, category="ogim")
                _, pt_hours = _pt_loc(reg_pt)
                reg_hours = i18n_content.localize_hours(uni.ogim_hours, lcode) if uni and uni.ogim_hours else pt_hours
                reg_desc = f"{rule_summary} {proto_note}".strip()
                action_url = rule.online_portal_url
                action_label = (
                    (reg_tpl.get("action_go_portal") or "Перейти в {portal}").format(portal=portal_name)
                    if portal_name
                    else ""
                )
                if uni:
                    location = (reg_tpl.get("location_online_or_ogim") or "Онлайн ({portal}) или {ogim}").format(
                        portal=portal_name, ogim=ogim_name_loc
                    )
                else:
                    location = (reg_tpl.get("location_online") or "Онлайн ({portal})").format(portal=portal_name)

            dl_fmt = deadline.strftime("%d.%m.%Y")
            if rule.grace_days >= 30:
                reg_title = (
                    reg_tpl.get("title_grace") or "Льготный срок без регистрации — {days} сут. (до {date})"
                ).format(days=rule.grace_days, date=dl_fmt)
            else:
                reg_title = (
                    reg_tpl.get("title_reg") or "Временная регистрация (срок до {date})"
                ).format(date=dl_fmt)

            steps.append(
                PlanStep(
                    id="registration",
                    title=reg_title,
                    description=reg_desc,
                    deadline_date=deadline.isoformat(),
                    days_left=days_left,
                    urgency=_calc_urgency(days_left, step_done),
                    location=location,
                    map_point_id=reg_pt.id if reg_pt else "",
                    lat=reg_pt.lat if reg_pt else None,
                    lon=reg_pt.lon if reg_pt else None,
                    place_hours=reg_hours,
                    action_url=action_url,
                    action_label=action_label,
                    source_title=rule_src_title,
                    source_url=rule.source_url,
                    verified_at=rule.verified_at,
                    completed=step_done,
                )
            )

    # Шаги конкретного университета (Слой 2: модуль «Вуз и город»)
    if uni and purpose == "study":
        uni_short_loc = uni_tr.get("short_name") or uni.short_name
        for ustep in uni.onboarding_steps:
            st_tr = i18n_content.get_onboarding_step_tr(ustep.id, lcode)
            dl = arrival + timedelta(days=ustep.deadline_days)
            d_left = (dl - today).days
            done = completed_map.get(ustep.id, False)
            ustep_pt = _resolve_step_place(uni, ustep.map_point_id)
            pt_loc, pt_hours = _pt_loc(ustep_pt)
            steps.append(
                PlanStep(
                    id=ustep.id,
                    title=st_tr.get("title") or ustep.title,
                    description=st_tr.get("description") or ustep.description,
                    deadline_date=dl.isoformat(),
                    days_left=d_left,
                    urgency=_calc_urgency(d_left, done),
                    location=st_tr.get("location") or ustep.location or pt_loc,
                    map_point_id=ustep_pt.id if ustep_pt else ustep.map_point_id,
                    lat=ustep_pt.lat if ustep_pt else None,
                    lon=ustep_pt.lon if ustep_pt else None,
                    place_hours=pt_hours,
                    source_title=st_tr.get("source_title") or ustep.source_title or uni_short_loc,
                    source_url=ustep.source_url,
                    completed=done,
                )
            )
    elif purpose == "tourism":
        tour_tpl = i18n_content.get_plan_tpl("tourism_insurance", lcode)
        ins_done = completed_map.get("tourism_insurance", False)
        ins_pt = (
            _resolve_step_place(uni, "belgosstrakh")
            or _resolve_step_place(uni, "minsk_belgosstrakh")
        )
        ins_loc, ins_hours = _pt_loc(ins_pt)
        city_loc = uni_tr.get("city") or (uni.city if uni else "")
        fallback_loc = (
            (tour_tpl.get("fallback_loc_city") or "Город прибытия: {city}").format(city=city_loc)
            if uni
            else (tour_tpl.get("fallback_loc_generic") or "Страховой пункт при въезде")
        )
        steps.append(
            PlanStep(
                id="tourism_insurance",
                title=tour_tpl.get("title") or "Медицинская страховка и правила безвизового режима",
                description=(
                    (tour_tpl.get("desc_by") or (
                        "Проверьте наличие действующего полиса медицинского страхования на весь срок поездки "
                        "(для РБ подходит «Белгосстрах» или «Белэксимгарант») и соблюдайте установленный коридор пребывания."
                    ))
                    if dest_code == "BY"
                    else (tour_tpl.get("desc_other") or "Проверьте медицинскую страховку и сохраняйте подтверждения регистрации в отелях до выезда.")
                ),
                deadline_date=(arrival + timedelta(days=1)).isoformat(),
                days_left=((arrival + timedelta(days=1)) - today).days,
                urgency=_calc_urgency(((arrival + timedelta(days=1)) - today).days, ins_done),
                location=ins_loc or fallback_loc,
                map_point_id=ins_pt.id if ins_pt else "",
                lat=ins_pt.lat if ins_pt else None,
                lon=ins_pt.lon if ins_pt else None,
                place_hours=ins_hours,
                source_title=(tour_tpl.get("source_title_by") or "МИД РБ / Госпрограмма «Туризм»") if dest_code == "BY" else "",
                source_url="https://mfa.gov.by" if dest_code == "BY" else "",
                completed=ins_done,
            )
        )

    # Бытовой шаг (связь + оплата)
    daily_tpl = i18n_content.get_plan_tpl("daily_basics", lcode)
    daily_done = completed_map.get("daily_basics", False)
    daily_pt = (
        _resolve_step_place(uni, category="bank")
        or _resolve_step_place(uni, category="telecom")
    )
    daily_loc, daily_hours = _pt_loc(daily_pt)
    steps.append(
        PlanStep(
            id="daily_basics",
            title=daily_tpl.get("title") or "Связь, банковская карта и нужные места рядом",
            description=daily_tpl.get("description") or (
                "Оформите местную SIM-карту (нужен паспорт) и проверьте работу платёжных карт. "
                "Откройте вкладку «Карта», чтобы увидеть ближайшие салоны связи, банки, аптеки и халяль-кафе."
            ),
            deadline_date=(arrival + timedelta(days=2)).isoformat(),
            days_left=((arrival + timedelta(days=2)) - today).days,
            urgency=_calc_urgency(((arrival + timedelta(days=2)) - today).days, daily_done),
            location=daily_loc or daily_tpl.get("fallback_location") or "Ближайший банк или салон связи (вкладка «Карта»)",
            map_point_id=daily_pt.id if daily_pt else "",
            lat=daily_pt.lat if daily_pt else None,
            lon=daily_pt.lon if daily_pt else None,
            place_hours=daily_hours,
            completed=daily_done,
        )
    )

    # Слияние пользовательских правок, скрытых шагов и карточек от ИИ/пользователя
    builtin_ids = {s.id for s in steps}
    steps_by_id = {s.id: s for s in steps}
    has_overrides = False

    for item in custom_items or []:
        sid = str(item.get("step_id") or "").strip()
        if not sid:
            continue
        is_override = bool(item.get("is_override"))
        is_deleted = bool(item.get("is_deleted"))

        if sid in builtin_ids or is_override:
            has_overrides = True
            if is_deleted:
                steps_by_id.pop(sid, None)
                continue
            existing = steps_by_id.get(sid)
            if not existing:
                continue
            if item.get("title"):
                existing.title = str(item["title"]).strip()
            if item.get("description") is not None and str(item.get("description", "")).strip():
                existing.description = str(item["description"]).strip()
            dl_raw = item.get("deadline_date")
            if dl_raw:
                try:
                    dl_obj = date.fromisoformat(str(dl_raw)[:10])
                    existing.deadline_date = dl_obj.isoformat()
                    existing.days_left = (dl_obj - today).days
                    existing.urgency = _calc_urgency(existing.days_left, existing.completed)
                except ValueError:
                    pass
            mp_id = str(item.get("map_point_id") or "").strip()
            loc_val = str(item.get("location") or "").strip()
            if mp_id:
                pt = _resolve_step_place(uni, mp_id)
                if pt:
                    pt_loc_str, pt_hrs_str = _pt_loc(pt)
                    existing.map_point_id = pt.id
                    existing.lat = pt.lat
                    existing.lon = pt.lon
                    existing.place_hours = pt_hrs_str
                    if not loc_val:
                        loc_val = pt_loc_str
            elif loc_val and loc_val != existing.location:
                pt = _match_point_by_text(uni, loc_val)
                if pt:
                    _, pt_hrs_str = _pt_loc(pt)
                    existing.map_point_id = pt.id
                    existing.lat = pt.lat
                    existing.lon = pt.lon
                    existing.place_hours = pt_hrs_str
                else:
                    existing.map_point_id = ""
                    existing.lat = None
                    existing.lon = None
                    existing.place_hours = ""
            if loc_val:
                existing.location = loc_val
            existing.origin = "edited"
        else:
            if is_deleted:
                continue
            dl_str: str | None = None
            d_left: int | None = None
            dl_raw = item.get("deadline_date")
            if dl_raw:
                try:
                    dl_obj = date.fromisoformat(str(dl_raw)[:10])
                    dl_str = dl_obj.isoformat()
                    d_left = (dl_obj - today).days
                except ValueError:
                    pass
            title_val = str(item.get("title") or "").strip() or "Пользовательский шаг"
            desc_val = str(item.get("description") or "").strip()
            loc_val = str(item.get("location") or "").strip()
            mp_id = str(item.get("map_point_id") or "").strip()
            pt = _resolve_step_place(uni, mp_id) or _match_point_by_text(uni, f"{title_val} {loc_val}")
            pt_loc_str, pt_hrs_str = _pt_loc(pt)
            if pt and not loc_val:
                loc_val = pt_loc_str
            elif pt and mp_id:
                loc_val = pt_loc_str
            done = completed_map.get(sid, False)
            origin_val = str(item.get("origin") or "user")
            if origin_val not in ("user", "ai"):
                origin_val = "user"
            steps_by_id[sid] = PlanStep(
                id=sid,
                title=title_val,
                description=desc_val,
                deadline_date=dl_str,
                days_left=d_left,
                urgency=_calc_urgency(d_left, done),
                location=loc_val,
                map_point_id=pt.id if pt else mp_id,
                lat=pt.lat if pt else None,
                lon=pt.lon if pt else None,
                place_hours=pt_hrs_str,
                completed=done,
                origin=origin_val,
                is_custom=True,
            )

    steps = list(steps_by_id.values())

    # Сортировка по срочности: невыполненные сверху от самого срочного срока к позднему, выполненные внизу
    steps.sort(
        key=lambda s: (
            1 if s.completed else 0,
            s.days_left if s.days_left is not None else 9999,
            _step_priority(s.id),
        )
    )

    dest_name_loc = i18n_content.get_country_name(dest_code, country.name if country else dest_code, lcode)
    uni_name_loc = (uni_tr.get("short_name") or uni.short_name) if uni else None
    default_disclaimer = (
        "Справочный план рассчитан детерминированным алгоритмом по проверенной базе правил "
        "(без генерации ИИ). Окончательное решение принимают органы по гражданству и миграции."
    )

    return PersonalPlan(
        citizenship=citizenship.upper(),
        destination=dest_code,
        destination_name=dest_name_loc,
        university_id=uni.id if uni else None,
        university_name=uni_name_loc,
        purpose=purpose,
        housing_type=housing_type,
        entry_via_rf=entry_via_rf,
        arrival_date=arrival.isoformat(),
        steps=steps,
        has_overrides=has_overrides,
        disclaimer=i18n_content.get_plan_disclaimer(default_disclaimer, lcode),
    )
