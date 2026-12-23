from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
import re

from config import settings

logger = logging.getLogger("atlas.i18n")

SUPPORTED_LANGS = ("ru", "by", "en", "uz", "zh")

_PLAN_TOOLKIT_DATA: dict = {}
_MAP_POINTS_DATA: dict = {}
_DYNAMIC_STEP_CACHE: dict[tuple[str, str], str] = {}

_I18N_DIR = Path(settings.data_dir) / "i18n"


def norm_lang(lang: str | None) -> str:
    code = (lang or "ru").strip().lower()
    if code == "be":
        return "by"
    if code.startswith("zh"):
        return "zh"
    if code in SUPPORTED_LANGS:
        return code
    return "ru"


def reload_i18n() -> None:
    global _PLAN_TOOLKIT_DATA, _MAP_POINTS_DATA
    pt_path = _I18N_DIR / "plan_and_toolkit.json"
    mp_path = _I18N_DIR / "map_points.json"
    try:
        if pt_path.exists():
            _PLAN_TOOLKIT_DATA = json.loads(pt_path.read_text(encoding="utf-8"))
        if mp_path.exists():
            _MAP_POINTS_DATA = json.loads(mp_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Не удалось загрузить словари локализации: %s", exc)


reload_i18n()


def localize_hours(hours: str, lang: str) -> str:
    code = norm_lang(lang)
    if not hours or code == "ru":
        return hours
    repls_by_lang: dict[str, list[tuple[str, str]]] = {
        "by": [
            ("Круглосуточно", "Кругласутачна"),
            ("Ежедневно", "Штодзённа"),
            ("вых.", "вых."),
            ("обед", "абед"),
            ("техперерыв", "тэхперапынак"),
            ("вахта", "вахта"),
            ("пропускной режим", "прапускны рэжым"),
            ("уточнять часы приёма граждан", "удакладняць гадзіны прыёму"),
            ("уточнять перед визитом", "удакладняць перад візітам"),
            ("Общежитие", "Інтэрнат"),
            ("Здравпункт", "Здраўпункт"),
            ("Пн", "Пн"), ("Вт", "Аў"), ("Ср", "Ср"), ("Чт", "Чц"), ("Пт", "Пт"), ("Сб", "Сб"), ("Вс", "Нд"),
        ],
        "en": [
            ("Круглосуточно", "24/7"),
            ("Ежедневно", "Daily"),
            ("вых.", "closed"),
            ("обед", "lunch"),
            ("техперерыв", "break"),
            ("вахта", "concierge desk"),
            ("пропускной режим", "pass access"),
            ("уточнять часы приёма граждан", "confirm reception hours"),
            ("уточнять перед визитом", "confirm before visiting"),
            ("Общежитие", "Dorm"),
            ("Здравпункт", "Health point"),
            ("Пн", "Mon"), ("Вт", "Tue"), ("Ср", "Wed"), ("Чт", "Thu"), ("Пт", "Fri"), ("Сб", "Sat"), ("Вс", "Sun"),
        ],
        "uz": [
            ("Круглосуточно", "24/7"),
            ("Ежедневно", "Har kuni"),
            ("вых.", "dam olish"),
            ("обед", "tushlik"),
            ("техперерыв", "texnik tanaffus"),
            ("вахта", "navbatchi"),
            ("пропускной режим", "ruxsatnoma rejimi"),
            ("уточнять часы приёма граждан", "qabul soatlarini aniqlashtiring"),
            ("уточнять перед визитом", "tashrifdan oldin aniqlashtiring"),
            ("Общежитие", "Yotoqxona"),
            ("Здравпункт", "Tibbiy punkt"),
            ("Пн", "Du"), ("Вт", "Se"), ("Ср", "Ch"), ("Чт", "Pa"), ("Пт", "Ju"), ("Сб", "Sh"), ("Вс", "Ya"),
        ],
        "zh": [
            ("Круглосуточно", "24小时"),
            ("Ежедневно", "每日"),
            ("вых.", "休息"),
            ("обед", "午休"),
            ("техперерыв", "维护"),
            ("вахта", "值班台"),
            ("пропускной режим", "门禁通行"),
            ("уточнять часы приёма граждан", "请提前确认接待时间"),
            ("уточнять перед визитом", "请提前确认营业时间"),
            ("Общежитие", "宿舍"),
            ("Здравпункт", "校医室"),
            ("Пн", "周一"), ("Вт", "周二"), ("Ср", "周三"), ("Чт", "周四"), ("Пт", "周五"), ("Сб", "周六"), ("Вс", "周日"),
        ],
    }
    out = hours
    for src, dst in repls_by_lang.get(code, []):
        out = out.replace(src, dst)
    return out


def get_country_name(code: str, fallback: str, lang: str) -> str:
    lcode = norm_lang(lang)
    entry = _PLAN_TOOLKIT_DATA.get("countries", {}).get(code.upper(), {})
    return entry.get(lcode) or fallback


def get_university_tr(uni_id: str | None, lang: str) -> dict:
    lcode = norm_lang(lang)
    if not uni_id or lcode == "ru":
        return {}
    return _PLAN_TOOLKIT_DATA.get("universities", {}).get(uni_id, {}).get(lcode, {})


def get_plan_tpl(section: str, lang: str) -> dict:
    lcode = norm_lang(lang)
    if lcode == "ru":
        return {}
    return _PLAN_TOOLKIT_DATA.get("plan_templates", {}).get(section, {}).get(lcode, {})


def get_rule_tr(dest_code: str, citizenship: str, lang: str) -> dict:
    lcode = norm_lang(lang)
    if lcode == "ru":
        return {}
    key = f"{dest_code.upper()}:{citizenship.upper()}"
    return _PLAN_TOOLKIT_DATA.get("plan_templates", {}).get("rules", {}).get(key, {}).get(lcode, {})


def get_onboarding_step_tr(step_id: str, lang: str) -> dict:
    lcode = norm_lang(lang)
    if lcode == "ru":
        return {}
    return _PLAN_TOOLKIT_DATA.get("plan_templates", {}).get("onboarding_steps", {}).get(step_id, {}).get(lcode, {})


def get_plan_disclaimer(fallback: str, lang: str) -> str:
    lcode = norm_lang(lang)
    if lcode == "ru":
        return fallback
    return _PLAN_TOOLKIT_DATA.get("plan_templates", {}).get("disclaimer", {}).get(lcode) or fallback


def localize_map_point_dict(pt_dict: dict, lang: str) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(pt_dict)
    res["raw_address"] = pt_dict.get("address", "")
    if lcode == "ru":
        return res
    pid = str(pt_dict.get("id") or "")
    tr = _MAP_POINTS_DATA.get(pid, {}).get(lcode, {})
    if tr.get("name"):
        res["name"] = tr["name"]
    if tr.get("address"):
        res["address"] = tr["address"]
    if tr.get("note"):
        res["note"] = tr["note"]
    if res.get("hours"):
        res["hours"] = localize_hours(res["hours"], lcode)
    return res


def localize_modules_response(modules_dict: dict, lang: str) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(modules_dict)
    if lcode == "ru":
        return res
    for c in res.get("countries", []):
        c["name"] = get_country_name(c.get("code", ""), c.get("name", ""), lcode)
    for u in res.get("universities", []):
        utr = get_university_tr(u.get("id"), lcode)
        for field in ("name", "short_name", "city", "international_office_name", "international_office_address"):
            if utr.get(field):
                u[field] = utr[field]
    return res


def localize_map_response(map_dict: dict, uni_id: str | None, lang: str) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(map_dict)
    res["raw_city"] = map_dict.get("city", "")
    if uni_id and lcode != "ru":
        utr = get_university_tr(uni_id, lcode)
        if utr.get("short_name"):
            res["university"] = utr["short_name"]
        if utr.get("city"):
            res["city"] = utr["city"]
    res["points"] = [localize_map_point_dict(p, lcode) for p in res.get("points", [])]
    return res


def localize_toolkit_response(
    toolkit_dict: dict,
    dest_code: str,
    uni_id: str | None,
    lang: str,
) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(toolkit_dict)
    if lcode == "ru":
        return res

    res["country"] = get_country_name(dest_code, res.get("country", ""), lcode)
    if uni_id:
        utr = get_university_tr(uni_id, lcode)
        if utr.get("short_name"):
            res["university"] = utr["short_name"]
        if res.get("university_office"):
            off = res["university_office"]
            if utr.get("international_office_name"):
                off["name"] = utr["international_office_name"]
            if utr.get("short_name"):
                off["university"] = utr["short_name"]
            if utr.get("international_office_address"):
                off["address"] = utr["international_office_address"]

    sc_map = _PLAN_TOOLKIT_DATA.get("show_cards", {})
    for card in res.get("show_cards", []):
        tr = sc_map.get(card.get("id", ""), {}).get(lcode, {})
        if tr.get("target_role"):
            card["target_role"] = tr["target_role"]
        if tr.get("sub_note"):
            card["sub_note"] = tr["sub_note"]
        if tr.get("native_hint"):
            card["native_hint"] = tr["native_hint"]

    erip_map = _PLAN_TOOLKIT_DATA.get("erip_guides", {})
    for item in res.get("erip_guides", []):
        tr = erip_map.get(item.get("id", ""), {}).get(lcode, {})
        for field in ("title", "steps", "input_hint", "fee_note", "source_title"):
            if tr.get(field):
                item[field] = tr[field]

    sit_map = _PLAN_TOOLKIT_DATA.get("phrase_situations", {})
    for ph in res.get("phrases", []):
        sit = ph.get("situation", "")
        if sit in sit_map and sit_map[sit].get(lcode):
            ph["situation"] = sit_map[sit][lcode]

    sos_map = _PLAN_TOOLKIT_DATA.get("sos_contacts", {})
    for s in res.get("contacts", []):
        tr = sos_map.get(s.get("title", ""), {}).get(lcode, {})
        if tr.get("title"):
            s["title"] = tr["title"]
        if tr.get("note"):
            s["note"] = tr["note"]

    return res


def localize_sos_response(sos_dict: dict, dest_code: str, uni_id: str | None, lang: str) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(sos_dict)
    if lcode == "ru":
        return res
    res["country"] = get_country_name(dest_code, res.get("country", ""), lcode)
    if uni_id and res.get("university_office"):
        utr = get_university_tr(uni_id, lcode)
        off = res["university_office"]
        if utr.get("international_office_name"):
            off["name"] = utr["international_office_name"]
        if utr.get("short_name"):
            off["university"] = utr["short_name"]
        if utr.get("international_office_address"):
            off["address"] = utr["international_office_address"]
    sos_map = _PLAN_TOOLKIT_DATA.get("sos_contacts", {})
    for s in res.get("contacts", []):
        tr = sos_map.get(s.get("title", ""), {}).get(lcode, {})
        if tr.get("title"):
            s["title"] = tr["title"]
        if tr.get("note"):
            s["note"] = tr["note"]
    return res


def localize_phrasebook_response(pb_dict: dict, dest_code: str, lang: str) -> dict:
    lcode = norm_lang(lang)
    res = copy.deepcopy(pb_dict)
    if lcode == "ru":
        return res
    res["country"] = get_country_name(dest_code, res.get("country", ""), lcode)
    sit_map = _PLAN_TOOLKIT_DATA.get("phrase_situations", {})
    for ph in res.get("phrases", []):
        sit = ph.get("situation", "")
        if sit in sit_map and sit_map[sit].get(lcode):
            ph["situation"] = sit_map[sit][lcode]
    return res


_LANG_LABELS = {
    "ru": "Russian",
    "by": "Belarusian",
    "en": "English",
    "uz": "Uzbek (Latin script)",
    "zh": "Simplified Chinese",
}


async def translate_custom_steps_async(steps: list, lang: str, llm_translate_fn) -> None:
    """
    Кэшируемый пакетный перевод пользовательских/ИИ-шагов плана (origin in ('user', 'ai', 'edited')),
    если пользователь переключил интерфейс на другой язык.
    """
    lcode = norm_lang(lang)
    if lcode == "ru":
        return

    targets = [s for s in steps if getattr(s, "is_custom", False) or getattr(s, "origin", "") == "edited"]
    if not targets:
        return

    to_translate: list[str] = []
    seen_texts: set[str] = set()
    for s in targets:
        for attr in ("title", "description", "location"):
            val = (getattr(s, attr, "") or "").strip()
            if not val:
                continue
            if attr == "location" and getattr(s, "map_point_id", ""):
                # Точка уже переведена по словарю map_points.json
                continue
            if (lcode, val) in _DYNAMIC_STEP_CACHE:
                continue
            if val not in seen_texts:
                seen_texts.add(val)
                to_translate.append(val)

    if to_translate and llm_translate_fn is not None:
        try:
            prompt = (
                f"Translate each string in this JSON array into {_LANG_LABELS.get(lcode, lcode)}. "
                "Return ONLY a valid JSON array of translated strings in the exact same order, with no extra text.\n"
                + json.dumps(to_translate, ensure_ascii=False)
            )
            raw = await llm_translate_fn(prompt)
            if raw:
                cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.S | re.I).strip()
                fenced = re.search(r"```(?:json)?\s*(\[.*\])\s*```", cleaned, flags=re.S | re.I)
                json_str = fenced.group(1) if fenced else cleaned
                arr = json.loads(json_str)
                if isinstance(arr, list) and len(arr) == len(to_translate):
                    for orig, tr in zip(to_translate, arr):
                        if isinstance(tr, str) and tr.strip():
                            _DYNAMIC_STEP_CACHE[(lcode, orig)] = tr.strip()
        except Exception as exc:
            logger.debug("Пропуск автоперевода кастомных шагов (%s): %s", lcode, exc)

    for s in targets:
        for attr in ("title", "description", "location"):
            val = (getattr(s, attr, "") or "").strip()
            if not val:
                continue
            if attr == "location" and getattr(s, "map_point_id", ""):
                continue
            cached = _DYNAMIC_STEP_CACHE.get((lcode, val))
            if cached:
                setattr(s, attr, cached)
