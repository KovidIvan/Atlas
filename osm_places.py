from __future__ import annotations

import logging
import math
import re
import time
from urllib.parse import quote_plus

import httpx
from pydantic import BaseModel

import i18n_content
from loader import registry

logger = logging.getLogger("atlas.osm")

_OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
_USER_AGENT = "AtlasAdaptationPlatform/1.2 (+https://atlas-vsu.duckdns.org)"
_CACHE_TTL_SECONDS = 1800.0  # 30 минут кэша в оперативной памяти


class LivePlace(BaseModel):
    name: str
    address: str = ""
    hours: str = ""
    cuisine: str = ""
    lat: float
    lon: float
    distance_km: float
    maps_url: str


class LivePoiResult(BaseModel):
    intent_key: str
    city_name: str
    alcohol_query: bool = False
    places: list[LivePlace] = []
    search_maps_url: str = ""


# (pattern, center_lat, center_lon, dlat, dlon, names_by_lang)
_KNOWN_CITIES: list[tuple[re.Pattern[str], float, float, float, float, dict[str, str]]] = [
    (
        re.compile(r"(?:витебск\w*|віцебск\w*|vitebsk|vitsyebsk|维捷布斯克)", re.I),
        55.1927,
        30.2063,
        0.036,
        0.052,
        {"ru": "Витебск", "by": "Віцебск", "en": "Vitebsk", "uz": "Vitebsk", "zh": "维捷布斯克"},
    ),
    (
        re.compile(r"(?:минск\w*|мінск\w*|minsk|明斯克)", re.I),
        53.8980,
        27.5550,
        0.045,
        0.068,
        {"ru": "Минск", "by": "Мінск", "en": "Minsk", "uz": "Minsk", "zh": "明斯克"},
    ),
    (
        re.compile(r"(?:брест\w*|брэст\w*|brest|布列斯特)", re.I),
        52.0938,
        23.6851,
        0.038,
        0.055,
        {"ru": "Брест", "by": "Брэст", "en": "Brest", "uz": "Brest", "zh": "布列斯特"},
    ),
    (
        re.compile(r"(?:гродн[оа]\w*|grodno|hrodna|格罗德诺)", re.I),
        53.6778,
        23.8295,
        0.038,
        0.055,
        {"ru": "Гродно", "by": "Гродна", "en": "Grodno", "uz": "Grodno", "zh": "格罗德诺"},
    ),
    (
        re.compile(r"(?:гомел[ьяюе]\w*|gomel|homiel|戈梅利)", re.I),
        52.4242,
        31.0143,
        0.040,
        0.058,
        {"ru": "Гомель", "by": "Гомель", "en": "Gomel", "uz": "Gomel", "zh": "戈梅利"},
    ),
    (
        re.compile(r"(?:могил[её]в\w*|магілё[ўв]\w*|mogilev|mahilyow|莫吉廖夫)", re.I),
        53.8981,
        30.3325,
        0.038,
        0.055,
        {"ru": "Могилёв", "by": "Магілёў", "en": "Mogilev", "uz": "Mogilyov", "zh": "莫吉廖夫"},
    ),
    (
        re.compile(r"(?:ташкент\w*|toshkent\w*|tashkent|塔什干)", re.I),
        41.3111,
        69.2797,
        0.048,
        0.068,
        {"ru": "Ташкент", "by": "Ташкент", "en": "Tashkent", "uz": "Toshkent", "zh": "塔什干"},
    ),
    (
        re.compile(r"(?:самарканд\w*|samarqand\w*|samarkand|撒马尔罕)", re.I),
        39.6542,
        66.9597,
        0.038,
        0.055,
        {"ru": "Самарканд", "by": "Самарканд", "en": "Samarkand", "uz": "Samarqand", "zh": "撒马尔罕"},
    ),
]

# (intent_key, regex, osm_tag_pairs, alcohol_flag, gmaps_keyword_by_lang)
_POI_INTENTS: list[tuple[str, re.Pattern[str], list[tuple[str, str]], bool, dict[str, str]]] = [
    (
        "drinks",
        re.compile(
            r"(?:выпит\w*|выпіц\w*|бар\b|бары\b|баре\b|баров\b|паб\b|пабы\b|пив[оае]\b|пивн\w*|піва\b|"
            r"коктейл\w*|рюмочн\w*|вино\b|винн\w*|кальян\w*|ночн\w+\s+клуб\w*|клуб\b|клубы\b|"
            r"\bbar\b|\bbars\b|\bpub\b|\bpubs\b|\bbeer\b|\bdrinks?\b|cocktail\w*|nightlife|nightclub\w*|"
            r"pivo|ichish|酒吧|喝酒|啤酒|夜店)",
            re.I,
        ),
        [("amenity", "bar"), ("amenity", "pub"), ("amenity", "biergarten")],
        True,
        {"ru": "бары и пабы", "by": "бары і пабы", "en": "bars and pubs", "uz": "barlar", "zh": "bars"},
    ),
    (
        "halal",
        re.compile(r"(?:халял\w*|halal|halol|清真)", re.I),
        [("diet:halal", "yes"), ("amenity", "restaurant"), ("amenity", "fast_food")],
        False,
        {"ru": "халяль кафе", "by": "халяль кафэ", "en": "halal restaurants", "uz": "halol oshxona", "zh": "halal food"},
    ),
    (
        "coffee",
        re.compile(
            r"(?:кофе\b|кофейн\w*|капучино|латте|эспрессо|кава\b|кавярн\w*|пекарн\w*|кондитерск\w*|"
            r"десерт\w*|круассан\w*|завтрак\w*|позавтракат\w*|чай\b|чайн\w*|"
            r"coffee|cafe\b|cafes\b|bakery|dessert\w*|breakfast|pastry|"
            r"qahva\w*|shirinlik|nonushta|咖啡|甜品|面包店|早餐)",
            re.I,
        ),
        [("amenity", "cafe"), ("shop", "bakery"), ("shop", "pastry")],
        False,
        {"ru": "кофейни и кафе", "by": "кавярні і кафэ", "en": "coffee shops", "uz": "qahvaxonalar", "zh": "coffee shops"},
    ),
    (
        "food",
        re.compile(
            r"(?:поесть|покушат\w*|пообедат\w*|поужинат\w*|перекусит\w*|паесці|еда\b|кухн\w*|"
            r"ресторан\w*|рэстаран\w*|кафе\b|кафэ\b|столов\w*|сталов\w*|бистро|"
            r"пицц\w*|суши|роллы|бургер\w*|шаурм\w*|фастфуд|драник\w*|"
            r"restaurant\w*|\beat\b|dining|dinner|lunch|\bfood\b|pizza|sushi|burger\w*|fast\s*food|"
            r"ovqat\w*|oshxona|restoran\w*|tushlik|kechki\s+ovqat|餐厅|吃饭|美食|午餐|晚餐)",
            re.I,
        ),
        [("amenity", "restaurant"), ("amenity", "cafe"), ("amenity", "fast_food")],
        False,
        {"ru": "кафе и рестораны", "by": "кафэ і рэстараны", "en": "restaurants and cafes", "uz": "restoran va kafelar", "zh": "restaurants"},
    ),
    (
        "culture",
        re.compile(
            r"(?:музе[йяеи]\w*|выставк\w*|галере\w*|театр\w*|тэатр\w*|филармон\w*|"
            r"достопримечательн\w*|экскурс\w*|что\s+посмотрет\w*|што\s+паглядзец\w*|памятник\w*|"
            r"museum\w*|galler\w*|theat(?:er|re)\w*|sightseeing|attraction\w*|landmark\w*|"
            r"muzey\w*|teatr\w*|diqqatga\s+sazovor|博物馆|美术馆|剧院|景点)",
            re.I,
        ),
        [("tourism", "museum"), ("tourism", "gallery"), ("amenity", "theatre"), ("tourism", "attraction")],
        False,
        {"ru": "музеи и достопримечательности", "by": "музеі і славутасці", "en": "museums and sights", "uz": "muzeylar", "zh": "museums"},
    ),
    (
        "parks",
        re.compile(
            r"(?:парк\w*|сквер\w*|набережн\w*|погулят\w*|гулят\w*|прогулк\w*|прогулят\w*|пагуляц\w*|шпацыр\w*|"
            r"\bpark\b|\bparks\b|garden\w*|\bwalk\b|stroll|riverfront|"
            r"sayr|bog['‘’`]|xiyobon|公园|散步)",
            re.I,
        ),
        [("leisure", "park"), ("leisure", "garden")],
        False,
        {"ru": "парки и скверы", "by": "паркі і скверы", "en": "parks", "uz": "bog‘lar", "zh": "parks"},
    ),
    (
        "sport",
        re.compile(
            r"(?:спортзал\w*|тренажер\w*|тренажёр\w*|фитнес\w*|бассейн\w*|каток|стадион\w*|спартзал\w*|басейн\w*|"
            r"\bgym\b|fitness|swimming\s*pool|ice\s*rink|"
            r"sportzal\w*|basseyn|健身房|游泳馆)",
            re.I,
        ),
        [("leisure", "fitness_centre"), ("leisure", "sports_centre"), ("leisure", "swimming_pool")],
        False,
        {"ru": "фитнес и бассейны", "by": "фітнес і басейны", "en": "gyms and pools", "uz": "sport zallari", "zh": "gyms"},
    ),
    (
        "shopping",
        re.compile(
            r"(?:\bтц\b|\bтрц\b|\bтрк\b|торгов\w+\s+центр\w*|гандлёв\w+|шопинг\w*|шоппинг\w*|"
            r"супермаркет\w*|гипермаркет\w*|сувенир\w*|магазин\w+\s+одежд\w*|купить\s+продукт\w*|"
            r"\bmall\b|shopping|supermarket\w*|souvenir\w*|grocery|"
            r"savdo\s+markazi|supermarket|bozor|商场|购物中心|超市|纪念品)",
            re.I,
        ),
        [("shop", "mall"), ("shop", "department_store"), ("shop", "supermarket"), ("shop", "gift")],
        False,
        {"ru": "торговые центры", "by": "гандлёвыя цэнтры", "en": "shopping malls", "uz": "savdo markazlari", "zh": "shopping malls"},
    ),
    (
        "services_daily",
        re.compile(
            r"(?:парикмахер\w*|барбер\w*|пострич\w*|стрижк\w*|прачечн\w*|химчистк\w*|книжн\w+|цвет[ыо]\w*|"
            r"barber\w*|haircut|hairdresser|laundry|dry\s*clean\w*|bookstore|florist|"
            r"sartarosh\w*|kir\s+yuvish|理发|洗衣店|书店|花店)",
            re.I,
        ),
        [("shop", "hairdresser"), ("shop", "laundry"), ("shop", "dry_cleaning"), ("shop", "books"), ("shop", "florist")],
        False,
        {"ru": "бытовые услуги", "by": "бытавыя паслугі", "en": "local services", "uz": "maishiy xizmatlar", "zh": "local services"},
    ),
    (
        "leisure",
        re.compile(
            r"(?:развлеч\w*|развлечен\w*|куда\s+сходит\w*|куды\s+схадзіц\w*|отдохнут\w*|адпачыц\w*|отдых\w*|досуг\w*|"
            r"скучно|вечер\w*|выходн\w*|кино\b|кинотеатр\w*|боулинг\w*|бильярд\w*|караоке|квест\w*|"
            r"\bfun\b|entertainment|leisure|hangout|things\s+to\s+do|cinema\w*|movie\w*|bowling|weekend|"
            r"dam\s+olish|ko['‘’`]?ngilochar|qayerga\s+borish|kino|娱乐|好玩|去哪玩|电影|保龄球|周末)",
            re.I,
        ),
        [("amenity", "cinema"), ("amenity", "theatre"), ("tourism", "museum")],
        False,
        {"ru": "развлечения и куда сходить", "by": "куды схадзіць", "en": "things to do", "uz": "dam olish joylari", "zh": "things to do"},
    ),
]

_GENERIC_SKIP_NAMES = {
    "бар", "кафе", "кафэ", "ресторан", "рэстаран", "столовая", "сталовая", "кофейня", "кавярня",
    "кафетерий", "буфет", "паб", "пиццерия", "шаурма", "мини-кафе", "летнее кафе", "закусочная",
    "магазин", "крама", "супермаркет", "парикмахерская", "аптека", "кинотеатр", "парк", "сквер",
    "bar", "cafe", "restaurant", "pub", "shop", "park",
}

_EXCLUDED_NAME_SUBSTRINGS = (
    "веста №", "веста n", "евроопт", "копеечка", "доброном", "хит!", "три цены",
    "мега шанс", "мега шанец", "вегас", "вулкан", "макслайн", "maxline", "фонбет", "fonbet", "betera",
    "букмекер", "игорн", "казино", "ломбард",
)

_MEM_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def resolve_city_context(
    query: str,
    destination: str | None,
    university_id: str | None,
    lang: str = "ru",
) -> tuple[str, str, float, float, float, float]:
    """
    Определяет город и bounding-box для живого поиска:
    1) если пользователь прямо назвал город в вопросе («в Витебске», «in Minsk») — берём его;
    2) иначе берём город выбранного университета;
    3) иначе берём столицу выбранной страны (Минск / Ташкент).
    Возвращает: (city_key_ru, localized_city_name, lat, lon, dlat, dlon).
    """
    lcode = i18n_content.norm_lang(lang)
    for pat, lat, lon, dlat, dlon, names in _KNOWN_CITIES:
        if pat.search(query):
            return names["ru"], names.get(lcode, names["ru"]), lat, lon, dlat, dlon

    uni = registry.universities.get(university_id or "") if university_id else None
    if uni:
        for pat, lat, lon, dlat, dlon, names in _KNOWN_CITIES:
            if pat.search(uni.city):
                return names["ru"], names.get(lcode, names["ru"]), lat, lon, dlat, dlon
        clat, clon = (uni.center[0], uni.center[1]) if len(uni.center) >= 2 else (55.1927, 30.2063)
        utr = i18n_content.get_university_tr(uni.id, lcode)
        loc_city = utr.get("city") or uni.city
        return uni.city, loc_city, clat, clon, 0.038, 0.055

    dest = (destination or "BY").upper()
    if dest == "UZ":
        _, lat, lon, dlat, dlon, names = _KNOWN_CITIES[6]  # Ташкент
        return names["ru"], names.get(lcode, names["ru"]), lat, lon, dlat, dlon

    _, lat, lon, dlat, dlon, names = _KNOWN_CITIES[1]  # Минск
    return names["ru"], names.get(lcode, names["ru"]), lat, lon, dlat, dlon


def detect_live_poi_intent(query: str) -> tuple[str, list[tuple[str, str]], bool, dict[str, str]] | None:
    for key, pat, pairs, alcohol_flag, kw_map in _POI_INTENTS:
        if pat.search(query):
            return key, pairs, alcohol_flag, kw_map
    return None


async def _fetch_overpass_elements(bbox: str, tag_pairs: list[tuple[str, str]]) -> list[dict]:
    clauses = [f'node["{k}"="{v}"]({bbox});way["{k}"="{v}"]({bbox});' for k, v in tag_pairs]
    overpass_ql = f'[out:json][timeout:8];({"".join(clauses)});out center;'
    headers = {"User-Agent": _USER_AGENT}

    async with httpx.AsyncClient(timeout=8.5, headers=headers) as client:
        for endpoint in _OVERPASS_ENDPOINTS:
            try:
                resp = await client.post(endpoint, data={"data": overpass_ql})
                if resp.status_code == 200 and resp.text.lstrip().startswith("{"):
                    data = resp.json()
                    elems = data.get("elements")
                    if isinstance(elems, list):
                        return elems
            except Exception as exc:
                logger.warning("Overpass mirror %s недоступен: %s", endpoint, exc)
    return []


async def _fetch_nominatim_fallback(
    city_ru: str,
    kw_ru: str,
    clat: float,
    clon: float,
    dlat: float,
    dlon: float,
) -> list[dict]:
    """Резервный поиск через Nominatim OpenStreetMap, если Overpass перегружен или вернул пустой ответ."""
    viewbox = f"{clon - dlon:.4f},{clat + dlat:.4f},{clon + dlon:.4f},{clat - dlat:.4f}"
    # Для слишком широких фраз используем точный короткий запрос
    short_kw = kw_ru.split(" и ")[0].strip()
    search_queries = [f"{short_kw} {city_ru}"]
    if short_kw.lower() in ("развлечения", "парки", "бытовые услуги"):
        search_queries = [f"музей {city_ru}", f"парк {city_ru}"] if short_kw.lower() != "бытовые услуги" else [f"парикмахерская {city_ru}"]

    headers = {"User-Agent": _USER_AGENT}
    out_elements: list[dict] = []
    async with httpx.AsyncClient(timeout=7.0, headers=headers) as client:
        for q_text in search_queries:
            try:
                resp = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={
                        "q": q_text,
                        "format": "jsonv2",
                        "addressdetails": 1,
                        "extratags": 1,
                        "bounded": 1,
                        "viewbox": viewbox,
                        "limit": 10,
                    },
                )
                if resp.status_code != 200:
                    continue
                items = resp.json()
                if not isinstance(items, list):
                    continue
                for item in items:
                    try:
                        lat = float(item["lat"])
                        lon = float(item["lon"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    addr_obj = item.get("address") or {}
                    extra = item.get("extratags") or {}
                    name = (item.get("name") or "").strip()
                    if not name:
                        continue
                    tags: dict[str, str] = {"name": name}
                    street = addr_obj.get("road") or addr_obj.get("pedestrian") or ""
                    if street:
                        tags["addr:street"] = street
                    house = addr_obj.get("house_number") or ""
                    if house:
                        tags["addr:housenumber"] = str(house)
                    if extra.get("opening_hours"):
                        tags["opening_hours"] = str(extra["opening_hours"])
                    if extra.get("cuisine"):
                        tags["cuisine"] = str(extra["cuisine"])
                    if extra.get("diet:halal"):
                        tags["diet:halal"] = str(extra["diet:halal"])
                    if item.get("type"):
                        tags["amenity"] = str(item["type"])
                    out_elements.append({"lat": lat, "lon": lon, "tags": tags})
            except Exception as exc:
                logger.warning("Nominatim fallback (%s) недоступен: %s", q_text, exc)
    return out_elements


def _pick_place_name(tags: dict, lang: str) -> str:
    lcode = i18n_content.norm_lang(lang)
    if lcode in ("en", "zh") and tags.get("name:en"):
        return str(tags["name:en"]).strip()
    if lcode == "by" and tags.get("name:be"):
        return str(tags["name:be"]).strip()
    return str(tags.get("name:ru") or tags.get("name") or "").strip()


def _humanize_osm_hours(raw: str, lang: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    lcode = i18n_content.norm_lang(lang)
    if s == "24/7":
        return {"ru": "Круглосуточно", "by": "Кругласутачна", "en": "24/7", "uz": "24/7", "zh": "24小时营业"}.get(lcode, "24/7")
    day_maps = {
        "ru": [("Mo", "Пн"), ("Tu", "Вт"), ("We", "Ср"), ("Th", "Чт"), ("Fr", "Пт"), ("Sa", "Сб"), ("Su", "Вс"), ("off", "вых.")],
        "by": [("Mo", "Пн"), ("Tu", "Аў"), ("We", "Ср"), ("Th", "Чц"), ("Fr", "Пт"), ("Sa", "Сб"), ("Su", "Нд"), ("off", "вых.")],
        "en": [("Mo", "Mon"), ("Tu", "Tue"), ("We", "Wed"), ("Th", "Thu"), ("Fr", "Fri"), ("Sa", "Sat"), ("Su", "Sun")],
        "uz": [("Mo", "Du"), ("Tu", "Se"), ("We", "Ch"), ("Th", "Pa"), ("Fr", "Ju"), ("Sa", "Sh"), ("Su", "Ya"), ("off", "dam")],
        "zh": [("Mo", "周一"), ("Tu", "周二"), ("We", "周三"), ("Th", "周四"), ("Fr", "周五"), ("Sa", "周六"), ("Su", "周日"), ("off", "休息")],
    }
    for src, dst in day_maps.get(lcode, day_maps["ru"]):
        s = re.sub(rf"\b{src}\b", dst, s)
    return i18n_content.localize_hours(s.replace("-", "–"), lcode)


def _format_osm_address(tags: dict, lang: str) -> str:
    lcode = i18n_content.norm_lang(lang)
    street = (
        (tags.get("addr:street:en") if lcode in ("en", "zh") else None)
        or (tags.get("addr:street:be") if lcode == "by" else None)
        or tags.get("addr:street:ru")
        or tags.get("addr:street")
        or ""
    ).strip()
    house = str(tags.get("addr:housenumber") or "").strip()
    if street and house:
        return f"{street}, {house}"
    return street or ""


async def search_osm_places(
    query: str,
    destination: str | None = None,
    university_id: str | None = None,
    lang: str = "ru",
    limit: int = 7,
) -> LivePoiResult | None:
    """
    Выполняет живой бесплатный поиск реальных заведений и мест города в OpenStreetMap (Overpass API)
    с 30-минутным кэшированием и фильтрацией случайного шума.
    """
    detected = detect_live_poi_intent(query)
    if detected is None:
        return None

    intent_key, tag_pairs, alcohol_flag, kw_map = detected
    lcode = i18n_content.norm_lang(lang)
    city_ru, city_loc, clat, clon, dlat, dlon = resolve_city_context(query, destination, university_id, lang=lcode)

    kw = kw_map.get(lcode) or kw_map["ru"]
    search_city = city_loc if lcode in ("ru", "by", "en") else city_ru
    gmaps_search_url = f"https://www.google.com/maps/search/?api=1&query={quote_plus(f'{kw} {search_city}')}"

    cache_key = (city_ru.lower(), intent_key)
    now = time.monotonic()
    cached = _MEM_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
        elements = cached[1]
    else:
        bbox = f"{clat - dlat:.4f},{clon - dlon:.4f},{clat + dlat:.4f},{clon + dlon:.4f}"
        elements = await _fetch_overpass_elements(bbox, tag_pairs)
        if not elements:
            elements = await _fetch_nominatim_fallback(city_ru, kw_map["ru"], clat, clon, dlat, dlon)
        if elements:
            _MEM_CACHE[cache_key] = (now, elements)

    seen_names: set[str] = set()
    scored_places: list[tuple[float, LivePlace]] = []

    for el in elements:
        tags = el.get("tags") or {}
        if tags.get("gambling") or tags.get("amenity") == "casino":
            continue

        raw_name = _pick_place_name(tags, lcode).strip(" «»\"'")
        if len(raw_name) < 3:
            continue
        low_name = raw_name.lower()
        if low_name in _GENERIC_SKIP_NAMES:
            continue
        if any(bad in low_name for bad in _EXCLUDED_NAME_SUBSTRINGS):
            continue
        if low_name in seen_names:
            continue

        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue

        cuisine = str(tags.get("cuisine") or "").replace(";", ", ").replace("_", " ").strip()
        if intent_key == "halal":
            is_halal_tagged = str(tags.get("diet:halal") or "").lower() in ("yes", "only")
            is_eastern = any(
                c in f"{low_name} {cuisine.lower()}"
                for c in ("halal", "халял", "восточ", "узбек", "турец", "kebab", "turkish", "uzbek", "arab", "plov", "чайхан")
            )
            if not (is_halal_tagged or is_eastern):
                continue

        seen_names.add(low_name)
        addr = _format_osm_address(tags, lcode)
        raw_hours = str(tags.get("opening_hours") or "").strip()
        hours = _humanize_osm_hours(raw_hours, lcode) if raw_hours else ""
        dist_km = round(_haversine_km(clat, clon, float(lat), float(lon)), 2)

        # Приоритет точкам с заполненным адресом, часами работы и ближе к центру города / кампусу
        score = (
            (3.2 if addr else 0.0)
            + (2.0 if hours else 0.0)
            + (0.8 if cuisine else 0.0)
            + (2.5 if str(tags.get("diet:halal") or "").lower() in ("yes", "only") else 0.0)
            - dist_km * 0.55
        )
        maps_url = f"https://www.google.com/maps/search/?api=1&query={float(lat):.5f},{float(lon):.5f}"
        scored_places.append(
            (
                score,
                LivePlace(
                    name=raw_name,
                    address=addr,
                    hours=hours[:90],
                    cuisine=cuisine[:60],
                    lat=round(float(lat), 5),
                    lon=round(float(lon), 5),
                    distance_km=dist_km,
                    maps_url=maps_url,
                ),
            )
        )

    scored_places.sort(key=lambda item: item[0], reverse=True)
    top_places = [item[1] for item in scored_places[:limit]]

    return LivePoiResult(
        intent_key=intent_key,
        city_name=city_loc,
        alcohol_query=alcohol_flag,
        places=top_places,
        search_maps_url=gmaps_search_url,
    )
