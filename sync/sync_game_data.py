#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
سحب المعدات والأركانا والتعويذات إلى Supabase — نفس فكرة سحب الأبطال
(`sync_hok_to_supabase.py`)، بس للمصادر اللي بتغطي التلات فئات دي.

المشكلة اللي بيحلها: جداول `equipment` و `talents` (الأركانا) و `spells`
بتتقرا من التطبيق بشكل ديناميكي (loadVersionedDataset)، لكن مفيش حاجة بتكتب
فيها. أي معدة جديدة في اللعبة كانت محتاجة إدخال يدوي، والأسماء القديمة كانت
بتفضل زي ما هي بعد ما اللعبة تغيّرها.

المصادر (كلها اتأكدت حيّة وقت الكتابة، والتفاصيل في `sync/README.md`):

  المعدات    https://hokmeta.com/api/items.json      (JSON عالمي، أسماء إنجليزي،
                                                      أيقونات من CDN كامب الرسمي)
  الأركانا   https://hokmeta.com/arcana/             (30 أركانا لفل 5، أسماء
                                                      إنجليزي، أيقونات Symbol من
                                                      res.sgameglobal.com)
  التعويذات  https://hub-game.com/hok/en/spells      (11 تعويذة، أسماء إنجليزي)

قوائم المراقبة الرسمية (pvp.qq.com — بيانات السيرفر الرسمي) بتتقري كمان، بس
**للكشف فقط**: أي id جديد فيها ولسه مش في المصدر العالمي بيتسجل في
`sync_runs.details` كـ pending، ومابيتكتبش في أي عمود بيظهر للمستخدم — عشان
مايبقاش فيه أسماء صيني في تطبيق عربي.

قواعد الكتابة (مهمة):
  - upsert بـ `source_id` (id اللعبة الرقمي، ثابت عبر إعادة التسمية).
  - الأعمدة التحريرية (الاسم العربي، القصة، النصايح، مين بيقابل مين،
    is_visible، recipe...) مابتتلمسش أبدًا. السحب بيملا اللي فاضي بس.
  - إعادة التشغيل = صفر كتابة: لو بصمة المصدر (`source_hash`) مطابقة،
    الصف بيتخطى من غير أي UPDATE، فـ updated_at مابيتحركش والبصمة اللي
    التطبيق بيقراها مابتتغيرش.
  - مفيش DELETE نهائيًا. الصف اللي اختفى من المصدر بيتسجل، ولو غاب في
    تشغيلين ورا بعض بيتخفت (`is_visible=false`) — إخفاء مش حذف، وبيرجع
    بقلب العلم بإيد. اللي اتخفت كده مابيتلمسش تاني، فالإظهار اليدوي بيفضل.
  - الترجمة الناقصة مش إخفاء دائم: الصف بيتحاول يترجم طول ساعة السماح
    (`TRANSLATION_GRACE_MINUTES`)، ولو فشلت كل المحاولات بيظهر بنصه الإنجليزي
    ويدخل قايمة «ظاهر من غير ترجمة» عشان حد يترجمه بنفسه. الإخفاء
    بيتسجل سببه في `hidden_reason`، والسوّيبر بيفكّ `translation` بس.

الاستخدام:
    python sync/sync_game_data.py            # سحب فعلي
    python sync/sync_game_data.py --check    # فحص بس + تسجيل في sync_runs
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html as html_module
import json
import os
import re
import sys
import traceback
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from translate import Translator, set_in, source_hash, walk_missing, western_digits

from supabase import create_client
import hero_matchups

UA = "HokHub-Sync/1.0 (+https://github.com/Tarek-Hegazy/hok-hub-app)"
TIMEOUT = 60
RETRIES = 3

# ساعة السماح: صف ترجمته ناقصة بيفضل مستخبي من أول ما اتسحب لحد المدة دي،
# وبيتحاول يترجم طولها (كل 10 دقايق). لو الترجمة فشلت كلها، الصف بيظهر بنصه
# الإنجليزي ويدخل قايمة «ظاهر من غير ترجمة» عشان حد يترجمه بنفسه.
TRANSLATION_GRACE_MINUTES = 60

ITEMS_URL = "https://hokmeta.com/api/items.json"
ARCANA_URL = "https://hokmeta.com/arcana/"
SPELLS_URL = "https://hub-game.com/hok/en/spells"

# قوائم المراقبة الرسمية — كشف بس (مصدر السيرفر الرسمي، أسماء صيني)
# سياسة المصادر (قاعدة ثابتة):
#   - البيانات (اسم/وصف/إحصاء/باسيف) من سيرفرات عالمية بس: hokmeta (معدات وأركانا)،
#     hub-game (تعويذات)، وCamp (أبطال).
#   - الكتالوج الصيني (pvp.qq.com) **للكشف بس**: بيتقرا منه ids عشان نعرف إن الصف
#     لسه موجود في اللعبة. ممنوع أي نص أو رقم ييجي من هنا — السيرفر الصيني بيسبق
#     الإصدار العالمي، فأي id موجود فيه ولسه مش في مصدر عالمي بيفضل «معلّق» بلا صف.
#   - أي كود بياخد نص من الكتالوج الصيني = باج.
HERO_MATCHUP_URL = "https://hokmeta.com/api/heroes.json"
WATCH_ITEMS_URL = "https://pvp.qq.com/web201605/js/item.json"
WATCH_ARCANA_URL = "https://pvp.qq.com/web201605/js/ming.json"
WATCH_SPELLS_URL = "https://pvp.qq.com/web201605/js/summoner.json"

# الأيقونات: نفس الـCDN الرسمي اللي الأبطال بيجيبوا منه صورهم.
ITEM_ICON = "https://camp.honorofkings.com/social/game/BattleEquip/{}.png"
ARCANA_ICON = "https://res.sgameglobal.com/social/game/Symbol/{}.png"
# مفيش CDN رسمي لأيقونات التعويذات (اتجربت مسارات sgameglobal و camp ورجّعت 404).
SPELL_ICON = "https://hub-game.com/hok/images/summoners/{}.webp"

# hub-game: نفس الموقع اللي بياخد منه التعويذات. صفحة المحاكي بتعرض كل المعدات
# (115) بالاسم والسعر وسطر السمات في صفحة واحدة — بتتقري **للكمال والتحقق بس**:
# اللي ناقص في المصدر الأول بيتضاف منها، واللي المصدرين مختلفين فيه بيفضل رأي
# المصدر الأول ويتسجل الخلاف للمراجعة.
HUBGAME_ITEMS_URL = "https://hub-game.com/hok/en/items/simulator"

# أسماء السمات الموحّدة: المصدر بيكتب اختصارات (PATK/HP/CDR) والقاعدة والتطبيق
# بالأسماء الكاملة. أي اختصار جديد لازم يتضاف هنا، واللي مش هنا بيتسجل في
# details.unknownStatLabels ويدخل باسمه الخام بدل ما يتخمّن.
CANONICAL_STATS = {
    "HP": "Max Health",
    "Max HP": "Max Health",
    "MP": "Max Mana",
    "Max MP": "Max Mana",
    "PATK": "Physical Attack",
    "MATK": "Magical Attack",
    "PDEF": "Physical Defense",
    "MDEF": "Magical Defense",
    "ASPD": "Attack Speed",
    "MSPD": "Movement Speed",
    "CDR": "Cooldown Reduction",
    "Crit Rate": "Critical Rate",
    "Critical Rate": "Critical Rate",
    "Physical Lifesteal": "Physical Lifesteal",
    "Magical Lifesteal": "Magical Lifesteal",
    "Lifesteal": "Lifesteal",
    "Resistance": "Resistance",
    "Mana Regeneration": "Mana Regeneration",
    "Health Regen": "Health Regen",
    "Physical Attack": "Physical Attack",
    "Magical Attack": "Magical Attack",
    "Physical Defense": "Physical Defense",
    "Magical Defense": "Magical Defense",
    "Attack Speed": "Attack Speed",
    "Movement Speed": "Movement Speed",
    "Cooldown Reduction": "Cooldown Reduction",
}

# بصمة السمات بالصيني — بتُستخدم لمطابقة id المعدة في الكتالوج الرسمي
# (ids بس، من غير أي نص أو رقم بيتكتب في القاعدة).
CN_STAT_TOKENS = {
    "Physical Attack": ("物理攻击", "物理"),
    "Magical Attack": ("法术攻击", "法术"),
    "Max Health": ("最大生命", "生命值"),
    "Max Mana": ("最大法力", "法力"),
    "Physical Defense": ("物理防御",),
    "Magical Defense": ("法术防御",),
    "Attack Speed": ("攻击速度",),
    "Movement Speed": ("移速", "移动速度"),
    "Cooldown Reduction": ("冷却缩减", "减冷却"),
    "Critical Rate": ("暴击率",),
    "Physical Lifesteal": ("物理吸血",),
    "Magical Lifesteal": ("法术吸血",),
}

# الاسم العربي لكل سمة موحّدة. بيتكتب مع كل سمة في القاعدة، عشان الصف يبقى
# مقروء من غير كود، وعشان كل الشاشات تجمّع بنفس المفتاح: سمة واحدة = مفتاح واحد.
CANONICAL_STATS_AR = {
    "Max Health": "الصحة القصوى",
    "Max Mana": "المانا القصوى",
    "Physical Attack": "هجوم جسدي",
    "Magical Attack": "هجوم سحري",
    "Physical Defense": "دفاع جسدي",
    "Magical Defense": "دفاع سحري",
    "Attack Speed": "سرعة الهجوم",
    "Movement Speed": "سرعة الحركة",
    "Cooldown Reduction": "تقليل وقت التهدئة",
    "Critical Rate": "معدل الضربة الحرجة",
    "Physical Lifesteal": "سرقة الحياة الجسدية",
    "Magical Lifesteal": "سرقة الحياة السحرية",
    "Lifesteal": "سرقة الحياة",
    "Resistance": "مقاومة",
    "Mana Regeneration": "استعادة المانا",
    "Health Regen": "استعادة الصحة",
}

# مصادر رجعت شكل مش متوقع — بتتسجل هنا والتشغيل بيفشل في الآخر، عشان مصدر
# بيتغيّر شكله ما يعديش بصمت وهو بيكتب صفر صفوف.
SOURCE_FAILURES: List[str] = []

HERO_ALIASES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hero_aliases.json")

# نوع المعدة في المصدر ← فئة التطبيق. القيم دي بتتعلم من الصفوف المطابقة
# الموجودة أصلًا في القاعدة (أغلبية)، والدول دي احتياطي لو مفيش صفوف كفاية.
TYPE_CATEGORY_FALLBACK = {
    "Attack": ("Physical Attack", "هجوم جسدي"),
    "Magic": ("Magic", "سحري"),
    "Defense": ("Physical Defense", "دفاع جسدي"),
    "Movement": ("Movement", "حركة"),
    "Jungle": ("Jungle", "أدغال"),
}

CONNECTOR_WORDS = {"of", "the", "and", "a", "an", "s"}


# --------------------------------------------------------------------------
# شبكة
# --------------------------------------------------------------------------
def http_get(url: str) -> str:
    """GET نصّي بمحاولات — المصادر المجتمعية بترجع 5xx أحيانًا."""
    last: Optional[Exception] = None
    for attempt in range(1, RETRIES + 1):
        try:
            request = Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urlopen(request, timeout=TIMEOUT) as response:
                return response.read().decode("utf-8", "replace")
        except (HTTPError, URLError, TimeoutError) as exc:
            last = exc
            if attempt < RETRIES:
                time.sleep(2 * attempt)
    raise RuntimeError(f"تعذر جلب {url}: {last}")


def http_get_json(url: str) -> Any:
    return json.loads(http_get(url))


# --------------------------------------------------------------------------
# أدوات نص
# --------------------------------------------------------------------------
def norm_name(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def tokens(value: Optional[str]) -> set:
    raw = re.findall(r"[a-z0-9]+", (value or "").lower())
    return {word for word in raw if word not in CONNECTOR_WORDS}


def slugify(value: str) -> str:
    # الفاصلة العليا بتتشال قبل أي حاجة: Dragon's Rage ← dragons_rage
    cleaned = re.sub(r"['\u2019\u2018]", "", (value or "").lower())
    slug = re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")
    return slug or "item"


def localize(value: Optional[str]) -> Optional[Dict[str, str]]:
    """نص إنجليزي في شكل {en} اللي التطبيق بيفهمه."""
    if not value:
        return None
    text = value.strip()
    return {"en": text} if text else None


GLOSSARY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "arabic_glossary.json")

# كلمات إنجليزية مالهاش ترجمة لازم (أدوات ربط) — بتتشال قبل التوليد.
SKIP_WORDS = {"of", "the", "all", "and", "a", "an"}


SUPPLEMENTS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "source_supplements.json")


def load_supplements() -> List[Dict[str, Any]]:
    """صفوف رسمية المصدر العالمي ناقصها — بترجع بنفس شكل صفوف fetch_items()."""
    try:
        with open(SUPPLEMENTS_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return []
    rows = []
    for row in data.get("items") or []:
        if isinstance(row, dict) and row.get("source_id"):
            if not str(row.get("why") or "").strip():
                # صف بدون سبب مكتوب (بيوضّح الدليل العالمي) مابيتضافش.
                print(f"⚠️ supplement بدون why: {row.get('source_id')} — اتجاهل")
                continue
            marked = dict(row)
            marked["_supplement"] = True
            rows.append(marked)
    return rows


def load_glossary() -> Dict[str, Any]:
    with open(GLOSSARY_PATH, encoding="utf-8") as handle:
        data = json.load(handle)
    for key in ("items", "arcana", "spells", "terms"):
        data.setdefault(key, {})
    return data


def _clean_words(name: str) -> List[str]:
    without_possessive = re.sub(r"['\u2019]s\b", "", name or "")
    return [w.lower() for w in re.findall(r"[A-Za-z]+", without_possessive)]


def compose_arabic(name_en: str, terms: Dict[str, str], adjectives: Optional[set] = None) -> Optional[str]:
    """توليد اسم عربي من مفردات القاموس. بيرجع None لو فيه كلمة مش معروفة.

    الإنجليزي بيحط الصفة قبل الاسم (Vampiric Scythe)، والعربي العكس
    (منجل مصّاص) — فلو أول كلمة صفة والتانية اسم بنقلبهم.
    """
    adjectives = adjectives or set()
    parts = [p.strip() for p in re.split(r"\s+-\s+|\s+—\s+", name_en) if p.strip()]
    out_parts: List[str] = []
    for part in parts or [name_en]:
        words = [w for w in _clean_words(part) if w not in SKIP_WORDS]
        if not words:
            return None
        translated = []
        for word in words:
            arabic = terms.get(word)
            if not arabic:
                return None
            translated.append(arabic)
        if len(words) == 2 and words[0] in adjectives and words[1] not in adjectives:
            translated.reverse()
        # أسماء المعدات في التطبيق بتاخد «ال» التعريف على أول كلمة.
        if translated and not translated[0].startswith("ال"):
            translated[0] = "ال" + translated[0]
        out_parts.append(" ".join(translated))
    return " - ".join(out_parts) if out_parts else None


def translate_name(
    category: str,
    name_en: str,
    glossary: Dict[str, Any],
    db_arabic: Dict[str, str],
) -> Tuple[Optional[str], str]:
    """الاسم العربي لاسم إنجليزي: قاموس القاعدة ← قاموس الملف ← توليد من المفردات."""
    key = norm_name(name_en)
    if db_arabic.get(key):
        return db_arabic[key], "db"
    direct = glossary.get(category, {}).get(name_en)
    if direct:
        return direct, "glossary"
    composed = compose_arabic(name_en, glossary.get("terms", {}), set(glossary.get("adjectives") or []))
    if composed:
        return composed, "composed"
    return None, ""


def short_arabic_label(text: Optional[str]) -> Optional[str]:
    """اسم قصير من غير كلمة «بيلد» — «الدفاع الحصين» مش «بيلد الدفاع الحصين»."""
    if not text:
        return text
    cleaned = re.sub(r"^(?:بيلد|البناء|بناء|بِلد)\s+", "", western_digits(text.strip()))
    return cleaned or text


NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}


def source_numbers_to_digits(text: str) -> str:
    """بيحوّل الأرقام الرومانية والكلمات الرقمية لأرقام قبل الترجمة.

    «(Whatever (II))» و«up to three hacks» بتتحول (2) و3، عشان فحص الأمانة
    يقدر يقارن نفس الأرقام في النصين بدل ما يرفض ترجمة سليمة.
    """
    if not text:
        return text
    out = text.replace("(III)", "(3)").replace("(II)", "(2)").replace("(I)", "(1)")
    for word, digit in NUMBER_WORDS.items():
        out = re.sub(r"\b" + word + r"\b", digit, out, flags=re.I)
    return out


def digest(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------
# المصادر
# --------------------------------------------------------------------------
def fetch_items() -> List[Dict[str, Any]]:
    raw = http_get_json(ITEMS_URL)
    if not isinstance(raw, list) or len(raw) < 50:
        raise RuntimeError(f"رد items.json مش متوقع ({type(raw).__name__}) — اتوقف قبل الكتابة")
    rows: List[Dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        source_id = str(entry.get("id") or "").strip()
        name = (entry.get("name") or "").strip()
        if not source_id or not name:
            continue
        rows.append(
            {
                "source_id": source_id,
                "name_en": name,
                "name_zh": entry.get("nameZh"),
                "gold": entry.get("gold"),
                "type": entry.get("type"),
                "level": entry.get("level"),
                "description": entry.get("description"),
                "passives": entry.get("passiveSkills") or [],
                "icon": (entry.get("icon") or ITEM_ICON.format(source_id)).strip(),
            }
        )
    if not rows:
        raise RuntimeError("items.json رجع صفر صف — اتوقف قبل الكتابة")
    return rows


# --------------------------------------------------------------------------
# hub-game (معدات) — كمال وتحقق
# --------------------------------------------------------------------------
CN_ATTR_RE = re.compile(r"([+\-]?\d+(?:\.\d+)?%?)\s*([\u4e00-\u9fff]+)")


def fetch_hubgame_items() -> List[Dict[str, Any]]:
    """معدات hub-game (115) من صفحة المحاكي: الاسم + السعر + سطر السمات.

    الصفحة بتعرض كل معدة كـ: الاسم / السعر / G / سطر السمات. أي فشل هنا
    مابيوقفش السحب — بترجع [] والمصدر الأول بيكمّل لوحده.
    """
    try:
        html_text = http_get(HUBGAME_ITEMS_URL)
    except Exception as exc:  # noqa: BLE001 - مصدر مساعد
        print(f"⚠️ تعذر قراءة معدات hub-game: {exc}")
        SOURCE_FAILURES.append(f"hub-game items: {exc}")
        return []
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html_text, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", text)
    text = html_module.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    rows: List[Dict[str, Any]] = []
    seen: set = set()
    index = 0
    while index + 2 < len(lines):
        name, gold, unit = lines[index], lines[index + 1], lines[index + 2]
        if unit != "G" or not re.fullmatch(r"[\d,]+", gold) or not name[:1].isalpha():
            index += 1
            continue
        stats = ""
        if index + 3 < len(lines) and lines[index + 3].startswith("+"):
            stats = lines[index + 3]
            index += 4
        else:
            index += 3
        key = norm_name(name)
        if not key or key in seen or (not stats and not int(gold.replace(",", ""))):
            continue
        seen.add(key)
        rows.append({"name_en": name, "gold": int(gold.replace(",", "")), "description": stats})
    if len(rows) < 80:
        print(f"⚠️ hub-game رجّع {len(rows)} معدة — أقل من المتوقع، شكل الصفحة اتغيّر؟")
        SOURCE_FAILURES.append(f"hub-game items: {len(rows)} rows only")
        return []
    # نص المهارة/الباسيف مش في الصفحة الظاهرة — موجود في حمولة JSON جوه الصفحة
    # نفسها. بنقراه احتياطي للحقول الفاضية بس (المصدر الأساسي يفضل هو الأول).
    skills = hubgame_skill_texts(html_text)
    for row in rows:
        skill = skills.get(norm_name(row["name_en"]))
        if skill:
            row["passive_text"] = skill
    return rows


def hubgame_skill_texts(html_text: str) -> Dict[str, str]:
    """اسم المعدة ← نص المهارة/الباسيف من حمولة JSON جوه صفحة hub-game."""
    payload = html_text.replace('\\"', '"').replace('\\\\', '\\')
    pattern = re.compile(
        r'\{"id":\d+,"name":"((?:[^"\\]|\\.)*)","icon":"[^"]*","price":\d+,"statsText":"(?:[^"\\]|\\.)*","passive":"((?:[^"\\]|\\.)*)","active":"((?:[^"\\]|\\.)*)"'
    )
    out: Dict[str, str] = {}
    for match in pattern.finditer(payload):
        name, passive, active = match.group(1), match.group(2), match.group(3)
        text = (active or "").strip() or (passive or "").strip()
        if not name or not text:
            continue
        out[norm_name(name)] = text
    return out


def fetch_official_item_catalog() -> List[Dict[str, Any]]:
    """الكتالوج الرسمي (صيني) — **ids وسمات للمطابقة بس**.

    ممنوع أي نص أو رقم منه يتكتب في القاعدة (السيرفر الصيني بيسبق العالمي).
    اللي بناخده هنا: id المعدة لما نطابقها بسعرها وسماتها.
    """
    try:
        data = http_get_json(WATCH_ITEMS_URL)
    except Exception as exc:  # noqa: BLE001 - مساعد
        print(f"⚠️ تعذر قراءة كتالوج المعدات الرسمي: {exc}")
        SOURCE_FAILURES.append(f"official item catalog: {exc}")
        return []
    rows: List[Dict[str, Any]] = []
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        total = entry.get("total_price")
        try:
            gold = int(str(total))
        except (TypeError, ValueError):
            continue
        rows.append(
            {
                "item_id": str(entry.get("item_id") or "").strip(),
                "gold": gold,
                "signature": cn_signature(str(entry.get("des1") or "")),
            }
        )
    return [row for row in rows if row["item_id"]]


def cn_signature(des: str) -> Tuple[Tuple[str, str], ...]:
    """بصمة سمات الكتالوج الرسمي: (رمز السمة الصيني، الرقم)."""
    pairs = []
    for value, token in CN_ATTR_RE.findall(des or ""):
        pairs.append((token.strip(), value.lstrip("+")))
    return tuple(sorted(pairs))


def stat_tokens_for(attributes: Optional[List[Dict[str, Any]]]) -> Tuple[Tuple[str, str], ...]:
    """بصمة سمات صف عندنا بنفس شكل بصمة الكتالوج الرسمي."""
    pairs: List[Tuple[str, str]] = []
    for attr in attributes or []:
        if not isinstance(attr, dict):
            continue
        name = attr.get("name")
        label = canonical_stat((name or {}).get("en") or "") if isinstance(name, dict) else ""
        tokens = CN_STAT_TOKENS.get(label)
        value = str(attr.get("value") or "").lstrip("+")
        if not tokens or not value:
            continue
        pairs.append((tokens, value))
    return tuple(sorted(pairs))


def resolve_official_id(
    gold: Optional[int],
    attributes: Optional[List[Dict[str, Any]]],
    catalog: List[Dict[str, Any]],
) -> Tuple[Optional[str], str]:
    """id المعدة من الكتالوج الرسمي بمطابقة السعر + بصمة السمات.

    بيرجع (id, طريقة). المطابقة الغامضة (أكتر من صف بنفس السعر والبصمة) بترجع
    فاضي بدل ما تخمّن.
    """
    if gold is None or not attributes:
        return None, "no-data"
    wanted = []
    for token_group, value in stat_tokens_for(attributes):
        wanted.append((set(token_group), value))
    if not wanted:
        return None, "no-tokens"
    hits = []
    for entry in catalog:
        if entry["gold"] != int(gold):
            continue
        sig = entry["signature"]
        if len(sig) != len(wanted):
            continue
        pool = list(sig)
        ok = True
        for tokens, value in wanted:
            found = None
            for candidate in pool:
                if candidate[1] == value and candidate[0] in tokens:
                    found = candidate
                    break
            if not found:
                ok = False
                break
            pool.remove(found)
        if ok:
            hits.append(entry["item_id"])
    if len(hits) == 1:
        return hits[0], "gold+stats"
    if len(hits) > 1:
        return None, f"ambiguous:{','.join(sorted(hits))}"
    return None, "no-match"


def load_hero_aliases() -> Dict[str, List[str]]:
    """أسماء بديلة للأبطال (اسم المصدر ← id بتاعنا) عشان مطابقة المواجهات."""
    try:
        with open(HERO_ALIASES_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    aliases = data.get("aliases") if isinstance(data, dict) else None
    return {str(k): [str(v) for v in values] for k, values in (aliases or {}).items()}


def ignored_matchup_names() -> set:
    """أسماء في المصدر مش أبطال أصلًا (زي «Data unavailable») — تتخطى بصمت."""
    try:
        with open(HERO_ALIASES_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return set()
    names = data.get("ignore") if isinstance(data, dict) else None
    return {norm_name(str(name)) for name in (names or [])}


def merge_attributes(
    current: Any, desired: Optional[List[Dict[str, Any]]]
) -> Optional[List[Dict[str, Any]]]:
    """سمات المصدر بتحل محل سمات الصف لما تختلف، مع الاحتفاظ بالاسم العربي.

    القاعدة القديمة كانت «املا الفاضي بس»، وهي اللي خلّت قيم قديمة غلط تفضل
    في القاعدة للأبد. الرقم حقيقة من المصدر مش تحرير، فبيتكتب؛ الاسم العربي
    المكتوب في الصف بيتنقل على السمة الجديدة لو الاسم واحد.
    """
    if not desired:
        return None
    arabic: Dict[str, str] = {}
    for attr in current or []:
        if not isinstance(attr, dict):
            continue
        name = attr.get("name")
        if not isinstance(name, dict):
            continue
        label = canonical_stat(name.get("en") or name.get("ar") or "")
        if label and name.get("ar"):
            arabic.setdefault(label, str(name["ar"]))
    merged: List[Dict[str, Any]] = []
    for attr in desired:
        label = attr["name"]["en"]
        name: Dict[str, str] = {"en": label}
        # الاسم العربي الموحّد هو اللي بيتكتب، مش صيغة الصف القديمة: سمة واحدة
        # بمفتاح واحد في كل الشاشات («Max Health» و«الصحة القصوى» كانوا سطرين
        # في المجاميع).
        arabic_label = CANONICAL_STATS_AR.get(label) or arabic.get(label)
        if arabic_label:
            name["ar"] = arabic_label
        merged.append({"name": name, "value": attr["value"]})

    def signature(seq: Any) -> List[Tuple[str, str, str]]:
        out = []
        for attr in seq or []:
            if not isinstance(attr, dict):
                continue
            name = attr.get("name")
            if isinstance(name, dict):
                label = canonical_stat(name.get("en") or name.get("ar") or "")
                arabic_value = str(name.get("ar") or "")
            else:
                label, arabic_value = canonical_stat(str(name or "")), ""
            out.append((label, str(attr.get("value") or ""), arabic_value))
        return out

    if signature(current) == signature(merged):
        return None
    return merged


ARCANA_CARD_RE = re.compile(
    r"Symbol/(\d+)\.png.*?<h2[^>]*>Lvl\s*(\d+):\s*([^<]+)</h2>"
    r".*?leading-relaxed[^>]*>([^<]*)</p>",
    re.S,
)


def fetch_arcana() -> List[Dict[str, Any]]:
    html = http_get(ARCANA_URL)
    rows: List[Dict[str, Any]] = []
    seen = set()
    for match in ARCANA_CARD_RE.finditer(html):
        source_id, level, name, stat = match.groups()
        name = re.sub(r"&#x27;|&#39;", "'", name).strip()
        name = re.sub(r"&amp;", "&", name)
        if not source_id or not name or source_id in seen:
            continue
        seen.add(source_id)
        rows.append(
            {
                "source_id": source_id,
                "name_en": name,
                "level": int(level),
                "stat": re.sub(r"\s+", " ", stat or "").strip(),
                "icon": ARCANA_ICON.format(source_id),
            }
        )
    if len(rows) < 20:
        raise RuntimeError(f"صفحة الأركانا رجّعت {len(rows)} أركانا — الشكل اتغير؟ اتوقف قبل الكتابة")
    return rows


SPELL_INDEX_RE = re.compile(
    r'href="#spell-([a-z0-9-]+)".*?/summoners/(\d+)\.webp.*?leading-tight[^>]*>([^<]+)</span>',
    re.S,
)
SPELL_DETAIL_RE = re.compile(
    r'id="spell-([a-z0-9-]+)"(.{0,4000}?)(?=id="spell-[a-z0-9-]+"|$)',
    re.S,
)


def _spell_detail(html: str, slug: str) -> Tuple[Optional[str], Optional[str]]:
    """كولداون + وصف من بلوك التفاصيل. بيرجع (None, None) لو الشكل مش مفهوم."""
    for match in SPELL_DETAIL_RE.finditer(html):
        if match.group(1) != slug:
            continue
        text = re.sub(r"<[^>]+>", "|", match.group(2))
        text = re.sub(r"\|+", "|", text)
        text = re.sub(r"\s+", " ", text)
        cooldown_match = re.search(r"\|\s*(\d+)\s*\|\s*s CD", text)
        cooldown = cooldown_match.group(1) if cooldown_match else None
        description = None
        unlock = re.search(r"Unlocks at account Lv\.?\s*\d+\|([^|]+)", text)
        if unlock:
            description = unlock.group(1).strip()
        return cooldown, description
    return None, None


def fetch_spells() -> List[Dict[str, Any]]:
    html = http_get(SPELLS_URL)
    rows: List[Dict[str, Any]] = []
    seen = set()
    for match in SPELL_INDEX_RE.finditer(html):
        slug, source_id, name = match.group(1), match.group(2), match.group(3).strip()
        if not slug or not source_id or slug in seen:
            continue
        seen.add(slug)
        cooldown, description = _spell_detail(html, slug)
        rows.append(
            {
                "source_id": source_id,
                "slug": slug,
                "name_en": name,
                "cooldown": cooldown,
                "description": description,
                "icon": SPELL_ICON.format(source_id),
            }
        )
    if len(rows) < 8:
        raise RuntimeError(f"صفحة التعويذات رجّعت {len(rows)} تعويذة — الشكل اتغير؟ اتوقف قبل الكتابة")
    return rows


def fetch_hero_matchups() -> List[Dict[str, Any]]:
    """مواجهات الأبطال من المصدر العالمي (hokmeta): مين بيغلب مين.

    كل بطل عنده `counters` (أبطال بيغلبهم) و`counteredBy` (أبطال بيغلبوه)،
    بأسماء إنجليزي + `tencentId` (id اللعبة). ده مصدر عالمي، ومابيتخدش أي حاجة
    من الكتالوج الصيني.
    """
    data = http_get_json(HERO_MATCHUP_URL)
    rows = data if isinstance(data, list) else (data.get("heroes") or [])
    return [row for row in rows if isinstance(row, dict)]


def watchlist_ids(url: str, id_key: str, extra_filter=None) -> set:
    """ids من القائمة الرسمية — للكشف بس. أي فشل هنا مابيوقفش السحب."""
    try:
        data = http_get_json(url)
        if not isinstance(data, list):
            return set()
        ids = set()
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if extra_filter and not extra_filter(entry):
                continue
            value = entry.get(id_key)
            if value is not None:
                ids.add(str(value))
        return ids
    except Exception as exc:  # noqa: BLE001 - المراقبة اختيارية
        print(f"⚠️ تعذر قراءة قائمة المراقبة {url}: {exc}")
        return set()


# --------------------------------------------------------------------------
# تحويل بيانات المصدر لصفوف الجداول
# --------------------------------------------------------------------------
STAT_RE = re.compile(r"([A-Za-z][A-Za-z ./'-]*?)\s*([+\-]?[\d,]+(?:\.\d+)?%?)")
# بعض المصادر بتكتب القيمة الأول («+40 Physical Attack») والتانية الاسم الأول
# («HP +1,350»). الاتنين مقبولين، واللي بيتحفظ في القاعدة شكل واحد.
VALUE_FIRST_RE = re.compile(r"([+\-]?[\d,]+(?:\.\d+)?%?)\s*([A-Za-z][A-Za-z ./'-]*)")


def canonical_stat(label: str) -> str:
    """الاختصار ← الاسم الكامل (`PDEF` ← `Physical Defense`)."""
    clean = (label or "").strip()
    return CANONICAL_STATS.get(clean, clean)


def parse_attributes(description: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """«PDEF +150, HP +1,350, CDR +7.5%» ← [{name:{en:PDEF}, value:'+150'}].

    الفاصلة جوه الرقم (1,350) مابتقسّمش الإحصائية، والإحصائية اللي من غير رقم
    (زي «Attack Speed» لوحدها) بتتخطى — النص الأصلي بيتحفظ كامل في
    short_description، فمفيش معلومة بتضيع.

    بس للمعدات الجديدة؛ الصفوف الموجودة عندها attributes مكتوبة يدوي ومابتتلمسش.
    """
    if not description:
        return None
    attributes: List[Dict[str, Any]] = []
    # سطر الإحصاءات ممكن يكون أكتر من سطر (المصدر بيكتب «PATK +35» وبعده
    # «CDR +7.5%»)، وأول سطر مافيهوش أرقام = بداية الوصف مش إحصاءات.
    for line in description.strip().splitlines():
        parsed_line = _parse_stat_line(line.strip())
        if not parsed_line:
            break
        attributes.extend(parsed_line)
    return attributes or None


def _parse_stat_line(first_line: str) -> List[Dict[str, Any]]:
    """إحصاءات سطر واحد. فاضي = السطر ده مش إحصاءات."""
    attributes: List[Dict[str, Any]] = []
    for match in STAT_RE.finditer(first_line):
        label = canonical_stat(match.group(1).strip(" ,"))
        value = match.group(2).replace(",", "").strip()
        if not label or not value or not any(ch.isdigit() for ch in value):
            continue
        attributes.append({"name": {"en": label}, "value": value})
    if not attributes:
        for match in VALUE_FIRST_RE.finditer(first_line):
            value = match.group(1).replace(",", "").strip()
            label = canonical_stat(match.group(2).strip(" ,"))
            if not label or not value or not any(ch.isdigit() for ch in value):
                continue
            attributes.append({"name": {"en": label}, "value": value})
    return attributes


def parse_passives(passives: Optional[List[str]]) -> Optional[List[Dict[str, Any]]]:
    """«Passive - Ice Armor\\nنص» ← [{name:{en:..}, description:{en:..}}]."""
    if not passives:
        return None
    parsed: List[Dict[str, Any]] = []
    for block in passives:
        if not isinstance(block, str) or not block.strip():
            continue
        text = block.strip()
        head, _, body = text.partition("\n")
        head = head.strip()
        body = body.strip()
        label = re.sub(r"^Passive\s*[-–:]?\s*", "", head, flags=re.I).strip()
        if body:
            parsed.append(
                {
                    "name": {"en": label} if label else None,
                    "description": {"en": body},
                }
            )
        elif text:
            parsed.append({"name": None, "description": {"en": text}})
    return parsed or None


def pick_category(source: Dict[str, Any], category_map: Dict[str, Dict[str, str]]) -> Optional[Dict[str, str]]:
    """فئة المعدة: النوع المتعلم من القاعدة، مع تفريق دفاع جسدي/سحري من الإحصائية.

    المصدر بيقول «Defense» بس؛ الإحصائية اللي فيها MDEF من غير PDEF معناها
    دفاع سحري. الدليل من بيانات المصدر نفسه، مش تخمين.
    """
    item_type = source.get("type") or ""
    description = (source.get("description") or "").upper()
    if item_type == "Defense" and "MDEF" in description and "PDEF" not in description:
        magical = category_map.get("Magical Defense") or {
            "en": "Magical Defense",
            "ar": "دفاع سحري",
        }
        return magical
    return category_map.get(item_type)


def learn_category_map(matched_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]]) -> Dict[str, Dict[str, str]]:
    """نوع المعدة ← فئة التطبيق، بالتعلم من الصفوف المطابقة (أغلبية)."""
    votes: Dict[str, Dict[Tuple[str, str], int]] = {}
    for source, row in matched_pairs:
        item_type = source.get("type")
        if not item_type:
            continue
        for category in row.get("category") or []:
            if isinstance(category, dict) and category.get("en") and category.get("ar"):
                key = (category["en"], category["ar"])
                votes.setdefault(item_type, {})
                votes[item_type][key] = votes[item_type].get(key, 0) + 1
    learned: Dict[str, Dict[str, str]] = {}
    for item_type, counter in votes.items():
        (en, ar), _ = max(counter.items(), key=lambda pair: pair[1])
        learned[item_type] = {"en": en, "ar": ar}
    for item_type, (en, ar) in TYPE_CATEGORY_FALLBACK.items():
        learned.setdefault(item_type, {"en": en, "ar": ar})
    return learned


# --------------------------------------------------------------------------
# المطابقة
# --------------------------------------------------------------------------
def passive_name_keys(passives: Any) -> set:
    """أسماء الباسيف من صف قاعدة (passives = [{name:{ar,en},description}])."""
    keys = set()
    if not isinstance(passives, list):
        return keys
    for entry in passives:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if isinstance(name, dict):
            for value in (name.get("en"), name.get("ar")):
                if value:
                    keys.add(norm_name(value))
        elif isinstance(name, str):
            keys.add(norm_name(name))
    return {k for k in keys if k}


def source_passive_name_keys(passives: Optional[List[str]]) -> set:
    """أسماء الباسيف من المصدر («Passive - Ice Armor\\n…»)."""
    keys = set()
    for block in passives or []:
        if not isinstance(block, str):
            continue
        head = block.strip().splitlines()[0] if block.strip() else ""
        label = re.sub(r"^Passive\s*[-–:]?\s*", "", head, flags=re.I).strip()
        if label:
            keys.add(norm_name(label))
    return {k for k in keys if k}


OFFICIAL_ICON_HOSTS = ("supabase.co", "sgameglobal.com", "camp.honorofkings.com")


def is_official_icon(url: Optional[str]) -> bool:
    return any(host in (url or "") for host in OFFICIAL_ICON_HOSTS)


def score_pair(source: Dict[str, Any], candidate: Dict[str, Any]) -> Tuple[int, int, int]:
    """درجة التشابه بين صف مصدر وصف قاعدة. (0,0,0) = مفيش دليل كفاية."""
    app_name = (candidate.get("name") or {}).get("en")
    if not app_name:
        return (0, 0, 0)
    app_tokens = tokens(app_name)
    source_tokens = tokens(source["name_en"])
    if not app_tokens or not source_tokens:
        return (0, 0, 0)
    app_cost = candidate.get("cost")
    source_cost = source.get("gold")
    cost_close = (
        source_cost is not None
        and app_cost is not None
        and abs(int(app_cost) - int(source_cost)) <= 200
    )
    # اسم الباسيف دليل قوي إن الصف هو نفس المعدة بعد إعادة تسمية/إعادة صياغة
    # (Winter → Amble - Winter، الاتنين فيهم «Ice Armor»).
    passive_hit = bool(
        source_passive_name_keys(source.get("passives")) & passive_name_keys(candidate.get("passives"))
    )
    shared_set = app_tokens & source_tokens
    shared = len(shared_set)
    same_cost = app_cost is not None and source_cost is not None and app_cost == source_cost
    # باسيف مشترك لوحده مش دليل: أسماء زي «Reward» و«Speed Aura» متكررة على
    # معدات مختلفة. لازم معاها كلمة مشتركة في الاسم أو سعر متساوي.
    if passive_hit and (shared or same_cost):
        primary = 4
    elif app_tokens <= source_tokens and cost_close:
        primary = 3
    elif cost_close and app_cost == source_cost and shared:
        primary = 2
    else:
        return (0, 0, 0)
    # كسر التعادل: أكتر كلمات مشتركة، وبعدها أقرب سعر.
    delta = abs(int(app_cost) - int(source_cost)) if (app_cost is not None and source_cost is not None) else 9999
    return (primary, shared, -delta)


def build_match_plan(
    source_rows: List[Dict[str, Any]],
    db_rows: List[Dict[str, Any]],
    by_source_id: Dict[str, Dict[str, Any]],
    by_name: Dict[str, Dict[str, Any]],
) -> Dict[str, Tuple[Dict[str, Any], str]]:
    """خطة المطابقة على تلات مراحل، عشان مطابقة مشكوك فيها ماتسرقش صف عنده
    مطابقة أكيدة:

      1) source_id — أكيد.
      2) الاسم الإنجليزي بعد التطبيع — أكيد.
      3) تشابه (باسيف/كلمات/سعر) — بس على الصفوف اللي لسه محدش خدها،
         وبالأعلى درجة الأول، ولو فيه تعادل بين اتنين بنحتفظ بالاتنين
         ونعتبره صف جديد بدل ما نخمّن.
    """
    plan: Dict[str, Tuple[Dict[str, Any], str]] = {}
    claimed: set = set()

    for source in source_rows:
        row = by_source_id.get(source["source_id"])
        if row is not None and id(row) not in claimed:
            plan[source["source_id"]] = (row, "source_id")
            claimed.add(id(row))

    for source in source_rows:
        if source["source_id"] in plan:
            continue
        row = by_name.get(norm_name(source["name_en"]))
        if row is not None and id(row) not in claimed:
            plan[source["source_id"]] = (row, "name")
            claimed.add(id(row))

    edges = []
    for source in source_rows:
        # صفوف source_supplements.json مالهاش مطابقة بالتشابه: أي تشابه بالاسم
        # هيلخبط صف تاني (حصّل فعلًا: «Guardian - Howl» اتطابق مع «Crimson
        # Shadow - Howl» بسبب كلمة howl والسعر). المطابقة بـsource_id أو
        # بالاسم بالظبط بس.
        if source.get("_supplement"):
            continue
        if source["source_id"] in plan:
            continue
        for candidate in db_rows:
            if id(candidate) in claimed:
                continue
            if candidate.get("source_id"):
                continue
            score = score_pair(source, candidate)
            if score:
                edges.append((score, source["source_id"], candidate))
    edges.sort(key=lambda edge: (-edge[0][0], -edge[0][1], -edge[0][2]))

    blocked: set = set()
    for score, source_id, candidate in edges:
        if source_id in plan or id(candidate) in claimed or source_id in blocked:
            continue
        rivals = [
            other
            for other in edges
            if other[0] == score and other[1] != source_id and other[2] is candidate
        ]
        if rivals:
            # نفس الصف مرشح بنفس الدرجة بالظبط لأكتر من معدة: مفيش مطابقة.
            blocked.add(source_id)
            for rival in rivals:
                blocked.add(rival[1])
            continue
        primary = score[0]
        plan[source_id] = (
            candidate,
            "rename-passive" if primary == 4 else ("rename-subset" if primary == 3 else "rename-cost"),
        )
        claimed.add(id(candidate))

    return plan


def stat_signature(value: Any) -> Optional[str]:
    """بصمة إحصاءات الصف — للمقارنة بين صفين مش للتخزين."""
    if not value:
        return None
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, dict):
                    name = name.get("en") or name.get("ar")
                parts.append(f"{norm_name(str(name))}={item.get('value')}")
            else:
                parts.append(str(item).strip())
        return "|".join(sorted(p for p in parts if p)) or None
    return norm_name(str(value)) or None


def icon_key(url: Optional[str]) -> Optional[str]:
    """اسم أيقونة الصف من غير امتداد ولا هاش المحتوى (`1721-3fa9c1de.webp`)."""
    if not url:
        return None
    name = str(url).split("?")[0].rsplit("/", 1)[-1]
    name = name.rsplit(".", 1)[0].lower()
    name = re.sub(r"-[0-9a-f]{8}$", "", name)
    return name or None


def merge_localized(
    current: Any,
    english: Optional[str],
    drop_stale_arabic: bool = True,
    keep_arabic: bool = False,
) -> Optional[Dict[str, str]]:
    """النص الإنجليزي بيتحدّث لو المصدر قال حاجة مختلفة (مش بس لو فاضي).

    لو الإنجليزي اتغيّر: العربي القديم بيتشال عشان يترجم من جديد — **إلا** لو
    الترجمة القديمة يدوية (`keep_arabic=True`)، ساعتها العربي بيفضل مكانه
    وبيتعلم `ar_stale` عشان يبان في شاشة مشكلات الترجمة بدل ما يتمسح.
    الأسماء بتستدعي الدالة بـ`drop_stale_arabic=False` عشان الاسم العربي يفضل.
    """
    if not english or not english.strip():
        return None
    english = english.strip()
    if isinstance(current, dict):
        old_en = str(current.get("en") or "").strip()
        if old_en == english:
            return None
        merged = dict(current)
        merged["en"] = english
        if drop_stale_arabic and old_en:
            if keep_arabic and merged.get("ar"):
                merged["ar_stale"] = True
            else:
                merged.pop("ar", None)
        return merged
    if current is None:
        return {"en": english}
    return None


def localized_en(node: Any) -> str:
    """النص الإنجليزي من عمود نصه {en, ar} (أو سلسلة قديمة)."""
    if isinstance(node, dict):
        return str(node.get("en") or "").strip()
    if isinstance(node, str):
        return node.strip()
    return ""


def passive_signature(passives: Any) -> List[Tuple[str, str]]:
    """بصمة الباسيف للمقارنة: (الاسم، الوصف) بالإنجليزي وبالترتيب."""
    out: List[Tuple[str, str]] = []
    if not isinstance(passives, list):
        return out
    for entry in passives:
        if not isinstance(entry, dict):
            continue
        out.append(
            (
                localized_en(entry.get("name")),
                localized_en(entry.get("description")),
            )
        )
    return out


def merge_passives(
    current: Any, desired: Optional[List[Dict[str, Any]]]
) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """باسيفات المصدر + أي باسيف موجود عندنا ومش في المصدر (مابيتشالش أبدًا).

    بيرجّع (القايمة المدمجة، أسماء الباسيفات اللي موجودة عندنا بس) عشان تتسجل
    كتحذير في تقرير التشغيل. العربي بيتحفظ لو الإنجليزي زي ما هو؛ ولو الإنجليزي
    اتغير، العربي القديم بيتشال عشان يترجم من جديد.
    """
    if not desired:
        return None, []
    current_list = current if isinstance(current, list) else []
    by_name: Dict[str, Dict[str, Any]] = {}
    for entry in current_list:
        if not isinstance(entry, dict):
            continue
        key = norm_name(localized_en(entry.get("name")))
        if key:
            by_name[key] = entry
    merged: List[Dict[str, Any]] = []
    seen: set = set()
    for entry in desired:
        key = norm_name(localized_en(entry.get("name")))
        seen.add(key)
        node = json.loads(json.dumps(entry, ensure_ascii=False))
        existing = by_name.get(key) or {}
        for field in ("name", "description"):
            old_node = existing.get(field) if isinstance(existing.get(field), dict) else {}
            new_node = node.get(field) if isinstance(node.get(field), dict) else None
            if not new_node:
                continue
            if old_node.get("ar") and str(old_node.get("en") or "").strip() == str(
                new_node.get("en") or ""
            ).strip():
                new_node["ar"] = old_node["ar"]
            elif old_node.get("ar") and not new_node.get("ar"):
                # الإنجليزي اتغير والترجمة الجديدة لسه ماجتش: العربي القديم
                # بيفضل مكانه — ممنوع يتكتب إنجليزي مكان عربي موجود. أول ما
                # الترجمة تنجح بتستبدله.
                new_node["ar"] = old_node["ar"]
                new_node["ar_stale"] = True
        merged.append(node)
    only_in_db: List[str] = []
    for key, entry in by_name.items():
        if key in seen:
            continue
        merged.append(entry)
        only_in_db.append(localized_en(entry.get("name")) or key)
    return merged, only_in_db


def passives_missing_arabic(passives: Any) -> bool:
    """فيه باسيف إنجليزي لسه من غير عربي؟ (بيتحكم في ظهور الصف الجديد)."""
    if not isinstance(passives, list):
        return False
    for entry in passives:
        if not isinstance(entry, dict):
            continue
        for field in ("name", "description"):
            node = entry.get(field)
            if isinstance(node, dict) and str(node.get("en") or "").strip() and not str(node.get("ar") or "").strip():
                return True
    return False


def category_signature(category: Any) -> List[str]:
    """بصمة الفئة: أسماء الفئات بالإنجليزي مرتبة."""
    if not isinstance(category, list):
        return []
    return sorted(localized_en(entry) for entry in category if localized_en(entry))


def merge_source_attributes(
    primary: Optional[List[Dict[str, Any]]], secondary: Optional[List[Dict[str, Any]]]
) -> Optional[List[Dict[str, Any]]]:
    """إحصاءات المصدر الأساسي + اللي المصدر التاني بيقوله وهو ساكت عنه.

    المصدر الأول بيكتب اسم السمة من غير رقم في 14 معدة («Attack Speed»
    لوحدها)، وبيسيب إحصاءات سطرها التاني في كام معدة. القيمة اللي المصدر
    الأول بيقولها هي اللي بتتكتب، والتاني بيكمّل الناقص بس — مش بيغلب.
    """
    if not primary and not secondary:
        return None
    out = [dict(attr) for attr in (primary or [])]
    known = {attr["name"]["en"] for attr in out}
    for attr in secondary or []:
        if attr["name"]["en"] not in known:
            out.append(dict(attr))
            known.add(attr["name"]["en"])
    return out or None


# --------------------------------------------------------------------------
# بيلدات وكومبوز وتعويذات الأبطال (hub-game)
# --------------------------------------------------------------------------
HUBGAME_HERO_URL = "https://hub-game.com/hok/en/heroes/{}"


HUBGAME_INDEX_URL = "https://hub-game.com/hok/en/heroes"
_SLUG_MAP: Dict[str, str] = {}


HOKSTATS_LIST_URL = "https://hokstats.gg/heroes/"
HOKSTATS_HERO_URL = "https://hokstats.gg/heroes/{}/"


HOKSTATS_CONCURRENCY = int(os.environ.get("HOKSTATS_CONCURRENCY", "8"))


def _fetch_page(url: str) -> Tuple[Optional[str], Optional[str]]:
    """(الصفحة، نص الخطأ) — عشان الـpool يعرف يفرّق بين 404 و429."""
    try:
        return http_get(url), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


def _is_throttle(error: Optional[str]) -> bool:
    text = (error or "").lower()
    return "429" in text or "too many requests" in text or "rate limit" in text


def fetch_hokstats_builds() -> Dict[str, Any]:
    """بيلدات hokstats لكل بطل: {slug: {"name": ..., "builds": [...]}}.

    hokstats بينشر بيلدات مرتّبة بالاستراتيجية (Full AD lethality، Tanky teamfight)
    مع المركز، وكل بيلد قايمة معدات مرتّبة بأرقام هي نفسها source_id عندنا.

    الصفحات بتتسحب بالتوازي (HOKSTATS_CONCURRENCY، افتراضي 8). لو ظهر rate
    limit على أي صفحة، اللي فشل بيتعاد على 2 بالتوازي — الدقة زي ما هي،
    السرعة بس.
    """
    listing = http_get(HOKSTATS_LIST_URL)
    slugs = sorted(set(re.findall(r'href="/heroes/([a-z0-9-]+)/"', listing)))
    if len(slugs) < 80:
        raise RuntimeError(f"فهرس hokstats مش متوقع ({len(slugs)} بطل) — اتوقف قبل الكتابة")

    fetched: Dict[str, str] = {}
    errors: Dict[str, str] = {}

    def pull(subset: List[str], workers: int) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {
                slug: pool.submit(_fetch_page, HOKSTATS_HERO_URL.format(slug)) for slug in subset
            }
            for slug, future in futures.items():
                raw, error = future.result()
                if raw is not None:
                    fetched[slug] = raw
                    errors.pop(slug, None)
                else:
                    errors[slug] = error or ""

    pull(slugs, HOKSTATS_CONCURRENCY)
    throttled = [slug for slug, error in errors.items() if _is_throttle(error)]
    if throttled:
        print(
            f"⚠️ hokstats رجّع rate limit على {len(throttled)} صفحة — "
            "بنتعاد على 2 بالتوازي بدل 8"
        )
        pull(throttled, 2)

    pages: Dict[str, Any] = {}
    for slug in slugs:
        raw = fetched.get(slug)
        if raw is None:  # بطل واحد مش موجود مش يفشّل السحب
            continue
        title = re.search(r"<h1[^>]*>(.*?)</h1>", raw, re.S)
        name = html_module.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip() if title else ""
        builds: List[Dict[str, Any]] = []
        for chunk in re.split(r"<h3[^>]*>", raw)[1:]:
            label = html_module.unescape(re.sub(r"<[^>]+>", "", chunk.split("</h3>")[0])).strip()
            if "·" not in label and "—" not in label:
                continue
            body = chunk.split("</h3>", 1)[1][:8000] if "</h3>" in chunk else ""
            nxt = body.find("<h3")
            if nxt > 0:
                body = body[:nxt]
            tag = re.search(r"bg-tier-[a-z]/15[^>]*>([^<]+)<", body)
            pos = re.search(r"Position\s*(\d)", body)
            items = re.findall(r'href="/items/(\d+)/"', body)
            if not items:
                continue
            builds.append(
                {
                    "label": label,
                    "tag": html_module.unescape(tag.group(1)).strip() if tag else None,
                    "position": int(pos.group(1)) if pos else None,
                    "itemIds": items,
                }
            )
        pages[slug] = {"name": name, "builds": builds}
    return pages


def fetch_hubgame_slug_map() -> Dict[str, str]:
    """خريطة id البطل عندنا ← سلَجه في hub-game، من فهرس الأبطال.

    أسماء الأبطال عندنا مختصرة (Gao / Fuzi / Cirrus) فالتخمين من الاسم بيفشل،
    لكن الفهرس بيحط صورة كل بطل باسم رقمي هو نفسه id البطل عندنا.
    """
    global _SLUG_MAP
    if _SLUG_MAP:
        return _SLUG_MAP
    html_text = http_get(HUBGAME_INDEX_URL)
    pairs = re.findall(
        r'href="/hok/en/heroes/([a-z0-9-]+)"><div[^>]*><img alt="[^"]*"[^>]*src="/hok/images/heroes/(\d+)\.webp"',
        html_text,
    )
    mapping = {str(hero_id): slug for slug, hero_id in pairs}
    if len(mapping) < 80:
        raise RuntimeError(f"فهرس أبطال hub-game مش متوقع ({len(mapping)} بطل) — اتوقف قبل الكتابة")
    _SLUG_MAP = mapping
    return mapping


def hero_slug(name: str) -> str:
    """«Hou Yi» ← hou-yi، «Flowborn (Mage)» ← flowborn."""
    clean = re.sub(r"\([^)]*\)", " ", name or "")
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    return slug


def extract_embedded_json(text: str, key: str) -> Any:
    """بيقرا JSON مدفون في الصفحة بهروب (\\\"key\\\": [...]).

    الصفحة بتحط البيلد والكومبو والأركانا في blob واحد. بنلاقي المفتاح،
    وبنمشي على الأقواس لحد ما يقفل، وبعدها نفك الهروب ونقرا JSON.
    """
    marker = '\\"%s\\":' % key
    start = text.find(marker)
    if start < 0:
        return None
    candidates = [pos for pos in (text.find("[", start), text.find("{", start)) if pos > 0]
    if not candidates:
        return None
    index = min(candidates)
    depth = 0
    in_string = False
    cursor = index
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text):
            cursor += 2
            continue
        if char == '"':
            in_string = not in_string
        elif not in_string:
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
                if depth == 0:
                    raw = text[index : cursor + 1]
                    try:
                        return json.loads(raw.replace('\\"', '"').replace("\\\\n", "\\n"))
                    except ValueError:
                        return None
        cursor += 1
    return None


def fetch_hubgame_hero(name_en: str, slug: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """بيلد + كومبو + تعويذة + أركانا بطل واحد من صفحته على hub-game."""
    url = HUBGAME_HERO_URL.format(slug or hero_slug(name_en))
    try:
        html_text = http_get(url)
    except Exception as exc:  # noqa: BLE001 - البطل ممكن يكون مش موجود عندهم
        return {"error": str(exc), "url": url}
    builds = extract_embedded_json(html_text, "itemBuilds") or []
    combos = extract_embedded_json(html_text, "combos") or []
    if not builds and not combos:
        return {"error": "no-build-block", "url": url}
    return {"builds": builds, "combos": combos, "url": url}


def spell_id_from_icon(icon: Optional[str]) -> Optional[str]:
    """«/images/summoners/80115.webp» ← 80115."""
    match = re.search(r"/(\d+)\.(?:webp|png|jpg)$", str(icon or ""))
    return match.group(1) if match else None


def unknown_stat_labels(rows: List[Dict[str, Any]]) -> List[str]:
    """أسماء سمات جت من المصدر ولسه مش في CANONICAL_STATS — للمراجعة."""
    seen: set = set()
    for row in rows:
        for attr in parse_attributes(row.get("description")) or []:
            label = (attr.get("name") or {}).get("en") or ""
            if label and label not in CANONICAL_STATS.values():
                seen.add(label)
    return sorted(seen)


# --------------------------------------------------------------------------
# تنفيذ السحب
# --------------------------------------------------------------------------
class _SkipMatchups(Exception):
    """علامة داخلية: الحاجة دي اتخطّت في الوضع ده."""


class Sync:
    def __init__(self, client, apply: bool) -> None:
        self.client = client
        self.apply = apply
        self.now = datetime.now(timezone.utc).isoformat()
        self.report: Dict[str, Any] = {}
        self.glossary = load_glossary()
        self.translator = Translator(client, apply, self.glossary)
        self._previous_stale: Optional[Dict[str, Any]] = None
        self.builds_limit = 0
        self.builds_offset = 0
        self.only_missing = False
        self.skip_builds = False
        # الحذف مقفول في السحب العادي. بيتفتح بس في وضع prune، اللي بيتشغّل
        # بأمر صريح وقايمة ids موافق عليها.
        self.allow_delete = False
        self.prune_mode = False
        # رقم صف التشغيل في sync_runs — بيتفتح في الأول وبيتختم في الآخر،
        # عشان الشاشة تعرض تقدّم حقيقي وتلاقي رقم التشغيل على GitHub.
        self.run_id: Optional[int] = None

    # -- helpers -----------------------------------------------------------
    def read_table_optional(self, table: str, columns: str, extra: str) -> List[Dict[str, Any]]:
        """قراءة بترجع من غير العمود الإضافي لو الميجريشن لسه ماتطبقش.

        `untranslated_since` و`hidden_reason` بيتضافوا بميجريشن
        ‏20261225000001 — السحب بيكمل من غيرهم بدل ما يفشل كله.
        """
        try:
            return self.read_table(table, columns + "," + extra)
        except Exception as exc:  # noqa: BLE001 - العمود لسه مش موجود
            print(f"⚠️ {table}: العمود {extra} مش موجود ({exc}) — هنقرا من غيره")
            return self.read_table(table, columns)

    def read_table(self, table: str, columns: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        page = 0
        while True:
            chunk = (
                self.client.table(table)
                .select(columns)
                .range(page * 1000, page * 1000 + 999)
                .execute()
                .data
                or []
            )
            rows.extend(chunk)
            if len(chunk) < 1000:
                return rows
            page += 1

    def update_row(self, table: str, row_id: str, changes: Dict[str, Any]) -> None:
        if not changes or not self.apply:
            return
        self.client.table(table).update(changes).eq("id", row_id).execute()

    def insert_rows(self, table: str, rows: List[Dict[str, Any]]) -> None:
        if not rows or not self.apply:
            return
        for start in range(0, len(rows), 100):
            self.client.table(table).insert(rows[start : start + 100]).execute()

    def delete_row(self, table: str, row_id: str) -> None:
        """حذف صف واحد — من وضع prune بس، وبعد موافقة صريحة على الـid.

        السحب العادي مابيوصّلش هنا أصلًا: `allow_delete` بيتفتح في وضع المسح
        لوحده، والاستثناء هنا حزام أمان لو حد نادى الحذف من مسار تاني.
        """
        if not self.apply or not self.allow_delete:
            raise RuntimeError("حذف صف مسموح في وضع prune بس (بأمر صريح وقايمة موافق عليها)")
        self.client.table(table).delete().eq("id", row_id).execute()

    def human_translation_texts(self) -> set:
        """نصوص إنجليزية ترجمتها مسجلة يدوي (provider=human) — ممنوع تتبدل آليًا."""
        try:
            rows = (
                self.client.table("translations")
                .select("source_text")
                .eq("provider", "human")
                .execute()
                .data
                or []
            )
            return {str(r.get("source_text") or "").strip() for r in rows if r.get("source_text")}
        except Exception:  # noqa: BLE001 - الكاش مش حرج
            return set()

    def hide_row(self, table: str, row_id: str, reason: str) -> None:
        """إخفاء صف (is_visible=false) — مفيش حذف خالص.

        بعض الجداول (equipment/talents/spells) مالهاش عمود `hidden_reason`،
        فلو الكتابة بالسبب فشلت بنكتب الإخفاء لوحده بدل ما نفشّل السحب كله.
        """
        if not self.apply:
            return
        try:
            self.update_row(table, row_id, {"is_visible": False, "hidden_reason": reason})
        except Exception as exc:  # noqa: BLE001 - العمود مش موجود في الجداول دي
            print(f"⚠️ {table}: تعذر تسجيل سبب الإخفاء ({exc}) — الإخفاء بدون سبب")
            self.update_row(table, row_id, {"is_visible": False})

    @staticmethod
    def names_by_id(rows: List[Dict[str, Any]]) -> Dict[str, str]:
        """id ← الاسم الإنجليزي، لتقرير مرشحين المسح (أسماء مش ids بس)."""
        out: Dict[str, str] = {}
        for row in rows:
            name = row.get("name") or {}
            if isinstance(name, dict):
                out[row["id"]] = ((name.get("en") or name.get("ar") or "") or "").strip()
        return out

    # -- بيلدات وكومبوز الأبطال ---------------------------------------------
    def sync_hero_builds_hokstats(self) -> Dict[str, Any]:
        """بيلدات hokstats — المصدر الأساسي للبيلدات.

        hokstats بينشر بيلدات بأسماء استراتيجية ومراكز، والمعدات بأرقام = source_id
        عندنا. بناخد أول 3 بيلدات لكل بطل، وكل صف بيقول مصدره hokstats، ومفيش
        بيلد بيتخلط بمصدر تاني.
        """
        heroes = self.read_table("heroes", "id,name")
        equipment = self.read_table("equipment", "id,source_id,name")
        item_by_source = {str(r["source_id"]): r["id"] for r in equipment if r.get("source_id")}
        item_by_name = {norm_name((r.get("name") or {}).get("en")): r["id"] for r in equipment}
        hero_by_name = {
            norm_name((h.get("name") or {}).get("en")): str(h["id"]) for h in heroes
        }

        pages = fetch_hokstats_builds()
        unmatched_items: Dict[str, str] = {}
        unmatched_names: List[str] = []
        written = 0
        heroes_with_build = 0
        translated = 0
        untranslated: List[str] = []

        for slug, page in pages.items():
            hero_id = hero_by_name.get(norm_name(page.get("name") or ""))
            if not hero_id:
                unmatched_names.append(f"{page.get('name') or slug} ({slug})")
                continue
            builds = (page.get("builds") or [])[:3]
            if not builds:
                continue

            rows: List[Dict[str, Any]] = []
            texts: List[Tuple[str, str, str, str]] = []
            for index, build in enumerate(builds):
                item_ids: List[str] = []
                for source_id in build.get("itemIds") or []:
                    mapped = item_by_source.get(str(source_id)) or item_by_name.get(
                        norm_name(str(source_id))
                    )
                    if mapped:
                        if mapped not in item_ids:
                            item_ids.append(mapped)
                    else:
                        unmatched_items[str(source_id)] = str(source_id)
                if not item_ids:
                    continue
                row_id = f"{hero_id}:hok:{index}"
                label_en = (build.get("label") or "").strip()
                tag_en = (build.get("tag") or "").strip()
                if label_en:
                    texts.append((label_en, "label", "hero_builds", row_id))
                if tag_en:
                    texts.append((tag_en, "when", "hero_builds", row_id))
                rows.append(
                    {
                        "id": row_id,
                        "hero_id": hero_id,
                        "source": "hokstats",
                        "label_en": label_en or None,
                        "when_en": tag_en or None,
                        "item_ids": item_ids,
                        "arcana": [],
                        "spell_id": None,
                        "spell_name": None,
                        "position": index,
                        "source_hash": digest(
                            {"label": label_en, "tag": tag_en, "items": item_ids, "src": "hokstats"}
                        ),
                        "is_visible": True,
                    }
                )

            translations: Dict[Tuple[str, str, str], Optional[str]] = {}
            # وضع الفحص مايترجمش: الترجمة نداءات مزوّد (وبطء + انتظار 429)،
            # والفحص محتاج يعرف «فيه تغييرات؟» بس. الترجمة بتحصل في وضع apply،
            # والكاش في جدول translations بيخلي التشغيلات اللي بعده سريعة.
            if texts and self.apply and self.translator.ready():
                for (text, kind, table, row_id), arabic in zip(
                    texts, self.translator.translate_many(texts)
                ):
                    translations[(kind, row_id, text)] = arabic

            for row in rows:
                row_id = row["id"]
                for kind, en_key, ar_key in (("label", "label_en", "label_ar"), ("when", "when_en", "when_ar")):
                    english = row.get(en_key)
                    if not english:
                        row[ar_key] = None
                        continue
                    arabic = translations.get((kind, row_id, english))
                    if arabic:
                        translated += 1
                        row[ar_key] = short_arabic_label(arabic) if kind == "label" else arabic
                    else:
                        row[ar_key] = english
                        untranslated.append(f"hero_builds:{row_id}:{kind}")
                self.upsert_hero_row("hero_builds", row)
                written += 1
            heroes_with_build += 1

        return {
            "rows": written,
            "heroes": heroes_with_build,
            "translated": translated,
            "untranslated": untranslated,
            "unmatchedItems": unmatched_items,
            "unmatchedHeroes": unmatched_names,
        }

    def sync_hero_builds(self) -> Dict[str, Any]:
        """بيلد وكومبو وتعويذة وأركانا لكل بطل من hub-game، ids مش أسماء."""
        heroes = self.read_table("heroes", "id,name")
        slug_map = fetch_hubgame_slug_map()
        if self.builds_offset:
            heroes = heroes[self.builds_offset :]
        if self.builds_limit:
            heroes = heroes[: self.builds_limit]
        existing_builds = {
            row["id"]: row
            for row in self.read_table_optional(
                "hero_builds",
                "id,hero_id,source_hash,label_en,label_ar,when_en,when_ar",
                "untranslated_since",
            )
        }
        existing_combos = {
            row["id"]: row
            for row in self.read_table_optional(
                "hero_combos",
                "id,source_hash,title_en,title_ar,sequence_en,sequence_ar,description_en,description_ar",
                "untranslated_since",
            )
        }
        if self.only_missing:
            have = {str(row.get("hero_id")) for row in existing_builds.values()}
            heroes = [h for h in heroes if str(h["id"]) not in have]

        equipment = self.read_table("equipment", "id,source_id,name")
        talents = self.read_table("talents", "id,source_id,name")
        spells = self.read_table("spells", "id,source_id,name")

        item_by_source = {str(r["source_id"]): r["id"] for r in equipment if r.get("source_id")}
        # بعض المعدات في hub-game بتيجي بـ id مختلف عن id المصدر العالمي، فبنطابقها
        # بالاسم الإنجليزي بالحرف — مطابقة تامة، مش تخمين.
        item_by_name = {norm_name((r.get("name") or {}).get("en")): r["id"] for r in equipment}
        arcana_by_source = {str(r["source_id"]): r["id"] for r in talents if r.get("source_id")}
        spell_by_source = {str(r["source_id"]): r["id"] for r in spells if r.get("source_id")}

        unmatched_items: Dict[str, str] = {}
        unmatched_arcana: Dict[str, str] = {}
        unmatched_spells: Dict[str, str] = {}
        missing_heroes: List[str] = []
        untranslated: List[str] = []
        matched_by_name: List[str] = []
        unchanged = 0
        builds_written = 0
        combos_written = 0
        heroes_with_build = 0
        heroes_with_combo = 0
        heroes_with_spell = 0
        translated = 0

        # صفحات hub-game بتتسحب بالتوازي الأول (شبكة بس)، والتحليل والكتابة
        # بيفضلوا بالترتيب زي ما هما — نفس النتيجة، وقت أقل.
        prefetched: Dict[str, Any] = {}
        prefetch_targets = [
            (str(h["id"]), (h.get("name") or {}).get("en") or "", slug_map.get(str(h["id"])))
            for h in heroes
            if (h.get("name") or {}).get("en") and slug_map.get(str(h["id"]))
        ]
        if prefetch_targets:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=max(1, HOKSTATS_CONCURRENCY)) as pool:
                futures = {
                    hero_id: pool.submit(fetch_hubgame_hero, name_en, slug)
                    for hero_id, name_en, slug in prefetch_targets
                }
                for hero_id, future in futures.items():
                    try:
                        prefetched[hero_id] = future.result()
                    except Exception as exc:  # noqa: BLE001
                        prefetched[hero_id] = {"error": str(exc)}

        for hero in heroes:
            hero_id = str(hero["id"])
            name_en = (hero.get("name") or {}).get("en") or ""
            if not name_en:
                continue
            slug = slug_map.get(hero_id)
            if not slug:
                missing_heroes.append(f"{name_en} (مش في فهرس hub-game)")
                continue
            page = prefetched.get(hero_id) or fetch_hubgame_hero(name_en, slug)
            if not page or page.get("error"):
                missing_heroes.append(f"{name_en} ({page.get('error') if page else 'no page'})")
                continue

            # كل نصوص البطل في نداء ترجمة واحد بدل نداء لكل حقل.
            wanted: List[Tuple[str, str, str, str]] = []
            for position, build in enumerate(page.get("builds") or []):
                note = build.get("note") or {}
                for kind, value in (
                    ("label", str(note.get("label") or "").strip()),
                    ("when", str(note.get("when") or "").strip()),
                ):
                    if value:
                        wanted.append((value, kind, "hero_builds", f"{hero_id}:{position}"))
            for position, combo in enumerate(page.get("combos") or []):
                for kind, value in (
                    ("title", str(combo.get("title") or "").strip()),
                    ("sequence", str(combo.get("sequence") or "").strip()),
                    ("description", str(combo.get("description") or "").strip()),
                ):
                    if value:
                        wanted.append(
                            (
                                source_numbers_to_digits(value),
                                kind,
                                "hero_combos",
                                f"{hero_id}:{position}",
                            )
                        )
            translated_map: Dict[Tuple[str, str, str], Optional[str]] = {}
            # نفس السبب: الفحص مايترجمش، والترجمة في وضع apply بس.
            if wanted and self.apply and self.translator.ready():
                for (value, kind, table, row_id), arabic in zip(
                    wanted, self.translator.translate_many(wanted)
                ):
                    translated_map[(kind, row_id, value)] = arabic

            def tr(kind: str, text: str, table: str, row_id: str) -> Optional[str]:
                value = (text or "").strip()
                if not value:
                    return None
                if table == "hero_combos":
                    value = source_numbers_to_digits(value)
                return translated_map.get((kind, row_id, value))

            for position, build in enumerate(page.get("builds") or []):
                note = build.get("note") or {}
                label_en = str(note.get("label") or "").strip()
                when_en = str(note.get("when") or "").strip()

                item_ids: List[str] = []
                for item in build.get("items") or []:
                    source_id = str(item.get("id") or "").strip()
                    mapped = item_by_source.get(source_id)
                    if mapped:
                        if mapped not in item_ids:
                            item_ids.append(mapped)
                    elif source_id:
                        by_name = item_by_name.get(norm_name(item.get("name") or ""))
                        if by_name:
                            if by_name not in item_ids:
                                item_ids.append(by_name)
                            matched_by_name.append(f"{source_id}→{by_name}")
                        else:
                            unmatched_items[source_id] = str(item.get("name") or "")

                arcana: List[Dict[str, Any]] = []
                for arc in build.get("arcana") or []:
                    source_id = str(arc.get("id") or "").strip()
                    mapped = arcana_by_source.get(source_id)
                    if mapped:
                        arcana.append({"id": mapped, "count": arc.get("count") or 1})
                    elif source_id:
                        unmatched_arcana[source_id] = str(arc.get("name") or "")

                spell = build.get("spell") or {}
                spell_source = spell_id_from_icon(spell.get("icon"))
                spell_id = spell_by_source.get(str(spell_source)) if spell_source else None
                if spell_source and not spell_id:
                    unmatched_spells[spell_source] = str(spell.get("name") or "")
                if spell_id:
                    heroes_with_spell += 1

                row_id = f"{hero_id}:hub:{position}"
                row_hash = digest({"label": label_en, "when": when_en, "items": item_ids, "arcana": arcana, "spell": spell_id})
                prev = existing_builds.get(row_id) or {}
                if (
                    prev.get("source_hash") == row_hash
                    and (not label_en or (prev.get("label_ar") and prev["label_ar"] != label_en))
                    and (not when_en or (prev.get("when_ar") and prev["when_ar"] != when_en))
                ):
                    unchanged += 1
                    continue

                label_ar = short_arabic_label(tr("label", label_en, "hero_builds", f"{hero_id}:{position}"))
                when_ar = tr("when", when_en, "hero_builds", f"{hero_id}:{position}")
                translated += bool(label_ar) + bool(when_ar)
                # الترجمة اللي بتفشل بتتخزن إنجليزي زي ما هي — الصف مايتشالش،
                # وبيظهر في تحذير «ناقص ترجمة» لحد ما يترجم تاني.
                missing = False
                if label_en and not label_ar:
                    label_ar = label_en
                    missing = True
                    untranslated.append(f"hero_builds:{hero_id}:{position}:label")
                if when_en and not when_ar:
                    when_ar = when_en
                    missing = True
                    untranslated.append(f"hero_builds:{hero_id}:{position}:when")
                since = self.untranslated_since(prev, missing)
                visible, reason = self.visibility(bool(item_ids), missing, since)

                payload = {
                    "id": f"{hero_id}:hub:{position}",
                    "hero_id": hero_id,
                    "source": "hub-game",
                    "label_en": label_en or None,
                    "label_ar": label_ar,
                    "when_en": when_en or None,
                    "when_ar": when_ar,
                    "item_ids": item_ids,
                    "arcana": arcana,
                    "spell_id": spell_id,
                    "spell_name": spell.get("name"),
                    "position": position,
                    "source_hash": digest({"label": label_en, "when": when_en, "items": item_ids, "arcana": arcana, "spell": spell_id}),
                    "is_visible": visible,
                    "hidden_reason": reason,
                    "untranslated_since": since,
                }
                self.upsert_hero_row("hero_builds", payload)
                builds_written += 1
                if item_ids:
                    heroes_with_build += 1

            for position, combo in enumerate(page.get("combos") or []):
                title_en = str(combo.get("title") or "").strip()
                sequence_en = str(combo.get("sequence") or "").strip()
                description_en = str(combo.get("description") or "").strip()
                combo_id = f"{hero_id}:hub:{position}"
                combo_hash = digest({"title": title_en, "sequence": sequence_en, "description": description_en})
                prev_combo = existing_combos.get(combo_id) or {}
                if (
                    prev_combo.get("source_hash") == combo_hash
                    and (not title_en or (prev_combo.get("title_ar") and prev_combo["title_ar"] != title_en))
                    and (not sequence_en or (prev_combo.get("sequence_ar") and prev_combo["sequence_ar"] != sequence_en))
                    and (
                        not description_en
                        or (prev_combo.get("description_ar") and prev_combo["description_ar"] != description_en)
                    )
                ):
                    unchanged += 1
                    continue

                title_ar = short_arabic_label(tr("title", title_en, "hero_combos", f"{hero_id}:{position}"))
                sequence_ar = tr("sequence", sequence_en, "hero_combos", f"{hero_id}:{position}")
                description_ar = tr("description", description_en, "hero_combos", f"{hero_id}:{position}")
                translated += bool(title_ar) + bool(sequence_ar) + bool(description_ar)
                missing = False
                for kind, english, arabic in (
                    ("title", title_en, title_ar),
                    ("sequence", sequence_en, sequence_ar),
                    ("description", description_en, description_ar),
                ):
                    if english and not arabic:
                        missing = True
                        untranslated.append(f"hero_combos:{hero_id}:{position}:{kind}")
                title_ar = title_ar or (title_en or None)
                sequence_ar = sequence_ar or (sequence_en or None)
                description_ar = description_ar or (description_en or None)
                since = self.untranslated_since(prev_combo, missing)
                visible, reason = self.visibility(bool(sequence_en or description_en), missing, since)
                payload = {
                    "id": f"{hero_id}:hub:{position}",
                    "hero_id": hero_id,
                    "source": "hub-game",
                    "title_en": title_en or None,
                    "title_ar": title_ar,
                    "sequence_en": sequence_en or None,
                    "sequence_ar": sequence_ar,
                    "description_en": description_en or None,
                    "description_ar": description_ar,
                    "position": position,
                    "source_hash": digest({"title": title_en, "sequence": sequence_en, "description": description_en}),
                    "is_visible": visible,
                    "hidden_reason": reason,
                    "untranslated_since": since,
                }
                self.upsert_hero_row("hero_combos", payload)
                combos_written += 1
                heroes_with_combo += 1

        return {
            "heroes": len(heroes),
            "builds": builds_written,
            "combos": combos_written,
            "heroesWithBuild": heroes_with_build,
            "heroesWithCombo": heroes_with_combo,
            "heroesWithSpell": heroes_with_spell,
            "translated": translated,
            "unmatchedItems": unmatched_items,
            "unmatchedArcana": unmatched_arcana,
            "unmatchedSpells": unmatched_spells,
            "missingHeroes": missing_heroes,
            "untranslated": untranslated,
            "matchedByName": matched_by_name,
            "unchanged": unchanged,
        }

    def upsert_hero_row(self, table: str, payload: Dict[str, Any]) -> None:
        if not self.apply:
            return
        self.client.table(table).upsert(payload, on_conflict="id").execute()

    # -- ساعة السماح للترجمة ------------------------------------------------
    def untranslated_since(self, prev: Dict[str, Any], missing: bool) -> Optional[str]:
        """أول لحظة عرفنا فيها إن الصف ناقص ترجمة.

        مهم إنها تفضل ثابتة عبر التشغيلات: لو الساعة بدأت من الأول كل سحب،
        الصف اللي ترجمته بتفشل كل مرة كان هيفضل مستخبي للأبد — وده بالظبط
        اللي طارق رافضه.
        """
        if not missing:
            return None
        return (prev or {}).get("untranslated_since") or datetime.now(timezone.utc).isoformat()

    @staticmethod
    def grace_over(since: Optional[str]) -> bool:
        if not since:
            return False
        try:
            stamp = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - stamp >= timedelta(minutes=TRANSLATION_GRACE_MINUTES)

    def visibility(self, has_content: bool, missing: bool, since: Optional[str]) -> Tuple[bool, Optional[str]]:
        """ظهور الصف: مفيش إخفاء بسبب الترجمة خلاص.

        الصف اللي ملوش ترجمة بيظهر إنجليزي زي ما هو، وبيتسجل في
        `needs_translation` عشان يبان في شاشة «مشكلات الترجمة» في الأدمن.
        الإخفاء الوحيد الباقي: صف مالوش محتوى أصلًا.
        """
        if not has_content:
            return False, "no_content"
        return True, None

    # -- مواجهات الأبطال ---------------------------------------------------
    def sync_matchups(self) -> Dict[str, Any]:
        """مواجهات الأبطال: مصدر واحد مدموج، وكل علاقة معاها سبب من كيت البطلين.

        المصادر (بترتيب السلطة عند التعارض): علاقات الأبطال الرسمية في موقع
        اللعبة ← صفحات الكونتر في hokmeta ← بيانات hokmeta اللي عندنا ← قايمة
        المحرّر (بتأكد بس). كل علاقة بتتكتب مع وسم مصادرها، والسبب بيتحسب هنا
        مرة واحدة وبيتخزن في `matchupReasons` عشان الشاشة تعرضه فورًا.

        قايمة المحرّر لوحدها مابتدخلش: أي علاقة مش موجودة في مصدر تاني بتتسجل
        في التقرير وبتتسقط، عشان مفيش صف بيتعرض بتخمين.
        """
        source = fetch_hero_matchups()
        if not source:
            return {"error": "empty source"}

        columns = (
            "id,name,role,lane,skills,strengths,weaknesses,base_stats,"
            "goodAgainstHeroIds,weakAgainstHeroIds"
        )
        # عمود الأسباب بيتضاف بميجريشن؛ لو لسه مش موجود السحب بيكمل من غيره
        # بدل ما يفشل كله (العلاقات أهم من السبب).
        reasons_ready = True
        try:
            rows = self.read_table("heroes", columns + ",matchupReasons")
        except Exception as exc:  # noqa: BLE001
            reasons_ready = False
            print(f"⚠️ عمود matchupReasons مش موجود ({exc}) — العلاقات هتتكتب من غير أسباب")
            rows = self.read_table("heroes", columns)
        by_id = {str(row["id"]): row for row in rows}

        # قايمة المحرّر: بذرة قديمة بأقل سلطة، إلا الصف اللي طارق حفظه بنفسه
        # (admin_edited_at متسجل) — ده بيدخل admin فوق كل المصادر.
        editorial: Dict[str, Dict[str, Any]] = {}
        try:
            guide_rows = self.read_table(
                "hero_counter_guides", "hero_id,counter_hero_ids,is_visible,admin_edited_at"
            )
        except Exception:  # noqa: BLE001 - العمود بيتضاف بميجريشن
            guide_rows = self.read_table("hero_counter_guides", "hero_id,counter_hero_ids,is_visible")
        for guide in guide_rows:
            if guide.get("is_visible") is False:
                continue
            ids = [str(x) for x in (guide.get("counter_hero_ids") or []) if str(x).strip()]
            if ids:
                editorial[str(guide.get("hero_id"))] = {
                    "ids": ids,
                    "admin": bool(guide.get("admin_edited_at")),
                }

        sources, collect_report = hero_matchups.collect_sources(rows, source, editorial)
        final, conflicts = hero_matchups.merge_edges(sources)
        built = hero_matchups.build_matchup_rows(rows, final)

        updated = 0
        changed_edges = 0
        for hero_id, payload in built["rows"].items():
            row = by_id.get(hero_id)
            if not row:
                continue
            changes: Dict[str, Any] = {}
            for column in ("goodAgainstHeroIds", "weakAgainstHeroIds"):
                current = row.get(column) or []
                if isinstance(current, str):
                    try:
                        current = json.loads(current)
                    except ValueError:
                        current = []
                current_ids = [str(x) for x in current if str(x).strip()]
                incoming = payload[column]
                # بنكتب الأعمدة دايمًا: المقارنة كانت بتسيب قيم قديمة لو النوع
                # رجع من القراءة مختلف، والشاشات بتقرأ الأعمدة دي مباشرة.
                if sorted(current_ids) != sorted(incoming):
                    changed_edges += len(set(incoming) ^ set(current_ids))
                changes[column] = incoming
            if reasons_ready:
                current_reasons = row.get("matchupReasons") or {}
                if current_reasons != payload["matchupReasons"]:
                    changes["matchupReasons"] = payload["matchupReasons"]
            if changes:
                self.update_row("heroes", hero_id, changes)
                updated += 1

        # فحص بعد الكتابة: بنقرأ صفين ونتأكد إن الأعمدة بقت بالعدد اللي حسبناه،
        # عشان أي فشل كتابة يبان في تقرير السحب بدل ما يعدي صامت.
        verify: Dict[str, Any] = {}
        if self.apply:
            try:
                check = self.read_table("heroes", "id,goodAgainstHeroIds,weakAgainstHeroIds")
                got = {str(r["id"]): r for r in check}
                for hero_id in list(built["rows"])[:3]:
                    want = built["rows"][hero_id]
                    row_now = got.get(hero_id) or {}
                    verify[hero_id] = {
                        "good": [len(row_now.get("goodAgainstHeroIds") or []), len(want["goodAgainstHeroIds"])],
                        "weak": [len(row_now.get("weakAgainstHeroIds") or []), len(want["weakAgainstHeroIds"])],
                    }
            except Exception as exc:  # noqa: BLE001
                verify = {"error": str(exc)}

        return {
            "sourceHeroes": len(source),
            "heroes": built["stats"]["heroes"],
            "edges": built["stats"]["edges"],
            "levelA": sum(1 for tags in final.values() if hero_matchups.level_of(tags) == "A"),
            "levelB": sum(1 for tags in final.values() if hero_matchups.level_of(tags) == "B"),
            "conflicts": len(conflicts),
            "sourceOnlyReasons": built["stats"]["sourceOnlyReasons"],
            "reasonsWritten": reasons_ready,
            "updated": updated,
            "changedEdges": changed_edges,
            "collect": collect_report,
            "conflictSample": conflicts[:10],
            "adminFlips": hero_matchups.admin_flips(conflicts)[:40],
            "agreement": hero_matchups.agreement_stats(final, conflicts),
            "verify": verify,
        }

    # -- الترجمة -----------------------------------------------------------
    def translate_table(self, table: str, rows: List[Dict[str, Any]], columns: List[str]) -> Dict[str, Any]:
        """بيرجم النصوص اللي لسه من غير عربي، ويكتبها في نفس الصف.

        الترتيب: فرق (الصفوف اللي فيها نص إنجليزي من غير عربي) → ترجمة →
        فحص أمانة → كاش → كتابة → الظهور. الصف اللي مالوش اسم عربي بيفضل مخفي
        لحد ما يبقى له اسم؛ الصف الظاهر أصلًا مابيتخفيش بسبب فشل مؤقت في مزوّد.
        """
        if not self.translator.ready():
            return {"ready": False, "translated": 0, "needsTranslation": 0, "failures": []}
        # نجمع هاشات كل النصوص المطلوبة ونجيب ترجماتها في استعلام واحد —
        # بدل استعلام لكل نص (كانت مئات الاستعلامات في التشغيل).
        wanted_hashes: List[str] = []
        for row in rows:
            for column in columns:
                value = row.get(column)
                if value is None:
                    continue
                for _path, english in walk_missing(value):
                    wanted_hashes.append(source_hash(english))
        if wanted_hashes:
            self.translator.prefetch(wanted_hashes)

        if not self.apply:
            # وضع الفحص مايترجمش: الترجمة كتابة، والفحص بيقيس بس. من غير كده
            # الفحص بيكلّم المزوّد على كل نص ناقص (مئات النداءات) ويقعد نص ساعة.
            return {
                "ready": self.translator.ready(),
                "translated": 0,
                "needsTranslation": len(wanted_hashes),
                "dryRun": True,
                "samples": [],
                "failures": [],
            }

        translated: List[Dict[str, str]] = []
        needs = 0
        for row in rows:
            changes: Dict[str, Any] = {}
            for column in columns:
                value = row.get(column)
                if value is None:
                    continue
                for path, english in walk_missing(value):
                    arabic, info = self.translator.translate(english, column, table, row["id"])
                    if not arabic:
                        needs += 1
                        continue
                    target = changes.get(column)
                    if target is None:
                        target = json.loads(json.dumps(value, ensure_ascii=False))
                        changes[column] = target
                    set_in(target, path, arabic)
                    translated.append(
                        {"id": row["id"], "field": column, "en": english[:90], "ar": arabic[:90]}
                    )
            if changes:
                # مفيش إخفاء بسبب الترجمة: الصف بيظهر بالإنجليزي لحد ما العربي
                # يتكتب، والقرار ده مش قرار السحب.
                self.update_row(table, row["id"], changes)
        return {
            "ready": True,
            "translated": len(translated),
            "needsTranslation": needs,
            "apiCalls": self.translator.api_calls,
            "cacheHits": self.translator.cache_hits,
            "samples": translated[:6],
            "failures": self.translator.failures[-10:],
        }

    # -- وصف المعدة بالعربي ---------------------------------------------
    def fill_short_descriptions(self) -> Dict[str, Any]:
        """بيكتب وصف المعدة العربي من النص الإنجليزي اللي في `source_description`.

        قواعد:
          - وصف عربي موجود أصلًا مابيتلمسش (مكتوب بإيد أو في seed).
          - الترجمة اللي تفشل مابتسيبش الحقل فاضي: النص الإنجليزي بينزل زي ما
            هو و`needs_translation` بيترفع، فالشاشة بتعرض حاجة والتقرير بيقراها.
          - الصفوف اللي `needs_translation` بتاعتها true بتتحاول تاني في كل سحب،
            وأول ما الترجمة تنجح بترجع عربي والعلم بينزل.
        """
        rows = self.read_table_optional(
            "equipment",
            "id,short_description,source_description",
            "needs_translation",
        )
        pending: List[Dict[str, Any]] = []
        for row in rows:
            english = (row.get("source_description") or "").strip()
            if not english:
                continue
            arabic = (row.get("short_description") or "").strip()
            if arabic and not row.get("needs_translation"):
                continue
            pending.append(row)
        if not pending:
            return {"translated": 0, "fallback": 0, "pending": 0, "ready": self.translator.ready()}

        wanted = [
            (row["source_description"].strip(), "short_description", "equipment", row["id"])
            for row in pending
        ]
        results = (
            self.translator.translate_many(wanted)
            if self.translator.ready()
            else [None] * len(wanted)
        )
        translated = 0
        fallback = 0
        for row, arabic in zip(pending, results):
            english = row["source_description"].strip()
            if arabic:
                self.update_row(
                    "equipment",
                    row["id"],
                    {"short_description": arabic, "needs_translation": False},
                )
                translated += 1
            else:
                self.update_row(
                    "equipment",
                    row["id"],
                    {"short_description": english, "needs_translation": True},
                )
                fallback += 1
        return {
            "translated": translated,
            "fallback": fallback,
            "pending": len(pending),
            "ready": self.translator.ready(),
            "failures": self.translator.failures[-5:],
        }

    # -- الصفوف اللي المصدر شالها -----------------------------------------
    def previous_stale(self) -> Dict[str, Any]:
        """حالة الإخفاء من التشغيل اللي قبله، من `sync_runs.details`.

        تشغيل الفحص والتشغيل اللي فيه خطأ مابيتحسبوش — عشان «غايب في تشغيلين»
        يعني تشغيلين حقيقيين، مش فحص زيادة.
        """
        if self._previous_stale is None:
            self._previous_stale = {}
            try:
                rows = (
                    self.client.table("sync_runs")
                    .select("details")
                    .eq("source", "game_data")
                    .eq("ok", True)
                    .neq("mode", "check")
                    .order("started_at", desc=True)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                self._previous_stale = ((rows[0] or {}).get("details") or {}).get("stale") or {}
            except Exception as exc:  # noqa: BLE001 - السجل مش حرج للسحب نفسه
                print(f"⚠️ تعذر قراءة سجل التشغيل السابق: {exc}")
        return self._previous_stale

    @staticmethod
    def stale_ids(
        db_rows: List[Dict[str, Any]], present_ids, keep_ids: Optional[set] = None
    ) -> List[str]:
        """صفوف مربوطة بمصدر و id بتاعها مش موجود في المصدر الحالي.

        `keep_ids` = ids الكتالوج الرسمي (pvp.qq.com). الصف اللي لسه في
        الكتالوج الرسمي مش «اتشال» — يمكن يكون لسه مالهوش بيانات في المصدر
        العالمي، فمابيتحسبش غايب.
        """
        present = set(present_ids) | set(keep_ids or ())
        return sorted(
            r["id"] for r in db_rows if r.get("source_id") and r["source_id"] not in present
        )

    def hide_stale(
        self,
        table: str,
        kind: str,
        stale: List[str],
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """صف غاب عن المصدر: بيفضل زي ما هو — مفيش إخفاء ولا حذف.

        القاعدة الثابتة: أي صف موجود عندنا ومش موجود في المصدر يفضل ظاهر زي ما
        هو، وبيتسجل في تقرير التشغيل كـ«مرشح للمسح» (اسم + id + سبب) ويتعرض على
        صاحب البيانات. المسح الفعلي ليه وضع لوحده (`--prune`) بأمر صريح وقايمة
        ids موافق عليها. السبب: المصدر ممكن يكون ناقص مؤقتًا، وإخفاء معدة شغالة
        في اللعبة أسوأ من سيبها.
        """
        prev = self.previous_stale().get(kind) or {}
        already_hidden = set(prev.get("hidden") or [])
        if stale:
            print(
                f"  ⚠️ {len(stale)} صف في القاعدة ومش في المصدر — سايبهم زي ما هم: "
                + ", ".join(stale[:8])
            )
        by_id = {r["id"]: r for r in (rows or [])}
        candidates: List[Dict[str, Any]] = []
        for row_id in stale:
            row = by_id.get(row_id) or {}
            name = row.get("name")
            if not isinstance(name, dict):
                name = {}
            candidates.append(
                {
                    "id": row_id,
                    "name": (name.get("en") or "").strip() or row_id,
                    "nameAr": (name.get("ar") or "").strip() or None,
                    "lastSeen": row.get("source_synced_at"),
                    "why": "غايب عن المصدر",
                }
            )
        return {
            "candidates": stale,
            "candidateNames": candidates,
            "grace": [],
            "hiddenNow": [],
            "hidden": sorted(already_hidden),
            "keptVisible": sorted(stale),
        }

    def prune_rows(self, approved: List[str]) -> Dict[str, Any]:
        """مسح الصفوف الموافق عليها بس، واللي غايبة عن المصدر فعلًا.

        بيتنادى من وضع `--prune` بس. أي id في القايمة ومش في القاعدة، أو لسه
        موجود في المصدر، بيترفض ويتسجل سببه — مابيتحذفش. ولو المصدر مارجعش
        (شبكة/شكل مختلف) المسح بيتوقف كله بدل ما يحذف بالغلط.
        """
        wanted = {str(x).strip() for x in approved if str(x).strip()}
        tables = (
            ("equipment", "items", fetch_items),
            ("talents", "arcana", fetch_arcana),
            ("spells", "spells", fetch_spells),
        )
        deleted: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        candidates: Dict[str, List[str]] = {}
        in_db: set = set()
        for table, kind, fetcher in tables:
            db_rows = self.read_table(table, "id,name,source_id")
            names = self.names_by_id(db_rows)
            try:
                source_ids = {row["source_id"] for row in fetcher()}
            except Exception as exc:  # noqa: BLE001 - مسح بلا مصدر = خطر
                raise RuntimeError(f"{table}: تعذر قراءة المصدر ({exc}) — المسح اتوقف") from exc
            stale = set(self.stale_ids(db_rows, source_ids))
            candidates[kind] = sorted(stale)
            for row_id in sorted(wanted & {row["id"] for row in db_rows}):
                in_db.add(row_id)
                if row_id not in stale:
                    rejected.append({"id": row_id, "table": table, "why": "لسه موجود في المصدر"})
                    continue
                self.delete_row(table, row_id)
                deleted.append({"id": row_id, "table": table, "name": names.get(row_id) or row_id})
        for row_id in sorted(wanted - in_db):
            rejected.append({"id": row_id, "table": None, "why": "مش موجود في القاعدة"})
        return {
            "approved": sorted(wanted),
            "deleted": deleted,
            "rejected": rejected,
            "candidates": candidates,
        }

    def guard_duplicates(
        self, table: str, kind: str, rows: List[Dict[str, Any]], icon_col: str, stats_col: str
    ) -> Dict[str, Any]:
        """حارس التكرار: نفس المعدة/الأركانا مرتين = واحدة ظاهرة بس.

        الإشارة القوية هي الأيقونة + الإحصاءات: اللعبة بتدي نفس المعدة نفس
        الأيقونة ونفس الأرقام حتى لو غيّرت اسمها أو رجّعت id جديد، وده بالظبط
        شكل التكرار اللي بيتسلل من المصدر. الاسم المطابق لوحده تكرار برضه.
        الإحصاءات لوحدها مش إشارة — أحذية كتير بتشترك في نفس السطر.

        بيخفي الأحدث (تاريخ الإنشاء الأكبر) وبيسيب الأقدم، ومابيحذفش حاجة.
        """
        def prepared(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not row.get("is_visible"):
                return None
            label = row.get("name") if isinstance(row.get("name"), dict) else {}
            return {
                "id": row["id"],
                "name": norm_name((label or {}).get("en") or ""),
                "nameEn": ((label or {}).get("en") or "").strip(),
                "nameAr": ((label or {}).get("ar") or "").strip() or None,
                "icon": icon_key(row.get(icon_col)),
                "stats": stat_signature(row.get(stats_col)),
                "created": str(row.get("created_at") or "9999"),
            }

        pool = [p for p in (prepared(r) for r in rows) if p]
        groups: Dict[tuple, List[Dict[str, Any]]] = {}
        for row in pool:
            if row["icon"] and row["stats"]:
                groups.setdefault(("icon+stats", row["icon"], row["stats"]), []).append(row)
            if row["name"]:
                groups.setdefault(("name", row["name"]), []).append(row)

        findings: List[Dict[str, Any]] = []
        already_hidden: set = set()
        for key, members in groups.items():
            if len(members) < 2:
                continue
            members.sort(key=lambda r: (r["created"], r["id"]))
            keep = members[0]
            for dup in members[1:]:
                if dup["id"] in already_hidden:
                    continue
                already_hidden.add(dup["id"])
                self.hide_row(table, dup["id"], "duplicate")
                findings.append(
                    {
                        "kept": keep["id"],
                        "hidden": dup["id"],
                        "name": dup.get("nameEn") or dup["id"],
                        "nameAr": dup.get("nameAr"),
                        "why": "same name" if key[0] == "name" else "same icon + same stats",
                        "icon": dup["icon"],
                        "stats": dup["stats"],
                    }
                )
        return {"checked": len(pool), "found": findings, "hiddenNow": [f["hidden"] for f in findings] if self.apply else []}

    # -- المعدات -----------------------------------------------------------
    def resolve_name_ar(
        self, table: str, name_en: str, row_id: str, db_arabic: Dict[str, Any]
    ) -> Tuple[Optional[str], str]:
        """الاسم العربي: القاموس الأول، وبعده الترجمة الآلية.

        الصف مابيتوقفش على الترجمة. الترجمة هي المسار الافتراضي، والإنجليزي
        بيظهر بس لو الترجمة فشلت فعلًا (مزود واقع أو بيرجّع فاضي)، والاسم
        العربي بيتعدّل بعدين من لوحة الإدارة. اللي ممنوع إن صف جديد يستنى.
        """
        arabic, how = translate_name(table, name_en, self.glossary, db_arabic)
        if arabic:
            return arabic, how
        if self.translator.ready():
            translated, _info = self.translator.translate(name_en, "name", table, row_id)
            if translated:
                return translated, "gemini"
        return None, "none"

    def hubgame_extras(
        self,
        existing: List[Dict[str, Any]],
        db_rows: List[Dict[str, Any]],
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """معدات hub-game اللي المصدر الأول ناقصها — بمعرّف لعبة حقيقي.

        المصدر الأول (hokmeta) ناقصه 5 معدات موجودة في اللعبة (منهم 3 في
        الكتالوج الرسمي بالأسعار والسمات نفسها). بنجيبها من hub-game، وبنطابق
        id اللعبة من الكتالوج الرسمي بالسعر + بصمة السمات؛ اللي مابيتطابقش
        بيتسجل في التقرير بدل ما يدخل بمعرّف مخترع.
        """
        if rows is None:
            rows = fetch_hubgame_items()
        if not rows:
            return []
        # المقارنة مع قايمة المصدر (بعد الملحقات) بس — مش مع القاعدة. عشان
        # المعدات دي تفضل جزء من المصدر في كل تشغيل، وإلا تتحسب «غايبة عن
        # المصدر» وتتخفي بعد تشغيلين.
        known = {norm_name(row["name_en"]) for row in existing}
        extras = [row for row in rows if norm_name(row["name_en"]) not in known]
        if not extras:
            return []
        catalog = fetch_official_item_catalog() if self.apply else []
        out: List[Dict[str, Any]] = []
        unresolved: List[Dict[str, Any]] = []
        for row in extras:
            attributes = parse_attributes(row["description"])
            source_id, how = resolve_official_id(row["gold"], attributes, catalog)
            if not source_id:
                unresolved.append({"name": row["name_en"], "gold": row["gold"], "why": how})
                continue
            out.append(
                {
                    "source_id": source_id,
                    "name_en": row["name_en"],
                    "name_zh": None,
                    "gold": row["gold"],
                    "type": None,
                    "level": None,
                    "description": row["description"],
                    "passives": [],
                    "icon": ITEM_ICON.format(source_id),
                }
            )
        self.report["hubgameExtras"] = {
            "candidates": len(extras),
            "added": [row["name_en"] for row in out],
            "unresolved": unresolved,
        }
        if unresolved:
            print(f"  ⚠️ معدات في hub-game من غير id رسمي مطابق: {unresolved}")
        return out

    def sync_items(
        self, category_map: Dict[str, Dict[str, str]], official_ids: Optional[set] = None
    ) -> Dict[str, Any]:
        source_rows = fetch_items()
        mirror_ids = {row["source_id"] for row in source_rows}
        supplements = [row for row in load_supplements() if row["source_id"] not in mirror_ids]
        source_rows = source_rows + supplements
        db_rows = self.read_table(
            "equipment",
            "id,name,cost,category,image_url,attributes,passives,item_level,is_visible,source_id,source_hash,source_description,season_key,source_synced_at",
        )
        # المعدات الموسمية (زي «النصل الزئبقي» في موسم 17) صفوف بيديرها التطبيق:
        # مفتاح موسم + تاريخ انتهاء، ومش موجودة في أي مصدر. بنشيلها من القايمة
        # هنا عشان السحب ما يلمسهاش، وما يعتبرهاش «في الداتابيز ومش في المصدر»،
        # وما يخفيهاش كتكرار ولا يحاول يترجمها.
        db_rows = [r for r in db_rows if not r.get("season_key")]
        by_source_id = {r["source_id"]: r for r in db_rows if r.get("source_id")}
        by_name = {norm_name((r.get("name") or {}).get("en")): r for r in db_rows}
        claimed: set = set()
        inserts: List[Dict[str, Any]] = []
        updates: List[Dict[str, Any]] = []
        renames: List[Dict[str, str]] = []
        unchanged = 0
        used_ids = {r["id"] for r in db_rows}

        db_arabic = {
            norm_name((r.get("name") or {}).get("en")): (r.get("name") or {}).get("ar")
            for r in db_rows
            if (r.get("name") or {}).get("ar")
        }
        translated: List[Dict[str, str]] = []
        needs_translation: List[str] = []

        hub_rows = fetch_hubgame_items()
        hub_attributes = {
            norm_name(row["name_en"]): parse_attributes(row["description"]) for row in hub_rows
        }
        hub_by_name = {norm_name(row["name_en"]): row for row in hub_rows}
        filled_from_hub: List[Dict[str, Any]] = []
        extras = self.hubgame_extras(source_rows, db_rows, hub_rows)
        if extras:
            source_rows = source_rows + extras

        attributes_fixed: List[Dict[str, Any]] = []
        price_fixed: List[Dict[str, Any]] = []
        passives_fixed: List[Dict[str, Any]] = []
        kept_only_in_db: List[Dict[str, Any]] = []
        description_fixed: List[Dict[str, Any]] = []
        category_fixed: List[Dict[str, Any]] = []
        plan = build_match_plan(source_rows, db_rows, by_source_id, by_name)
        for source in source_rows:
            matched = plan.get(source["source_id"])
            row, how = (matched[0], matched[1]) if matched else (None, None)
            source_hash = digest(
                {
                    "id": source["source_id"],
                    "name": source["name_en"],
                    "gold": source["gold"],
                    "type": source["type"],
                    "level": source["level"],
                    "icon": source["icon"],
                    "description": source["description"],
                    "passives": source["passives"],
                }
            )

            if row is None:
                row_id = slugify(source["name_en"])
                if row_id in used_ids:
                    row_id = f"{row_id}_{source['source_id']}"
                used_ids.add(row_id)
                category = pick_category(source, category_map)
                arabic, ar_how = self.resolve_name_ar("items", source["name_en"], row_id, db_arabic)
                if arabic:
                    translated.append({"id": row_id, "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
                inserts.append(
                    {
                        "id": row_id,
                        "name": {"en": source["name_en"], "ar": arabic} if arabic else {"en": source["name_en"]},
                        "cost": source["gold"],
                        "image_url": source["icon"],
                        "item_level": str(source["level"]) if source["level"] is not None else None,
                        "category": [category] if category else None,
                        # [] مش None: المعدة اللي مالهاش سمات خالص (معدات
                        # الأدغال الابتدائية) بتتسجل «فاضية» مش «ناقصة».
                        "attributes": merge_source_attributes(
                            parse_attributes(source["description"]),
                            hub_attributes.get(norm_name(source["name_en"])),
                        )
                        or [],
                        "passives": parse_passives(source["passives"]),
                        "source_description": (source["description"] or "").strip() or None,
                        # الصف الجديد بيظهر على طول. الترجمة اللي لسه ماجتش
                        # بتتسجل في needs_translation — مفيش إخفاء بسبب الترجمة.
                        "is_visible": True,
                        "needs_translation": bool(not arabic) or passives_missing_arabic(parse_passives(source["passives"])),
                        "source_id": source["source_id"],
                        "source_synced_at": self.now,
                        "source_hash": source_hash,
                    }
                )
                if source.get("row"):
                    # صف كامل من source_supplements.json (إحصاءات وباسيف
                    # بالعربي على نمط العائلة) — بيغلب القيم المشتقة.
                    inserts[-1].update(source["row"])
                continue

            claimed.add(id(row))
            # البصمة مطابقة = مفيش كتابة. بس لو الصف لسه من غير اسم عربي
            # (اتضاف قبل ما القاموس يغطيه) بنكمّل عشان الترجمة تتطبق عليه.
            # إحصاءات المصدر الأول + اللي المصدر التاني بيقوله وهو ساكت عنه.
            desired_attributes = merge_source_attributes(
                parse_attributes(source["description"]),
                hub_attributes.get(norm_name(source["name_en"])),
            )
            merged_attributes = merge_attributes(row.get("attributes"), desired_attributes)
            price_wrong = source["gold"] is not None and row.get("cost") != source["gold"]
            # المقارنة حقل-بحقل قبل تخطي الصف: البصمة (`source_hash`) ممكن تكون
            # مطابقة والنص المخزّن قديم (كتب مرة واحدة زمان وساب قيمة أقدم)،
            # فالتخطي بالبصمة لوحدها بيسيب الغلط للأبد.
            desired_category = pick_category(source, category_map)
            parsed_passives, passives_only_in_db = merge_passives(
                row.get("passives"), parse_passives(source["passives"])
            )
            # المصدر الأساسي ساكت والصف فاضي عندنا؟ hub-game بيكمّل — إضافة
            # للحقل الفاضي بس، ومفيش استبدال لأي نص موجود.
            if not parsed_passives and not (row.get("passives") or []):
                hub_skill = str(
                    (hub_by_name.get(norm_name(source["name_en"])) or {}).get("passive_text") or ""
                ).strip()
                if hub_skill:
                    head_text = hub_skill.split(":")[0].strip() or hub_skill[:40]
                    parsed_passives = [
                        {"name": {"en": head_text}, "description": {"en": hub_skill}}
                    ]
                    filled_from_hub.append(
                        {"id": row["id"], "field": "passives", "source": "hub-game", "text": hub_skill[:120]}
                    )
            desired_description = (source["description"] or "").strip()
            category_wrong = bool(desired_category) and category_signature(
                [desired_category]
            ) != category_signature(row.get("category"))
            passives_wrong = bool(parsed_passives) and passive_signature(
                parsed_passives
            ) != passive_signature(row.get("passives"))
            for name_only in passives_only_in_db:
                kept_only_in_db.append({"id": row["id"], "passive": name_only})
            description_wrong = bool(desired_description) and desired_description != str(
                row.get("source_description") or ""
            ).strip()
            if (
                row.get("source_id") == source["source_id"]
                and row.get("source_hash") == source_hash
                and (row.get("name") or {}).get("ar")
                and merged_attributes is None
                and not price_wrong
                and not category_wrong
                and not passives_wrong
                and not description_wrong
            ):
                unchanged += 1
                continue

            changes: Dict[str, Any] = {
                "source_id": source["source_id"],
                "source_synced_at": self.now,
                "source_hash": source_hash,
            }
            if not row.get("source_id"):
                # أول مرة يتعرف على الصف: بنسجل الـid بس (من غير لمس أي محتوى).
                pass
            name_patch = merge_localized(row.get("name"), source["name_en"], drop_stale_arabic=False)
            if name_patch:
                changes["name"] = name_patch
            elif how and how.startswith("rename") and (row.get("name") or {}).get("en") != source["name_en"]:
                # اللعبة غيّرت الاسم (Winter → Amble - Winter): بنحدّث الإنجليزي
                # والعربي بيفضل زي ما هو لأنه ترجمة المعنى الأصلي.
                merged = dict(row.get("name") or {})
                merged["en"] = source["name_en"]
                changes["name"] = merged
                renames.append(
                    {
                        "id": row["id"],
                        "from": (row.get("name") or {}).get("en") or "",
                        "to": source["name_en"],
                    }
                )
            if not (row.get("name") or {}).get("ar"):
                arabic, ar_how = self.resolve_name_ar("items", source["name_en"], row["id"], db_arabic)
                if arabic:
                    merged = dict(changes.get("name") or row.get("name") or {})
                    merged["ar"] = arabic
                    merged.setdefault("en", source["name_en"])
                    changes["name"] = merged
                    changes["is_visible"] = True
                    translated.append({"id": row["id"], "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
            # السعر والمستوى والإحصاءات حقائق من المصدر: بتتصلح لما تختلف، مش
            # بس لما تكون فاضية. القاعدة القديمة (املا الفاضي بس) هي اللي خلّت
            # قيم قديمة غلط تفضل في القاعدة من غير ما حد ياخد باله.
            if price_wrong:
                changes["cost"] = source["gold"]
                price_fixed.append({"id": row["id"], "from": row.get("cost"), "to": source["gold"]})
            if source["level"] is not None and str(row.get("item_level") or "") != str(source["level"]):
                changes["item_level"] = str(source["level"])
            if merged_attributes is not None:
                changes["attributes"] = merged_attributes
                attributes_fixed.append(
                    {
                        "id": row["id"],
                        "from": [f"{(a.get('name') or {}).get('en')}={a.get('value')}" for a in (row.get("attributes") or [])],
                        "to": [f"{(a.get('name') or {}).get('en')}={a.get('value')}" for a in merged_attributes],
                    }
                )
            if source["icon"]:
                current_value = row.get("image_url")
                if current_value in (None, ""):
                    changes["image_url"] = source["icon"]
                elif not is_official_icon(current_value) and is_official_icon(source["icon"]):
                    # أيقونة مستضافة عند طرف تالت (hotlink) بتتبدل بأيقونة
                    # الـCDN الرسمي، عشان ماتبقاش معتمدة على موقع حد تاني.
                    changes["image_url"] = source["icon"]
            if category_wrong:
                changes["category"] = [desired_category]
                category_fixed.append(
                    {
                        "id": row["id"],
                        "name": source["name_en"],
                        "from": [c.get("en") for c in (row.get("category") or []) if isinstance(c, dict)],
                        "to": [desired_category.get("en")],
                    }
                )
            if passives_wrong:
                changes["passives"] = parsed_passives
                passives_fixed.append(
                    {
                        "id": row["id"],
                        "name": source["name_en"],
                        "from": [
                            f"{entry.get('name') or ''}: {entry.get('description') or ''}"
                            for entry in (row.get("passives") or [])
                            if isinstance(entry, dict)
                        ],
                        "to": [
                            f"{(entry.get('name') or {}).get('en') or ''}: "
                            f"{(entry.get('description') or {}).get('en') or ''}"
                            for entry in parsed_passives
                        ],
                    }
                )
            if description_wrong:
                changes["source_description"] = desired_description
                description_fixed.append(
                    {
                        "id": row["id"],
                        "name": source["name_en"],
                        "from": str(row.get("source_description") or "")[:200],
                        "to": desired_description[:200],
                    }
                )

            # علامة «محتاج ترجمة» لشاشة الأدمن: أي نص لسه إنجليزي في الصف.
            final_name = changes.get("name") or row.get("name") or {}
            final_passives = parsed_passives if parsed_passives else (row.get("passives") or [])
            final_sd = changes.get("short_description")
            if final_sd is None:
                final_sd = row.get("short_description")
            sd_text = final_sd.get("ar") if isinstance(final_sd, dict) else final_sd
            # ar_stale = العربي قديم والمراجعة مطلوبة (الترجمة كانت يدوية والإنجليزي اتغير).
            stale_arabic = bool(isinstance(final_name, dict) and final_name.get("ar_stale")) or any(
                isinstance(entry.get(field), dict) and entry[field].get("ar_stale")
                for entry in (final_passives or [])
                if isinstance(entry, dict)
                for field in ("name", "description")
            )
            changes["needs_translation"] = bool(
                stale_arabic
                or not (final_name.get("ar") if isinstance(final_name, dict) else "")
                or passives_missing_arabic(final_passives)
                or (isinstance(sd_text, str) and sd_text.strip() and not re.search(r"[\u0600-\u06FF]", sd_text))
            )
            updates.append({"id": row["id"], "changes": changes})

        for entry in updates:
            self.update_row("equipment", entry["id"], entry["changes"])
        self.insert_rows("equipment", inserts)
        duplicates = self.guard_duplicates(
            "equipment", "items", db_rows + inserts, "image_url", "attributes"
        )

        matched = len(claimed)
        unmatched_db = [r["id"] for r in db_rows if id(r) not in claimed]
        stale = self.hide_stale(
            "equipment",
            "items",
            self.stale_ids(db_rows, (s["source_id"] for s in source_rows), official_ids),
            db_rows,
        )
        # وصف المعدة العربي: بيتكتب هنا وقت المزامنة، مش بإيد في seed.
        descriptions = self.fill_short_descriptions()
        return {
            "sourceCount": len(source_rows),
            "sourceIds": [s["source_id"] for s in source_rows],
            "dbCountBefore": len(db_rows),
            "matched": matched,
            "added": len(inserts),
            "updated": len(updates),
            "unchanged": unchanged,
            "addedNames": [r["name"]["en"] for r in inserts if r.get("name")],
            "renames": renames,
            "translated": translated,
            "needsTranslation": needs_translation,
            "inDbNotInSource": unmatched_db,
            "stale": stale,
            "duplicates": duplicates,
            "attributesFixed": attributes_fixed,
            "priceFixed": price_fixed,
            "passivesFixed": passives_fixed,
            "passivesKeptOnlyInDb": kept_only_in_db,
            "filledFromHubGame": filled_from_hub,
            "descriptionFixed": description_fixed,
            "categoryFixed": category_fixed,
            "descriptions": descriptions,
            "unknownStatLabels": unknown_stat_labels(source_rows),
        }

    # -- الأركانا ----------------------------------------------------------
    def sync_arcana(self, official_ids: Optional[set] = None) -> Dict[str, Any]:
        source_rows = fetch_arcana()
        db_rows = self.read_table(
            "talents", "id,name,icon_url,arcana_color,arcana_type,max_level,quantity,benefits,is_visible,source_id,source_hash,emblem_id,source_synced_at"
        )
        by_source_id = {r["source_id"]: r for r in db_rows if r.get("source_id")}
        by_name = {norm_name((r.get("name") or {}).get("en")): r for r in db_rows if r.get("name")}
        claimed: set = set()
        inserts: List[Dict[str, Any]] = []
        updates: List[Dict[str, Any]] = []
        unchanged = 0
        used_ids = {r["id"] for r in db_rows}
        color_by_prefix = self._learn_arcana_colors(source_rows, db_rows, by_name)
        db_arabic = {
            norm_name((r.get("name") or {}).get("en")): (r.get("name") or {}).get("ar")
            for r in db_rows
            if (r.get("name") or {}).get("ar")
        }
        translated: List[Dict[str, str]] = []
        needs_translation: List[str] = []

        for source in source_rows:
            row = by_source_id.get(source["source_id"])
            if row is None:
                row = by_name.get(norm_name(source["name_en"]))
                if row is not None and id(row) in claimed:
                    row = None
            source_hash = digest(
                {
                    "id": source["source_id"],
                    "name": source["name_en"],
                    "stat": source["stat"],
                    "icon": source["icon"],
                    "level": source["level"],
                }
            )

            if row is None:
                row_id = slugify(source["name_en"])
                if row_id in used_ids:
                    row_id = f"{row_id}_{source['source_id']}"
                used_ids.add(row_id)
                color = color_by_prefix.get(source["source_id"][:1])
                arabic, ar_how = self.resolve_name_ar("arcana", source["name_en"], row_id, db_arabic)
                if arabic:
                    translated.append({"id": row_id, "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
                inserts.append(
                    {
                        "id": row_id,
                        "name": {"en": source["name_en"], "ar": arabic} if arabic else {"en": source["name_en"]},
                        "icon_url": source["icon"],
                        "arcana_color": color,
                        "arcana_type": color,
                        "max_level": source["level"],
                        "quantity": 10,
                        "benefits": localize(source["stat"]),
                        "is_visible": True,
                        "source_id": source["source_id"],
                        "source_synced_at": self.now,
                        "source_hash": source_hash,
                    }
                )
                continue

            claimed.add(id(row))
            # البصمة مطابقة = مفيش كتابة. بس لو الصف لسه من غير اسم عربي
            # (اتضاف قبل ما القاموس يغطيه) بنكمّل عشان الترجمة تتطبق عليه.
            desired_color = color_by_prefix.get(source["source_id"][:1])
            color_wrong = bool(desired_color) and (
                row.get("arcana_color") != desired_color or row.get("arcana_type") != desired_color
            )
            level_wrong = source["level"] is not None and str(row.get("max_level") or "") != str(
                source["level"]
            )
            quantity_wrong = row.get("quantity") != 10
            if (
                row.get("source_id") == source["source_id"]
                and row.get("source_hash") == source_hash
                and (row.get("name") or {}).get("ar")
                and not color_wrong
                and not level_wrong
                and not quantity_wrong
            ):
                unchanged += 1
                continue

            changes: Dict[str, Any] = {
                "source_id": source["source_id"],
                "source_synced_at": self.now,
                "source_hash": source_hash,
            }
            name_patch = merge_localized(row.get("name"), source["name_en"], drop_stale_arabic=False)
            if name_patch:
                changes["name"] = name_patch
            if not (row.get("name") or {}).get("ar"):
                arabic, ar_how = self.resolve_name_ar("arcana", source["name_en"], row["id"], db_arabic)
                if arabic:
                    merged = dict(changes.get("name") or row.get("name") or {})
                    merged["ar"] = arabic
                    merged.setdefault("en", source["name_en"])
                    changes["name"] = merged
                    changes["is_visible"] = True
                    translated.append({"id": row["id"], "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
            if not row.get("icon_url"):
                changes["icon_url"] = source["icon"]
            elif not is_official_icon(row.get("icon_url")):
                # أركانا الأيقونات بتاعتها كانت مستضافة عند zilliongamer؛
                # بنستبدلها بأيقونة Symbol من CDN اللعبة الرسمي.
                changes["icon_url"] = source["icon"]
            if color_wrong:
                changes["arcana_color"] = desired_color
                changes["arcana_type"] = desired_color
            if level_wrong:
                changes["max_level"] = source["level"]
            if quantity_wrong:
                changes["quantity"] = 10
            benefits_patch = merge_localized(
                row.get("benefits"),
                source["stat"],
                keep_arabic=str(((row.get("benefits") or {}) or {}).get("en") or "").strip()
                in self.human_translation_texts(),
            )
            if benefits_patch:
                changes["benefits"] = benefits_patch
            updates.append({"id": row["id"], "changes": changes})

        for entry in updates:
            self.update_row("talents", entry["id"], entry["changes"])
        self.insert_rows("talents", inserts)
        duplicates = self.guard_duplicates(
            "talents", "arcana", db_rows + inserts, "icon_url", "benefits"
        )

        unmatched_db = [
            r["id"]
            for r in db_rows
            if id(r) not in claimed and not r.get("emblem_id") and r.get("arcana_color")
        ]
        stale = self.hide_stale(
            "talents",
            "arcana",
            self.stale_ids(db_rows, (s["source_id"] for s in source_rows), official_ids),
            db_rows,
        )
        return {
            "sourceCount": len(source_rows),
            "sourceIds": [s["source_id"] for s in source_rows],
            "dbCountBefore": len(db_rows),
            "matched": len(claimed),
            "added": len(inserts),
            "updated": len(updates),
            "unchanged": unchanged,
            "addedNames": [r["name"]["en"] for r in inserts if r.get("name")],
            "translated": translated,
            "needsTranslation": needs_translation,
            "inDbNotInSource": unmatched_db,
            "stale": stale,
            "duplicates": duplicates,
        }

    def _learn_arcana_colors(
        self,
        source_rows: List[Dict[str, Any]],
        db_rows: List[Dict[str, Any]],
        by_name: Dict[str, Dict[str, Any]],
    ) -> Dict[str, str]:
        """بادئة الـid ← اللون، بالتعلم من الصفوف المطابقة الموجودة."""
        votes: Dict[str, Dict[str, int]] = {}
        for source in source_rows:
            row = by_name.get(norm_name(source["name_en"]))
            color = (row or {}).get("arcana_color")
            if color:
                prefix = source["source_id"][:1]
                votes.setdefault(prefix, {})
                votes[prefix][color] = votes[prefix].get(color, 0) + 1
        learned = {prefix: max(counter.items(), key=lambda p: p[1])[0] for prefix, counter in votes.items()}
        # احتياطي لما مفيش صفوف مطابقة: 1=أحمر 2=أخضر 3=أزرق (نفس ترتيب اللعبة).
        for prefix, color in (("1", "red"), ("2", "green"), ("3", "blue")):
            learned.setdefault(prefix, color)
        return learned

    # -- التعويذات ---------------------------------------------------------
    def sync_spells(self, official_ids: Optional[set] = None) -> Dict[str, Any]:
        source_rows = fetch_spells()
        db_rows = self.read_table(
            "spells", "id,name,image_url,cooldown,description,is_visible,source_id,source_hash,source_synced_at"
        )
        by_source_id = {r["source_id"]: r for r in db_rows if r.get("source_id")}
        by_name = {norm_name((r.get("name") or {}).get("en")): r for r in db_rows if r.get("name")}
        by_id = {r["id"]: r for r in db_rows}
        claimed: set = set()
        inserts: List[Dict[str, Any]] = []
        updates: List[Dict[str, Any]] = []
        renames: List[Dict[str, str]] = []
        unchanged = 0
        used_ids = {r["id"] for r in db_rows}
        db_arabic = {
            norm_name((r.get("name") or {}).get("en")): (r.get("name") or {}).get("ar")
            for r in db_rows
            if (r.get("name") or {}).get("ar")
        }
        translated: List[Dict[str, str]] = []
        needs_translation: List[str] = []

        for source in source_rows:
            row = by_source_id.get(source["source_id"]) or by_name.get(norm_name(source["name_en"]))
            if row is None:
                row = by_id.get(source["slug"])
            if row is not None and id(row) in claimed:
                row = None
            source_hash = digest(
                {
                    "id": source["source_id"],
                    "name": source["name_en"],
                    "slug": source["slug"],
                    "cooldown": source["cooldown"],
                    "description": source["description"],
                }
            )

            if row is None:
                row_id = source["slug"] or slugify(source["name_en"])
                if row_id in used_ids:
                    row_id = f"{row_id}_{source['source_id']}"
                used_ids.add(row_id)
                arabic, ar_how = self.resolve_name_ar("spells", source["name_en"], row_id, db_arabic)
                if arabic:
                    translated.append({"id": row_id, "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
                inserts.append(
                    {
                        "id": row_id,
                        "name": {"en": source["name_en"], "ar": arabic} if arabic else {"en": source["name_en"]},
                        "image_url": source["icon"],
                        "cooldown": source["cooldown"],
                        "description": localize(source["description"]),
                        "is_visible": True,
                        "source_id": source["source_id"],
                        "source_synced_at": self.now,
                        "source_hash": source_hash,
                    }
                )
                continue

            claimed.add(id(row))
            # البصمة مطابقة = مفيش كتابة. بس لو الصف لسه من غير اسم عربي
            # (اتضاف قبل ما القاموس يغطيه) بنكمّل عشان الترجمة تتطبق عليه.
            # نفس منطق المعدات: مقارنة حقل-بحقل قبل التخطي، عشان صف بصمته
            # مطابقة وقيمه قديمة يتصلح بدل ما يتخطى.
            spell_icon = source["icon"]
            icon_wrong = bool(spell_icon) and row.get("image_url") not in (None, "") and (
                not is_official_icon(row.get("image_url")) and is_official_icon(spell_icon)
            )
            if row.get("image_url") in (None, "") and spell_icon:
                icon_wrong = True
            cooldown_wrong = source["cooldown"] is not None and str(
                row.get("cooldown") or ""
            ) != str(source["cooldown"])
            if (
                row.get("source_id") == source["source_id"]
                and row.get("source_hash") == source_hash
                and (row.get("name") or {}).get("ar")
                and not icon_wrong
                and not cooldown_wrong
            ):
                unchanged += 1
                continue

            changes: Dict[str, Any] = {
                "source_id": source["source_id"],
                "source_synced_at": self.now,
                "source_hash": source_hash,
            }
            name_patch = merge_localized(row.get("name"), source["name_en"], drop_stale_arabic=False)
            if name_patch:
                changes["name"] = name_patch
            if not (row.get("name") or {}).get("ar"):
                arabic, ar_how = self.resolve_name_ar("spells", source["name_en"], row["id"], db_arabic)
                if arabic:
                    merged = dict(changes.get("name") or row.get("name") or {})
                    merged["ar"] = arabic
                    merged.setdefault("en", source["name_en"])
                    changes["name"] = merged
                    changes["is_visible"] = True
                    translated.append({"id": row["id"], "en": source["name_en"], "ar": arabic, "how": ar_how})
                else:
                    needs_translation.append(source["name_en"])
            for key, desired in (
                ("image_url", source["icon"]),
                ("cooldown", source["cooldown"]),
            ):
                if desired is None:
                    continue
                current_value = row.get(key)
                if key == "image_url" and current_value not in (None, ""):
                    # الأيقونة المستضافة عند طرف تالت بتتبدل بالرسمية بس.
                    if is_official_icon(current_value) or not is_official_icon(desired):
                        continue
                elif str(current_value or "") == str(desired):
                    continue
                changes[key] = desired
            description_patch = merge_localized(
                row.get("description"),
                source["description"],
                keep_arabic=str(((row.get("description") or {}) or {}).get("en") or "").strip()
                in self.human_translation_texts(),
            )
            if description_patch:
                changes["description"] = description_patch
            updates.append({"id": row["id"], "changes": changes})

        for entry in updates:
            self.update_row("spells", entry["id"], entry["changes"])
        self.insert_rows("spells", inserts)
        duplicates = self.guard_duplicates(
            "spells", "spells", db_rows + inserts, "image_url", "description"
        )

        unmatched_db = [r["id"] for r in db_rows if id(r) not in claimed]
        stale = self.hide_stale(
            "spells",
            "spells",
            self.stale_ids(db_rows, (s["source_id"] for s in source_rows), official_ids),
            db_rows,
        )
        return {
            "sourceCount": len(source_rows),
            "sourceIds": [s["source_id"] for s in source_rows],
            "dbCountBefore": len(db_rows),
            "matched": len(claimed),
            "added": len(inserts),
            "updated": len(updates),
            "unchanged": unchanged,
            "addedNames": [r["name"]["en"] for r in inserts if r.get("name")],
            "renames": renames,
            "translated": translated,
            "needsTranslation": needs_translation,
            "inDbNotInSource": unmatched_db,
            "stale": stale,
            "duplicates": duplicates,
        }

    # -- أسماء الوصفة -------------------------------------------------------
    def sync_recipe_components(self) -> Dict[str, Any]:
        """اسْم المعدة عربي واحد في كل مكان.

        قسم «الوصفة» في شاشة المعدة بيقرا من جدول `recipe_components`، مش من
        صفوف `equipment`. فلو الاسمين اختلفوا، نفس المعدة بتظهر باسمين. المعدة
        في `equipment` هي المرجع، وده بيمرّر الاسم العربي (والأيقونة والوصف لو
        موجودين عند المعدة) على صف الوصفة المشترك. بيشتغل كل سحب، فإعادة
        التسمية بعد كده بتوصل للمكانين.
        """
        db_rows = self.read_table("equipment", "id,name,image_url,short_description")
        components = self.read_table(
            "recipe_components", "id,name,image_url,short_description,attributes"
        )
        if not components:
            return {"checked": 0, "updated": 0, "changes": []}
        by_id = {row["id"]: row for row in db_rows}
        updates: List[Dict[str, Any]] = []
        changes_log: List[Dict[str, str]] = []

        for component in components:
            item = by_id.get(component["id"])
            if not item:
                continue
            changes: Dict[str, Any] = {}
            item_name = item.get("name") or {}
            component_name = dict(component.get("name") or {})
            if item_name.get("ar") and component_name.get("ar") != item_name["ar"]:
                component_name["ar"] = item_name["ar"]
                if not component_name.get("en") and item_name.get("en"):
                    component_name["en"] = item_name["en"]
                changes["name"] = component_name
                changes_log.append(
                    {
                        "id": component["id"],
                        "from": (component.get("name") or {}).get("ar") or "",
                        "to": item_name["ar"],
                    }
                )
            if item.get("image_url") and component.get("image_url") != item["image_url"]:
                changes["image_url"] = item["image_url"]
            if item.get("short_description") and component.get("short_description") != item["short_description"]:
                changes["short_description"] = item["short_description"]
            if changes:
                updates.append({"id": component["id"], "changes": changes})

        for entry in updates:
            self.update_row("recipe_components", entry["id"], entry["changes"])

        return {"checked": len(components), "updated": len(updates), "changes": changes_log}

    # -- السجل -------------------------------------------------------------
    def start_run(self) -> None:
        """بيفتح صف «جاري» في `sync_runs` قبل أي خطوة.

        ليه: الشاشة تعرف تعرض تقدّم حقيقي (الخطوة الحالية) وتلاقي رقم تشغيل
        GitHub (`runId`) عشان زرار الإلغاء يبقى ليه هدف. الصف بيتقفل في
        `log_run`؛ ولو العملية اتقتلت، الصف بيفضل مفتوح (finished_at فاضي)
        والشاشة بتعرضه كـ«متوقف».
        """
        if not self.apply or self.no_log:
            return
        trigger = os.environ.get("SYNC_TRIGGER", "manual")
        details: Dict[str, Any] = {"running": True, "progress": {"step": "بدء"}}
        run_id = (os.environ.get("GITHUB_RUN_ID") or "").strip()
        if run_id:
            details["runId"] = run_id
        try:
            data = (
                self.client.table("sync_runs")
                .insert(
                    {
                        "started_at": self.started_at,
                        "finished_at": None,
                        "mode": trigger,
                        "source": "game_data",
                        "actor": trigger,
                        "found": 0,
                        "added": 0,
                        "pending": 0,
                        "errors": 0,
                        "ok": False,
                        "details": details,
                    }
                )
                .execute()
                .data
                or []
            )
            self.run_id = (data[0] or {}).get("id") if data else None
        except Exception as exc:  # noqa: BLE001 - فشل التسجيل مايفشّلش السحب
            print(f"⚠️ تعذر فتح سجل التشغيل: {exc}")

    def progress(self, step: str, **extra: Any) -> None:
        """بيحدّث خطوة التشغيل الحالية — للعرض بس، وفشله مايوقفش حاجة."""
        # الوقت المنقضي مع كل خطوة: بيخلي اللوج يقولنا فين بيتحرق الوقت.
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(self.started_at)).total_seconds()
        except Exception:  # noqa: BLE001
            elapsed = 0.0
        print(f"… {step} (+{elapsed:.0f}s)")
        if not self.run_id:
            return
        payload: Dict[str, Any] = {"running": True, "progress": {"step": step}}
        payload["progress"].update(extra)
        try:
            self.client.table("sync_runs").update({"details": payload}).eq("id", self.run_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ تعذر تحديث تقدّم التشغيل: {exc}")

    def log_run(self, ok: bool, details: Dict[str, Any], started_at: str, found: int, added: int) -> None:
        """تسجيل كل تشغيل — حتى وضع الفحص، عشان لوحة الأدمن تشوفه."""
        row = {
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "mode": "check"
            if not self.apply
            else ("prune" if self.prune_mode else os.environ.get("SYNC_TRIGGER", "manual")),
            "source": "game_data",
            "actor": os.environ.get("SYNC_TRIGGER", "manual"),
            "found": found,
            "added": added,
            "pending": sum(
                len((entry or {}).get("pendingIds") or [])
                for entry in (details.get("sources") or {}).values()
            ),
            "errors": 0 if ok else 1,
            "ok": ok,
            "details": details,
        }
        try:
            if self.run_id:
                # الصف مفتوح من `start_run`: بنقفله بدل ما نضيف صف تاني.
                self.client.table("sync_runs").update(row).eq("id", self.run_id).execute()
                return
            self.client.table("sync_runs").insert(
                {
                    "started_at": started_at,
                    "finished_at": row["finished_at"],
                    "mode": row["mode"],
                    "source": row["source"],
                    "actor": row["actor"],
                    "found": found,
                    "added": added,
                    "pending": row["pending"],
                    "errors": row["errors"],
                    "ok": ok,
                    "details": details,
                }
            ).execute()
        except Exception as exc:  # noqa: BLE001 - فشل التسجيل مايفشّلش السحب
            print(f"⚠️ تعذر تسجيل السحب في sync_runs: {exc}")


# آخر تشغيل: بيتسجل هنا عشان لو أي استثناء طلع بره المسار العادي،
# السجل في `sync_runs` يبقى فيه سبب الفشل مش بس exit code.
_RUN: Dict[str, Any] = {}


def _log_fatal(exc: BaseException) -> None:
    sync = _RUN.get("sync")
    started_at = _RUN.get("started_at") or datetime.now(timezone.utc).isoformat()
    error = f"{type(exc).__name__}: {exc}"
    print(f"\n❌ السحب وقع قبل ما يخلص: {error}")
    traceback.print_exc()
    if sync is None or _RUN.get("no_log"):
        return
    details = {
        "fatal": True,
        "error": error,
        "traceback": traceback.format_exc()[-4000:],
        "apply": bool(getattr(sync, "apply", False)),
    }
    sync.log_run(False, details, started_at, 0, 0)


KIND_TYPES = {"items": "equipment", "arcana": "arcana", "spells": "spell"}


def build_prune_candidates(details: Dict[str, Any]) -> List[Dict[str, Any]]:
    """قايمة «مرشحين للمسح» بشكل موحّد للشاشة.

    الشكل: id / type / name / nameAr / reason / lastSeen (+ duplicateOf للتكرار).
    مابيتحذفش حاجة هنا — دي قايمة عرض بس، والحذف في وضع prune بأمر صريح.
    """
    out: List[Dict[str, Any]] = []
    for kind, entry in (details.get("stale") or {}).items():
        for row in (entry or {}).get("candidateNames") or []:
            out.append(
                {
                    "id": row["id"],
                    "type": KIND_TYPES.get(kind, kind),
                    "name": row.get("name") or row["id"],
                    "nameAr": row.get("nameAr"),
                    "reason": "missing_from_source",
                    "lastSeen": row.get("lastSeen"),
                }
            )
    for kind, entry in (details.get("duplicates") or {}).items():
        for row in (entry or {}).get("found") or []:
            out.append(
                {
                    "id": row["hidden"],
                    "type": KIND_TYPES.get(kind, kind),
                    "name": row.get("name") or row["hidden"],
                    "nameAr": row.get("nameAr"),
                    "reason": "duplicate",
                    "lastSeen": None,
                    "duplicateOf": row.get("kept"),
                }
            )
    return out


def _run_prune(sync, approved: List[str], args, details: Dict[str, Any], started_at: str) -> int:
    """وضع المسح: حذف الصفوف الموافق عليها بس، بأمر صريح لوحده.

    السحب العادي مابيوصلش هنا. مفيش مسح من غير قايمة ids، ومفيش مسح في وضع
    الفحص، وأي id مش «غايب عن المصدر» بيترفض.
    """
    if not sync.apply:
        print("❌ وضع المسح مايشتغلش مع --check — المسح أمر صريح لوحده")
        return 2
    if not approved:
        print("❌ وضع المسح محتاج قايمة ids موافق عليها: --prune-ids أو --prune-file")
        return 2
    print(f"\n=== مسح: {len(approved)} صف موافق عليه ===")
    sync.prune_mode = True
    sync.allow_delete = True
    try:
        result = sync.prune_rows(approved)
    finally:
        sync.allow_delete = False
    details["mode"] = "prune"
    details["prune"] = result
    details["changedRows"] = len(result["deleted"])
    details["hasChanges"] = bool(result["deleted"])
    print(f"اتمسح: {len(result['deleted'])} | اترفض: {len(result['rejected'])}")
    for row in result["deleted"]:
        print(f"  🗑️ {row['table']}/{row['id']} — {row['name']}")
    for row in result["rejected"]:
        print(f"  ⏭️ {row['id']} — {row['why']}")
    if not args.no_log:
        sync.log_run(True, details, started_at, 0, 0)
    return 0


def main() -> int:
    """المسار العادي، وأي استثناء بيطلع منه بيتسجل في `sync_runs` قبل الخروج."""
    try:
        return _run_sync()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - أي فشل بيتسجل ويفشّل التشغيل
        _log_fatal(exc)
        return 1


def _run_sync() -> int:
    parser = argparse.ArgumentParser(description="سحب المعدات والأركانا والتعويذات إلى Supabase")
    parser.add_argument("--check", action="store_true", help="فحص بس: بيحسب الفرق ويسجله من غير أي كتابة في الجداول")
    parser.add_argument("--no-log", action="store_true", help="ماتسجلش في sync_runs (للتجارب المحلية)")
    parser.add_argument("--matchups-only", action="store_true", help="مواجهات الأبطال بس — بتتشغّل مع الأبطال")
    parser.add_argument("--skip-matchups", action="store_true", help="من غير مواجهات — الوظيفة اليومية")
    parser.add_argument("--builds-limit", type=int, default=0, help="تجربة: أول N بطل بس")
    parser.add_argument("--builds-offset", type=int, default=0, help="تجربة: ابدأ من البطل رقم N")
    parser.add_argument("--builds-only", action="store_true", help="بيلدات وكومبوز الأبطال بس")
    parser.add_argument("--only-missing", action="store_true", help="الأبطال اللي لسه مالهومش صفوف بس")
    parser.add_argument(
        "--skip-builds",
        action="store_true",
        help="من غير بيلدات وكومبوز الأبطال (بتتشغّل أسبوعيًا مع التحديث الكامل)",
    )
    parser.add_argument(
        "--translate-only",
        action="store_true",
        help="ترجمة الصفوف اللي لسه إنجليزي بس، من غير سحب من أي مصدر",
    )
    parser.add_argument(
        "--descriptions-only",
        action="store_true",
        help="وصف المعدات العربي بس: بيكمّل اللي فاضي أو اللي نازل إنجليزي fallback",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="وضع المسح: بيحذف الصفوف الموافق عليها بس (محتاج --prune-ids أو --prune-file)",
    )
    parser.add_argument("--prune-ids", default="", help="ids الموافق على مسحها، مفصولة بفواصل")
    parser.add_argument("--prune-file", default="", help="ملف فيه id في كل سطر (أو JSON array)")
    args = parser.parse_args()

    approved: List[str] = []
    if args.prune_ids:
        raw_ids = args.prune_ids.strip()
        if raw_ids.startswith("["):
            approved += [str(x).strip() for x in json.loads(raw_ids) if str(x).strip()]
        else:
            approved += [part.strip() for part in raw_ids.split(",") if part.strip()]
    if args.prune_file:
        with open(args.prune_file, encoding="utf-8") as handle:
            raw = handle.read().strip()
        if raw.startswith("["):
            approved += [str(x).strip() for x in json.loads(raw) if str(x).strip()]
        else:
            approved += [line.strip() for line in raw.splitlines() if line.strip()]

    apply = not args.check
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("❌ SUPABASE_URL و SUPABASE_SERVICE_ROLE_KEY لازم يكونوا موجودين")
        return 2

    started_at = datetime.now(timezone.utc).isoformat()
    client = create_client(url, key)
    sync = Sync(client, apply)
    _RUN.update({"sync": sync, "started_at": started_at, "no_log": args.no_log})
    sync.started_at = started_at
    sync.no_log = args.no_log
    sync.builds_limit = args.builds_limit
    sync.builds_offset = args.builds_offset
    sync.only_missing = args.only_missing
    sync.skip_builds = args.skip_builds
    status = 0
    details: Dict[str, Any] = {"mode": "apply" if apply else "check", "sources": {}}
    # صف «جاري» بيتفتح في وضع السحب بس (الفحص مايكتبش صفوف مؤقتة).
    if apply and not (args.translate_only or args.builds_only or args.descriptions_only):
        sync.start_run()

    if args.prune:
        return _run_prune(sync, approved, args, details, started_at)

    if args.descriptions_only:
        # وصف المعدات لوحده: بيكمّل اللي فاضي أو اللي نازل إنجليزي fallback،
        # من غير ما يلمس أي حاجة تانية في الصف.
        started = datetime.now(timezone.utc).isoformat()
        summary = sync.fill_short_descriptions()
        details["descriptions"] = summary
        print(f"\n=== وصف المعدات ===\n{summary}")
        if not args.no_log:
            sync.log_run((summary.get("fallback") or 0) == 0, details, started, 0, 0)
        return 0

    if args.translate_only:
        # مسار الترجمة لوحده: بيلف على الصفوف اللي لسه إنجليزي ويترجمها، من غير
        # ما يلمس المصادر. ده اللي بيشتغل بعد ما مفتاح المزوّد يتصلح.
        started = datetime.now(timezone.utc).isoformat()
        summary: Dict[str, Any] = {}
        failed = 0
        for name, table, columns in (
            ("items", "equipment", ["passives", "short_description", "story", "tips", "active_skill"]),
            ("arcana", "talents", ["benefits", "description"]),
            ("spells", "spells", ["description", "summary", "use_cases"]),
        ):
            extra = ",season_key" if table == "equipment" else ""
            rows = sync.read_table(table, "id,name," + ",".join(columns) + extra)
            # الصفوف الموسمية بتتكتب عربي كامل من الأصل — مش محتاجة ترجمة.
            rows = [row for row in rows if not row.get("season_key")]
            names_done = 0
            for row in rows:
                current = row.get("name") or {}
                if (current.get("ar") or "").strip() or not (current.get("en") or "").strip():
                    continue
                arabic, how = sync.resolve_name_ar(name, current["en"], row["id"], {})
                if arabic:
                    sync.update_row(table, row["id"], {"name": {**current, "ar": arabic}})
                    names_done += 1
                else:
                    failed += 1
            texts = sync.translate_table(table, rows, columns)
            failed += len(texts.get("failures") or [])
            summary[name] = {
                "names": names_done,
                "texts": texts.get("translated", 0),
                "pending": texts.get("needsTranslation", 0),
                "ready": texts.get("ready", False),
            }
        # وصف المعدات العربي: الصف اللي نازل إنجليزي fallback بيتحاول تاني هنا
        # (مابيتحسبش فشل: الـfallback مسموح، والعلم هو اللي بيقول الحقيقة).
        summary["descriptions"] = sync.fill_short_descriptions()
        # بيلدات وكومبوز الأبطال: الصف اللي اتخزن إنجليزي بعد فشل ترجمة بيتصلح هنا.
        for table, pairs in (
            ("hero_builds", (("label", "label_en", "label_ar"), ("when", "when_en", "when_ar"))),
            (
                "hero_combos",
                (
                    ("title", "title_en", "title_ar"),
                    ("sequence", "sequence_en", "sequence_ar"),
                    ("description", "description_en", "description_ar"),
                ),
            ),
        ):
            try:
                rows = sync.read_table_optional(
                    table,
                    "id," + ",".join(en for _, en, _ in pairs),
                    "is_visible,untranslated_since,hidden_reason",
                )
            except Exception as exc:  # noqa: BLE001
                print(f"⚠️ {table}: {exc}")
                continue
            fixed = 0
            pending = 0
            for row in rows:
                patch: Dict[str, Any] = {}
                for kind, en_col, ar_col in pairs:
                    english = (row.get(en_col) or "").strip()
                    arabic = (row.get(ar_col) or "").strip()
                    if not english or (arabic and arabic != english):
                        continue
                    value, _ = sync.translator.translate(english, kind, table, row["id"])
                    if value:
                        patch[ar_col] = value
                    else:
                        pending += 1
                # نتيجة المحاولة بتحدد الظهور: نجحت كل الحقول ← الصف بيظهر مترجم
                # على طول؛ لسه ناقص ← بيفضل مستخبي جوه الساعة (والسوّيبر بيظهره
                # لما الساعة تخلص)، ومابنتلمسش صف متخفي لسبب تاني (تكرار/stale).
                still = any(
                    (row.get(en_col) or "").strip()
                    and (patch.get(ar_col) or row.get(ar_col) or "").strip()
                    in ("", (row.get(en_col) or "").strip())
                    for _, en_col, ar_col in pairs
                )
                reason = row.get("hidden_reason")
                since = row.get("untranslated_since")
                # بنكتب بس اللي اتغير فعلًا: تشغيل ترجمة مافيهوش نص جديد لازم
                # يبقى صفر كتابة، وإلا `updated_at` بيتهز في 1115 صف كل مرة.
                # مفيش إخفاء بسبب الترجمة: بنسجل بس إن الصف محتاج ترجمة.
                if still:
                    if not since:
                        patch["untranslated_since"] = datetime.now(timezone.utc).isoformat()
                else:
                    if since:
                        patch["untranslated_since"] = None
                    if reason == "translation":
                        patch["hidden_reason"] = None
                        patch["is_visible"] = True
                if patch:
                    sync.update_row(table, row["id"], patch)
                    fixed += 1
            summary[table] = {"rows": fixed, "pending": pending}
            failed += pending

        details["translateOnly"] = summary
        details["translationFailures"] = failed
        print(f"\n=== ترجمة الناقص ===\n{summary}")
        if not sync.translator.ready():
            print("❌ الترجمة مش جاهزة (مفتاح المزوّد مش شغال) — الصفوف سايب زي ما هي")
            details["error"] = "ترجمة: مفتاح المزوّد مش شغال"
            status = 1
        elif failed:
            print(f"❌ {failed} نص لسه محتاج ترجمة — التشغيل بيفشل عشان يبان مش يعدي صامت")
            details["error"] = f"ترجمة: {failed} نص لسه محتاج ترجمة"
            status = 1
        if not args.no_log:
            sync.log_run(status == 0, details, started, 0, 0)
        return status
    found = added = 0

    # خريطة الفئات بتتعلم من الصفوف المطابقة الموجودة (الاسم نفسه).
    try:
        equipment_db = sync.read_table("equipment", "id,name,category,cost,source_id")
        source_items = fetch_items()
        by_name = {norm_name((r.get("name") or {}).get("en")): r for r in equipment_db}
        pairs = [
            (s, by_name[norm_name(s["name_en"])])
            for s in source_items
            if norm_name(s["name_en"]) in by_name
        ]
        category_map = learn_category_map(pairs)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ تعذر تعلم خريطة الفئات، هنستخدم الاحتياطي: {exc}")
        category_map = {
            key_: {"en": en, "ar": ar} for key_, (en, ar) in TYPE_CATEGORY_FALLBACK.items()
        }
    details["categoryMap"] = category_map
    sync.progress("خريطة الفئات")

    runners = () if (args.matchups_only or args.builds_only) else (
        ("items", lambda official: sync.sync_items(category_map, official), lambda: watchlist_ids(WATCH_ITEMS_URL, "item_id")),
        (
            "arcana",
            sync.sync_arcana,
            lambda: watchlist_ids(WATCH_ARCANA_URL, "ming_id", lambda e: str(e.get("ming_grade")) == "5"),
        ),
        ("spells", sync.sync_spells, lambda: watchlist_ids(WATCH_SPELLS_URL, "summoner_id")),
    )
    source_labels = {"items": "المعدات", "arcana": "الأركانا", "spells": "التعويذات"}
    for name, runner, watcher in runners:
        sync.progress(source_labels.get(name, name))
        print(f"\n=== {name} ===")
        try:
            # الكتالوج الرسمي (pvp.qq) بيتقرا للكشف بس: أي id لسه مش في المصدر
            # العالمي. مش محتاجينه في وضع الفحص، وسحبه من بيئة GitHub بطيء
            # جدًا (بيتحول لـtimeout)، فبنتخطاه في الفحص.
            official = set(watcher()) if apply else set()
        except Exception as exc:  # noqa: BLE001 - القائمة الرسمية للكشف بس
            official = set()
            print(f"⚠️ تعذر قراءة الكتالوج الرسمي: {exc}")
        try:
            result = runner(official)
        except Exception as exc:  # noqa: BLE001 - كل فئة لوحدها
            print(f"❌ {name}: {exc}")
            details["sources"][name] = {"error": str(exc)}
            status = 1
            continue

        # ids الرسمية اللي لسه مش في المصدر العالمي = في اللعبة ولسه مالهاش
        # اسم إنجليزي/بيانات في المصدر العالمي. بتتسجل للمتابعة، ومابتتكتبش.
        pending = sorted(official - set(result.get("sourceIds") or []))
        result["pendingIds"] = pending
        stale = result.pop("stale", None)
        if stale:
            details.setdefault("stale", {})[name] = stale
        duplicates = result.pop("duplicates", None)
        if duplicates:
            details.setdefault("duplicates", {})[name] = duplicates
        details["sources"][name] = result
        found += result["sourceCount"]
        added += result["added"]
        print(
            f"المصدر: {result['sourceCount']} | القاعدة قبل: {result['dbCountBefore']} | "
            f"متطابق: {result['matched']} | جديد: {result['added']} | "
            f"اتحدث: {result['updated']} | من غير تغيير: {result['unchanged']}"
        )
        if result.get("addedNames"):
            print(f"  جديد: {', '.join(result['addedNames'][:12])}")
        if result.get("renames"):
            print(f"  إعادة تسمية: {result['renames']}")
        if result.get("translated"):
            print(f"  ترجمة: {len(result['translated'])} صف — " + ", ".join(
                f"{t['en']} → {t['ar']} ({t['how']})" for t in result["translated"][:6]
            ))
        if result.get("needsTranslation"):
            print(f"  محتاج ترجمة (داخل مخفي): {result['needsTranslation']}")
        if result.get("inDbNotInSource"):
            print(f"  في القاعدة ومش في المصدر (مش بيتلمس): {result['inDbNotInSource']}")
        if result.get("attributesFixed"):
            fixed = result["attributesFixed"]
            print(f"  ✅ اتصلحت سمات {len(fixed)} صف — أول 3: " + " | ".join(
                f"{f['id']}: {' / '.join(f['from']) or 'فاضي'} → {' / '.join(f['to'])}" for f in fixed[:3]
            ))
        if result.get("priceFixed"):
            fixed = result["priceFixed"]
            print(f"  ✅ اتصلح سعر {len(fixed)} صف — " + ", ".join(
                f"{f['id']}: {f['from']} → {f['to']}" for f in fixed[:8]
            ))
        if result.get("unknownStatLabels"):
            print(f"  ⚠️ أسماء سمات مش في القاموس الموحّد: {result['unknownStatLabels']}")
        if stale and stale["hiddenNow"]:
            print(f"  ⚠️ اتخفت (غايب عن المصدر في تشغيلين ورا بعض): {stale['hiddenNow']}")
        elif stale and stale["grace"]:
            print(f"  غايب عن المصدر (أول تشغيل — فترة سماح): {stale['grace']}")
        if duplicates and duplicates["found"]:
            print(f"  ⚠️ تكرار: {len(duplicates['found'])} — " + ", ".join(
                f"{f['hidden']} (زي {f['kept']})" for f in duplicates["found"][:6]
            ))
        if pending:
            print(f"  في اللعبة الرسمية ولسه مش في المصدر العالمي: {pending}")

    # بيلدات وكومبوز وتعويذات الأبطال — من hub-game، ids وتترجم زي الباقي.
    try:
        if args.matchups_only or args.translate_only or args.skip_builds:
            raise _SkipMatchups()
        sync.progress("بيلدات وكومبوز الأبطال")
        hokstats = sync.sync_hero_builds_hokstats()
        details["heroBuildsHokstats"] = hokstats
        print(
            f"\n=== بيلدات hokstats (الأساسي) ===\nبيلدات: {hokstats['rows']} | أبطال: {hokstats['heroes']} | "
            f"مترجم: {hokstats['translated']}"
        )
        if hokstats.get("unmatchedItems"):
            print(f"  ⚠️ معدات مش متطابقة: {hokstats['unmatchedItems']}")
        if hokstats.get("unmatchedHeroes"):
            print(f"  • صفحات مش متطابقة مع بطل: {hokstats['unmatchedHeroes']}")
        if hokstats.get("untranslated"):
            print(f"  ⚠️ لسه إنجليزي: {len(hokstats['untranslated'])}")

        hero_builds = sync.sync_hero_builds()
        details["heroBuilds"] = hero_builds
        print(
            f"\n=== بيلدات الأبطال ===\nبيلدات: {hero_builds['builds']} | كومبوز: {hero_builds['combos']} | "
            f"أبطال عندهم بيلد: {hero_builds['heroesWithBuild']} | كومبو: {hero_builds['heroesWithCombo']} | "
            f"تعويذة: {hero_builds['heroesWithSpell']} | مترجم: {hero_builds['translated']}"
        )
        for key, label in (("unmatchedItems", "معدات"), ("unmatchedArcana", "أركانا"), ("unmatchedSpells", "تعويذات")):
            if hero_builds.get(key):
                print(f"  ⚠️ {label} مش متطابقة: {hero_builds[key]}")
        if hero_builds.get("missingHeroes"):
            print(f"  • أبطال مالهومش صفحة: {hero_builds['missingHeroes']}")
        if hero_builds.get("untranslated"):
            print(f"  ⚠️ لسه إنجليزي (مستني ترجمة): {len(hero_builds['untranslated'])} — {hero_builds['untranslated'][:8]}")
    except _SkipMatchups:
        details["heroBuilds"] = {"skipped": True}
    except Exception as exc:  # noqa: BLE001
        print(f"❌ بيلدات الأبطال: {exc}")
        details["heroBuilds"] = {"error": str(exc)}
        status = 1

    if args.builds_only:
        return status

    # مواجهات الأبطال (مين بيغلب مين) — بتتشغّل مع الأبطال أسبوعيًا.
    try:
        if args.skip_matchups:
            raise _SkipMatchups()
        sync.progress("مواجهات الأبطال")
        matchups = sync.sync_matchups()
        details["matchups"] = matchups
        print(
            f"\n=== مواجهات الأبطال ===\nأبطال المصدر: {matchups.get('sourceHeroes')} | "
            f"متطابق: {matchups.get('matched')} | اتحدث: {matchups.get('updated')} | "
            f"علاقات جديدة: {matchups.get('addedRelations')}"
        )
        if matchups.get("removedRelations"):
            print(f"  علاقات اتشالت (المصدر شالها): {matchups['removedRelations']}")
        if matchups.get("fuzzyMatches"):
            print(f"  مطابقة تقريبية: {matchups['fuzzyMatches']}")
        if matchups.get("unmappedNames"):
            print(f"  أسماء مش في القاعدة (اتخطت): {matchups['unmappedNames']}")
        if matchups.get("unmatchedHeroes"):
            print(f"  أبطال المصدر اللي مالهمش صف عندنا: {matchups['unmatchedHeroes']}")
    except _SkipMatchups:
        details["matchups"] = {"skipped": True}
        print("\n=== مواجهات الأبطال === اتخطّت")
    except Exception as exc:  # noqa: BLE001
        print(f"❌ مواجهات الأبطال: {exc}")
        details["matchups"] = {"error": str(exc)}
        status = 1

    # أسماء قسم الوصفة بتتظبط على اسم المعدة بعد ما المعدات تتكتب.
    try:
        if args.matchups_only:
            raise _SkipMatchups()
        sync.progress("وصفة المعدات")
        recipe_result = sync.sync_recipe_components()
        details["recipeComponents"] = recipe_result
        print(
            f"\n=== وصفة المعدات ===\nمتطابق: {recipe_result['checked']} | "
            f"اتظبط: {recipe_result['updated']}"
        )
        for change in recipe_result["changes"][:8]:
            print(f"  {change['id']}: {change['from']} → {change['to']}")
    except _SkipMatchups:
        details["recipeComponents"] = {"skipped": True}
    except Exception as exc:  # noqa: BLE001
        print(f"❌ وصفة المعدات: {exc}")
        details["recipeComponents"] = {"error": str(exc)}
        status = 1

    # نصوص لسه من غير عربي (وصف، باسيف، نصيحة) بتترجم هنا قبل ما الصف يبقى ظاهر.
    try:
        if args.matchups_only:
            raise _SkipMatchups()
        sync.progress("الترجمة")
        translation = {}
        for name, table, columns in (
            ("items", "equipment", ["passives", "short_description", "story", "tips", "active_skill"]),
            ("arcana", "talents", ["benefits", "description"]),
            ("spells", "spells", ["description", "summary", "use_cases"]),
        ):
            cols = "id,name," + ",".join(columns)
            translation[name] = sync.translate_table(table, sync.read_table(table, cols), columns)
        details["translation"] = translation
        total = sum(entry.get("translated", 0) for entry in translation.values())
        pending = sum(entry.get("needsTranslation", 0) for entry in translation.values())
        if pending:
            details["translationPending"] = pending
        calls = sum(entry.get("apiCalls", 0) for entry in translation.values())
        print(f"\n=== الترجمة ===\nمترجم: {total} | محتاج مراجعة: {pending} | نداءات المزوّد: {calls}")
        for name, entry in translation.items():
            for sample in (entry.get("samples") or [])[:2]:
                print(f"  {name}.{sample['id']} [{sample['field']}]: {sample['en'][:60]} → {sample['ar'][:60]}")
    except _SkipMatchups:
        details["translation"] = {"skipped": True}
    except Exception as exc:  # noqa: BLE001 - الترجمة مابتوقفش السحب
        print(f"❌ الترجمة: {exc}")
        details["translation"] = {"error": str(exc)}

    if SOURCE_FAILURES:
        details["sourceFailures"] = list(SOURCE_FAILURES)
        print("\n❌ مصادر رجعت شكل مش متوقع:")
        for failure in SOURCE_FAILURES:
            print(f"   - {failure}")
        status = 1
    # مرشحين المسح: كل صف عندنا ومش في المصدر، بالاسم والسبب. بيتعرض على صاحب
    # البيانات، ومابيتحذفش غير في وضع prune بأمر صريح.
    # شكل موحّد للشاشة: id / type / name / nameAr / reason / lastSeen
    candidates = build_prune_candidates(details)
    details["pruneCandidates"] = candidates
    if candidates:
        print(f"\n=== مرشحين للمسح (محتاجين موافقة قبل أي حذف) === {len(candidates)}")
        for row in candidates[:20]:
            print(f"  • {row['type']}: {row['name']} ({row['id']}) — {row['reason']}")
    # التكرار جوه نفس الفئة: الصف المكرر بيتخفي (is_visible=false) ومابيتحذفش،
    # وبيتسجل هنا بالاسم عشان يبان في التقرير مش يتخفي مع الإخفاء.
    hidden_dups: List[Dict[str, Any]] = []
    for kind, entry in (details.get("duplicates") or {}).items():
        for row in (entry or {}).get("found") or []:
            hidden_dups.append(
                {"kind": kind, "id": row["hidden"], "kept": row["kept"], "why": row["why"]}
            )
    details["hiddenDuplicates"] = hidden_dups
    if hidden_dups:
        print(f"\n=== صفوف مكررة متخفية (is_visible=false، مفيش حذف) === {len(hidden_dups)}")
        for row in hidden_dups[:20]:
            print(f"  • {row['kind']}: {row['id']} — زي {row['kept']} ({row['why']})")
    if sync.report:
        details["aux"] = sync.report
    details["apply"] = apply
    # «فيه تغييرات؟» بتحسب من نتيجة التشغيل نفسه: صفوف جديدة أو متغيّرة في أي
    # مصدر + بيلدات/كومبوز + مواجهات. الـworkflow بيقراها من صف الفحص عشان
    # يقرر يكمل سحب ولا لأ في وضع auto.
    sources_changed = sum(
        int((entry or {}).get("added") or 0) + int((entry or {}).get("updated") or 0)
        for entry in (details.get("sources") or {}).values()
        if isinstance(entry, dict)
    )
    # البيلدات/الكومبوز: `builds`/`combos` بيعدّوا الصفوف اللي اتكتبت في الوضع
    # العادي، لكن في وضع الفحص مفيش كتابة — فبنحسب المطلوب كتابته بس
    # (المكتوب ناقص اللي من غير تغيير)، عشان الفحص مايقولش «فيه تغييرات» غلط.
    builds_result = details.get("heroBuilds") or {}
    builds_changed = 0
    if isinstance(builds_result, dict):
        written = int(builds_result.get("builds") or 0) + int(builds_result.get("combos") or 0)
        unchanged_rows = int(builds_result.get("unchanged") or 0)
        builds_changed = max(written - unchanged_rows, 0)
    # المواجهات: `updated` بيعدّ كل الأبطال (الأعمدة بتتكتب دايمًا)، والتغيير
    # الحقيقي هو عدد العلاقات اللي اتغيرت.
    matchups_result = details.get("matchups") or {}
    matchups_changed = 0
    if isinstance(matchups_result, dict):
        matchups_changed = int(matchups_result.get("changedEdges") or 0) + int(
            matchups_result.get("addedRelations") or 0
        )
    changed_rows = sources_changed + builds_changed + matchups_changed
    details["changedRows"] = changed_rows
    details["hasChanges"] = bool(changed_rows)
    if sync.run_id:
        details["runId"] = (os.environ.get("GITHUB_RUN_ID") or "").strip() or details.get("runId")
    if not args.no_log:
        sync.log_run(status == 0, details, started_at, found, added)
    print("\n✅ خلص" if status == 0 else "\n⚠️ خلص بأخطاء")
    return status


if __name__ == "__main__":
    sys.exit(main())
