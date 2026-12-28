import asyncio
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from hok import HOKAPI, cache_manager
from supabase import Client, create_client

load_dotenv()

ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
VALID_TIERS = {"S", "A", "B", "C"}


def to_serializable(obj: Any) -> Any:
    """تحويل كائنات Dataclass و Enum و datetime إلى هياكل JSON آمنة."""
    if is_dataclass(obj):
        return {k: to_serializable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "value") and not isinstance(obj, (str, bytes, dict, list, tuple)):
        return obj.value
    if isinstance(obj, list):
        return [to_serializable(i) for i in obj]
    if isinstance(obj, tuple):
        return [to_serializable(i) for i in obj]
    if isinstance(obj, dict):
        return {str(k): to_serializable(v) for k, v in obj.items()}
    if hasattr(obj, "__dict__"):
        return {k: to_serializable(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return obj


def contains_arabic(text: Optional[str]) -> bool:
    """التحقق من وجود أحرف عربية في النص."""
    if not text or not isinstance(text, str):
        return False
    return bool(ARABIC_CHAR_RE.search(text))


def find_comment_lists(obj: Any, found: List[Dict[str, Any]]) -> None:
    """البحث التكراري عن أي قوائم تعليقات داخل ugcData."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "commentList" and isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        found.append(item)
            else:
                find_comment_lists(v, found)
    elif isinstance(obj, list):
        for item in obj:
            find_comment_lists(item, found)


def extract_arabic_comments(details: Dict[str, Any]) -> List[Dict[str, Any]]:
    """استخراج وفلترة التعليقات العربية فقط من ugcData."""
    ugc_data = details.get("ugcData") or {}
    raw_comments: List[Dict[str, Any]] = []
    find_comment_lists(ugc_data, raw_comments)

    arabic_comments: List[Dict[str, Any]] = []
    seen_ids = set()

    for item in raw_comments:
        text = (
            item.get("content")
            or item.get("commentContent")
            or item.get("commentText")
            or item.get("text")
            or ""
        )
        if not contains_arabic(text):
            continue

        cid = str(item.get("commentId") or item.get("id") or f"{text[:30]}_{len(arabic_comments)}")
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        arabic_comments.append(item)

    return arabic_comments


def extract_patch_history(details: Dict[str, Any]) -> List[Dict[str, Any]]:
    """استخراج سجل تعديلات الباتش والمواسم من heroData.adjustData."""
    hero_data = details.get("heroData") or {}
    adjust_data = hero_data.get("adjustData")
    if isinstance(adjust_data, list):
        return adjust_data
    if isinstance(adjust_data, dict):
        return [adjust_data]
    return []


FORM_ORDINALS = {
    1: "الهيئة الأساسية",
    2: "الهيئة الثانية",
    3: "الهيئة الثالثة",
    4: "الهيئة الرابعة",
    5: "الهيئة الخامسة",
}


def _form_name_from_prefix(names: List[str]) -> str:
    """اسم الهيئة لو المهارات بادئتها بتقولها (زي «التألق: …»).

    الباسيف عادةً اسمه من غير بادئة، فبنقرا البادئة من المهارات اللي فيها ":"
    وبس، وبشرط إن اتنين على الأقل يتشاركوا نفس البادئة عشان ما نغلطش في مهارة
    واحدة اسمها فيه نقطتين.
    """
    counts: Dict[str, int] = {}
    for name in names:
        text = (name or "").strip()
        if ":" not in text:
            continue
        prefix = text.split(":", 1)[0].strip()
        if prefix:
            counts[prefix] = counts.get(prefix, 0) + 1
    if not counts:
        return ""
    prefix, hits = max(counts.items(), key=lambda item: item[1])
    return prefix if hits >= 2 else ""


def extract_skills(details: Dict[str, Any]) -> List[Dict[str, Any]]:
    """استخراج قائمة مهارات البطل من strategyData.skill.

    كل مجموعة (group) في strategyData.skill = هيئة/شكل مهارات مختلف. بنكتب مع
    كل مهارة formIndex (١، ٢، ٣…) و formName، عشان التطبيق يقدر يعرض كل هيئة
    لوحدها. البطل اللي عنده مجموعة واحدة: formIndex = 1 و formName فاضي
    (مفيش عنوان ليه).
    """
    strategy = details.get("strategyData") or {}
    skill_groups = strategy.get("skill") or []
    skills_flat: List[Dict[str, Any]] = []

    groups: List[List[Dict[str, Any]]] = []
    if isinstance(skill_groups, list):
        for group in skill_groups:
            collected: List[Dict[str, Any]] = []
            if isinstance(group, dict):
                s_list = group.get("skillList") or []
                if isinstance(s_list, list):
                    collected = [s for s in s_list if isinstance(s, dict)]
            elif isinstance(group, list):
                collected = [s for s in group if isinstance(s, dict)]
            # مجموعة فاضية مش هيئة؛ مش بنحسبها في الترتيب.
            if collected:
                groups.append(collected)

    multi_form = len(groups) > 1
    for index, collected in enumerate(groups, start=1):
        names = [str(s.get("skillName") or s.get("name") or "") for s in collected]
        form_name = ""
        if multi_form:
            form_name = _form_name_from_prefix(names) or FORM_ORDINALS.get(index, f"الهيئة {index}")
        for skill in collected:
            row = dict(skill)
            row["formIndex"] = index
            row["formName"] = form_name
            skills_flat.append(row)

    return skills_flat


def extract_partner_hero_ids(details: Dict[str, Any], self_hero_id_str: str) -> List[str]:
    """استخراج أرقام IDs الأبطال الشركاء من strategyData.combination."""
    strategy = details.get("strategyData") or {}
    combinations = strategy.get("combination") or []
    partner_ids: List[str] = []
    seen_ids = set()

    if isinstance(combinations, list):
        for combo in combinations:
            if not isinstance(combo, dict):
                continue
            hero_list = combo.get("heroCombination") or []
            if isinstance(hero_list, list):
                for h in hero_list:
                    if not isinstance(h, dict):
                        continue
                    hid = str(h.get("heroId") or "").strip()
                    if not hid or hid == self_hero_id_str or hid in seen_ids:
                        continue
                    seen_ids.add(hid)
                    partner_ids.append(hid)

    return partner_ids


def extract_skins_and_wallpapers(
    details: Dict[str, Any],
    fallback_icon: str,
    fallback_cover: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """استخراج السكنات والخلفيات من worldData.libraryList و baseInfo.displayData."""
    base_info = details.get("baseInfo") or {}
    display_data = base_info.get("displayData") or {}
    world_data = details.get("worldData") or {}
    library_list = world_data.get("libraryList") or []

    skins: List[Dict[str, Any]] = []
    wallpapers: List[Dict[str, Any]] = []
    seen_wp_urls = set()

    def add_wallpaper(wp: Dict[str, Any]) -> None:
        url = (wp.get("url") or wp.get("oriPicUrl") or "").strip()
        if not url or url in seen_wp_urls:
            return
        seen_wp_urls.add(url)
        wallpapers.append(wp)

    for key, label in [
        ("heroCover", "غلاف البطل الرئيسي"),
        ("heroCoverHz", "غلاف طولي"),
        ("heroTopCover", "غلاف علوي"),
        ("heroWorldIcon", "صورة عالم البطل"),
    ]:
        u = display_data.get(key)
        if isinstance(u, str) and u.startswith("http"):
            add_wallpaper({"title": label, "url": u, "source": f"displayData.{key}"})

    if isinstance(library_list, list):
        for entry in library_list:
            if not isinstance(entry, dict):
                continue
            img = entry.get("image") or {}
            title = img.get("title1") or img.get("title2") or ""
            url = img.get("oriPicUrl") or ""
            width = img.get("oriPicWidth")
            height = img.get("oriPicHeight")

            item_obj = {
                "id": img.get("id") or entry.get("id"),
                "title": title,
                "subtitle": img.get("title2") or "",
                "url": url,
                "width": width,
                "height": height,
                "heatValue": img.get("heatValue"),
            }
            if url:
                skins.append(item_obj)
                add_wallpaper(item_obj)

    if not skins and (fallback_cover or fallback_icon):
        skins.append({
            "id": "default",
            "title": "المظهر الأساسي",
            "url": fallback_cover or fallback_icon,
        })

    return skins, wallpapers


def _pick_rate(stats: Dict[str, Any]) -> Optional[float]:
    """نسبة الاختيار % من Camp (showRate كسر من 1) — أو None لو مش موجودة."""
    value = (stats or {}).get("showRate")
    if isinstance(value, (int, float)) and value > 0:
        return round(float(value) * 100, 2)
    return None


def hero_fingerprint(entry: Dict[str, Any], season_id: str) -> str:
    """بصمة ملخص البطل من فهرس Camp.

    البصمة دي بتتغير لما الملخص نفسه يتغير (اسم، دور، مسار، أيقونة، موسم).
    أرقام الرانك مش داخلة فيها بقصد: بتتحدث من `get_hero_rankings` كل تشغيل
    من غير ما تحتاج صفحة تفاصيل البطل.
    """
    payload = {"hero": entry, "season": season_id}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def load_hero_state(supabase: Client) -> Dict[str, str]:
    """بصمات آخر سحب لكل بطل من جدول `hero_sync_state`."""
    try:
        rows = supabase.table("hero_sync_state").select("hero_id,fingerprint").execute().data or []
    except Exception as exc:  # noqa: BLE001 - الجدول لسه مش موجود
        print(f"⚠️ تعذر قراءة بصمات الأبطال ({exc}) — هنعيد سحب تفاصيل كل الأبطال")
        return {}
    return {str(r["hero_id"]): str(r.get("fingerprint") or "") for r in rows if r.get("hero_id")}


def save_hero_state(supabase: Client, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    try:
        supabase.table("hero_sync_state").upsert(rows, on_conflict="hero_id").execute()
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ تعذر تخزين بصمات الأبطال: {exc}")


def build_stats_map(rankings_data: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """بناء خريطة إحصائيات الرانك لكل بطل حسب heroId."""
    stats_by_hero: Dict[str, Dict[str, Any]] = {}
    for entry in rankings_data:
        if not isinstance(entry, dict):
            continue
        hero_id = entry.get("heroId") or (entry.get("heroInfo") or {}).get("heroId")
        if hero_id is None:
            continue
        hero_info = entry.get("heroInfo") or {}
        stats_by_hero[str(hero_id)] = {
            "heroId": entry.get("heroId"),
            "winRate": entry.get("winRate"),
            "banRate": entry.get("banRate"),
            "showRate": entry.get("showRate"),
            "tRank": entry.get("tRank"),
            "position": entry.get("position"),
            "heroCover": hero_info.get("heroCover") or "",
            "heroCareer": hero_info.get("heroCareer") or "",
            "beginPhase": entry.get("beginPhase"),
            "midPhase": entry.get("midPhase"),
            "endPhase": entry.get("endPhase"),
            "killNum": entry.get("killNum"),
            "output": entry.get("output"),
            "money": entry.get("money"),
            "moneyPerMin": entry.get("moneyPerMin"),
            "suffer": entry.get("suffer"),
            "assist": entry.get("assist"),
            "towerDamage": entry.get("towerDamage"),
            "towerNum": entry.get("towerNum"),
            "mvp": entry.get("mvp"),
            "goldPlay": entry.get("goldPlay"),
            "teamWinRate": entry.get("teamWinRate"),
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
    return stats_by_hero


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        or os.environ.get("SUPABASE_ANON_KEY", "").strip()
        or os.environ.get("SUPABASE_KEY", "").strip()
    )
    if not url or not key:
        raise RuntimeError(
            "يرجى ضبط SUPABASE_URL و SUPABASE_SERVICE_ROLE_KEY أو SUPABASE_ANON_KEY في ملف .env"
        )
    return create_client(url, key)


async def fetch_en_hero_names() -> Dict[str, str]:
    """جلب الأسماء الإنجليزية للأبطال لإضافتها داخل name.en."""
    en_api = HOKAPI(region=608, language="en")
    en_names: Dict[str, str] = {}
    try:
        # use_cache=False مقصودة: كاش المكتبة مش بيفرّق بين اللغات.
        en_heroes_raw = await en_api.get_all_heroes(use_cache=False)
        for eh in (en_heroes_raw or []):
            eh_ser = to_serializable(eh) or {}
            eh_id = eh_ser.get("heroId") or eh_ser.get("id")
            eh_name = eh_ser.get("heroName") or ""
            if eh_id is not None and eh_name:
                en_names[str(eh_id)] = str(eh_name).strip()
    except Exception as exc:
        print(f"⚠️ تعذر جلب الأسماء الإنجليزية: {exc}")
    finally:
        await en_api.close()
    return en_names


async def fetch_hero_details_safe(api: HOKAPI, hero_id: Any, retries: int = 4) -> Dict[str, Any]:
    """جلب تفاصيل البطل مع إعادة المحاولة عند حدوث قفل مؤقت في قاعدة الكاش."""
    for attempt in range(1, retries + 1):
        try:
            raw = await api.get_hero_details(hero_id)
            return to_serializable(raw) or {}
        except Exception as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < retries:
                await asyncio.sleep(0.5 * attempt)
                continue
            print(f"⚠️ تعذر جلب تفاصيل البطل {hero_id}: {exc}")
            return {}
    return {}



def arabic_season_name(raw: str, season_id: str = "") -> str:
    """اسم الموسم بالعربي اللي التطبيق بيستخدمه.

    Camp بيرجّع الاسم الإنجليزي (مثال: "S17" أو "Season 17") والشاشات عربية،
    فبنحوّله لـ«الموسم 17» بدل ما يظهر "S17" للمستخدم.
    """
    raw = (raw or "").strip()
    if not raw:
        return f"الموسم {season_id}" if season_id else ""
    if ARABIC_CHAR_RE.search(raw):
        return raw
    match = re.match(r"^(?:S|Season)\s*(\d+)$", raw, re.IGNORECASE)
    if match:
        return f"الموسم {match.group(1)}"
    if season_id:
        return f"الموسم {season_id}"
    return raw


def start_sync_run(supabase: Client, started_at: str) -> Optional[int]:
    """بيفتح صف «جاري» قبل السحب — عشان الشاشة تعرض تقدّم وزرار الإلغاء يلاقي
    رقم تشغيل GitHub (`GITHUB_RUN_ID` موجود في Actions كمتغير افتراضي)."""
    trigger = os.environ.get("SYNC_TRIGGER", "manual")
    details: Dict[str, Any] = {"running": True, "progress": {"step": "بدء"}}
    run_id = (os.environ.get("GITHUB_RUN_ID") or "").strip()
    if run_id:
        details["runId"] = run_id
    try:
        data = (
            supabase.table("sync_runs")
            .insert(
                {
                    "started_at": started_at,
                    "finished_at": None,
                    "mode": trigger,
                    "source": "camp",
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
        return (data[0] or {}).get("id") if data else None
    except Exception as exc:  # noqa: BLE001 - فشل التسجيل مايفشّلش السحب
        print(f"⚠️ تعذر فتح سجل التشغيل: {exc}")
        return None


def report_progress(supabase: Client, run_id: Optional[int], step: str, **extra: Any) -> None:
    """تحديث خطوة التشغيل الحالية للعرض — فشله مايوقفش السحب."""
    if not run_id:
        return
    payload: Dict[str, Any] = {"running": True, "progress": {"step": step}}
    payload["progress"].update(extra)
    try:
        supabase.table("sync_runs").update({"details": payload}).eq("id", run_id).execute()
    except Exception:  # noqa: BLE001
        pass


def log_sync_run(
    supabase: Client,
    *,
    started_at: str,
    found: int,
    added_ids: List[str],
    added_names: List[str],
    season_id: str,
    season_name: str,
    ok: bool,
    error: Optional[str] = None,
    run_id: Optional[int] = None,
) -> None:
    """تسجيل نتيجة السحب في جدول sync_runs — فشل التسجيل ما بيفشّلش السحب نفسه.

    `run_id` = الصف اللي اتفتح في `start_sync_run`؛ لو موجود بنقفله بدل ما
    نضيف صف تاني.
    """
    trigger = os.environ.get("SYNC_TRIGGER", "manual")
    details: Dict[str, Any] = {
        "addedIds": added_ids,
        "addedNames": added_names,
        "seasonId": season_id,
        "seasonName": season_name,
        "runUrl": os.environ.get("GITHUB_RUN_URL", ""),
    }
    if error:
        details["error"] = error
    row = {
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "mode": trigger,
        "source": "camp",
        "actor": trigger,
        "found": found,
        "added": len(added_ids),
        "pending": 0,
        "errors": 0 if ok else 1,
        "ok": ok,
        "details": details,
    }
    try:
        if run_id:
            supabase.table("sync_runs").update(row).eq("id", run_id).execute()
        else:
            supabase.table("sync_runs").insert(row).execute()
    except Exception as exc:
        print(f"⚠️ تعذر تسجيل نتيجة السحب في sync_runs: {exc}")
    print("SYNC_SUMMARY " + json.dumps(details, ensure_ascii=False))


async def sync_all(concurrency: int = 2, full: bool = False) -> None:
    supabase = get_supabase_client()
    await cache_manager.initialize()

    started_at = datetime.now(timezone.utc).isoformat()
    # صف «جاري» من الأول: الشاشة بتقرا منه التقدّم، والإلغاء بيلاقي رقم التشغيل.
    run_id = start_sync_run(supabase, started_at)
    done = {"n": 0}
    report_progress(supabase, run_id, "قراءة الأبطال الحاليين")
    try:
        before_rows = (
            supabase.table("heroes").select("id,name,tier,hero_title,pick_rate,stats").execute().data or []
        )
        before_ids = {str(r.get("id")) for r in before_rows}
        before_meta = {str(r.get("id")): r for r in before_rows}
        before_names = {
            str((r.get("name") or {}).get("en") or ""): str(r.get("id")) for r in before_rows
        }
    except Exception as exc:
        print(f"⚠️ تعذر قراءة الأبطال الحاليين قبل السحب: {exc}")
        before_ids = set()
        before_meta = {}
        before_names = {}

    report_progress(supabase, run_id, "أسماء الأبطال بالإنجليزي")
    en_name_map = await fetch_en_hero_names()

    api = HOKAPI(region=608, language="ar")
    try:
        print("⏳ جاري سحب قائمة الأبطال والإحصائيات والتحديثات...")
        # use_cache=False مقصودة: كاش المكتبة مش بيفرّق بين اللغات.
        heroes_raw = await api.get_all_heroes(use_cache=False)
        rankings_raw = await api.get_hero_rankings()
        seasonal_raw = await api.get_seasonal_adjustments()
        homepage_raw = await api.get_homepage_content()
        cards_raw = await api.get_information_cards()

        heroes = [to_serializable(h) for h in (heroes_raw or [])]

        # حماية: Camp بيرجّع الاسم في heroName حسب اللغة المطلوبة. لو الرد جه
        # إنجليزي (كاش قديم أو لغة غلط)، منكتبش إنجليزي مكان العربي.
        arabic_names = sum(
            1
            for h in heroes
            if ARABIC_CHAR_RE.search(str(h.get("heroName") or ""))
        )
        if heroes and arabic_names < len(heroes) * 0.5:
            raise RuntimeError(
                f"رد Camp جه بغير العربي ({arabic_names}/{len(heroes)} اسم عربي) — اتوقف قبل الكتابة"
            )
        rankings = [to_serializable(r) for r in (rankings_raw or [])]
        seasonal = to_serializable(seasonal_raw) or {}
        homepage = to_serializable(homepage_raw) or {}
        cards = to_serializable(cards_raw) or []

        stats_map = build_stats_map(rankings)
        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. مزامنة جدول hok_feed
        season_data = seasonal.get("data") if isinstance(seasonal, dict) else {}
        season_id = str((season_data or {}).get("seasonId") or "")
        season_name = arabic_season_name(
            str((season_data or {}).get("seasonName") or ""), season_id
        )

        feed_rows = [
            {
                "id": "seasonal_adjustments_latest",
                "feed_type": "seasonal_adjustments",
                "season_id": season_id,
                "season_name": season_name,
                "title": f"تعديلات {season_name}" if season_name else "تعديلات التحديث والموسم",
                "payload": seasonal,
                "updated_at": now_iso,
            },
            {
                "id": "homepage_content_latest",
                "feed_type": "homepage_posts",
                "season_id": season_id,
                "season_name": season_name,
                "title": "محتوى وأخبار الصفحة الرئيسية",
                "payload": homepage,
                "updated_at": now_iso,
            },
            {
                "id": "information_cards_latest",
                "feed_type": "information_cards",
                "season_id": season_id,
                "season_name": season_name,
                "title": "بطاقات الأدلة والميتا",
                "payload": {"categories": cards},
                "updated_at": now_iso,
            },
        ]
        supabase.table("hok_feed").upsert(feed_rows, on_conflict="id").execute()
        print(f"✅ تم تحديث جدول hok_feed ({len(feed_rows)} سجلات).")

        # 2. تفاصيل الأبطال — اللي اتغير بس
        # الفكرة: الفهرس (get_all_heroes) هو اللي بيقول مين اتغير. البطل اللي
        # بصمة ملخصه زي آخر سحب مش محتاج صفحة تفاصيل، وأرقامه (رانك/نسبة
        # اختيار) بتتحدّث من الفهرس نفسه. يوم من غير تغييرات = طلبات الفهرس بس.
        state = load_hero_state(supabase)
        fingerprints: Dict[str, str] = {}
        heroes_to_process: List[Dict[str, Any]] = []
        heroes_skipped: List[Dict[str, Any]] = []
        for h in heroes:
            hid = str(h.get("heroId") or h.get("id") or "")
            if not hid:
                continue
            fp = hero_fingerprint(h, season_id)
            fingerprints[hid] = fp
            if not full and state.get(hid) == fp and hid in before_meta:
                heroes_skipped.append(h)
            else:
                heroes_to_process.append(h)
        print(
            f"🔎 بصمات الأبطال: {len(heroes_skipped)} زي ما هم (بدون صفحة تفاصيل) · "
            f"{len(heroes_to_process)} محتاجين تحديث" + (" · تحديث كامل" if full else "")
        )
        report_progress(
            supabase,
            run_id,
            "تفاصيل الأبطال",
            done=0,
            total=len(heroes_to_process),
            skipped=len(heroes_skipped),
        )

        semaphore = asyncio.Semaphore(concurrency)
        hero_rows: List[Dict[str, Any]] = []
        detail_failures: List[str] = []

        async def process_hero(hero_obj: Dict[str, Any]) -> None:
            hero_id = hero_obj.get("heroId") or hero_obj.get("id")
            if hero_id is None:
                return
            hero_id_str = str(hero_id)

            async with semaphore:
                details = await fetch_hero_details_safe(api, hero_id)
                await asyncio.sleep(0.1)

            if not details:
                # صفحة التفاصيل فشلت: مانكتبش صف فاضي مكان بيانات موجودة.
                # الفشل بيتسجل ويفشّل التشغيل في الآخر (بلوك أو rate limit).
                detail_failures.append(hero_id_str)
                return

            base_info = details.get("baseInfo") or {}
            detail_hero_info = base_info.get("heroInfo") or {}
            display_data = base_info.get("displayData") or {}
            hero_data = details.get("heroData") or {}
            strategy_data = details.get("strategyData") or {}
            world_data = details.get("worldData") or {}
            world_meta = world_data.get("world") or {}

            hero_stats = dict(stats_map.get(hero_id_str, {}))
            base_meta_data = hero_data.get("baseData") or {}
            if base_meta_data:
                hero_stats["metaBaseData"] = base_meta_data

            partner_ids = extract_partner_hero_ids(details, hero_id_str)

            hero_name_ar = (
                detail_hero_info.get("heroName")
                or hero_obj.get("heroName")
                or hero_id_str
            ).strip()
            hero_name_en = en_name_map.get(hero_id_str, "")

            existing_row = before_meta.get(hero_id_str) or {}
            existing_title = str((existing_row.get("hero_title") or {}).get("ar") or "").strip()
            existing_tier = str(existing_row.get("tier") or "").strip() or None
            # Camp بيبعت showRate لبعض الأبطال بس؛ اللي جاي منه هو اللي بيتكتب،
            # واللي Camp ساكت عنه بيفضل زي ما هو بدل ما يتمسح null.
            existing_pick_rate = existing_row.get("pick_rate")

            hero_title = (
                world_meta.get("identity")
                or detail_hero_info.get("heroTitle")
                or ""
            ).strip()
            # Camp بيرجّع عنوان فاضي لبعض الأبطال؛ منمسحش عنوان موجود في الداتابيز.
            if not hero_title:
                hero_title = existing_title

            main_role = (
                detail_hero_info.get("mainJobName")
                or hero_obj.get("mainJobName")
                or hero_stats.get("heroCareer")
                or ""
            ).strip()
            minor_role = (
                detail_hero_info.get("minorJobName")
                or hero_obj.get("minorJobName")
                or ""
            ).strip()

            roles_clean: List[str] = []
            for r in [main_role, minor_role]:
                if r and r not in roles_clean:
                    roles_clean.append(r)

            lane_name = (
                detail_hero_info.get("recommendRoadName")
                or hero_obj.get("recommendRoadName")
                or ""
            ).strip()

            icon_url = (
                detail_hero_info.get("icon")
                or hero_obj.get("icon")
                or ""
            )
            cover_url = (
                display_data.get("heroCover")
                or hero_obj.get("cover")
                or hero_stats.get("heroCover")
                or ""
            )

            story_payload = {
                "world": world_meta,
                "cg": base_info.get("cg") or {},
                "techVideos": {
                    "baseTechVideo": strategy_data.get("baseTechVideo") or "",
                    "advancedTechVideo": strategy_data.get("advancedTechVideo") or "",
                    "techVideoCover": strategy_data.get("techVideoCover") or "",
                },
            }
            desc_text = (
                world_meta.get("identity")
                or hero_title
                or f"{hero_name_ar} - {main_role}".strip(" -")
            )

            raw_tier = str(base_meta_data.get("hot") or "").strip().upper()
            auto_tier: Optional[str] = raw_tier if raw_tier in VALID_TIERS else None

            auto_tags: List[str] = []
            for t in roles_clean + ([lane_name] if lane_name else []):
                if t and t not in auto_tags:
                    auto_tags.append(t)

            skills = extract_skills(details)
            skins, wallpapers = extract_skins_and_wallpapers(details, icon_url, cover_url)
            patch_history = extract_patch_history(details)
            for entry in patch_history:
                if isinstance(entry, dict):
                    entry["seasonName"] = arabic_season_name(
                        str(entry.get("seasonName") or ""),
                        str(entry.get("seasonId") or ""),
                    )
            arabic_comments = extract_arabic_comments(details)

            row: Dict[str, Any] = {
                "id": hero_id_str,
                "name": {
                    "ar": hero_name_ar,
                    "en": hero_name_en,
                },
                "hero_title": {"ar": hero_title},
                "role": {"ar": main_role, "all": roles_clean},
                "lane": {"ar": lane_name},
                "image_url": icon_url,
                "full_image_url": cover_url,
                "description": {"ar": desc_text},
                "hero_story": story_payload,
                "skills": skills,
                "skins": skins,
                "wallpapers": wallpapers,
                "stats": hero_stats,
                # نسبة الاختيار كعمود مستقل: Camp بيسميها showRate (كسر من 1).
                # لو مش موجودة بنسيبها زي ما هي (مفيش تخمين).
                "pick_rate": (
                    _pick_rate(hero_stats)
                    if _pick_rate(hero_stats) is not None
                    else existing_pick_rate
                ),
                "patch_history": patch_history,
                "arabic_comments": arabic_comments,
                "hero_tags": auto_tags,
                "partnerHeroIds": partner_ids,
                # كل الصفوف لازم يكون فيها نفس المفاتيح: upsert الجماعي في
                # PostgREST بيوحّد الأعمدة، فأي صف ناقصه مفتاح بيتكتب null
                # ويمسح قيمة موجودة (ده اللي لغى تير 19 بطل في سحب 22/12).
                # فالتير بيتاخد من الداتابيز للصفوف الموجودة، ومن Camp للجديد بس.
                "tier": existing_tier or auto_tier,
                "updated_at": now_iso,
            }
            hero_rows.append(row)
            done["n"] += 1
            if done["n"] % 10 == 0 or done["n"] == len(heroes_to_process):
                report_progress(
                    supabase,
                    run_id,
                    "تفاصيل الأبطال",
                    done=done["n"],
                    total=len(heroes_to_process),
                    skipped=len(heroes_skipped),
                )

        await asyncio.gather(*(process_hero(h) for h in heroes_to_process))

        report_progress(
            supabase, run_id, "رفع الأبطال", done=len(hero_rows), total=len(heroes_to_process)
        )
        batch_size = 20
        for i in range(0, len(hero_rows), batch_size):
            chunk = hero_rows[i : i + batch_size]
            supabase.table("heroes").upsert(chunk, on_conflict="id").execute()
            print(f"⬆️ تم رفع الدفعة {i // batch_size + 1} ({len(chunk)} أبطال)...")

        # بصمات اللي اتسحبوا فعلاً — عشان التشغيل الجاي يتخطاهم لو ملخصهم ما اتغيرش.
        save_hero_state(
            supabase,
            [
                {
                    "hero_id": str(r["id"]),
                    "fingerprint": fingerprints.get(str(r["id"]), ""),
                    "synced_at": now_iso,
                }
                for r in hero_rows
                if fingerprints.get(str(r["id"]))
            ],
        )

        # الأبطال اللي اتخطوا: أرقام الرانك ونسبة الاختيار بتتغير كل يوم، فبنحدّثها
        # من الفهرس من غير صفحة تفاصيل، وبنحافظ على اللي جاي من الصفحة (metaBaseData).
        stats_patched = 0
        for h in heroes_skipped:
            hid = str(h.get("heroId") or h.get("id") or "")
            existing = before_meta.get(hid) or {}
            current_stats = existing.get("stats") if isinstance(existing.get("stats"), dict) else {}
            fresh = stats_map.get(hid) or {}
            if not fresh:
                continue
            merged = {**current_stats, **fresh}
            if current_stats.get("metaBaseData") and "metaBaseData" not in fresh:
                merged["metaBaseData"] = current_stats["metaBaseData"]
            patch: Dict[str, Any] = {}
            if merged != current_stats:
                patch["stats"] = merged
            pick = _pick_rate(fresh)
            if pick is not None and existing.get("pick_rate") != pick:
                patch["pick_rate"] = pick
            if patch:
                try:
                    supabase.table("heroes").update(patch).eq("id", hid).execute()
                    stats_patched += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"⚠️ تعذر تحديث أرقام البطل {hid}: {exc}")
        print(f"📊 أرقام اتحدّثت لبطل واحد من غير تفاصيل: {stats_patched}")

        added_ids = sorted({str(r["id"]) for r in hero_rows} - before_ids)
        added_names = [
            str((r.get("name") or {}).get("ar") or (r.get("name") or {}).get("en") or r["id"])
            for r in hero_rows
            if str(r["id"]) in set(added_ids)
        ]

        print(f"🎉 اكتملت المزامنة! أبطال اتسحبوا: {len(hero_rows)} · متخطّين: {len(heroes_skipped)}")
        log_sync_run(
            supabase,
            started_at=started_at,
            found=len(hero_rows),
            added_ids=added_ids,
            added_names=added_names,
            season_id=season_id,
            season_name=season_name,
            ok=not detail_failures,
            error=(
                f"{len(detail_failures)} بطل فشل جلب تفاصيله (بلوك/rate limit؟): "
                + ", ".join(detail_failures[:15])
                if detail_failures
                else None
            ),
            run_id=run_id,
        )
        if detail_failures:
            raise RuntimeError(
                f"{len(detail_failures)} بطل فشل جلب تفاصيله من Camp — "
                f"الأرجح بلوك أو rate limit. الصفوف القديمة سيبت زي ما هي: "
                + ", ".join(detail_failures[:15])
            )

    except Exception as exc:
        log_sync_run(
            supabase,
            started_at=started_at,
            found=0,
            added_ids=[],
            added_names=[],
            season_id="",
            season_name="",
            ok=False,
            error=str(exc),
            run_id=run_id,
        )
        raise

    finally:
        await api.close()



async def diff_changes() -> dict:
    """كشف التغييرات بين Camp والداتابيز من غير أي كتابة في الأبطال.

    بيرجّع: أبطال جداد، أبطال اتشالوا، تغيّر الموسم، وعدد الأبطال اللي
    أرقامهم (نسبة الفوز) اتغيرت. ويسجّل النتيجة في sync_runs بوضع check
    عشان شاشة الأدمن تقراها.
    """
    supabase = get_supabase_client()
    await cache_manager.initialize()
    api = HOKAPI(region=608, language="ar")
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        heroes_raw = await api.get_all_heroes(use_cache=False)
        rankings_raw = await api.get_hero_rankings()
        seasonal_raw = await api.get_seasonal_adjustments()

        heroes = [to_serializable(h) for h in (heroes_raw or [])]
        rankings = [to_serializable(r) for r in (rankings_raw or [])]
        seasonal = to_serializable(seasonal_raw) or {}
        season_data = seasonal.get("data") if isinstance(seasonal, dict) else {}
        season_id = str((season_data or {}).get("seasonId") or "")
        season_name = arabic_season_name(str((season_data or {}).get("seasonName") or ""), season_id)

        db_rows = supabase.table("heroes").select("id,name,stats").execute().data or []
        db_ids = {str(r.get("id")) for r in db_rows}
        db_names = {
            str((r.get("name") or {}).get("en") or "").strip().lower(): str(r.get("id"))
            for r in db_rows
        }
        db_win = {}
        for r in db_rows:
            stats = r.get("stats") or {}
            if isinstance(stats, dict) and isinstance(stats.get("winRate"), (int, float)):
                db_win[str(r.get("id"))] = float(stats["winRate"])

        source_ids = set()
        new_heroes = []
        for h in heroes:
            hid = str(h.get("heroId") or h.get("id") or "")
            if not hid:
                continue
            source_ids.add(hid)
            name_ar = str(h.get("heroName") or "").strip()
            if hid in db_ids:
                continue
            new_heroes.append({"id": hid, "name": name_ar, "role": str(h.get("mainJobName") or ""), "lane": str(h.get("recommendRoadName") or "")})

        removed = sorted(db_ids - source_ids)

        src_win = {}
        for r in rankings:
            hid = str(r.get("heroId") or "")
            win = r.get("winRate")
            if hid and isinstance(win, (int, float)):
                src_win[hid] = float(win)
        changed_numbers = sum(
            1
            for hid, win in src_win.items()
            if hid in db_win and abs(win - db_win[hid]) > 0.005
        )

        feed = supabase.table("hok_feed").select("season_id,season_name").eq("id", "seasonal_adjustments_latest").execute().data or []
        db_season = str((feed[0] if feed else {}).get("season_id") or "")

        result = {
            "hasChanges": bool(new_heroes or removed or (season_id and season_id != db_season) or changed_numbers),
            "newHeroes": new_heroes,
            "removedHeroes": removed,
            "seasonFrom": db_season,
            "seasonTo": season_id,
            "seasonName": season_name,
            "seasonChanged": bool(season_id and season_id != db_season),
            "numbersChanged": changed_numbers,
            "sourceHeroCount": len(heroes),
            "dbHeroCount": len(db_rows),
        }

        try:
            supabase.table("sync_runs").insert(
                {
                    "started_at": started_at,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "mode": "check",
                    "source": "camp",
                    "actor": os.environ.get("SYNC_TRIGGER", "manual"),
                    "found": len(heroes),
                    "added": len(new_heroes),
                    "pending": 0,
                    "errors": 0,
                    "ok": True,
                    "details": result,
                }
            ).execute()
        except Exception as exc:
            print(f"⚠️ تعذر تسجيل الفحص في sync_runs: {exc}")

        return result
    finally:
        await api.close()


async def check_source() -> None:
    """كشف فقط: بيقرا من Camp ويطبع عدد الأبطال والموسم — من غير أي كتابة."""
    await cache_manager.initialize()
    api = HOKAPI(region=608, language="ar")
    try:
        heroes_raw = await api.get_all_heroes(use_cache=False)
        seasonal_raw = await api.get_seasonal_adjustments()
        heroes = [to_serializable(h) for h in (heroes_raw or [])]
        seasonal = to_serializable(seasonal_raw) or {}
        season_data = seasonal.get("data") if isinstance(seasonal, dict) else {}
        raw_season_name = str((season_data or {}).get("seasonName") or "")
        raw_season_id = str((season_data or {}).get("seasonId") or "")
        report = {
            "heroCount": len(heroes),
            "seasonId": raw_season_id,
            "seasonName": arabic_season_name(raw_season_name, raw_season_id),
            "seasonNameRaw": raw_season_name,
            "heroes": sorted(
                str(h.get("heroName") or "") for h in heroes if h.get("heroName")
            ),
        }
        print(json.dumps(report, ensure_ascii=False))
    finally:
        await api.close()


if __name__ == "__main__":
    if "--diff" in sys.argv:
        print(json.dumps(asyncio.run(diff_changes()), ensure_ascii=False))
    elif "--check" in sys.argv:
        asyncio.run(check_source())
    else:
        asyncio.run(sync_all(full="--full" in sys.argv))