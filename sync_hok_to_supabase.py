import asyncio
import os
import re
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


def extract_skills(details: Dict[str, Any]) -> List[Dict[str, Any]]:
    """استخراج قائمة مهارات البطل من strategyData.skill."""
    strategy = details.get("strategyData") or {}
    skill_groups = strategy.get("skill") or []
    skills_flat: List[Dict[str, Any]] = []

    if isinstance(skill_groups, list):
        for group in skill_groups:
            if isinstance(group, dict):
                s_list = group.get("skillList") or []
                if isinstance(s_list, list):
                    for s in s_list:
                        if isinstance(s, dict):
                            skills_flat.append(s)
            elif isinstance(group, list):
                for s in group:
                    if isinstance(s, dict):
                        skills_flat.append(s)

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
        en_heroes_raw = await en_api.get_all_heroes()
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


async def sync_all(concurrency: int = 2) -> None:
    supabase = get_supabase_client()
    await cache_manager.initialize()

    en_name_map = await fetch_en_hero_names()

    api = HOKAPI(region=608, language="ar")
    try:
        print("⏳ جاري سحب قائمة الأبطال والإحصائيات والتحديثات...")
        heroes_raw = await api.get_all_heroes()
        rankings_raw = await api.get_hero_rankings()
        seasonal_raw = await api.get_seasonal_adjustments()
        homepage_raw = await api.get_homepage_content()
        cards_raw = await api.get_information_cards()

        heroes = [to_serializable(h) for h in (heroes_raw or [])]
        rankings = [to_serializable(r) for r in (rankings_raw or [])]
        seasonal = to_serializable(seasonal_raw) or {}
        homepage = to_serializable(homepage_raw) or {}
        cards = to_serializable(cards_raw) or []

        stats_map = build_stats_map(rankings)
        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. مزامنة جدول hok_feed
        season_data = seasonal.get("data") if isinstance(seasonal, dict) else {}
        season_id = str((season_data or {}).get("seasonId") or "")
        season_name = str((season_data or {}).get("seasonName") or "")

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

        # 2. سحب تفاصيل كل بطل وتجهيز صفوف heroes
        semaphore = asyncio.Semaphore(concurrency)
        hero_rows: List[Dict[str, Any]] = []

        async def process_hero(hero_obj: Dict[str, Any]) -> None:
            hero_id = hero_obj.get("heroId") or hero_obj.get("id")
            if hero_id is None:
                return
            hero_id_str = str(hero_id)

            async with semaphore:
                details = await fetch_hero_details_safe(api, hero_id)
                await asyncio.sleep(0.1)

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

            hero_title = (
                world_meta.get("identity")
                or detail_hero_info.get("heroTitle")
                or ""
            ).strip()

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
                "patch_history": patch_history,
                "arabic_comments": arabic_comments,
                "hero_tags": auto_tags,
                "partnerHeroIds": partner_ids,
                "tier": auto_tier,
                "updated_at": now_iso,
            }
            hero_rows.append(row)

        await asyncio.gather(*(process_hero(h) for h in heroes))

        batch_size = 20
        for i in range(0, len(hero_rows), batch_size):
            chunk = hero_rows[i : i + batch_size]
            supabase.table("heroes").upsert(chunk, on_conflict="id").execute()
            print(f"⬆️ تم رفع الدفعة {i // batch_size + 1} ({len(chunk)} أبطال)...")

        print(f"🎉 اكتملت المزامنة بنجاح! إجمالي الأبطال المحدّثين: {len(hero_rows)}")

    finally:
        await api.close()


if __name__ == "__main__":
    asyncio.run(sync_all())