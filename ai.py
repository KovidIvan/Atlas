from __future__ import annotations

import base64
from collections import Counter
from datetime import date, timedelta
import json
import logging
import math
import re
from pydantic import BaseModel, Field

from openai import AsyncOpenAI

from config import persist_llm_config, settings
import i18n_content
from loader import MapPoint, registry
from osm_places import LivePlace, LivePoiResult, search_osm_places

logger = logging.getLogger("atlas.ai")


# --- Privacy Firewall (локальное обезличивание ПД до отправки в любой ИИ) ---
# Порядок от точных форматов (карта, 14-значный ID, паспорт) к общим (телефон)
_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Email
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[СКРЫТО_EMAIL]"),
    # Номера банковских карт (16 цифр с пробелами/дефисами или слитно)
    (re.compile(r"(?<!\d)(?:\d{4}[\s\-]?){3}\d{4}(?!\d)"), "[СКРЫТО_КАРТА]"),
    # Личный номер РБ (14 символов: 7 цифр + буква + 3 цифры + 2 буквы + цифра)
    (re.compile(r"\b\d{7}[A-ZА-Я]\d{3}[A-ZА-Я]{2}\d\b", re.IGNORECASE), "[СКРЫТО_ИДЕНТИФИКАТОР]"),
    # ПИНФЛ / 14-значный национальный идентификатор
    (re.compile(r"(?<!\d)\d{14}(?!\d)"), "[СКРЫТО_ИДЕНТИФИКАТОР]"),
    # Номера паспортов (РБ/РУз: 2 буквы + 7 цифр; КНР: E/G + 8 цифр; РФ: 4 цифры + 6 цифр)
    (
        re.compile(r"\b(?:[A-ZА-Я]{2}\s?\d{7}|[EG]\d{8}|\d{2}\s?\d{2}\s?\d{6})\b", re.IGNORECASE),
        "[СКРЫТО_ПАСПОРТ]",
    ),
    # Телефоны (РБ, СНГ, международные: 10–15 цифр)
    (re.compile(r"(?<!\d)(?:\+?\d[\s\-()]*){9,14}\d(?!\d)"), "[СКРЫТО_ТЕЛЕФОН]"),
]


def scrub_pii(text: str) -> tuple[str, int]:
    """Удаляет персональные данные из текста до отправки во внешние сервисы (Закон РБ № 99-З)."""
    scrubbed = text
    total_hits = 0
    for pattern, placeholder in _PII_PATTERNS:
        scrubbed, count = pattern.subn(placeholder, scrubbed)
        total_hits += count
    return scrubbed, total_hits


class VerifiedSource(BaseModel):
    card_id: str
    title: str
    source_title: str
    source_url: str
    verified_at: str


class SuggestedPlanStep(BaseModel):
    title: str
    description: str
    due_in_days: int = 2
    deadline_date: str = ""
    location: str = ""
    map_point_id: str = ""
    lat: float | None = None
    lon: float | None = None
    place_hours: str = ""


class AiAnswer(BaseModel):
    answer: str
    sources: list[VerifiedSource] = Field(default_factory=list)
    is_legal: bool = False
    confident: bool = True
    escalate_to_university: bool = False
    pii_redacted_count: int = 0
    scrubbed_query: str = ""
    retrieved_chunks: int = 0
    topic: str = "general"
    mode: str = "verified_kb"  # sovereign_llm | cloud_llm_scrubbed | verified_kb
    disclaimer: str = ""
    suggested_step: SuggestedPlanStep | None = None
    step_auto_added: bool = False
    added_step_id: str = ""
    live_places: list[LivePlace] = Field(default_factory=list)
    live_search_url: str = ""
    live_city: str = ""


class RagChunk(BaseModel):
    """Единица индекса гибридного RAG (охватывает НПА, правила, точки карты, ЕРИП, шаги и SOS)."""
    id: str
    kind: str  # card | rule | step | place | erip | sos
    country_code: str
    university_id: str | None = None
    topic: str
    title: str
    content: str
    keywords: str = ""
    source_title: str
    source_url: str
    verified_at: str


_STOPWORDS = {
    "как", "где", "что", "когда", "какой", "какая", "какие", "для", "при", "или", "это", "мне",
    "нужно", "можно", "есть", "надо", "его", "она", "они", "мы", "вы", "вас", "нас", "тут", "там",
    "про", "без", "через", "после", "до", "из", "по", "на", "за", "от", "под", "над",
    "the", "and", "for", "with", "how", "where", "what", "when", "can", "should", "from", "into",
}

_MULTILINGUAL_BRIDGES: list[tuple[tuple[str, ...], str]] = [
    (
        ("fine", "fines", "penalty", "overstay", "jarima", "штраф", "просроч", "24.35", "коап", "депортац", "罚款", "逾期"),
        "штраф просрочка наказание депортация 24.35 коап базовая",
    ),
    (
        ("registration", "register", "ogim", "migration", "ro'yxat", "royxat", "рэгістрац", "агім", "огим", "епэу", "pasluga", "注册", "登记", "移民局"),
        "регистрация огим епэу e-pasluga временная срок",
    ),
    (
        ("russia", "russian", "moscow", "smolensk", "rossiya", "расі", "через рф", "через россию", "москв", "смоленск", "俄罗斯", "转机"),
        "рф россия граница билет огим лично",
    ),
    (
        ("dorm", "dormitory", "hostel", "checkin", "room", "yotoqxona", "інтэрнат", "общежит", "заселен", "пропуск", "фрунзе", "терешков", "дзержинск", "宿舍", "入住"),
        "общежитие заселение пропуск студгородок",
    ),
    (
        ("sim", "сим", "сим-карт", "симкарт", "симк", "mobile", "telecom", "mts", "мтс", "a1", "bank", "card", "exchange", "currency", "pay", "payment", "erip", "aloqa", "to'lov", "tolov", "картк", "аплат", "ерип", "арип", "пошлин", "валют", "обмен", "беларусбанк", "银行", "电话卡", "支付", "缴费"),
        "сим связь мтс а1 банк беларусбанк карта обмен оплата ерип госпошлина",
    ),
    (
        ("doctor", "hospital", "clinic", "medical", "checkup", "insurance", "pharmacy", "medicine", "shifokor", "dorixona", "sug'urta", "лекарств", "страховк", "медосмотр", "здравпункт", "поликлиник", "аптек", "белгосстрах", "урач", "аптэк", "医院", "保险", "药店", "体检"),
        "медицина страховка белгосстрах врач поликлиника здравпункт аптека круглосуточно медосмотр 103",
    ),
    (
        ("halal", "food", "eat", "cafe", "shop", "supermarket", "halol", "ovqat", "еда", "кафе", "поесть", "магазин", "продукт", "халяль", "харчаван", "清真", "餐厅", "超市"),
        "халяль еда питание кафе магазин супермаркет восточная",
    ),
    (
        ("visa", "visafree", "tourist", "tourism", "airport", "безвиз", "виза", "туризм", "турист", "аэропорт", "bepul viza", "бязвіз", "免签", "旅游", "机场"),
        "безвиз виза туризм аэропорт въезд",
    ),
    (
        ("lost", "stolen", "embassy", "consulate", "police", "потерял", "украли", "утеря", "паспорт", "посольств", "консульств", "милици", "yo'qot", "elchixona", "丢失", "护照", "大使馆"),
        "утеря паспорт милиция 102 посольство справка",
    ),
    (
        ("notary", "translate", "translation", "нотариус", "перевод паспорта", "белтпп", "tarjima", "notarius", "公证", "翻译"),
        "перевод нотариус белтпп нотариальная паспорт",
    ),
    (
        ("train", "bus", "station", "вокзал", "автовокзал", "поезд", "автобус", "метро", "vokzal", "火车站", "车站"),
        "вокзал автовокзал транспорт поезд автобус",
    ),
    (
        ("international office", "dean", "международный отдел", "деканат", "фоиг", "умс", "201б", "ленинградская", "xalqaro bo'lim", "国际处"),
        "международный отдел связей корпус 201б фоиг умс",
    ),
    (
        ("развлеч", "развлечен", "сходить", "погулять", "гулять", "отдохнуть", "отдых", "досуг", "кино", "парк", "музей", "театр", "достопримечательн", "вечером", "выходн", "посмотреть", "скучно", "кофе", "тц", "трц", "fun", "entertainment", "leisure", "hangout", "sightseeing", "park", "museum", "cinema", "walk", "dam olish", "sayr", "ko'ngilochar", "muzey", "qayerga borish", "娱乐", "好玩", "散步", "景点", "公园", "电影", "去哪玩"),
        "досуг развлечения прогулки достопримечательности парк музей кино театр кафе куда сходить погулять отдохнуть",
    ),
]


def _expand_query_terms(query: str) -> list[str]:
    low = query.lower()
    extras: list[str] = []
    for triggers, bridge in _MULTILINGUAL_BRIDGES:
        if any(t in low for t in triggers):
            extras.append(bridge)
    return _tokenize_list(" ".join(extras)) if extras else []


def _stem_token(w: str) -> str:
    if len(w) <= 4:
        return w
    # Мягкий стемминг русских/белорусских/узбекских/английских окончаний
    for suf in (
        "ами", "ями", "ого", "его", "ому", "ему", "иях", "иям", "ией", "ться", "ость",
        "lar", "ning", "dan", "ga", "da", "ing", "tion", "ments", "ment",
        "ов", "ев", "ей", "ам", "ям", "ах", "ях", "ой", "ий", "ый", "ая", "яя", "ое", "ее", "ые", "ие", "ую", "юю",
    ):
        if len(w) - len(suf) >= 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w[:6] if len(w) > 6 else w


def _tokenize_list(text: str) -> list[str]:
    raw_words = re.findall(r"[a-zA-Zа-яА-ЯёЁўЎқҚғҒҳҲіІ0-9.\-]{2,}", text.lower())
    tokens: list[str] = []
    for w in raw_words:
        w_clean = w.strip(".-")
        if len(w_clean) < 2 or w_clean in _STOPWORDS:
            continue
        tokens.append(w_clean)
        stem = _stem_token(w_clean)
        if stem != w_clean:
            tokens.append(stem)
        if "-" in w_clean:
            for part in w_clean.split("-"):
                p_clean = part.strip(".")
                if len(p_clean) >= 2 and p_clean not in _STOPWORDS:
                    tokens.append(p_clean)
                    p_stem = _stem_token(p_clean)
                    if p_stem != p_clean:
                        tokens.append(p_stem)
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", text)
    for i in range(len(cjk_chars) - 1):
        tokens.append(cjk_chars[i] + cjk_chars[i + 1])
    return tokens


def _char_trigrams(text: str) -> set[str]:
    clean = re.sub(r"\s+", " ", text.lower()).strip()
    if len(clean) < 3:
        return {clean} if clean else set()
    return {clean[i : i + 3] for i in range(min(len(clean) - 2, 260))}


class HybridRagIndex:
    """
    Полноценный локальный гибридный RAG-индекс (Okapi BM25 + символьные 3-граммы):
    индексирует карточки НПА, миграционную матрицу, шаги вуза, все точки карты с адресами/телефонами,
    деревья ЕРИП и контакты посольств. Автоматически пересобирается при обновлении модулей.
    """

    def __init__(self) -> None:
        self._signature: tuple = ()
        self.chunks: list[RagChunk] = []
        self._doc_tf: list[Counter[str]] = []
        self._doc_len: list[int] = []
        self._avgdl: float = 1.0
        self._idf: dict[str, float] = {}
        self._trigrams: list[set[str]] = []

    def _current_signature(self) -> tuple:
        return (
            tuple(sorted(registry.countries.keys())),
            tuple(sorted(registry.universities.keys())),
            sum(len(c.cards) + len(c.registration_rules) + len(c.sos_contacts) for c in registry.countries.values()),
            sum(len(u.cards) + len(u.map_points) + len(u.erip_guides) + len(u.onboarding_steps) for u in registry.universities.values()),
        )

    def ensure_built(self) -> None:
        sig = self._current_signature()
        if sig == self._signature and self.chunks:
            return
        self.rebuild()

    def rebuild(self) -> None:
        chunks: list[RagChunk] = []

        # 1. Модули стран (карточки НПА, матрица сроков регистрации, ЕРИП, SOS/посольства)
        for code, country in registry.countries.items():
            cc = code.upper()
            for card in country.cards:
                chunks.append(
                    RagChunk(
                        id=card.id,
                        kind="card",
                        country_code=cc,
                        topic=card.topic,
                        title=card.title,
                        content=card.content,
                        keywords=" ".join(card.tags),
                        source_title=card.source_title,
                        source_url=card.source_url,
                        verified_at=card.verified_at,
                    )
                )

            # Сводный чанк по миграционной матрице страны
            if country.registration_rules:
                rules_lines = []
                for r in country.registration_rules:
                    cit_label = "Все остальные страны" if r.citizenship == "*" else f"Гражданство {r.citizenship}"
                    rules_lines.append(f"• {cit_label} (срок {r.grace_days} сут.): {r.summary} {r.protocol_note}".strip())
                r0 = country.registration_rules[0]
                chunks.append(
                    RagChunk(
                        id=f"{cc.lower()}_rules_matrix",
                        kind="rule",
                        country_code=cc,
                        topic="migration",
                        title=f"Сроки регистрации по гражданству ({country.name})",
                        content="\n".join(rules_lines),
                        keywords="гражданство россия рф казахстан китай узбекистан армения кыргызстан туркменистан индия 90 30 10 дней суток регистрация",
                        source_title=r0.source_title,
                        source_url=r0.source_url,
                        verified_at=r0.verified_at,
                    )
                )

            for erip in country.erip_guides:
                path_str = " → ".join(erip.steps)
                chunks.append(
                    RagChunk(
                        id=erip.id,
                        kind="erip",
                        country_code=cc,
                        topic="finance",
                        title=erip.title,
                        content=f"Путь оплаты: {path_str}.\nЧто вводить: {erip.input_hint}\n{erip.fee_note}".strip(),
                        keywords="оплата сбор ерип пошлина",
                        source_title=erip.source_title or country.name,
                        source_url="https://raschet.by" if cc == "BY" else "https://emehmon.uz",
                        verified_at=erip.verified_at or "2026-11-24",
                    )
                )

            if country.sos_contacts:
                sos_lines = [
                    f"• {s.title}: {s.phone}" + (f" ({s.note})" if s.note else "")
                    for s in country.sos_contacts
                ]
                chunks.append(
                    RagChunk(
                        id=f"{cc.lower()}_sos_embassies",
                        kind="sos",
                        country_code=cc,
                        topic="migration",
                        title=f"Экстренные телефоны и посольства ({country.name})",
                        content="\n".join(sos_lines),
                        keywords="sos экстренный телефон милиция скорая мчс 112 102 103 посольство консульство кнр китай рф россия узбекистан казахстан туркменистан дгим мвд",
                        source_title=f"Справочник экстренных служб и диппредставительств ({country.name})",
                        source_url="https://mfa.gov.by" if cc == "BY" else "https://uzbekistan.travel",
                        verified_at="2026-11-24",
                    )
                )

        # 2. Модули университетов и городов (карточки, шаги, ЕРИП, все точки карты с адресами и часами!)
        for uid, uni in registry.universities.items():
            cc = uni.country_code.upper()
            uni_url = "https://bsu.by" if "bsu" in uid else "https://vsu.by"

            # Карточка контактов международного отдела и ОГиМ вуза
            chunks.append(
                RagChunk(
                    id=f"{uid}_office_ogim",
                    kind="step",
                    country_code=cc,
                    university_id=uid,
                    topic="university",
                    title=f"{uni.international_office_name} и ОГиМ ({uni.short_name})",
                    content=(
                        f"Международный отдел ({uni.short_name}, г. {uni.city}): {uni.international_office_address}. "
                        f"Телефон: {uni.international_office_phone}, email: {uni.international_office_email}.\n"
                        f"Закреплённый ОГиМ: {uni.ogim_name}, адрес: {uni.ogim_address}. "
                        f"Режим работы ОГиМ: {uni.ogim_hours}."
                    ),
                    keywords=f"{uni.short_name} {uni.city} международный отдел телефон адрес кабинет огим график часы работы",
                    source_title=uni.short_name,
                    source_url=uni_url,
                    verified_at="2026-11-24",
                )
            )

            for card in uni.cards:
                chunks.append(
                    RagChunk(
                        id=card.id,
                        kind="card",
                        country_code=cc,
                        university_id=uid,
                        topic=card.topic,
                        title=card.title,
                        content=card.content,
                        keywords=" ".join(card.tags) + f" {uni.city} {uni.short_name}",
                        source_title=card.source_title,
                        source_url=card.source_url,
                        verified_at=card.verified_at,
                    )
                )

            for step in uni.onboarding_steps:
                chunks.append(
                    RagChunk(
                        id=f"{uid}_{step.id}",
                        kind="step",
                        country_code=cc,
                        university_id=uid,
                        topic="university",
                        title=f"{step.title} ({uni.short_name})",
                        content=f"{step.description} (Рекомендуемый срок: первые {step.deadline_days} дн. после приезда. Адрес: {step.location}).",
                        keywords=f"{uni.short_name} {uni.city} заселение медосмотр поликлиника общежитие шаг",
                        source_title=step.source_title or uni.short_name,
                        source_url=step.source_url or uni_url,
                        verified_at="2026-11-24",
                    )
                )

            for erip in uni.erip_guides:
                path_str = " → ".join(erip.steps)
                chunks.append(
                    RagChunk(
                        id=erip.id,
                        kind="erip",
                        country_code=cc,
                        university_id=uid,
                        topic="finance",
                        title=f"{erip.title} ({uni.city})",
                        content=f"Дерево ЕРИП: {path_str}.\nЧто ввести: {erip.input_hint}\n{erip.fee_note}".strip(),
                        keywords=f"ерип оплата реквизиты госпошлина общежитие обучение {uni.short_name} {uni.city}",
                        source_title=erip.source_title or uni.short_name,
                        source_url="https://raschet.by",
                        verified_at=erip.verified_at or "2026-11-24",
                    )
                )

            # Индексируем каждую проверенную точку города/вуза (адреса, телефоны, часы работы)
            cat_topic_map = {
                "ogim": "migration",
                "university": "university",
                "dorm": "university",
                "pharmacy": "medicine",
                "bank": "finance",
                "telecom": "finance",
                "halal": "culture",
                "services": "general",
            }
            for pt in uni.map_points:
                details = [f"Адрес: г. {uni.city}, {pt.address}."]
                if pt.hours:
                    details.append(f"Часы работы: {pt.hours}.")
                if pt.phone:
                    details.append(f"Телефон: {pt.phone}.")
                if pt.note:
                    details.append(pt.note)
                if pt.halal:
                    details.append("Доступна продукция / блюда Халяль.")
                if pt.accessible:
                    details.append("Объект оборудован элементами безбарьерной среды.")
                chunks.append(
                    RagChunk(
                        id=f"place_{pt.id}",
                        kind="place",
                        country_code=cc,
                        university_id=uid,
                        topic=cat_topic_map.get(pt.category, "general"),
                        title=f"{pt.name} (г. {uni.city})",
                        content=" ".join(details),
                        keywords=f"{pt.category} {uni.city} {uni.short_name} адрес телефон график где находится",
                        source_title=f"Верифицированная карта «Атлас» · г. {uni.city}",
                        source_url=uni_url,
                        verified_at=pt.verified_at or "2026-11-24",
                    )
                )

        # Строим BM25 индекс (TF, DF, IDF) + символьные 3-граммы
        doc_tf: list[Counter[str]] = []
        doc_len: list[int] = []
        df: Counter[str] = Counter()
        trigrams: list[set[str]] = []

        for ch in chunks:
            # Заголовок и ключевые слова получают тройной вес в BM25
            weighted_text = f"{ch.title} {ch.title} {ch.keywords} {ch.keywords} {ch.content}"
            toks = _tokenize_list(weighted_text)
            tf = Counter(toks)
            doc_tf.append(tf)
            doc_len.append(len(toks))
            for term in tf:
                df[term] += 1
            trigrams.append(_char_trigrams(f"{ch.title} {ch.keywords}"))

        n_docs = max(len(chunks), 1)
        avgdl = sum(doc_len) / n_docs if doc_len else 1.0
        idf = {
            term: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }

        self.chunks = chunks
        self._doc_tf = doc_tf
        self._doc_len = doc_len
        self._avgdl = max(avgdl, 1.0)
        self._idf = idf
        self._trigrams = trigrams
        self._signature = self._current_signature()
        logger.info("Гибридный RAG-индекс построен: %d верифицированных фрагментов", len(chunks))

    def search(
        self,
        query: str,
        destination: str | None = None,
        university_id: str | None = None,
        top_k: int = 5,
    ) -> list[tuple[float, RagChunk]]:
        self.ensure_built()
        dest_code = destination.upper() if destination else None

        orig_tokens = _tokenize_list(query)
        orig_set = set(orig_tokens)
        bridge_tokens = [t for t in _expand_query_terms(query) if t not in orig_set]
        q_tris = _char_trigrams(query)

        k1 = 1.5
        b = 0.75
        scored: list[tuple[float, RagChunk]] = []

        for idx, ch in enumerate(self.chunks):
            # Строгая фильтрация по стране и выбранному вузу/городу (чтобы не путать Витебск и Минск)
            if dest_code and ch.country_code != dest_code:
                continue
            if university_id and ch.university_id and ch.university_id != university_id:
                continue

            tf = self._doc_tf[idx]
            dl = self._doc_len[idx]
            bm25 = 0.0
            # Основные слова запроса — полный вес 1.0
            for term in orig_tokens:
                f = tf.get(term, 0)
                if f == 0:
                    continue
                idf = self._idf.get(term, 0.5)
                bm25 += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / self._avgdl))

            # Мультиязычные синонимы-мосты — мягкий вес 0.22 (не перебивают точные слова запроса)
            for term in bridge_tokens:
                f = tf.get(term, 0)
                if f == 0:
                    continue
                idf = self._idf.get(term, 0.5)
                bm25 += 0.22 * idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / self._avgdl))

            # Нечёткое совпадение по символьным триграммам (устойчивость к опечаткам и падежам)
            tri_overlap = 0.0
            if q_tris and self._trigrams[idx]:
                inter = len(q_tris & self._trigrams[idx])
                if inter >= 2:
                    tri_overlap = inter / max(len(q_tris), 1)

            total_score = bm25 + (2.2 * tri_overlap if bm25 > 0 or tri_overlap >= 0.35 else 0.0)

            if total_score >= 0.65:
                scored.append((total_score, ch))

        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[:top_k]


rag_index = HybridRagIndex()


def _llm_client() -> AsyncOpenAI | None:
    if not settings.llm_api_key:
        return None
    return AsyncOpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=25.0,
        max_retries=1,
    )


_CONVERSATIONAL_PATTERNS = re.compile(
    r"^\s*(?:привет|здравствуй\w*|добрый\s+\w+|хай|алло|кто\s+ты|что\s+ты\s+умеешь|"
    r"чем\s+(?:ты\s+)?можешь\s+помочь|помоги\w*|спасибо|благодарю|тест|проверка|"
    r"прывітанне|вітаю|дзякуй|хто\s+ты|"
    r"hi|hello|hey|help|who\s+are\s+you|what\s+can\s+you\s+do|thanks|thank\s+you|test|"
    r"salom|assalomu\s+alaykum|rahmat|yordam|"
    r"你好|您好|谢谢|你是谁|你能做什么)[!?.،,\s]*$",
    re.IGNORECASE,
)

_LEGAL_INTENT_RE = re.compile(
    r"(?:закон\w*|коап|нпа|правов\w*|указ\w*|поправк\w*|стать[яеюи]\b|24\.35|99-з|105-з|"
    r"регистрац\w*|рэгістрац\w*|прописк\w*|рвп\b|внж\b|огим|агім|угим|дгим|миграц\w*|"
    r"срок\w*\s+(?:пребыван|регистрац|подач)|пребыван\w*|просроч\w*|штраф\w*|депортац\w*|высылк\w*|наказан\w*|базов\w+\s+величин|"
    r"виз[аеуы]\b|безвиз\w*|бязвіз\w*|через\s+(?:рф|росси\w*)|праз\s+расі\w*|границ\w*|штамп\w*|въезд\w*|уезд\w*|выезд\w*|"
    r"паспорт\w*|утер\w*|потерял\w*|украли|документ\w*|нотариус\w*|белтпп|перевод\s+паспорт\w*|справк\w*|"
    r"спецразрешен\w*|разрешен\w*\s+на\s+работ\w*|наём|наем|трудоустр\w*|контракт\w*|договор\w*|"
    r"страховк\w*|полис\w*|медосмотр\w*|белгосстрах|белэксимгарант|"
    r"ерип|аріп|госпошлин\w*|пошлин\w*|реквизит\w*|оплат\w*\s+(?:общежит|обучен|пошлин|регистрац)|"
    r"e-pasluga|епэу|emehmon|e-mehmon|заселен\w*|пропуск\w*|международн\w+\s+отдел|фоиг|умс|посольств\w*|консульств\w*|"
    r"law\b|legal|fine\w*|penalty|overstay|deport\w*|registration|register|ogim|migration|visa|visafree|"
    r"border|russia|passport|lost|stolen|notary|insurance|medical\s+checkup|erip|fee|tuition|embassy|consulate|"
    r"ro['‘’`]?yxat|jarima|qonun|chegara|rossiya|sug['‘’`]?urta|notarius|elchixona|to['‘’`]?lov|"
    r"法规|法律|罚款|逾期|注册|登记|移民|签证|免签|俄罗斯|护照|丢失|公证|保险|体检|缴费|使馆|领事|许可)",
    re.IGNORECASE,
)

_EVERYDAY_INTENT_RE = re.compile(
    r"(?:развлеч\w*|развлечен\w*|куда\s+сходить|сходить|погулять|гулять|отдохнуть|отдых\w*|досуг\w*|"
    r"кино\w*|фильм\w*|парк\w*|музе[йяеи]\w*|театр\w*|концерт\w*|выставк\w*|достопримечательн\w*|"
    r"вечер\w*|выходн\w*|посмотреть|скучно|кофе\w*|кафе\b|ресторан\w*|поесть|покушат\w*|пообедат\w*|поужинат\w*|еда\b|кухн\w*|сувенир\w*|"
    r"выпит\w*|выпіц\w*|бар\b|бары\b|баре\b|паб\b|пабы\b|пив[оае]\b|пивн\w*|коктейл\w*|кальян\w*|клуб\b|клубы\b|караоке|боулинг\w*|бильярд\w*|"
    r"пицц\w*|суши|бургер\w*|шаурм\w*|пекарн\w*|десерт\w*|завтрак\w*|столов\w*|халял\w*|"
    r"спортзал\w*|тренажер\w*|тренажёр\w*|фитнес\w*|бассейн\w*|каток|парикмахер\w*|барбер\w*|пострич\w*|прачечн\w*|химчистк\w*|"
    r"погод\w*|одежд\w*|шопинг\w*|тц\b|трц\b|трк\b|торгов\w+\s+центр\w*|супермаркет\w*|магазин\w*|прогул\w*|интересн\w*|"
    r"fun\b|entertainment|leisure|hangout|sightseeing|park\b|museum|cinema|theater|theatre|walk\b|cafe|coffee|food|eat|restaurant|"
    r"\bbar\b|\bbars\b|\bpub\b|\bbeer\b|\bdrinks?\b|nightlife|bowling|gym\b|fitness|mall\b|shopping|halal|barber|laundry|weather|"
    r"dam\s+olish|sayr|ko['‘’`]?ngilochar|muzey|qayerga\s+borish|ovqat|oshxona|qahva|halol|sportzal|bozor|ob-havo|"
    r"娱乐|好玩|散步|景点|公园|电影|博物馆|去哪玩|逛街|餐厅|咖啡|酒吧|喝酒|啤酒|清真|健身房|商场|超市|天气|吃饭)",
    re.IGNORECASE,
)


_EXPLICIT_PLAN_ADD_RE = re.compile(
    r"(?:добав\w*\s+(?:это\s+|шаг\s+|задач\w*\s+|карточк\w*\s+|пункт\s+)?в\s+(?:мой\s+|наш\s+)?(?:план|чек[\s\-]?лист|список)|"
    r"созда\w*\s+(?:шаг|карточк\w*|плашк\w*|задач\w*|пункт)(?:\s+в\s+(?:план|чек[\s\-]?лист))?|"
    r"внес\w*\s+в\s+(?:мой\s+|наш\s+)?(?:план|чек[\s\-]?лист)|"
    r"запиш\w*\s+в\s+(?:мой\s+|наш\s+)?(?:план|чек[\s\-]?лист)|"
    r"add\s+(?:this\s+)?to\s+(?:my\s+)?(?:plan|checklist)|"
    r"create\s+(?:a\s+)?(?:step|task|card)\s+(?:in|for)\s+(?:my\s+)?(?:plan|checklist)|"
    r"reja(?:ga)?\s+qo['‘’`]?sh|添加到计划|加入清单)",
    re.IGNORECASE,
)

_PLAN_CARD_LINE_RE = re.compile(r"(?:^|\n)\s*PLAN_CARD\s*:\s*([^\n]+)", re.IGNORECASE)


def _extract_plan_card(raw_text: str) -> tuple[str, tuple[str, str, int] | None]:
    """Вырезает служебную строку PLAN_CARD: title | desc | due_days из текста ответа."""
    if not raw_text:
        return "", None
    match = _PLAN_CARD_LINE_RE.search(raw_text)
    if not match:
        return raw_text.strip(), None
    payload = match.group(1).strip()
    cleaned = (raw_text[: match.start()] + "\n" + raw_text[match.end() :]).strip()
    parts = [p.strip() for p in payload.split("|")]
    title = parts[0][:120] if parts and parts[0] else ""
    if not title or title.upper() in ("NONE", "NO", "N/A", "-"):
        return cleaned, None
    desc = parts[1][:450] if len(parts) > 1 else ""
    due_days = 2
    if len(parts) > 2:
        m_num = re.search(r"(\d{1,2})", parts[2])
        if m_num:
            due_days = max(1, min(30, int(m_num.group(1))))
    return cleaned, (title, desc, due_days)


def _find_best_map_point(
    uni,
    query: str,
    title: str,
    description: str,
    matched: list[tuple[float, RagChunk]],
) -> MapPoint | None:
    if not uni or not uni.map_points:
        return None
    pts = [p for p in uni.map_points if p.lat is not None and p.lon is not None]
    if not pts:
        return None

    # 1. Прямая привязка из найденного чанка карты
    for _, ch in matched:
        if ch.kind == "place" and ch.id.startswith("place_"):
            pid = ch.id.removeprefix("place_")
            for pt in pts:
                if pt.id == pid:
                    return pt

    hay = f"{title} {query} {description}".lower()
    # 2. Точное совпадение адреса или названия
    for pt in pts:
        if (len(pt.address) >= 5 and pt.address.lower() in hay) or (len(pt.name) >= 6 and pt.name.lower() in hay):
            return pt

    # 3. Тематическая привязка по практическим действиям
    def _by_id(*ids: str) -> MapPoint | None:
        for pid in ids:
            for pt in pts:
                if pt.id == pid:
                    return pt
        return None

    def _by_cat(cat: str) -> MapPoint | None:
        for pt in pts:
            if pt.category == cat:
                return pt
        return None

    if any(k in hay for k in ("сим", "sim", "мтс", "a1", "life", "связ", "тариф", "телефон")):
        return _by_id("mts_9k1", "minsk_mts_a1") or _by_cat("telecom")
    if any(k in hay for k in ("белтпп", "перевод паспорт", "бюро перевод")):
        return _by_id("beltpp") or _by_cat("services")
    if any(k in hay for k in ("нотариус", "нотариальн", "заверен")):
        return _by_id("notary_1") or _by_cat("services")
    if any(k in hay for k in ("белгосстрах", "страховк", "полис")):
        return _by_id("belgosstrakh", "minsk_belgosstrakh") or _by_cat("services")
    if any(k in hay for k in ("поликлиник", "медосмотр", "врач")):
        return _by_id("polyclinic_3", "minsk_33_clinic") or _by_cat("pharmacy")
    if any(k in hay for k in ("аптек", "лекарств")):
        return _by_id("pharmacy_127", "minsk_pharmacy_24") or _by_cat("pharmacy")
    if any(k in hay for k in ("банк", "беларусбанк", "карт", "валют", "обмен", "ерип", "пошлин")):
        return _by_id("bank_45b", "minsk_belarusbank") or _by_cat("bank")
    if any(k in hay for k in ("огим", "регистрац", "миграц", "рвп")):
        return _by_id("ogim_okt", "minsk_ogim_moskovsky") or _by_cat("ogim")
    if any(k in hay for k in ("общежит", "заселен", "пропуск")):
        return _by_id("vsu_dorm_1_2", "bsu_dorm_village_11") or _by_cat("dorm")
    if any(k in hay for k in ("международн", "фоиг", "умс", "201б", "ленинградск")):
        return _by_id("bsu_ums", "vsu_main") or _by_cat("university")
    return None


_NO_DATA_LEGAL_BY_LANG = {
    "ru": "В проверенной нормативной базе «Атласа» пока нет точных сведений по этому вопросу. Чтобы исключить ошибки в сроках и документах, ассистент не додумывает правила — вы можете оставить заявку или обращение на рассмотрение кнопкой ниже.",
    "by": "У праверанай нарматыўнай базе «Атласа» пакуль няма дакладных звестак па гэтым пытанні. Каб пазбегнуць памылак, асістэнт не дадумвае правілы — вы можаце пакінуць заяўку або зварот кнопкай ніжэй.",
    "en": "Atlas does not yet have verified legal details for this exact question. To avoid errors with deadlines or documents, the assistant will not guess — you can leave a request or inquiry using the button below.",
    "uz": "«Atlas» tasdiqlangan huquqiy bazasida bu savol bo‘yicha aniq ma’lumot hozircha yo‘q. Xatolikka yo‘l qo‘ymaslik uchun yordamchi taxmin qilmaydi — quyidagi tugma orqali ariza yoki murojaat qoldiring.",
    "zh": "Atlas 核验法规库中暂未收录该问题的确切规定。为避免期限或证件办理出错，助手不会猜测 — 您可点击下方按钮提交申请或咨询。",
}

_NO_DATA_OFFLINE_BY_LANG = {
    "ru": "Сейчас внешний ИИ-модуль недоступен, а в локальной офлайн-базе пока нет карточки по этому запросу. Попробуйте спросить о прогулках, кафе, аптеках или документах, либо оставьте заявку или обращение кнопкой ниже.",
    "by": "Зараз знешні ШІ-модуль недаступны, а ў лакальнай афлайн-базе няма карткі па гэтым запыце. Пакіньце заяўку або зварот кнопкай ніжэй.",
    "en": "The external AI service is temporarily unavailable and no offline card matches this request. Try asking about walks, cafes, pharmacies or documents, or leave a request below.",
    "uz": "Tashqi AI moduli vaqtincha ishlamayapti va oflayn bazada bu so‘rov bo‘yicha kartochka yo‘q. Quyidagi tugma orqali ariza qoldirishingiz mumkin.",
    "zh": "外部 AI 服务暂时不可用，离线库中暂无对应词条。您可尝试询问景点、餐厅、药店或证件，或在下方提交申请。",
}

_DISCLAIMER_BY_LANG = {
    "ru": "Справочный ответ по нормативной базе «Атлас».",
    "by": "Даведачны адказ па нарматыўнай базе «Атлас».",
    "en": "Reference answer based on the verified Atlas legal database.",
    "uz": "«Atlas» tasdiqlangan huquqiy bazasiga asoslangan ma’lumotnoma javob.",
    "zh": "基于 Atlas 核验法规库的参考答复。",
}

_AUTO_ADDED_MSG_BY_LANG = {
    "ru": "Добавил задачу «{title}» в ваш чек-лист.",
    "by": "Дадаў задачу «{title}» у ваш чэк-ліст.",
    "en": "Added “{title}” to your checklist.",
    "uz": "«{title}» vazifasi chek-listingizga qo‘shildi.",
    "zh": "已将“{title}”添加到您的清单。",
}


async def translate_batch_texts(prompt: str) -> str:
    """Лёгкий вызов подключённой LLM для пакетного перевода пользовательских карточек плана."""
    client = _llm_client()
    if client is None:
        return ""
    return await _call_chat_llm(client, [{"role": "user", "content": prompt}], max_tokens=1024)


def _localize_point_for_step(pt: MapPoint, lang: str) -> tuple[str, str]:
    lp = i18n_content.localize_map_point_dict(pt.model_dump(), lang)
    return f"{lp['name']}, {lp['address']}", lp.get("hours", "")


def _build_or_enrich_suggested_step(
    parsed_card: tuple[str, str, int] | None,
    query: str,
    matched: list[tuple[float, RagChunk]],
    destination: str | None,
    university_id: str | None,
    lang: str = "ru",
    explicit_add: bool = False,
) -> SuggestedPlanStep | None:
    lcode = i18n_content.norm_lang(lang)
    if _CONVERSATIONAL_PATTERNS.match(query.strip()) and not explicit_add:
        return None

    dest_code = (destination or "BY").upper()
    uni = registry.universities.get(university_id or "") if university_id else None
    low = query.lower()

    title = ""
    desc = ""
    due_days = 2

    if parsed_card is not None:
        title, desc, due_days = parsed_card
    else:
        templates_i18n: list[tuple[tuple[str, ...], dict[str, tuple[str, str]], int]] = [
            (
                ("сим", "sim", "телефон", "связ", "мтс", "a1", "电话卡"),
                {
                    "ru": ("Оформить местную SIM-карту", "Возьмите оригинал паспорта и обратитесь в официальный салон связи (МТС, A1 или life:))."),
                    "by": ("Аформіць мясцовую SIM-картку", "Вазьміце арыгінал пашпарта і звярніцеся ў афіцыйны салон сувязі (МТС, A1 або life:))."),
                    "en": ("Get a local SIM card", "Bring your original passport to an official MTS, A1 or life:) telecom store."),
                    "uz": ("Mahalliy SIM-karta olish", "Pasportingiz bilan rasmiy MTS, A1 yoki life:) aloqa saloniga murojaat qiling."),
                    "zh": ("办理本地电话卡", "请携带护照原件前往 MTS、A1 或 life:) 官方营业厅办理。"),
                },
                1,
            ),
            (
                ("белтпп", "перевод паспорт", "бюро перевод", "翻译"),
                {
                    "ru": ("Сделать перевод паспорта (БелТПП)", "Возьмите паспорт и уточните срок выполнения перевода. Затем заверьте его у нотариуса."),
                    "by": ("Зрабіць пераклад пашпарта (БелТПП)", "Вазьміце пашпарт і ўдакладніце тэрмін перакладу. Потым заверце ў натарыуса."),
                    "en": ("Translate passport (BelCCI)", "Bring your passport and confirm the turnaround time, then notarize the translation."),
                    "uz": ("Pasport tarjimasini qilish (BelTPP)", "Pasportni oling va tarjima muddatini aniqlang, so‘ng notariusda tasdiqlating."),
                    "zh": ("办理护照翻译（工商会 BelCCI）", "请携带护照确认翻译周期，随后前往公证处公证。"),
                },
                2,
            ),
            (
                ("нотариус", "нотариальн", "заверен", "公证"),
                {
                    "ru": ("Заверить перевод паспорта у нотариуса", "Возьмите оригинал паспорта и готовый перевод (желательно записаться по телефону)."),
                    "by": ("Заверыць пераклад пашпарта ў натарыуса", "Вазьміце пашпарт і гатовы пераклад (пажадана запісацца па тэлефоне)."),
                    "en": ("Notarize passport translation", "Bring your original passport and translated copy (call ahead to book)."),
                    "uz": ("Pasport tarjimasini notariusda tasdiqlash", "Pasport va tayyor tarjimani oling (oldindan yozilish tavsiya etiladi)."),
                    "zh": ("公证护照翻译件", "请携带护照原件及翻译件（建议提前电话预约）。"),
                },
                2,
            ),
            (
                ("страховк", "белгосстрах", "полис", "sug'urta", "保险"),
                {
                    "ru": ("Оформить медицинскую страховку", "Возьмите паспорт и оформите полис обязательного медстрахования («Белгосстрах» или «Белэксимгарант»)."),
                    "by": ("Аформіць медыцынскую страхоўку", "Вазьміце пашпарт і аформіце поліс медстрахавання («Белдзяржстрах» або «Белэксімгарант»)."),
                    "en": ("Buy medical insurance policy", "Bring your passport to purchase mandatory medical insurance (Belgosstrakh or Beleximgarant)."),
                    "uz": ("Tibbiy sug‘urta rasmiylashtirish", "Pasport bilan majburiy tibbiy sug‘urta polisini oling (Belgosstrax / Beleksimgarant)."),
                    "zh": ("办理强制医疗保险", "请携带护照办理覆盖全程的医疗保险（Belgosstrakh 或 Beleximgarant）。"),
                },
                1,
            ),
            (
                ("медосмотр", "поликлиник", "врач", "medical checkup", "体检"),
                {
                    "ru": ("Пройти обязательный медосмотр", "Возьмите паспорт, страховку и направление от университета."),
                    "by": ("Прайсці абавязковы медагляд", "Вазьміце пашпарт, страхоўку і накіраванне ад універсітэта."),
                    "en": ("Complete mandatory medical checkup", "Bring your passport, insurance policy and university referral."),
                    "uz": ("Majburiy tibbiy ko‘rikdan o‘tish", "Pasport, sug‘urta va universitet yo‘llanmasini oling."),
                    "zh": ("完成入学体检", "请携带护照、保险单及学校转诊单前往指定医院。"),
                },
                5,
            ),
            (
                ("ерип", "оплат", "пошлин", "банк", "валют", "обмен", "карт", "erip", "bank", "缴费"),
                {
                    "ru": ("Обменять валюту / оплатить через ЕРИП", "Возьмите паспорт и номер договора / лицевой счёт из вкладки «ЕРИП». Сохраните чек."),
                    "by": ("Абмяняць валюту / аплаціць праз АРІП", "Вазьміце пашпарт і нумар дагавора з укладкі «АРІП». Захавайце чэк."),
                    "en": ("Exchange currency / pay via ERIP", "Bring your passport and account number from the ERIP tab. Keep the receipt."),
                    "uz": ("Valyuta almashtirish / ERIP to‘lovi", "Pasport va «ERIP» bo‘limidagi hisob raqamini oling. Chekni saqlang."),
                    "zh": ("换汇 / 通过 ERIP 缴费", "请携带护照及 ERIP 页中的缴费账号，并保存回执。"),
                },
                2,
            ),
            (
                ("общежит", "заселен", "пропуск", "dorm", "宿舍"),
                {
                    "ru": ("Заселиться в общежитие и получить пропуск", "Возьмите паспорт, направление от международного отдела и фото для пропуска."),
                    "by": ("Засяліцца ў інтэрнат і атрымаць пропуск", "Вазьміце пашпарт, накіраванне і фота для пропуску."),
                    "en": ("Check in to dorm & get pass", "Bring your passport, international office referral and pass photos."),
                    "uz": ("Yotoqxonaga joylashish va ruxsatnoma olish", "Pasport, yo‘llanma va rasm oling."),
                    "zh": ("入住学生宿舍并领取通行证", "请携带护照、国际处分配单及证件照。"),
                },
                2,
            ),
            (
                ("регистрац", "огим", "рвп", "register", "ogim", "注册", "登记"),
                {
                    "ru": ("Подать документы на временную регистрацию", "Возьмите паспорт, билет о въезде и медстраховку."),
                    "by": ("Падаць дакументы на часовую рэгістрацыю", "Вазьміце пашпарт, білет аб уездзе і медстрахоўку."),
                    "en": ("Submit temporary registration documents", "Bring your passport, entry ticket and medical insurance."),
                    "uz": ("Vaqtinchalik ro‘yxatga hujjat topshirish", "Pasport, kirish chiptasi va tibbiy sug‘urtani oling."),
                    "zh": ("提交临时居留登记材料", "请携带护照、入境车票/登机牌及医疗保险。"),
                },
                3,
            ),
        ]
        for keys, tpl_map, tpl_days in templates_i18n:
            if any(k in low for k in keys):
                t_pair = tpl_map.get(lcode) or tpl_map["ru"]
                if t_pair[0].startswith(("Подать документы", "Падаць", "Submit", "Vaqtinchalik", "提交临时")) and any(w in low for w in ("штраф", "fine", "jarima", "коап", "24.35")):
                    continue
                title, desc, due_days = t_pair[0], t_pair[1], tpl_days
                break

        if not title and explicit_add:
            cleaned_task = _EXPLICIT_PLAN_ADD_RE.sub("", query).strip(" :,—-.")
            title = (cleaned_task[:90] or "AIst task").capitalize()
            desc = (
                "Задача добавлена по вашей просьбе из чата AIst."
                if lcode == "ru"
                else ("Added from AIst chat." if lcode == "en" else ("已从 AIst 对话添加。" if lcode == "zh" else "AIst chatidan qo‘shildi."))
            )
            due_days = 2

    if not title:
        return None

    pt = _find_best_map_point(uni, query, title, desc, matched)
    if pt:
        location, place_hours = _localize_point_for_step(pt, lcode)
    else:
        place_hours = ""
        if uni:
            utr = i18n_content.get_university_tr(uni.id, lcode)
            location = utr.get("city") or uni.city
        else:
            location = i18n_content.get_country_name(dest_code, "Беларусь" if dest_code == "BY" else dest_code, lcode)
    deadline_date = (date.today() + timedelta(days=due_days)).isoformat()

    return SuggestedPlanStep(
        title=title,
        description=desc,
        due_in_days=due_days,
        deadline_date=deadline_date,
        location=location,
        map_point_id=pt.id if pt else "",
        lat=pt.lat if pt else None,
        lon=pt.lon if pt else None,
        place_hours=place_hours,
    )


def _is_legal_or_formality_query(query: str, matched: list[tuple[float, RagChunk]]) -> bool:
    if _CONVERSATIONAL_PATTERNS.match(query.strip()):
        return False
    if _LEGAL_INTENT_RE.search(query):
        return True
    if _EVERYDAY_INTENT_RE.search(query):
        return False
    for score, ch in matched[:2]:
        if score >= 2.2 and (
            ch.kind in ("rule", "erip")
            or ch.topic == "migration"
            or ch.id in ("by_penalties_2435", "by_reg_online", "by_medicine_insurance", "by_lost_passport", "by_tourism_visafree", "uz_reg_emehmon")
        ):
            return True
    return False


def _build_overview_chunk(destination: str | None, university_id: str | None) -> RagChunk:
    dest_code = (destination or "BY").upper()
    country = registry.countries.get(dest_code)
    uni = registry.universities.get(university_id or "") if university_id else None
    c_name = country.name if country else dest_code
    u_info = (
        f"Выбранный модуль города и вуза: {uni.name} (г. {uni.city}, международный отдел: {uni.international_office_address}, тел. {uni.international_office_phone}). "
        if uni
        else ""
    )
    return RagChunk(
        id="atlas_overview",
        kind="card",
        country_code=dest_code,
        university_id=uni.id if uni else None,
        topic="general",
        title=f"Возможности ИИ-ассистента AIst · Платформа «Атлас» ({c_name})",
        content=(
            f"Я — AIst, интеллектуальный проводник платформы «Атлас» для иностранных студентов и гостей ({c_name}). "
            f"{u_info}"
            "Я отвечаю строго по проверенной базе НПА и вуза: подскажу точные сроки регистрации по вашему гражданству "
            "(10, 30 или 90 суток), что делать при въезде через РФ, адреса и график работы ОГиМ, общежитий, поликлиники, "
            "круглосуточных аптек и банков, пошаговые пути оплаты в ЕРИП, штрафы по ст. 24.35 КоАП РБ, а также переведу фото вывески."
        ),
        source_title="Платформа «Атлас» (Strict RAG · Закон РБ № 99-З)",
        source_url="https://e-pasluga.by" if dest_code == "BY" else "https://emehmon.uz",
        verified_at="2026-11-24",
    )


def _parse_llm_output(raw: str, valid_ids: set[str]) -> tuple[str, list[str], str]:
    """
    Парсер ответов любых моделей (gpt-oss-120b, Qwen3.8, Gemini, OpenRouter, Ollama):
    возвращает (answer_text, used_ids, status), где status: 'ok' | 'no_data' | 'empty'.
    """
    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S | re.I).strip()
    if not cleaned:
        return "", [], "empty"

    if cleaned.upper().startswith("NO_DATA") or cleaned.upper() == "NO_DATA":
        return "", [], "no_data"

    # На случай если модель всё же вернула JSON
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S | re.I)
    json_candidate = fenced.group(1) if fenced else (
        cleaned if cleaned.startswith("{") and cleaned.endswith("}") else None
    )
    if json_candidate:
        try:
            parsed = json.loads(json_candidate)
            ans = str(parsed.get("answer", "")).strip()
            used = [cid for cid in parsed.get("card_ids", []) if cid in valid_ids]
            conf = bool(parsed.get("confident", True))
            if not conf:
                return "", [], "no_data"
            if ans:
                return ans, used, "ok"
        except Exception:
            pass

    # Основной надёжный текстовый формат с финальной строкой SOURCES: id1, id2
    cleaned, _ = _extract_plan_card(cleaned)
    used_ids: list[str] = []
    src_match = re.search(r"(?:^|\n)\s*SOURCES?\s*:\s*([^\n]+)\s*$", cleaned, flags=re.I)
    if src_match:
        raw_ids = re.findall(r"[a-zA-Z0-9_]+", src_match.group(1))
        if any(tok.upper() == "NO_DATA" for tok in raw_ids):
            return "", [], "no_data"
        used_ids = [cid for cid in raw_ids if cid in valid_ids]
        cleaned = cleaned[: src_match.start()].strip()

    for cid in valid_ids:
        if cid in cleaned and cid not in used_ids:
            used_ids.append(cid)

    plain = re.sub(r"\[[a-zA-Z0-9_]+\]", "", cleaned).strip()
    if not plain:
        return "", [], "empty"

    low = plain.lower()
    if "no_data" in low or "confident=false" in low:
        return "", [], "no_data"

    return plain, used_ids, "ok"


async def _call_chat_llm(
    client: AsyncOpenAI,
    messages: list[dict[str, str]],
    max_tokens: int = 2048,
) -> str:
    """
    Вызывает чат-модель с учётом особенностей reasoning-моделей (openai/gpt-oss-120b, qwen3):
    передаёт reasoning_effort='low' и достаточный бюджет токенов, чтобы внутреннее рассуждение
    не съедало весь лимит и не возвращало пустой message.content.
    """
    model_low = settings.llm_model.lower()
    extra_kwargs: dict = {}
    if any(tag in model_low for tag in ("gpt-oss", "o1", "o3", "o4")):
        extra_kwargs["reasoning_effort"] = "low"

    async def _do_request(use_extra: bool) -> str:
        kw = extra_kwargs if use_extra else {}
        resp = await client.chat.completions.create(
            model=settings.llm_model,
            temperature=0.1,
            max_tokens=max_tokens,
            messages=messages,
            **kw,
        )
        return resp.choices[0].message.content or ""

    try:
        return await _do_request(bool(extra_kwargs))
    except Exception as err:
        err_str = str(err)
        if extra_kwargs and ("reasoning_effort" in err_str or "400" in err_str):
            return await _do_request(False)
        if "404" in err_str or "model_not_found" in err_str:
            alt_model = await _discover_active_chat_model(client)
            if alt_model:
                persist_llm_config(settings.llm_base_url, None, alt_model, settings.llm_vision_model)
                return await _do_request(False)
        raise


def _synthesize_local_rag_answer(matched: list[tuple[float, RagChunk]], lang: str = "ru") -> tuple[str, list[RagChunk]]:
    """
    Структурированный локальный синтез по найденным RAG-фрагментам (когда внешний LLM не подключён
    или недоступен): объединяет правило/карточку с точными адресами, ЕРИП или телефонами.
    """
    primary = matched[0][1]
    used: list[RagChunk] = [primary]
    parts: list[str] = [f"{primary.title}\n{primary.content}"]

    # Если второй фрагмент дополняет ответ конкретным адресом, ЕРИП или шагом вуза — аккуратно добавляем
    for score, cand in matched[1:3]:
        if score >= matched[0][0] * 0.52 and cand.id != primary.id:
            if cand.kind in ("place", "erip", "step", "sos") or cand.topic == primary.topic:
                parts.append(f"Дополнительно — {cand.title}:\n{cand.content}")
                used.append(cand)
                if len(used) >= 3:
                    break

    return "\n\n".join(parts), used


_LANG_NAMES = {
    "ru": "русский (Russian)",
    "by": "белорусский (Беларуская мова)",
    "en": "английский (English)",
    "uz": "узбекский латиницей (O‘zbek tili)",
    "zh": "китайский упрощённый (简体中文)",
}


def _find_verified_leisure_card(
    osm_res: LivePoiResult,
    matched: list[tuple[float, RagChunk]],
    dest_code: str,
    university_id: str | None,
) -> tuple[str, str] | None:
    """Возвращает (title, content) проверенной карточки досуга из модулей «Атласа», если город совпадает."""
    if osm_res.intent_key not in ("leisure", "parks", "culture"):
        return None

    city_low = osm_res.city_name.lower()

    # 1. Ищем уже найденную RAG-карточку досуга
    for _, ch in matched:
        if ch.kind == "card" and "leisure" in ch.id.lower():
            if not city_low or city_low in ch.title.lower() or city_low in ch.content.lower():
                return ch.title, ch.content

    # 2. Проверяем активный модуль вуза (только если город запроса совпадает с городом вуза)
    uni = registry.universities.get(university_id or "") if university_id else None
    if uni and (uni.city.lower() in city_low or city_low in uni.city.lower() or osm_res.city_name.lower() in {"vitebsk", "віцебск", "维捷布斯克"} and "витебск" in uni.city.lower() or osm_res.city_name.lower() in {"minsk", "мінск", "明斯克"} and "минск" in uni.city.lower()):
        for card in uni.cards:
            if "leisure" in card.id.lower():
                return card.title, card.content

    # 3. Если город — Витебск/Минск, подберём профильную карточку из любого загруженного вуза этой страны
    for u in registry.universities.values():
        if u.country_code.upper() != dest_code:
            continue
        u_city = u.city.lower()
        same_city = (
            u_city in city_low
            or city_low in u_city
            or (city_low in ("vitebsk", "віцебск", "维捷布斯克") and "витебск" in u_city)
            or (city_low in ("minsk", "мінск", "明斯克") and "минск" in u_city)
        )
        if same_city:
            for card in u.cards:
                if "leisure" in card.id.lower():
                    return card.title, card.content

    # 4. Карточка досуга уровня страны (например, для Узбекистана)
    country = registry.countries.get(dest_code)
    if country:
        for card in country.cards:
            if "leisure" in card.id.lower():
                return card.title, card.content
    return None


def _format_osm_live_answer(
    osm_res: LivePoiResult,
    matched: list[tuple[float, RagChunk]],
    dest_code: str,
    university_id: str | None,
    lcode: str,
) -> str:
    """
    Детерминированно форматирует ответ по живым точкам OpenStreetMap (и проверенной карточке досуга
    «Атласа» для общих вопросов о прогулках/отдыхе) на 5 языках.
    LLM не участвует в генерации названий/адресов заведений, поэтому галлюцинации исключены.
    """
    dist_unit = {"ru": "км", "by": "км", "en": "km", "uz": "km", "zh": "公里"}.get(lcode, "км")
    all_link_text = {
        "ru": "Все места на Google Картах",
        "by": "Усе месцы на Google Картах",
        "en": "All places on Google Maps",
        "uz": "Barcha joylar Google Xaritada",
        "zh": "在 Google 地图查看全部地点",
    }.get(lcode, "Все места на Google Картах")

    city = osm_res.city_name
    leisure_card = _find_verified_leisure_card(osm_res, matched, dest_code, university_id)
    lines: list[str] = []

    if leisure_card and lcode in ("ru", "by"):
        c_title, c_content = leisure_card
        lines.append(f"**{c_title}**\n{c_content}")

    if osm_res.places:
        header = (
            {
                "ru": f"\nТакже вот конкретные места в г. {city} по живым данным OpenStreetMap (ниже — кнопки точного GPS-маршрута):",
                "by": f"\nТаксама вось канкрэтныя месцы ў г. {city} па жывых даных OpenStreetMap (ніжэй — кнопкі GPS-маршруту):",
                "en": f"Here are real places in {city} from live OpenStreetMap data (not invented by AI; exact GPS route buttons are attached below):",
                "uz": f"OpenStreetMap jonli ma’lumotlari bo‘yicha {city} shahridagi haqiqiy joylar (AI to‘qimagan; quyida aniq GPS-yo‘nalish tugmalari bor):",
                "zh": f"以下是通过 OpenStreetMap 实时检索到的 {city} 真实地点（非 AI 编造，下方附有精确 GPS 导航按钮）：",
            }.get(lcode)
            if (leisure_card and lcode in ("ru", "by"))
            else {
                "ru": f"Вот реальные места в г. {city} по живым данным OpenStreetMap (не придуманы ИИ; ниже прикреплены кнопки точного GPS-маршрута):",
                "by": f"Вось рэальныя месцы ў г. {city} па жывых даных OpenStreetMap (не прыдуманы ШІ; ніжэй — кнопкі дакладнага GPS-маршруту):",
                "en": f"Here are real places in {city} from live OpenStreetMap data (not invented by AI; exact GPS route buttons are attached below):",
                "uz": f"OpenStreetMap jonli ma’lumotlari bo‘yicha {city} shahridagi haqiqiy joylar (AI to‘qimagan; quyida aniq GPS-yo‘nalish tugmalari bor):",
                "zh": f"以下是通过 OpenStreetMap 实时检索到的 {city} 真实地点（非 AI 编造，下方附有精确 GPS 导航按钮）：",
            }.get(lcode)
        )
        lines.append(header or f"OpenStreetMap ({city}):")
        for p in osm_res.places[:6]:
            meta_parts = [x for x in (p.address, p.hours) if x]
            meta_parts.append(f"~{p.distance_km} {dist_unit}")
            lines.append(f"- **{p.name}** ({' · '.join(meta_parts)})")

        if osm_res.search_maps_url:
            lines.append(f"\n[{all_link_text}]({osm_res.search_maps_url})")
    elif leisure_card and lcode in ("ru", "by"):
        if osm_res.search_maps_url:
            lines.append(f"\n[{all_link_text}]({osm_res.search_maps_url})")
    else:
        if leisure_card:
            c_title, c_content = leisure_card
            lines.append(f"**{c_title}**\n{c_content}")
            if osm_res.search_maps_url:
                lines.append(f"\n[{all_link_text}]({osm_res.search_maps_url})")
        else:
            empty_msg = {
                "ru": f"По живым данным OpenStreetMap сейчас не удалось получить точный список мест в г. {city} (или сервис временно недоступен). Я не выдумываю названия заведений от себя — откройте актуальный список с отзывами и часами работы напрямую:",
                "by": f"Па жывых даных OpenStreetMap зараз не ўдалося атрымаць дакладны спіс месцаў у г. {city} (або сэрвіс часова недаступны). Я не прыдумляю назвы ўстаноў — адкрыйце актуальны спіс на карце:",
                "en": f"Live OpenStreetMap data returned no exact matches for {city} right now (or the service is temporarily unavailable). I will not invent venue names — open the live list with reviews and hours directly:",
                "uz": f"Hozircha OpenStreetMap orqali {city} bo‘yicha aniq joylar ro‘yxati olinmadi (yoki xizmat vaqtincha band). Taxminiy nomlar yozmayman — aktual ro‘yxatni xaritada oching:",
                "zh": f"目前 OpenStreetMap 暂时未返回 {city} 的精确地点（或服务暂时不可用）。为避免编造店名，请直接打开实时地图查看：",
            }.get(lcode, f"По живым данным OpenStreetMap сейчас не удалось получить точный список мест в г. {city}. Я не выдумываю названия заведений — откройте актуальный список напрямую:")

            lines.append(empty_msg)
            if osm_res.search_maps_url:
                lines.append(f"[{all_link_text}]({osm_res.search_maps_url})")

    if osm_res.alcohol_query and dest_code == "BY":
        reminder = {
            "ru": "Напоминание: в Беларуси продажа алкоголя разрешена с 18 лет, а распитие алкоголя и пива на улицах, набережных и в парках вне заведений и летних террас запрещено (ст. 19.3 КоАП РБ).",
            "by": "Напамін: у Беларусі продаж алкаголю дазволены з 18 гадоў, а распіццё алкаголю і піва на вуліцах, набярэжных і ў парках па-за ўстановамі забаронена (арт. 19.3 КоАП РБ).",
            "en": "Reminder: in Belarus, alcohol sales are 18+ only, and drinking alcohol or beer on streets, embankments, or parks outside licensed venues/terraces is prohibited (Art. 19.3 of the Code of Administrative Offenses of Belarus).",
            "uz": "Eslatma: Belarusda spirtli ichimliklar 18 yoshdan sotiladi; ko‘cha, qirg‘oq va bog‘larda (kafe/terrasadan tashqarida) ichish taqiqlanadi (Belarus Ma’muriy kodeksi 19.3-modda).",
            "zh": "提醒：在白俄罗斯，酒精饮料仅限 18 岁以上购买；禁止在餐厅/露天座以外的街道、河岸或公园饮酒（白俄罗斯行政违法法典第 19.3 条）。",
        }.get(lcode, "Напоминание: в Беларуси продажа алкоголя с 18 лет, а распитие на улицах и в парках вне заведений запрещено (ст. 19.3 КоАП РБ).")
        lines.append(f"\n{reminder}")

    return "\n".join(lines)


async def ask_aist(
    question: str,
    destination: str | None = None,
    university_id: str | None = None,
    lang: str = "ru",
    history: list[dict[str, str]] | None = None,
) -> AiAnswer:
    """
    Гибридный Strict-RAG ассистент AIst:
    1. Обезличивает вопрос и историю диалога через локальный Privacy Firewall (Закон РБ № 99-З).
    2. Ищет топ-5 фрагментов через гибридный индекс Okapi BM25 + символьные триграммы
       по всем 6 слоям базы (НПА, правила гражданств, шаги вуза, адреса/часы карты, ЕРИП, посольства).
    3. Если подключён LLM (Groq / Gemini / OpenRouter / Ollama) — генерирует точный ответ на выбранном
       языке СТРОГО по найденным фрагментам, а верифицированные ссылки подставляет бэкенд.
    4. Если уверенности нет — предлагает в 1 клик передать вопрос в международный отдел вуза.
    """
    clean_q, pii_hits = scrub_pii(question)

    # Учитываем контекст предыдущего сообщения при поиске (для уточняющих вопросов «А какой телефон?»)
    search_query = clean_q
    clean_history: list[dict[str, str]] = []
    if history:
        for turn in history[-4:]:
            role = turn.get("role", "")
            content = str(turn.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                scrubbed_turn, _ = scrub_pii(content[:600])
                clean_history.append({"role": role, "content": scrubbed_turn})
        if len(clean_q.split()) <= 6:
            prev_users = [t["content"] for t in clean_history if t["role"] == "user"]
            if prev_users:
                search_query = f"{prev_users[-1]} {clean_q}"

    matched = rag_index.search(
        search_query,
        destination=destination,
        university_id=university_id,
        top_k=5,
    )

    is_legal = _is_legal_or_formality_query(clean_q, matched)
    explicit_add = bool(_EXPLICIT_PLAN_ADD_RE.search(clean_q))
    if not matched and _CONVERSATIONAL_PATTERNS.match(clean_q):
        matched = [(5.0, _build_overview_chunk(destination, university_id))]
        is_legal = False

    client = _llm_client()
    mode_label = (
        ("sovereign_llm" if settings.is_sovereign_llm else "cloud_llm_scrubbed")
        if client is not None
        else "verified_kb"
    )
    target_lang_desc = _LANG_NAMES.get(lang, lang)

    def _build_verified_sources(chunks_list: list[RagChunk]) -> list[VerifiedSource]:
        if not is_legal:
            return []
        seen_urls: set[tuple[str, str]] = set()
        sources: list[VerifiedSource] = []
        for ch in chunks_list:
            if ch.topic == "culture" or ch.id == "atlas_overview":
                continue
            key = (ch.source_title, ch.source_url)
            if key not in seen_urls:
                seen_urls.add(key)
                sources.append(
                    VerifiedSource(
                        card_id=ch.id,
                        title=ch.title,
                        source_title=ch.source_title,
                        source_url=ch.source_url,
                        verified_at=ch.verified_at,
                    )
                )
        return sources

    lcode = i18n_content.norm_lang(lang)
    def _local_fallback_answer() -> AiAnswer:
        synth_text, used_chunks = _synthesize_local_rag_answer(matched, lang=lcode)
        legal_flag = is_legal
        suggested = _build_or_enrich_suggested_step(
            None, clean_q, matched, destination, university_id, lang=lcode, explicit_add=explicit_add
        )
        return AiAnswer(
            answer=synth_text,
            sources=_build_verified_sources(used_chunks),
            is_legal=legal_flag,
            confident=True,
            escalate_to_university=False,
            pii_redacted_count=pii_hits,
            scrubbed_query=clean_q,
            retrieved_chunks=len(matched),
            topic=used_chunks[0].topic,
            mode="verified_kb",
            disclaimer=_DISCLAIMER_BY_LANG.get(lcode, _DISCLAIMER_BY_LANG["ru"]) if legal_flag else "",
            suggested_step=suggested,
            step_auto_added=bool(explicit_add and suggested is not None),
        )

    plan_card_instruction = (
        "Если пользователь спрашивает, как или где выполнить практическое действие (оформить SIM-карту, "
        "обменять валюту / открыть карту, оплатить через ЕРИП, перевести и заверить паспорт, оформить страховку, "
        "пройти медосмотр, подать документы на регистрацию, заселиться в общежитие, посетить конкретное место) "
        "либо прямо просит добавить задачу в план/чек-лист — в самом конце ответа (перед строкой SOURCES, если она есть) "
        "добавь ОДНУ строку строго в формате (название и описание пиши СТРОГО на языке ответа: "
        f"{target_lang_desc}):\n"
        "PLAN_CARD: Short task title | Where to go, what to bring and deadline | Days_integer (1..14)\n"
        "Не добавляй PLAN_CARD для простых приветствий или чисто справочных вопросов без действия."
    )

    # --- РЕЖИМ B: Городской и бытовой гид с живым поиском OpenStreetMap (без галлюцинаций) ---
    if not is_legal:
        osm_res: LivePoiResult | None = None
        if not _CONVERSATIONAL_PATTERNS.match(clean_q.strip()):
            try:
                osm_res = await search_osm_places(
                    clean_q,
                    destination=destination,
                    university_id=university_id,
                    lang=lcode,
                    limit=7,
                )
            except Exception as exc:
                logger.warning("Живой поиск OpenStreetMap завершился с ошибкой: %s", exc)

        live_places_list = osm_res.places if osm_res else []
        live_search_url = osm_res.search_maps_url if osm_res else ""
        live_city_name = osm_res.city_name if osm_res else ""
        dest_code = (destination or "BY").upper()

        # Жёсткий нулевой уровень галлюцинаций: для запросов о реальных заведениях/местах
        # ответ формируется детерминированно из живого OpenStreetMap без участия LLM.
        if osm_res is not None and not explicit_add:
            return AiAnswer(
                answer=_format_osm_live_answer(osm_res, matched, dest_code, university_id, lcode),
                sources=[],
                is_legal=False,
                confident=True,
                escalate_to_university=False,
                pii_redacted_count=pii_hits,
                scrubbed_query=clean_q,
                retrieved_chunks=len(matched),
                topic="culture",
                mode="verified_kb",
                disclaimer="",
                live_places=live_places_list[:6],
                live_search_url=live_search_url,
                live_city=live_city_name,
            )

        if client is not None:
            country = registry.countries.get(dest_code)
            uni = registry.universities.get(university_id or "") if university_id else None
            c_name = country.name if country else dest_code
            city_name = live_city_name or (uni.city if uni else c_name)
            uni_hint = f" (университет: {uni.short_name})" if uni and not live_city_name else ""

            osm_lines: list[str] = []
            for p in live_places_list:
                meta_bits = []
                if p.address:
                    meta_bits.append(f"адрес: {p.address}")
                else:
                    meta_bits.append("точные GPS-координаты есть на карте (улица в OSM не указана — НЕ придумывай адрес!)")
                if p.hours:
                    meta_bits.append(f"часы: {p.hours}")
                if p.cuisine:
                    meta_bits.append(f"кухня: {p.cuisine}")
                meta_bits.append(f"~{p.distance_km} км от центра")
                osm_lines.append(f"• «{p.name}» ({'; '.join(meta_bits)})")

            osm_block = (
                f"\n\nЖИВЫЕ ДАННЫЕ КАРТЫ OpenStreetMap (реальные заведения г. {city_name}):\n" + "\n".join(osm_lines)
                if osm_lines
                else (
                    f"\n\nЖИВЫЕ ДАННЫЕ КАРТЫ OpenStreetMap: по этому узкому фильтру в г. {city_name} точных карточек с названиями не нашлось "
                    "(НЕ выдумывай названия заведений от себя — предложи воспользоваться кнопкой живого поиска в Google Картах под ответом)."
                    if osm_res is not None
                    else ""
                )
            )

            context_blocks = [
                f"• {ch.title}: {ch.content}"
                for _, ch in matched[:3]
            ]
            ctx_text = (
                "\n\nПроверенные заметки и ориентиры из справочника «Атлас»:\n" + "\n".join(context_blocks)
                if context_blocks
                else ""
            )

            alcohol_rule = (
                "\n7. Так как вопрос касается баров или алкоголя в Беларуси, в конце ответа коротко (одним предложением) "
                "напомни иностранному гостю важное правило: продажа алкоголя строго с 18 лет, а распитие алкоголя и пива "
                "на улицах, набережных и в парках вне заведений/летних террас запрещено (ст. 19.3 КоАП РБ)."
                if (osm_res and osm_res.alcohol_query and dest_code == "BY")
                else ""
            )

            city_prompt = (
                f"Ты — AIst, точный и дружелюбный городской помощник платформы «Атлас» для студентов и гостей.\n"
                f"Текущая локация запроса: {c_name}, г. {city_name}{uni_hint}.\n"
                "ЖЁСТКИЕ ПРАВИЛА ПРОТИВ ГАЛЛЮЦИНАЦИЙ:\n"
                "1. СТРОГО ЗАПРЕЩЕНО выдумывать или вспоминать по собственной памяти названия баров, пабов, кафе, ресторанов, "
                "клубов, магазинов, салонов, их улицы, номера домов, телефоны и цены.\n"
                "2. Называй ТОЛЬКО те конкретные заведения и места, которые явно перечислены ниже в блоках "
                "«ЖИВЫЕ ДАННЫЕ КАРТЫ OpenStreetMap» и «Справочник Атлас».\n"
                "3. Если у заведения из OpenStreetMap написано, что улица не указана — НЕ додумывай и НЕ приписывай ему адрес или улицу; "
                "укажи только название и часы работы (кнопки точного GPS-маршрута автоматически прикрепятся под твоим ответом).\n"
                "4. Если в OpenStreetMap нашлось мало точек или запрос очень специфический — честно перечисли то, что реально нашлось, "
                "подскажи центральные прогулочные улицы из справочника и порекомендуй открыть полный список с отзывами по кнопке Google Карт ниже.\n"
                "5. НЕ возвращай NO_DATA и НЕ добавляй служебную строку SOURCES.\n"
                f"6. Язык ответа: {target_lang_desc}. {plan_card_instruction}{alcohol_rule}"
            )
            city_messages: list[dict[str, str]] = [{"role": "system", "content": city_prompt}]
            city_messages.extend(clean_history[-4:])
            city_messages.append(
                {
                    "role": "user",
                    "content": f"Вопрос пользователя: {clean_q}{osm_block}{ctx_text}",
                }
            )
            try:
                raw_city = await _call_chat_llm(client, city_messages, max_tokens=1600)
                cleaned_city = re.sub(r"<think>.*?</think>", "", raw_city or "", flags=re.S | re.I).strip()
                cleaned_city = re.sub(r"(?:^|\n)\s*SOURCES?\s*:[^\n]*$", "", cleaned_city, flags=re.I).strip()
                cleaned_city, parsed_card = _extract_plan_card(cleaned_city)
                if cleaned_city:
                    suggested = _build_or_enrich_suggested_step(
                        parsed_card, clean_q, matched, destination, university_id, lang=lang, explicit_add=explicit_add
                    )
                    topic_val = matched[0][1].topic if matched else "culture"
                    return AiAnswer(
                        answer=cleaned_city,
                        sources=[],
                        is_legal=False,
                        confident=True,
                        escalate_to_university=False,
                        pii_redacted_count=pii_hits,
                        scrubbed_query=clean_q,
                        retrieved_chunks=len(matched),
                        topic=topic_val,
                        mode=mode_label,
                        disclaimer="",
                        suggested_step=suggested,
                        step_auto_added=bool(explicit_add and suggested is not None),
                        live_places=live_places_list[:6],
                        live_search_url=live_search_url,
                        live_city=live_city_name,
                    )
            except Exception as exc:
                logger.warning("Ошибка вызова LLM в режиме городского гида (%s)", exc)

        if live_places_list:
            header_by_lang = {
                "ru": f"Реальные места в г. {live_city_name} по данным OpenStreetMap:",
                "by": f"Рэальныя месцы ў г. {live_city_name} па даных OpenStreetMap:",
                "en": f"Verified OpenStreetMap places in {live_city_name}:",
                "uz": f"OpenStreetMap bo‘yicha {live_city_name} shahridagi joylar:",
                "zh": f"OpenStreetMap 实时检索到的 {live_city_name} 地点：",
            }
            bullet_lines = [header_by_lang.get(lcode, header_by_lang["ru"])]
            for p in live_places_list[:6]:
                extra = " · ".join([x for x in (p.address, p.hours) if x])
                bullet_lines.append(f"- **{p.name}**" + (f" ({extra})" if extra else ""))
            return AiAnswer(
                answer="\n".join(bullet_lines),
                sources=[],
                is_legal=False,
                confident=True,
                escalate_to_university=False,
                pii_redacted_count=pii_hits,
                scrubbed_query=clean_q,
                retrieved_chunks=len(matched),
                topic="culture",
                mode="verified_kb",
                disclaimer="",
                live_places=live_places_list[:6],
                live_search_url=live_search_url,
                live_city=live_city_name,
            )

        if matched:
            return _local_fallback_answer()

        suggested = _build_or_enrich_suggested_step(
            None, clean_q, [], destination, university_id, lang=lcode, explicit_add=explicit_add
        )
        if explicit_add and suggested is not None:
            return AiAnswer(
                answer=_AUTO_ADDED_MSG_BY_LANG.get(lcode, _AUTO_ADDED_MSG_BY_LANG["ru"]).format(title=suggested.title),
                sources=[],
                is_legal=False,
                confident=True,
                escalate_to_university=False,
                pii_redacted_count=pii_hits,
                scrubbed_query=clean_q,
                retrieved_chunks=0,
                topic="general",
                mode="verified_kb",
                disclaimer="",
                suggested_step=suggested,
                step_auto_added=True,
            )

        return AiAnswer(
            answer=_NO_DATA_OFFLINE_BY_LANG.get(lcode, _NO_DATA_OFFLINE_BY_LANG["ru"]),
            sources=[],
            is_legal=False,
            confident=False,
            escalate_to_university=True,
            pii_redacted_count=pii_hits,
            scrubbed_query=clean_q,
            retrieved_chunks=0,
            topic="unanswered",
            mode="verified_kb",
            disclaimer="",
        )

    # --- РЕЖИМ A: Правовой и процедурный Strict RAG ---
    if not matched:
        return AiAnswer(
            answer=_NO_DATA_LEGAL_BY_LANG.get(lcode, _NO_DATA_LEGAL_BY_LANG["ru"]),
            sources=[],
            is_legal=True,
            confident=False,
            escalate_to_university=True,
            pii_redacted_count=pii_hits,
            scrubbed_query=clean_q,
            retrieved_chunks=0,
            topic="unanswered",
            mode="verified_kb",
            disclaimer="",
        )

    chunks_by_id = {ch.id: ch for _, ch in matched}

    # Надёжный локальный синтез, если API-ключ ещё не указан
    if client is None:
        return _local_fallback_answer()

    context_blocks = [
        f"[{ch.id}] ({ch.kind}) {ch.title}\n{ch.content}"
        for _, ch in matched
    ]
    system_prompt = (
        "Ты — AIst, интеллектуальный ассистент платформы «Атлас» для иностранных студентов и гостей Беларуси.\n"
        "ПРАВИЛА ОТВЕТА (STRICT RAG ДЛЯ ПРАВОВЫХ И ПРОЦЕДУРНЫХ ВОПРОСОВ):\n"
        "1. Дай чёткий, полезный и хорошо структурированный ответ (обычным читаемым текстом, БЕЗ JSON) строго на основе переданных фрагментов базы.\n"
        "2. Обязательно включай точные сроки, статьи законов, адреса, кабинеты, телефоны, часы работы и шаги ЕРИП из фрагментов.\n"
        "3. Не выдумывай факты, нормы, цены или адреса, которых нет во фрагментах. Если во фрагментах нет точного ответа по сути вопроса — напиши ровно одно слово: NO_DATA\n"
        f"4. Язык ответа: {target_lang_desc}.\n"
        f"5. {plan_card_instruction}\n"
        "6. В самом конце ответа на отдельной новой строке укажи ID использованных фрагментов в формате:\n"
        "SOURCES: id1, id2"
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.extend(clean_history[-4:])
    messages.append(
        {
            "role": "user",
            "content": (
                "Верифицированные фрагменты из RAG-индекса «Атлас»:\n\n"
                + "\n\n".join(context_blocks)
                + f"\n\nВопрос пользователя (обезличен): {clean_q}"
            ),
        }
    )

    try:
        raw_content = await _call_chat_llm(client, messages, max_tokens=2048)
        raw_no_card, parsed_card = _extract_plan_card(raw_content)
        answer_text, used_ids, status = _parse_llm_output(raw_no_card, set(chunks_by_id.keys()))
    except Exception as exc:
        logger.warning("Ошибка вызова LLM (%s), переключение на локальный синтез RAG", exc)
        return _local_fallback_answer()

    # Если модель потратила все токены на внутренний reasoning и вернула пустую строку — отдаём точный синтез по найденным чанкам
    if status == "empty":
        logger.warning("LLM вернул пустой content — используем локальный синтез по найденным RAG-фрагментам")
        return _local_fallback_answer()

    if status == "no_data" or not answer_text:
        return AiAnswer(
            answer=_NO_DATA_LEGAL_BY_LANG.get(lcode, _NO_DATA_LEGAL_BY_LANG["ru"]),
            sources=[],
            is_legal=True,
            confident=False,
            escalate_to_university=True,
            pii_redacted_count=pii_hits,
            scrubbed_query=clean_q,
            retrieved_chunks=len(matched),
            topic="unanswered",
            mode=mode_label,
            disclaimer="",
        )

    if not used_ids:
        used_ids = [matched[0][1].id]

    used_chunks = [chunks_by_id[cid] for cid in used_ids if cid in chunks_by_id]
    verified_sources = _build_verified_sources(used_chunks)
    topic = used_chunks[0].topic if used_chunks else matched[0][1].topic
    suggested = _build_or_enrich_suggested_step(
        parsed_card, clean_q, matched, destination, university_id, lang=lcode, explicit_add=explicit_add
    )

    return AiAnswer(
        answer=answer_text,
        sources=verified_sources,
        is_legal=True,
        confident=True,
        escalate_to_university=False,
        pii_redacted_count=pii_hits,
        scrubbed_query=clean_q,
        retrieved_chunks=len(matched),
        topic=topic,
        mode=mode_label,
        disclaimer=_DISCLAIMER_BY_LANG.get(lcode, _DISCLAIMER_BY_LANG["ru"]),
        suggested_step=suggested,
        step_auto_added=bool(explicit_add and suggested is not None),
    )


async def translate_photo_bytes(image_bytes: bytes, target_lang: str = "ru") -> str:
    """
    Перевод вывесок, указателей и объявлений строго в оперативной памяти (0 байт на диске).
    Поддерживает бесплатные мультимодальные модели (Groq Llama 4 Scout, Google Gemini Flash, OpenRouter, Ollama).
    """
    client = _llm_client()
    if client is None:
        return (
            "Модуль распознавания вывесок работает в режиме RAM-only, но сейчас не подключён API-ключ ИИ. "
            "Откройте кабинет /admin (или файл .env) и укажите бесплатный ключ Groq / Google AI Studio."
        )

    b64 = base64.b64encode(image_bytes).decode("ascii")
    target_lang_desc = _LANG_NAMES.get(target_lang, target_lang)
    prompt = (
        f"На фото городская вывеска, дорожный указатель, расписание или объявление. "
        f"Переведи текст на {target_lang_desc} и в 1–2 коротких предложениях поясни практический смысл для иностранного студента или туриста. "
        "Если на фото личный документ (паспорт, банковская карта) — НЕ переписывай номера и вежливо напомни не фотографировать личные документы."
    )
    vision_model = settings.llm_vision_model or settings.llm_model
    try:
        resp = await client.chat.completions.create(
            model=vision_model,
            temperature=0.1,
            max_tokens=900,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                }
            ],
        )
        raw = resp.choices[0].message.content or "Не удалось распознать текст на изображении."
        return re.sub(r"<think>.*?</think>", "", raw, flags=re.S | re.I).strip()
    except Exception as exc:
        logger.warning("Ошибка Vision API (%s): %s", vision_model, exc)
        return (
            f"Текущая Vision-модель ({vision_model}) не смогла обработать изображение. "
            "Для бесплатного перевода фото укажите в /admin модель qwen/qwen3.8-27b (Groq) или gemini-2.5-flash (Gemini)."
        )


async def _discover_active_chat_model(client: AsyncOpenAI) -> str | None:
    """Если указанная модель устарела (404), запрашивает список доступных моделей у провайдера и выбирает лучшую."""
    try:
        models_page = await client.models.list()
        ids = [m.id for m in models_page.data if getattr(m, "id", "")]
        skip_words = ("whisper", "tts", "guard", "safeguard", "embed", "moderation", "orpheus")
        chat_ids = [m for m in ids if not any(sw in m.lower() for sw in skip_words)]
        for preferred in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "gemini-2.5-flash", "openrouter/free"):
            if preferred in chat_ids:
                return preferred
        for kw in ("gpt-oss", "qwen3", "gemini", "llama", "deepseek"):
            for m in chat_ids:
                if kw in m.lower():
                    return m
        return chat_ids[0] if chat_ids else None
    except Exception:
        return None


async def test_llm_connection() -> tuple[bool, str]:
    """Проверяет работоспособность настроенного API-ключа и при 404 автоматически подбирает актуальную модель."""
    client = _llm_client()
    if client is None:
        return True, "Внешний API-ключ не задан — активен автономный гибридный BM25 RAG по локальной базе"
    try:
        resp = await client.chat.completions.create(
            model=settings.llm_model,
            temperature=0.0,
            max_tokens=256,
            messages=[{"role": "user", "content": "Ответь одним словом: ОК"}],
        )
        reply = re.sub(r"<think>.*?</think>", "", resp.choices[0].message.content or "", flags=re.S).strip()
        return True, f"Соединение успешно ({settings.llm_model}): {reply[:40] or 'ОК'}"
    except Exception as exc:
        if "404" in str(exc) or "model_not_found" in str(exc):
            alt = await _discover_active_chat_model(client)
            if alt:
                persist_llm_config(settings.llm_base_url, None, alt, settings.llm_vision_model)
                try:
                    resp2 = await client.chat.completions.create(
                        model=alt,
                        temperature=0.0,
                        max_tokens=256,
                        messages=[{"role": "user", "content": "Ответь одним словом: ОК"}],
                    )
                    reply2 = re.sub(r"<think>.*?</think>", "", resp2.choices[0].message.content or "", flags=re.S).strip()
                    return True, f"Автоматически выбрана актуальная модель {alt} — соединение успешно ({reply2[:30] or 'ОК'})"
                except Exception as exc2:
                    return False, f"Ошибка подключения ({alt}): {exc2}"
        return False, f"Ошибка подключения к {settings.llm_base_url} ({settings.llm_model}): {exc}"
