"""مواجهات الأبطال: مصدر واحد مدموج، وكل علاقة معاها سبب مكتوب من الأبطال نفسهم.

الفكرة (قرار ٢٥ ديسمبر): صف الكونتر ماينفعش يبقى لستة مسحوبة وخلاص، ولازم
كل صف يقول ليه البطل ده بيغلب البطل ده، والسبب يطلع من تفاصيل البطلين نفسهم
(الضرر، التحكم، الاستعادة، المدى، الحصانة) مش من قالب واحد متكرر.

اللي بيعمله الموديول:
1. بيجمع العلاقات من أربع مصادر، كل واحدة بتسجل اسمها على العلاقة:
   - صفحات الكونتر في hokmeta (same-lane / other-lane)
   - صفحات علاقات الأبطال الرسمية في pvp.qq.com (ids بس، مفيش أرقام ولا نصوص)
   - أعمدة التطبيق الحالية (hokmeta api) — نفس أصل hokmeta، فبتتحسب مصدر واحد
   - قايمة المحرّر في hero_counter_guides (بتأكد بس، مابتقررش تعارض)
2. بيحل التعارض بالسلطة: الرسمي الصيني > صفحات hokmeta > hokmeta api > المحرّر.
3. بيكتب سبب لكل علاقة من كيت البطلين. العلاقة اللي مفيش لها تفسير ميكانيكي
   بتتكتب صريحة إن المصدر هو اللي قالها، ومفيش اختراع.
"""

from __future__ import annotations

import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

HOKMETA_COUNTER_PAGE = "https://hokmeta.com/hero/{slug}/counters/"

# hokmeta بيكتب بعض الأبطال باسم مختلف عن الاسم اللي عندنا — البديل هنا بيربطهم.
NAME_ALIASES = {
    "Master Luban": "لوبان السابع",
}

# قيم زبالة بتيجي في بيانات hokmeta مكان اسم بطل — بتتسقط مش بتتحسب.
JUNK_NAMES = {"Data unavailable", "N/A", "Unknown"}

# أسماء المصادر ممنوعة في أي نص بيظهر للمستخدم (قرار ٢٥ ديسمبر: «تفضحنا»).
# المصدر بيفضل في أعمدة البيانات (sources)، ومابيتكتبش في الجملة اللي بتتعرض.
FORBIDDEN_IN_TEXT = (
    "hokmeta", "hokstats", "hub-game", "hubgame", "hokbuild",
    "pvp.qq", "tencent", "camp", "hok camp",
    "حسب بيانات", "حسب مصدر", "مصدر اللعبة", "صفحة مواجهات", "بيانات hokmeta",
)


def has_source_name(text: str) -> bool:
    """هل النص فيه اسم مصدر؟ بيستخدم في الفحص قبل الكتابة وفي الاختبارات."""
    low = (text or "").lower()
    return any(token.lower() in low for token in FORBIDDEN_IN_TEXT)


def assert_clean_text(text: str, where: str = "") -> None:
    """بيفشل السحب لو أي نص هيظهر للمستخدم فيه اسم مصدر."""
    if has_source_name(text):
        raise ValueError(f"نص فيه اسم مصدر ({where}): {text[:120]}")
HOKSTATS_COUNTERS = "https://hokstats.gg/counters/"
CN_HERO_LIST = "https://pvp.qq.com/web201605/js/herolist.json"
CN_HERO_DETAIL = "https://pvp.qq.com/web201605/herodetail/{hero_id}.shtml"

# سلطة المصدر عند التعارض — الأعلى بيكسب.
# "admin" هي الصفوف اللي اتحفظت من لوحة الإدارة: هي الحكم النهائي فوق أي مصدر
# مسحوب. لو هو قال إن بطل ضعيف قدام بطل، ده الجواب ومفيش نقاش.
SOURCE_RANK = {
    # ترتيب طارق (٢٥ ديسمبر): مواقع اللعبة الأصلية هي الأساس ومحدش بيتجاوزها،
    # وhokstats هي الحكم لأي حاجة الرسمي مابيحسمهاش، وبعدها hokmeta.
    "cn_official": 6,
    "admin": 6,        # تعديله المحفوظ من لوحة الإدارة — نفس مستوى الرسمي
    "hokstats": 5,     # الحكم لما الرسمي يسكت
    "hokmeta_pages": 2,
    "hokmeta_api": 1,
    "editorial": 0,    # بذرة من وكيل قديم — مابتغلبش أي مصدر مسحوب
    "legacy": 0,
}

TAG_CONTROL = "التحكم في الحشود"
TAG_HEAL = "التعافي"
TAG_SHIELD = "الواقي"
TAG_DAMAGE = "الضرر"
TAG_CLEANSE = "التطهير"
TAG_IMMUNITY = "الحصانة"
TAG_SILENCE = "الكتم"
TAG_SLOW = "الإبطاء"
TAG_MARK = "العلامة"


def _sanitize(text: str) -> str:
    """اسم صاحب الحساب مايظهرش في نص بيوصل للمستخدم — السبب بيسمّي المصدر بس."""
    return text.replace("طارق", "لوحة الإدارة").replace("Tarek", "the editor")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(text or ""))).strip()


def hero_profile(row: Dict[str, Any]) -> Dict[str, Any]:
    """بصمة ميكانيكية للبطل من بياناته هو: مهاراته، أدواره، وستاته."""
    skills = row.get("skills") or []
    tags: Set[str] = set()
    texts: List[str] = []
    for skill in skills:
        for tag in skill.get("skillTag") or []:
            name = _clean(tag.get("name"))
            if name:
                tags.add(name)
        texts.append(_clean(skill.get("skillName")))
        texts.append(_clean(skill.get("skillDesc")))
    # القدرات بتتقري من المهارات + نقاط القوة بس. نقاط الضعف بتوصف اللي البطل
    # بيتغلب بيه، فلو خلطناها كانت بتطلع قدرات مش موجودة (مثال: «ضعيف في بداية
    # الجيم» كانت بتتحول لـ«بيضغط من بداية الجيم»).
    strengths_text = " ".join(_clean(x) for x in (row.get("strengths") or []))
    weaknesses_text = " ".join(_clean(x) for x in (row.get("weaknesses") or []))
    blob = " ".join(texts + [strengths_text])
    stats = ((row.get("base_stats") or {}).get("stats") or {})
    roles = set((row.get("role") or {}).get("all") or [])
    return {
        "tags": tags,
        "blob": blob,
        "strengths": strengths_text,
        "weaknesses": weaknesses_text,
        "roles": roles,
        "ranged": stats.get("attack_range") == "ranged",
        "hp": stats.get("max_hp") or 0,
        "skills": skills,
        # بصمات الميكانيكا
        "physical_immunity": bool(re.search(r"منيع\w* ضد الضرر (المادي|الجسدي)|مناعة ضد الضرر (المادي|الجسدي)", blob)),
        "untargetable": "غير قابل" in blob and "استهداف" in blob,
        "cleanse": TAG_CLEANSE in tags or "تطهير" in blob,
        # الكتم بيتقري من وسم المهارة بس: النص الحر في القوة/الضعف بيذكر
        # كلمات مش دقيقة، والوسم هو اللي جاي من اللعبة نفسها.
        "silence": TAG_SILENCE in tags,
        "true_damage": "ضرر حقيقي" in blob,
        "heal_reduction": "تقليل الشفاء" in blob or "تقلل الشفاء" in blob,
        "sustain": TAG_HEAL in tags or "استعادة" in blob or "امتصاص" in blob,
        "shield": TAG_SHIELD in tags,
        "hard_cc": TAG_CONTROL in tags or bool(re.search(r"صعق|إطاحة|اطاحة|تجميد|سحب|تحجير|قمع", blob)),
        "dash": bool(re.search(r"اندفاع|يقفز|قفزة|انتقال فوري|وميض|تخطي التضاريس", blob)),
        "marks": TAG_MARK in tags or "علامة" in blob or "تكديسات" in blob,
        "burst": "قاتل" in roles or "انفجار" in blob,
        "mage": "ساحر" in roles,
        "tank": "مدافع" in roles,
        "support": "داعم" in roles,
        "magic_damage": "سحري" in blob or "سحرية" in blob,
    }


def _first_skill_name(row: Dict[str, Any], want_tags: Iterable[str], keyword: str = "") -> str:
    """اسم أول مهارة فيها الوسم أو الكلمة — بنستخدمه في صياغة السبب."""
    wanted = set(want_tags)
    for skill in row.get("skills") or []:
        tags = {_clean(t.get("name")) for t in (skill.get("skillTag") or [])}
        text = _clean(skill.get("skillName")) + " " + _clean(skill.get("skillDesc"))
        if tags & wanted or (keyword and keyword in text):
            name = _clean(skill.get("skillName"))
            if name:
                return name
    return ""


def _skill(row: Dict[str, Any], want_tags: Iterable[str], keyword: str = "") -> str:
    """اسم مهارة حقيقية من كيت البطل، بوسم أو بكلمة. مفيش اسم = نص وصفي بديل."""
    wanted = set(want_tags)
    for skill in row.get("skills") or []:
        tags = {_clean(t.get("name")) for t in (skill.get("skillTag") or [])}
        text = _clean(skill.get("skillName")) + " " + _clean(skill.get("skillDesc"))
        if (wanted and tags & wanted) or (keyword and keyword in text):
            name = _clean(skill.get("skillName"))
            if name:
                return name
    return ""


def _dmg_word(profile: Dict[str, Any]) -> str:
    return "السحري" if profile["magic_damage"] and not profile["true_damage"] else "الجسدي"


def build_reason(
    loser: Dict[str, Any],
    winner: Dict[str, Any],
    sources: List[str],
    variant_seed: int = 0,
) -> Dict[str, str]:
    """سبب قصير (سطر واحد، سطرين بالكتير) لعلاقة (الفايز بيغلب الخاسر).

    كل صيغة بتشترط وجود الصفة عند الطرفين، وبتسمّي مهارة حقيقية من الكيت.
    مفيش تفسير ميكانيكي = جملة واحدة قصيرة بتسمّي المصدر بس.
    """
    L = hero_profile(loser)
    W = hero_profile(winner)
    l_name = (loser.get("name") or {}).get("ar") or (loser.get("name") or {}).get("en") or ""
    w_name = (winner.get("name") or {}).get("ar") or (winner.get("name") or {}).get("en") or ""
    seed = variant_seed
    candidates: List[Tuple[str, str, List[str]]] = []

    if W["physical_immunity"] and not L["magic_damage"]:
        candidates.append(("physical_immunity", "مناعة من الضرر الجسدي في كيت الفايز", [
            "مناعة {w} من الضرر الجسدي بتلغي ضرر {l} كله.",
            "بيتصدى للضرر الجسدي، و{l} مابيضربش غيره.",
        ]))
    if W["cleanse"] and L["hard_cc"] and not W["hard_cc"]:
        skill = _skill(winner, {TAG_CLEANSE}, "تطهير")
        head = f"{skill} " if skill else "التطهير "
        candidates.append(("cleanse_vs_control", "تطهير بيلغي تحكم الخاسر", [
            f"{head}بيشيل تحكم {l_name}.",
            f"تحكم {l_name} بيتشال بالتطهير.",
        ]))
    if W["silence"] and (L["mage"] or L["sustain"] or L["burst"]):
        skill = _skill(winner, {TAG_SILENCE}, "كتم")
        head = f"{skill} " if skill else "الكتم "
        candidates.append(("silence", "كتم يقطع سلسلة مهارات الخاسر", [
            f"{head}بيقطع سلسلة مهارات {l_name}.",
            f"بيقطع مهارات {l_name} في نصها.",
        ]))
    if W["true_damage"] and (L["tank"] or L["shield"] or L["hp"] >= 3450):
        candidates.append(("true_damage", "ضرر حقيقي بيتجاوز دروع الخاسر", [
            f"{w_name} بيضرب ضرر حقيقي بيتجاوز دروع {l_name}.",
            f"دروع {l_name} مابتحميهوش من الضرر الحقيقي.",
        ]))
    if W["untargetable"] and (L["marks"] or L["burst"] or L["hard_cc"]):
        skill = _skill(winner, {TAG_IMMUNITY}, "غير قابل")
        head = f"{skill} " if skill else "الحصانة "
        candidates.append(("untargetable", "غير قابل للاستهداف يقطع هدف الخاسر", [
            f"{head}بتخلي {w_name} غير قابل للاستهداف.",
            f"بيختفي عن الاستهداف فيقطع هدف {l_name}.",
        ]))
    if W["heal_reduction"] and L["sustain"]:
        candidates.append(("heal_reduction", "تقليل شفاء ضد بطل قيمته في الاستعادة", [
            f"تقليل الشفاء بيقفل استنزاف {l_name}.",
            "{w} بيقطع استعادة {l} في نص التبادل.",
        ]))
    if W["dash"] and L["ranged"] and not L["dash"]:
        skill = _skill(winner, {"الحركة"}, "اندفاع")
        head = f"{skill} " if skill else "الاندفاع "
        candidates.append(("dive_immobile", "اندفاع على بطل بعيد المدى بلا هروب", [
            f"{head}بتوصله لـ{l_name} وهو ثابت.",
            f"بيقفل المسافة على {l_name} في لحظة.",
        ]))
    if W["hard_cc"] and L["ranged"] and 0 < L["hp"] < 3350:
        skill = _skill(winner, {TAG_CONTROL}, "صعق")
        head = f"{skill} " if skill else "التحكم "
        candidates.append(("cc_squishy", "تحكم صلب على بطل هش", [
            f"{head}بتقفل {l_name} قبل ما يطلع ضرره.",
            f"{l_name} بيموت من أول تحكم من {w_name}.",
        ]))
    if W["ranged"] and not L["ranged"] and not L["dash"]:
        candidates.append(("range_vs_melee", "مدى أطول ضد بطل قريب بلا اندفاع", [
            f"{w_name} بيلعب من بره مدى {l_name}.",
            f"{l_name} مابيوصلوش غير وهو بيتاكل.",
        ]))
    if W["sustain"] and not L["sustain"] and not L["heal_reduction"]:
        candidates.append(("sustain", "استعادة في تبادل طويل ضد بطل بلا استعادة", [
            f"{w_name} استعادته بتكسبه التبادل الطويل.",
            f"{w_name} بيكسب التبادل الطويل، و{l_name} مابيعوضش.",
        ]))
    if W["shield"] and L["burst"] and L["hp"] < 3400:
        skill = _skill(winner, {TAG_SHIELD}, "درع")
        head = f"{skill} " if skill else "الدرع "
        candidates.append(("shield_vs_burst", "درع بياكل الانفجار", [
            f"{head}بياكل انفجار {l_name}.",
            f"انفجار {l_name} بيقع على الدرع.",
        ]))
    if "بداية الجيم" in W["strengths"] and "نهاية الجيم" in L["strengths"]:
        candidates.append(("early_pressure", "ضغط بدري ضد بطل بيتقوى متأخر", [
            "{w} بيضغط بدري و{l} بيتقوى متأخر.",
            "{w} بياخد من {l} وقت التطور كله.",
        ]))

    if candidates:
        mechanism, basis, variants = candidates[seed % len(candidates)]
        text = variants[(seed // len(candidates)) % len(variants)]
        text = text.replace("{l}", l_name).replace("{w}", w_name)
        return {"ar": _sanitize(text), "basis": basis, "mechanism": mechanism}

    return {
        "ar": _sanitize("المواجهة بتميل لصالحه."),
        "basis": "المصدر بس، من غير تفسير ميكانيكي من الكيت",
        "mechanism": "source_only",
    }


def _source_label(source: str) -> str:
    return {
        "cn_official": "مصدر اللعبة الرسمي",
        "hokstats": "بيانات hokstats",
        "hokmeta_pages": "صفحة مواجهات hokmeta",
        "hokmeta_api": "بيانات hokmeta",
        "admin": "لوحة الإدارة",
        "editorial": "قائمة المواجهات القديمة",
        "legacy": "بيانات قديمة",
    }.get(source, source)


# --------------------------------------------------------------------------
# جمع المصادر
# --------------------------------------------------------------------------
def parse_hokmeta_counter_page(raw: str) -> List[str]:
    """أسماء الأبطال اللي بتغلب بطل الصفحة، من صفحة الكونتر في hokmeta."""
    start = raw.find("Best Counters to")
    if start < 0:
        return []
    seg = raw[start:start + 30000]
    names: List[str] = []
    for chunk in re.split(r'<a class="flex flex-col gap-2', seg)[1:]:
        href = re.search(r'href="/hero/([a-z0-9\-]+)/counters/"', chunk)
        if not href:
            continue
        name = re.search(r'text-sm font-semibold text-white">([^<]+)<', chunk)
        if name:
            names.append(html.unescape(name.group(1)).strip())
    return names


def parse_hokstats_counters(raw: str) -> Dict[str, Dict[str, List[str]]]:
    """مواجهات hokstats: {"slug": {"strong": [...], "weak": [...]}} من الـ JSON المدمج.

    الصفحة بتحط كل الأبطال في <script type="application/json"> واحد: strong =
    أبطال البطل ده بيغلبهم، weak = أبطال بيغلبوه. الاتجاهين موجودين، فالمصدر ده
    بيدي صورة كاملة لكل بطل مش اتجاه واحد بس.
    """
    match = re.search(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', raw, re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return {}
    out: Dict[str, Dict[str, List[str]]] = {}
    for hero in data.get("heroes") or []:
        slug = str(hero.get("id") or "").strip()
        if not slug:
            continue
        out[slug] = {
            "strong": [str(x) for x in (hero.get("strong") or [])],
            "weak": [str(x) for x in (hero.get("weak") or [])],
        }
    return out


def parse_cn_hero_relations(raw_bytes: bytes) -> Dict[str, List[str]]:
    """علاقات البطل من صفحة اللعبة الرسمية: بيرجع {"beats": [...], "losesTo": [...]} بالأرقام."""
    raw = raw_bytes.decode("gb18030", errors="ignore")
    start = raw.find("英雄关系")
    if start < 0:
        return {}
    block = raw[start:start + 16000]
    parts = re.split(r'<div class="hero-info l info"', block)
    out: Dict[str, List[str]] = {}
    labels = {"压制英雄": "beats", "被压制英雄": "losesTo"}
    for part in parts[1:]:
        title = re.search(r"</i>([^<]+)</div>", part)
        if not title:
            continue
        key = labels.get(title.group(1).strip())
        if not key:
            continue
        out[key] = re.findall(r'href="(\d+)\.shtml"', part)
    return out


# --------------------------------------------------------------------------
# الدمج
# --------------------------------------------------------------------------
def source_trust(
    sources: Dict[Tuple[str, str], Set[str]],
    arbiter: str = "hokstats",
) -> Dict[Tuple[str, str], Dict[str, float]]:
    """ثقة كل مصدر عند كل بطل، مقاسة باتفاقه مع الحكم (hokstats) في المواضع اللي بيحكم فيها.

    بيرجع {(hero_id, source): {"agree": n, "disagree": n, "score": 0..1}}.
    الحكاية: مصدر بيتفق مع hokstats في اللي بيقوله، بيبقى أوثق في اللي هو لوحده
    بيقوله — ده ترتيب، مش اختراع علاقة.
    """
    arbiter_pairs = {pair for pair, tags in sources.items() if arbiter in tags}
    trust: Dict[Tuple[str, str], Dict[str, float]] = {}
    for (loser, winner), tags in sources.items():
        reverse = (winner, loser)
        agrees = (loser, winner) in arbiter_pairs
        disagrees = reverse in arbiter_pairs
        if not agrees and not disagrees:
            continue
        for hero in (loser, winner):
            for tag in tags:
                if tag == arbiter:
                    continue
                cell = trust.setdefault((hero, tag), {"agree": 0, "disagree": 0, "score": 0.5})
                cell["agree" if agrees else "disagree"] += 1
    for cell in trust.values():
        total = cell["agree"] + cell["disagree"]
        cell["score"] = round(cell["agree"] / total, 3) if total else 0.5
    return trust


def _trust_score(trust, hero: str, tags: Iterable[str]) -> float:
    """أعلى ثقة بين مصادر العلاقة عند البطل — بتستخدم وقت التعارض بس."""
    scores = [trust[(hero, t)]["score"] for t in tags if (hero, t) in trust]
    return max(scores) if scores else 0.5


def _top_source(tags: Iterable[str]) -> str:
    """المصدر الأعلى سلطة في وسم العلاقة — بيتسجل مع كل تعارض."""
    return max(tags, key=lambda t: (SOURCE_RANK.get(t, 0), t)) if tags else ""


def merge_edges(
    sources: Dict[Tuple[str, str], Set[str]],
) -> Tuple[Dict[Tuple[str, str], Set[str]], List[Dict[str, Any]]]:
    """بيدمج علاقات (خاسر، فايز) ← مصادر، ويحل التعارض بالسلطة.

    بيرجع (العلاقات النهائية، سجل التعارضات).
    """
    trust = source_trust(sources)

    def rank(tags: Set[str], hero: str = "") -> Tuple[int, float, int]:
        base = max((SOURCE_RANK.get(t, 0) for t in tags), default=0)
        return (base, _trust_score(trust, hero, tags), len(tags))

    drop: Set[Tuple[str, str]] = set()
    conflicts: List[Dict[str, Any]] = []
    for (loser, winner), tags in list(sources.items()):
        reverse = (winner, loser)
        if reverse not in sources or (loser, winner) in drop or reverse in drop:
            continue
        # الوقت اللي الحكم (hokstats) ساكت فيه: الثقة عند نفس البطل بتفصل بين
        # المصادر اللي على نفس الدرجة من السلطة.
        a, b = rank(tags, loser), rank(sources[reverse], loser)
        entry = {
            "kept": [loser, winner],
            "keptSources": sorted(tags),
            "dropped": [winner, loser],
            "droppedSources": sorted(sources[reverse]),
        }
        if a > b:
            drop.add(reverse)
            entry["decidedBy"] = _top_source(tags)
        elif b > a:
            drop.add((loser, winner))
            entry["kept"], entry["dropped"] = [winner, loser], [loser, winner]
            entry["keptSources"], entry["droppedSources"] = sorted(sources[reverse]), sorted(tags)
            entry["decidedBy"] = _top_source(sources[reverse])
        else:
            # تعادل في السلطة: بنفصل بالعدد، وبعد كده بالترتيب الثابت — مفيش
            # اتجاهين بيتسابوا، عشان العلاقة ماتضيعش من الاتنين.
            keep_reverse = len(sources[reverse]) > len(tags) or (
                len(sources[reverse]) == len(tags) and reverse < (loser, winner)
            )
            if keep_reverse:
                drop.add((loser, winner))
                entry["kept"], entry["dropped"] = [winner, loser], [loser, winner]
                entry["keptSources"], entry["droppedSources"] = sorted(sources[reverse]), sorted(tags)
                entry["decidedBy"] = _top_source(sources[reverse])
            else:
                drop.add(reverse)
                entry["decidedBy"] = _top_source(tags)
            entry["tieBreak"] = True
        conflicts.append(entry)

    final = {key: tags for key, tags in sources.items() if key not in drop}
    return final, conflicts


def agreement_stats(
    final: Dict[Tuple[str, str], Set[str]],
    conflicts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """اتفاق hokstats مع باقي المصادر: كام علاقة، كام واحدة حسمها، وكام لسه مختلفة."""
    stats_hok = [k for k, tags in final.items() if "hokstats" in tags]
    decided = [c for c in conflicts if c.get("decidedBy") == "hokstats"]
    contested = [c for c in conflicts if c.get("kept")]
    unresolved = [c for c in conflicts if not c.get("kept")]
    return {
        "relations": len(final),
        "hokstatsRelations": len(stats_hok),
        "hokstatsShare": round(100.0 * len(stats_hok) / len(final), 1) if final else 0.0,
        "contested": len(conflicts),
        "decidedByHokstats": len(decided),
        "decidedByOther": len(contested) - len(decided),
        "unresolved": len(unresolved),
        "unresolvedSample": unresolved[:10],
    }


def admin_flips(conflicts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """التعارضات اللي تعديل لوحة الإدارة كسبها ضد مصدر مسحوب — قايمة مراجعة.

    مش خطأ: هو الحكم. بس بنسجلها عشان تبقى ظاهرة لو حب يراجع تعديلاته.
    """
    out = []
    for entry in conflicts:
        kept = entry.get("keptSources") or []
        dropped = entry.get("droppedSources") or []
        if "admin" in kept and any(tag in dropped for tag in ("cn_official", "hokmeta_pages", "hokmeta_api")):
            out.append(entry)
    return out


def level_of(tags: Set[str]) -> str:
    """A = مصدرين مستقلين متفقين، B = مصدر واحد ولا حاجة بتناقضه."""
    independent = {t for t in tags if t not in ("legacy", "editorial")}
    return "A" if len(independent) >= 2 else "B"


def build_matchup_rows(
    heroes: List[Dict[str, Any]],
    edges: Dict[Tuple[str, str], Set[str]],
    keep_legacy: bool = True,
) -> Dict[str, Any]:
    """يحوّل العلاقات لصفوف جاهزة للكتابة: أعمدة العرض + أسباب لكل علاقة.

    keep_legacy: البطل اللي مفيش له أي علاقة في أي مصدر بيفضل على بياناته
    القديمة (متوسمة legacy) بدل ما قسم المواجهات بتاعه يبقى فاضي.
    """
    by_id = {str(h["id"]): h for h in heroes}
    edges = dict(edges)
    legacy_heroes: List[str] = []
    if keep_legacy:
        covered = {hero for edge in edges for hero in edge}
        for hero_id, hero in by_id.items():
            if hero_id in covered:
                continue
            current_good = [str(x) for x in (hero.get("goodAgainstHeroIds") or []) if str(x).strip()]
            current_weak = [str(x) for x in (hero.get("weakAgainstHeroIds") or []) if str(x).strip()]
            if not current_good and not current_weak:
                continue
            legacy_heroes.append(hero_id)
            for other in current_weak:
                if other in by_id:
                    edges.setdefault((hero_id, other), set()).add("legacy")
            for other in current_good:
                if other in by_id:
                    edges.setdefault((other, hero_id), set()).add("legacy")
    good: Dict[str, Set[str]] = {hid: set() for hid in by_id}
    weak: Dict[str, Set[str]] = {hid: set() for hid in by_id}
    reasons: Dict[str, Dict[str, Any]] = {hid: {} for hid in by_id}
    source_only = 0

    for index, ((loser, winner), tags) in enumerate(sorted(edges.items())):
        if loser not in by_id or winner not in by_id or loser == winner:
            continue
        weak[loser].add(winner)
        good[winner].add(loser)
        if tags == {"legacy"}:
            # علاقة قديمة مالهاش أي مصدر حالي: بتتحفظ زي ما هي ومابنخترعش ليها
            # تفسير، والسبب بيقول إنها بيانات قديمة.
            reason = {
                "ar": f"علاقة قديمة بين {by_id[loser]['name'].get('ar', '')} و{by_id[winner]['name'].get('ar', '')}، لسه محتاجة تأكيد.",
                "basis": "بيانات قديمة محفوظة",
                "mechanism": "legacy",
            }
        else:
            reason = build_reason(by_id[loser], by_id[winner], sorted(tags), variant_seed=index)
        assert_clean_text(reason["ar"], f"{loser}->{winner}")
        if reason["mechanism"] == "source_only":
            source_only += 1
        payload = {
            "dir": "losesTo",
            "level": level_of(tags),
            "sources": sorted(tags),
            "ar": reason["ar"],
            "basis": reason["basis"],
            "mechanism": reason["mechanism"],
        }
        reasons[loser][winner] = payload
        # نفس الجملة من ناحية الفايز: هي بتسمي الاتنين، فبتتقرا صح في الاتجاهين.
        reasons[winner][loser] = {**payload, "dir": "beats"}

    def ordered(ids: Set[str]) -> List[str]:
        return sorted(ids, key=lambda value: (len(value), value))

    rows = {}
    for hid in by_id:
        rows[hid] = {
            "goodAgainstHeroIds": ordered(good[hid]),
            "weakAgainstHeroIds": ordered(weak[hid]),
            "matchupReasons": reasons[hid],
        }
    return {
        "rows": rows,
        "stats": {
            "edges": sum(len(v) for v in good.values()),
            "heroes": len(by_id),
            "sourceOnlyReasons": source_only,
            "legacyHeroes": legacy_heroes,
        },
    }

# --------------------------------------------------------------------------
# الشبكة (الموديول مستقل: بيجيب مصادره بنفسه)
# --------------------------------------------------------------------------
UA = "HokHub-Sync/1.0 (+https://github.com/Tarek-Hegazy/hok-hub-app)"
TIMEOUT = 45
RETRIES = 3


def http_bytes(url: str) -> bytes:
    """GET خام — صفحات اللعبة الرسمية بترجع GBK مش UTF-8."""
    import time as _time
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    last: Optional[Exception] = None
    for attempt in range(1, RETRIES + 1):
        try:
            request = Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urlopen(request, timeout=TIMEOUT) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:  # noqa: PERF203
            last = exc
            if attempt < RETRIES:
                _time.sleep(2 * attempt)
    raise RuntimeError(f"تعذر جلب {url}: {last}")


def http_text(url: str) -> str:
    return http_bytes(url).decode("utf-8", "replace")


# التوازي: صفحات العلاقات كانت بتتسحب واحدة ورا التانية مع وقفة 0.15 ثانية لكل
# بطل، فالسحب كان بياخد دقايق (120 بطل). نفس نمط سحب المعدات: 8 طلبات مع بعض،
# والتوقف اليدوي بيتشال لأن الضغط الحقيقي على المصدر بقى محسوب بالتوازي ده.
CONCURRENCY = max(1, int(os.environ.get("MATCHUP_CONCURRENCY", "8")))


def fetch_many(urls: List[str], decode: bool = True) -> Dict[str, Tuple[Optional[Any], Optional[str]]]:
    """سحب صفحات كتير على التوازي — بيرجع url ← (المحتوى، الخطأ).

    كل صفحة لوحدها: فشل واحدة مايوقفش الباقي، والخطأ بيرجع مع الـurl عشان
    يتسجل في تقرير التشغيل بدل ما يضيع.
    """
    def one(url: str):
        try:
            data = http_bytes(url)
            return url, (data.decode("utf-8", "replace") if decode else data), None
        except Exception as exc:  # noqa: BLE001 - صفحة واحدة
            return url, None, str(exc)

    out: Dict[str, Tuple[Optional[Any], Optional[str]]] = {}
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        for url, content, error in pool.map(one, list(dict.fromkeys(urls))):
            out[url] = (content, error)
    return out


def collect_sources(
    heroes: List[Dict[str, Any]],
    hokmeta_rows: List[Dict[str, Any]],
    editorial: Dict[str, Dict[str, Any]],
    log: Optional[Any] = None,
) -> Tuple[Dict[Tuple[str, str], Set[str]], Dict[str, Any]]:
    """بيجمع العلاقات من كل المصادر ويرجعها (خاسر، فايز) ← وسوم.

    hokmeta_rows هي صفوف hokmeta/api/heroes.json زي ما هي (فيها slug و tencentId).
    """
    import time as _time

    by_id = {str(h["id"]): h for h in heroes}
    name_to_id: Dict[str, str] = {}
    slug_to_id: Dict[str, str] = {}
    # أسماء hokmeta الإنجليزية اللي بتختلف عن الاسم اللي عندنا لنفس البطل.
    ar_name_to_id: Dict[str, str] = {}
    for hid, hero in by_id.items():
        ar = (hero.get("name") or {}).get("ar") if isinstance(hero.get("name"), dict) else ""
        if ar:
            ar_name_to_id[str(ar)] = hid
    for alias, ar in NAME_ALIASES.items():
        if ar in ar_name_to_id:
            name_to_id[alias] = ar_name_to_id[ar]
    for row in hokmeta_rows:
        hid = str(row.get("tencentId") or "").strip()
        if not hid or hid not in by_id:
            continue
        name = row.get("name")
        if name:
            name_to_id[str(name)] = hid
        if row.get("slug"):
            slug_to_id[str(row["slug"])] = hid

    sources: Dict[Tuple[str, str], Set[str]] = {}
    report: Dict[str, Any] = {"hokmetaPages": 0, "cnOfficial": 0, "hokmetaApi": 0,
                              "admin": 0, "editorial": 0, "adminEdges": 0,
                              "pageFailures": [], "cnFailures": []}

    def add(loser: str, winner: str, tag: str) -> None:
        if loser == winner or loser not in by_id or winner not in by_id:
            return
        sources.setdefault((loser, winner), set()).add(tag)

    # 1) صفحات الكونتر في hokmeta — على التوازي
    page_urls = {slug: HOKMETA_COUNTER_PAGE.format(slug=slug) for slug in slug_to_id}
    pages = fetch_many(list(page_urls.values()))
    for slug, page_hero in sorted(slug_to_id.items()):
        raw, error = pages.get(page_urls[slug], (None, "لم تُسحب"))
        if raw is None:
            report["pageFailures"].append({"slug": slug, "error": error})
            continue
        for counter_name in parse_hokmeta_counter_page(raw):
            counter_id = name_to_id.get(counter_name)
            if counter_id:
                add(page_hero, counter_id, "hokmeta_pages")

    # 2) علاقات الأبطال الرسمية في pvp.qq.com (ids بس)
    try:
        cn_list = json.loads(http_text(CN_HERO_LIST).lstrip("\ufeff"))
    except Exception as exc:  # noqa: BLE001
        cn_list = []
        report["cnFailures"].append({"heroList": str(exc)})
    cn_ids = {str(entry.get("ename")) for entry in cn_list if entry.get("ename") is not None}
    cn_targets = sorted(cn_ids & set(by_id))
    cn_urls = {hero_id: CN_HERO_DETAIL.format(hero_id=hero_id) for hero_id in cn_targets}
    cn_pages = fetch_many(list(cn_urls.values()), decode=False)
    for hero_id in cn_targets:
        payload, error = cn_pages.get(cn_urls[hero_id], (None, "لم تُسحب"))
        if payload is None:
            report["cnFailures"].append({"hero": hero_id, "error": error})
            continue
        try:
            relations = parse_cn_hero_relations(payload)
        except Exception as exc:  # noqa: BLE001
            report["cnFailures"].append({"hero": hero_id, "error": str(exc)})
            continue
        for target in relations.get("beats", []):
            add(target, hero_id, "cn_official")
        for source in relations.get("losesTo", []):
            add(hero_id, source, "cn_official")

    # 3) hokstats: مجمّع بيدي الاتجاهين لكل بطل (Strong against / Countered by)
    try:
        stats_rows = parse_hokstats_counters(http_text(HOKSTATS_COUNTERS))
    except Exception as exc:  # noqa: BLE001
        stats_rows = {}
        report["cnFailures"].append({"hokstats": str(exc)})
    report["hokstats"] = 0
    for slug, sides in sorted(stats_rows.items()):
        hero_id = slug_to_id.get(slug)
        if not hero_id:
            continue
        for target_slug in sides.get("strong") or []:
            target = slug_to_id.get(target_slug)
            if target:
                add(target, hero_id, "hokstats")   # البطل بيغلبه
                report["hokstats"] += 1
        for target_slug in sides.get("weak") or []:
            target = slug_to_id.get(target_slug)
            if target:
                add(hero_id, target, "hokstats")   # البطل بيخسر منه
                report["hokstats"] += 1
    report["hokstatsHeroes"] = len(stats_rows)

    # 4) بيانات hokmeta اللي عندنا (نفس أصل الصفحات، فبتتسجل باسمها)
    for row in hokmeta_rows:
        hero_id = str(row.get("tencentId") or "").strip()
        if hero_id not in by_id:
            continue
        for counter_name in row.get("counters") or []:
            if str(counter_name) in JUNK_NAMES:
                continue
            target = name_to_id.get(str(counter_name))
            if target:
                add(target, hero_id, "hokmeta_api")
        for source_name in row.get("counteredBy") or []:
            if str(source_name) in JUNK_NAMES:
                continue
            target = name_to_id.get(str(source_name))
            if target:
                add(hero_id, target, "hokmeta_api")

    # 4) قايمة المحرّر:
    #   - الصف اللي اتحفظ من لوحة الإدارة (admin_edited_at متسجل) = مصدر كامل
    #     بأعلى سلطة، وبيضيف علاقاته زي ما هي.
    #   - البذرة القديمة (من غير ختم) = بتأكد بس. علاقة موجودة في مصدر مسحوب
    #     بتتوسم editorial، والعلاقة اللي مالهاش أي مصدر تاني بتتسقط ومابتظهرش.
    admin_edges = 0
    seed_only_dropped = 0
    for hero_id, entry in editorial.items():
        counter_ids = entry.get("ids") or []
        is_admin = bool(entry.get("admin"))
        for counter_id in counter_ids:
            key = (hero_id, str(counter_id))
            if is_admin:
                before = len(sources.get(key, ()))
                add(hero_id, str(counter_id), "admin")
                if len(sources.get(key, ())) > before:
                    admin_edges += 1
            elif key in sources:
                add(hero_id, str(counter_id), "editorial")
            else:
                seed_only_dropped += 1

    for tags in sources.values():
        for tag in tags:
            if tag == "hokmeta_pages":
                report["hokmetaPages"] += 1
            elif tag == "cn_official":
                report["cnOfficial"] += 1
            elif tag == "hokmeta_api":
                report["hokmetaApi"] += 1
            elif tag == "admin":
                report["admin"] += 1
            elif tag == "editorial":
                report["editorial"] += 1
    report["adminEdges"] = admin_edges
    report["seedOnlyDropped"] = seed_only_dropped
    return sources, report
