#!/usr/bin/env python3
"""سحب نصوص الباتش نوتس من موقع اللعبة الرسمي.

المصدر: واجهة الـCMS بتاعة موقع Honor of Kings العالمي.
  POST https://hok-sg-community.playerinfinite.com
       /api/gpts.information_feeds_svr.InformationFeedsSvr/GetContentInfoById
  body: {"content_id": "<id>"}   — من غير أي مفتاح أو توكن.

الـcontent_id هو اللي في public/data/patch-notes/patch-notes-index.json،
والرد بيرجّع العنوان والتاريخ ونص المقال كامل في الحقل content (HTML).

الاستخدام:
  python sync/patch_notes.py --content-id 724d... --season 16 \
      --season-name "Flow As One" --date 2026-09-22 --out-dir public/data/patch-notes
"""

from __future__ import annotations

import argparse
import html as html_module
import json
import os
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

CMS_HOST = "https://hok-sg-community.playerinfinite.com"
CMS_DETAIL_PATH = "/api/gpts.information_feeds_svr.InformationFeedsSvr/GetContentInfoById"
ARTICLE_URL = "https://www.honorofkings.com/global-en/news-detail.html?content_id={}"

KIND_MAP = {
    "quality upgrade": ("Quality", "Quality Upgrade"),
    "stats buffed": ("Buff", "Stats Buffed"),
    "stats nerfed": ("Nerf", "Stats Nerfed"),
    "stats adjusted": ("Adjust", "Stats Adjusted"),
    "stats changed": ("Adjust", "Stats Adjusted"),
}


def fetch_article(content_id: str) -> Dict[str, Any]:
    """بيرجّع {title, date, update_date, content_html, content_desc, pub_timestamp}."""
    body = json.dumps({"content_id": content_id}).encode("utf-8")
    request = urllib.request.Request(
        CMS_HOST + CMS_DETAIL_PATH,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    payload = json.loads(urllib.request.urlopen(request, timeout=45).read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"رد CMS مش ناجح: {payload.get('msg')}")
    data = payload["data"]
    return {
        "content_id": data["content_id"],
        "title": data.get("title") or "",
        "pub_timestamp": data.get("pub_timestamp"),
        "content_desc": data.get("content_desc") or "",
        "content_html": data.get("content") or "",
        "source_url": ARTICLE_URL.format(content_id),
    }


def html_to_lines(content_html: str) -> List[str]:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", content_html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|h[1-6]|li|tr|td)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_module.unescape(text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return [line.strip() for line in text.split("\n") if line.strip()]


SKILL_LINE = re.compile(r"^(Passive|Skill\s*\d|Ultimate)\s*[:\-]\s*(.+)$", re.I)


def skill_label(raw: str) -> str:
    value = raw.strip().lower()
    if value.startswith("passive"):
        return "Passive"
    if value.startswith("ultimate"):
        return "Ultimate"
    match = re.search(r"\d+", value)
    return f"Skill {match.group(0)}" if match else raw.strip()


def direction_of(before: str, after: str) -> Optional[str]:
    def first_number(value: str) -> Optional[float]:
        match = re.search(r"-?\d[\d,]*(?:\.\d+)?", value or "")
        if not match:
            return None
        try:
            return float(match.group(0).replace(",", ""))
        except ValueError:
            return None

    old, new = first_number(before), first_number(after)
    if old is None or new is None:
        return None
    if new > old:
        return "up"
    if new < old:
        return "down"
    return "flat"


def parse_changes(
    lines: List[str],
    *,
    season: int,
    season_name: str,
    date_str: str,
    content_id: str,
    source_url: str,
    hero_ids: Dict[str, str],
) -> List[Dict[str, Any]]:
    """بيرجّع قايمة تغييرات بنفس شكل season-17-changes.json."""
    changes: List[Dict[str, Any]] = []
    hero: Optional[str] = None
    kind = ("Adjust", "Stats Adjusted")
    skill_no: Optional[int] = None
    skill_lbl: Optional[str] = None
    skill_name: Optional[str] = None
    skill_order = 0
    pending_note: List[str] = []
    index = 0

    while index < len(lines):
        line = lines[index]

        # «Skill 2: Starflow Cascade» أو «Ultimate: Arcane Arts»
        skill_match = SKILL_LINE.match(line)
        if skill_match and hero:
            skill_lbl = skill_label(skill_match.group(1))
            skill_name = skill_match.group(2).strip()
            skill_no = int(re.sub(r"\D", "", skill_lbl) or 0) or None
            skill_order += 1
            pending_note = []
            index += 1
            continue

        lowered = line.lower()
        if lowered in KIND_MAP:
            kind = KIND_MAP[lowered]
            index += 1
            continue

        # «Base Damage:» ثم «Before: …» ثم «Now: …»
        if line.endswith(":") and index + 2 < len(lines) and lines[index + 1].lower().startswith("before"):
            field_name = line[:-1].strip()
            before = re.sub(r"^before\s*:\s*", "", lines[index + 1], flags=re.I).strip()
            after_line = lines[index + 2]
            after = re.sub(r"^now\s*:\s*", "", after_line, flags=re.I).strip()
            changes.append(
                {
                    "hero_slug": slugify(hero or ""),
                    "hero_name_en": hero,
                    "season": season,
                    "season_name": season_name,
                    "date": date_str,
                    "kind": kind[0],
                    "kind_label_en": kind[1],
                    "skill_no": skill_no,
                    "skill_label": skill_lbl,
                    "skill_name_en": skill_name,
                    "skill_order": skill_order,
                    "field_en": field_name,
                    "before": before,
                    "after": after,
                    "note_en": " ".join(pending_note) or None,
                    "direction": direction_of(before, after),
                    "is_new": False,
                    "hero_id": hero_ids.get(norm(hero or "")),
                    "source_content_id": content_id,
                    "source_url": source_url,
                    "update_date": date_str,
                }
            )
            pending_note = []
            index += 3
            continue

        if lowered.startswith(("new effect", "removed passive", "new passive")):
            pending_note = []
            index += 1
            continue

        # «Flowborn Universal Adjustment» — تعديل بيخص كل نسخ البطل
        universal = re.match(r"^(.+?)\s+Universal Adjustment$", line)
        if universal:
            hero = f"{universal.group(1)} (All)"
            kind = ("Adjust", "Stats Adjusted")
            skill_no = skill_lbl = skill_name = None
            skill_order = 0
            pending_note = []
            index += 1
            continue

        # سطر اسم بطل جديد: قصير، بدون نقطة، وأول حرف كابيتال
        if (
            2 <= len(line) <= 28
            and not line.endswith((".", ":", "%", "–"))
            and not (line.endswith(")") and "(" not in line)
            and not re.search(r"\d", line)
            and line[0].isupper()
            and lowered not in ("equipment balancing", "battlefield")
            and not lowered.startswith(("before", "now", "skill", "passive", "ultimate"))
        ):
            # الاسم بيتأكد لو السطر اللي بعده نوع تغيير
            if index + 1 < len(lines) and lines[index + 1].lower() in KIND_MAP:
                hero = line
                kind = KIND_MAP[lines[index + 1].lower()]
                skill_no = skill_lbl = skill_name = None
                skill_order = 0
                pending_note = []
                index += 2
                continue

        if pending_note is not None and line and not line.endswith(":"):
            if len(line) > 8:
                pending_note.append(line)
        index += 1

    return changes


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def load_hero_ids() -> Dict[str, str]:
    """id البطل من قاعدة البيانات لو المتغيرات موجودة — وإلا {}."""
    return {norm(row["name_en"]): row["id"] for row in load_hero_catalog() if row.get("name_en")}


FAMILY_SUFFIX = re.compile(r"^(.+?)\s*\(\s*all\s*\)\s*$", re.I)
FORM_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")


def load_hero_catalog() -> List[Dict[str, Any]]:
    """كل الأبطال من سوبابيز: id، الاسمين، الصورة، والمهارات.

    المهارات هي نفس اللي شاشة البطل بتعرضها (`heroes.skills`)، وفيها الاسم
    العربي والأيقونة — يعني أي تعديل في الباتش نوتس يقدر ياخد منهم اسم
    المهارة وصورتها من غير ما التطبيق يخمّن.
    """
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        return []
    try:
        request = urllib.request.Request(
            f"{url}/rest/v1/heroes?select=id,name,image_url,full_image_url,skills",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )
        rows = json.loads(urllib.request.urlopen(request, timeout=60).read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - غياب الكتالوج مش قاتل، الصفوف بتفضل زي ما هي
        print(f"⚠️ تعذر قراءة كتالوج الأبطال: {exc}")
        return []
    catalog: List[Dict[str, Any]] = []
    for row in rows:
        name = row.get("name") or {}
        catalog.append(
            {
                "id": str(row.get("id")),
                "name_en": (name.get("en") or "").strip(),
                "name_ar": (name.get("ar") or "").strip(),
                "image_url": row.get("image_url") or row.get("full_image_url"),
                "skills": row.get("skills") or [],
            }
        )
    return catalog


def skill_index_for_label(label: Optional[str], skills: List[Dict[str, Any]]) -> int:
    """مكان المهارة في مصفوفة الأبطال من عنوانها في المقال (نفس منطق التطبيق)."""
    value = (label or "").lower()
    if value.startswith("ultimate"):
        return next((i for i, s in enumerate(skills) if s.get("isUlt")), -1)
    if value.startswith("passive"):
        return next((i for i, s in enumerate(skills) if s.get("isPassive")), -1)
    match = re.search(r"skill\s*(\d+)", value)
    if match:
        wanted = int(match.group(1))
        by_index = next((i for i, s in enumerate(skills) if s.get("skillIndex") == wanted), -1)
        if by_index >= 0:
            return by_index
        numbered = [s for s in skills if not s.get("isPassive") and not s.get("isUlt")]
        if 1 <= wanted <= len(numbered):
            return skills.index(numbered[wanted - 1])
    return -1


def hero_family(catalog: List[Dict[str, Any]], base: str) -> List[Dict[str, Any]]:
    """نسخ البطل اللي بيخصها «(All)»: «Flowborn (All)» ← 581…585."""
    target = norm(base)
    if not target:
        return []
    return [h for h in catalog if norm(h["name_en"]).startswith(target + " ")]


def family_arabic(members: List[Dict[str, Any]]) -> Optional[str]:
    """الاسم العربي المشترك للعيلة: «السيل الجارف (ساحر)» ← «السيل الجارف»."""
    names = [FORM_SUFFIX.sub("", m["name_ar"]).strip() for m in members if m.get("name_ar")]
    if not names:
        return None
    return max(set(names), key=names.count)


def enrich_change(change: Dict[str, Any], catalog: List[Dict[str, Any]]) -> Dict[str, Any]:
    """بيكمّل الصف من كتالوج الأبطال: البطل، اسمه العربي، صورته، واسم المهارة وأيقونتها.

    القاعدة: مفيش تخمين. الاسم الإنجليزي لازم يطابق بطل حقيقي، والعنوان
    (`Skill 2` / `Passive` / `Ultimate`) لازم يطابق مهارة موجودة عنده. أي حاجة
    مش مطابقة بتفضل فاضية بدل ما تتخم بمعلومة غلط.
    """
    name_en = (change.get("hero_name_en") or "").strip()
    hero = next((h for h in catalog if h["name_en"] and norm(h["name_en"]) == norm(name_en)), None)
    family_members: List[Dict[str, Any]] = []
    if hero is None:
        match = FAMILY_SUFFIX.match(name_en)
        if match:
            family_members = hero_family(catalog, match.group(1))

    if hero is not None:
        change["hero_id"] = change.get("hero_id") or hero["id"]
        change["hero_name_ar"] = change.get("hero_name_ar") or hero["name_ar"] or None
        change["portrait_url"] = change.get("portrait_url") or hero["image_url"]
        target = hero
    elif family_members:
        change["hero_family"] = FAMILY_SUFFIX.match(name_en).group(1).strip()
        change["hero_name_ar"] = change.get("hero_name_ar") or family_arabic(family_members)
        change["portrait_url"] = change.get("portrait_url") or family_members[0].get("image_url")
        target = family_members[0]
    else:
        target = None

    if target is None:
        return change

    skills = target.get("skills") or []
    label = change.get("skill_label")
    # تعديل على التأثير الكامن من غير سطر «Passive:» في المقال: النص بيقولها
    # في الملاحظة، والمهارة الكامنة موجودة عند البطل — فبتتسجل مهارة كامنة.
    if not label and "passive" in (change.get("note_en") or "").lower():
        label = "Passive"
        change["skill_label"] = "Passive"
    index = skill_index_for_label(label, skills) if label else -1
    if index >= 0:
        skill = skills[index]
        change["skill_name_ar"] = change.get("skill_name_ar") or skill.get("skillName") or None
        change["skill_icon_url"] = change.get("skill_icon_url") or skill.get("skillIcon") or None
    return change


def push_changes(changes: List[Dict[str, Any]]) -> None:
    """بيخزن الصفوف المكمّلة في `patch_changes` — القراءة للتطبيق مش محتاجة سحب."""
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("⚠️ مفيش SUPABASE_URL/KEY — الصفوف اتكتبت في الملفات بس")
        return
    rows = []
    for change in changes:
        rows.append(
            {
                "id": change["id"],
                "season": change["season"],
                "season_name": change.get("season_name"),
                "update_date": change.get("update_date") or change.get("date"),
                "hero_slug": change.get("hero_slug"),
                "hero_id": change.get("hero_id"),
                "hero_family": change.get("hero_family"),
                "hero_name_en": change.get("hero_name_en"),
                "hero_name_ar": change.get("hero_name_ar"),
                "portrait_url": change.get("portrait_url"),
                "kind": change.get("kind"),
                "kind_label_en": change.get("kind_label_en"),
                "skill_label": change.get("skill_label"),
                "skill_no": change.get("skill_no"),
                "skill_order": change.get("skill_order"),
                "skill_name_en": change.get("skill_name_en"),
                "skill_name_ar": change.get("skill_name_ar"),
                "skill_icon_url": change.get("skill_icon_url"),
                "field_en": change.get("field_en"),
                "before_value": change.get("before"),
                "after_value": change.get("after"),
                "direction": change.get("direction"),
                "note_en": change.get("note_en"),
                "is_new": bool(change.get("is_new")),
                "source_content_id": change.get("source_content_id"),
                "source_url": change.get("source_url"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    request = urllib.request.Request(
        f"{url}/rest/v1/patch_changes?on_conflict=id",
        data=json.dumps(rows, ensure_ascii=False).encode("utf-8"),
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=60).read()
        print(f"patch_changes: {len(rows)} صف")
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ تعذر تخزين patch_changes: {exc}")


def update_date_from_lines(lines: List[str], fallback: str) -> str:
    """تاريخ التحديث الفعلي من نص المقال («Update Time: 9/23 …»)."""
    for line in lines[:40]:
        match = re.search(r"\b(\d{1,2})/(\d{1,2})\b", line)
        if match and ("update" in line.lower() or "maintenance" in line.lower()):
            base = date.fromisoformat(fallback)
            month, day = int(match.group(1)), int(match.group(2))
            year = base.year if month >= base.month else base.year + 1
            try:
                return date(year, month, day).isoformat()
            except ValueError:
                return fallback
    return fallback


def build_files(changes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for change in changes:
        key = change["hero_slug"]
        hero = grouped.setdefault(
            key,
            {
                "hero_slug": change["hero_slug"],
                "hero_name_en": change["hero_name_en"],
                "hero_id": change["hero_id"],
                "hero_family": change.get("hero_family"),
                "hero_name_ar": change.get("hero_name_ar"),
                "portrait_url": change.get("portrait_url"),
                "season": change["season"],
                "kind": change["kind"],
                "kind_label_en": change["kind_label_en"],
                "skills": [],
            },
        )
        skill = next(
            (
                item
                for item in hero["skills"]
                if item["skill_order"] == change["skill_order"]
                and item["skill_label"] == change["skill_label"]
            ),
            None,
        )
        if skill is None:
            skill = {
                "skill_order": change["skill_order"],
                "skill_no": change["skill_no"],
                "skill_label": change["skill_label"],
                "skill_name_en": change["skill_name_en"],
                "skill_name_ar": change.get("skill_name_ar"),
                "skill_icon_url": change.get("skill_icon_url"),
                "changes": [],
            }
            hero["skills"].append(skill)
        skill["changes"].append(
            {
                "id": change["id"],
                "field_en": change["field_en"],
                "before": change["before"],
                "after": change["after"],
                "direction": change["direction"],
                "is_new": change["is_new"],
                "note_en": change["note_en"],
            }
        )
    return list(grouped.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="سحب باتش نوتس الموسم من موقع اللعبة")
    parser.add_argument("--content-id", required=True)
    parser.add_argument("--season", type=int, required=True)
    parser.add_argument("--season-name", required=True)
    parser.add_argument("--date", required=True, help="تاريخ نشر المقال YYYY-MM-DD")
    parser.add_argument("--out-dir", default="public/data/patch-notes")
    parser.add_argument(
        "--enrich-only",
        action="store_true",
        help="ماتجيبش المقال تاني: كمّل الصفوف المحفوظة في --out-dir وبس (البطل، الاسم العربي، صورة المهارة)",
    )
    args = parser.parse_args()

    if args.enrich_only:
        changes_path = os.path.join(args.out_dir, f"season-{args.season}-changes.json")
        heroes_path = os.path.join(args.out_dir, f"season-{args.season}-by-hero.json")
        with open(changes_path, encoding="utf-8") as handle:
            changes = json.load(handle)
        catalog = load_hero_catalog()
        changes = [enrich_change(change, catalog) for change in changes]
        by_hero = build_files(changes)
        with open(changes_path, "w", encoding="utf-8") as handle:
            json.dump(changes, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
        with open(heroes_path, "w", encoding="utf-8") as handle:
            json.dump(by_hero, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
        push_changes(changes)
        gaps = [c["id"] for c in changes if not c.get("hero_id") and not c.get("hero_family")]
        no_ar = [c["id"] for c in changes if not c.get("hero_name_ar")]
        print(f"enriched: {len(changes)} | بدون بطل: {gaps or 'مفيش'} | بدون اسم عربي: {no_ar or 'مفيش'}")
        print(f"wrote {changes_path} and {heroes_path}")
        return 0

    article = fetch_article(args.content_id)
    lines = html_to_lines(article["content_html"])
    catalog = load_hero_catalog()
    hero_ids = {norm(row["name_en"]): row["id"] for row in catalog if row.get("name_en")}
    update_date = update_date_from_lines(lines, args.date)

    changes = parse_changes(
        lines,
        season=args.season,
        season_name=args.season_name,
        date_str=args.date,
        content_id=args.content_id,
        source_url=article["source_url"],
        hero_ids=hero_ids,
    )
    prefix = f"s{args.season}"
    for number, change in enumerate(changes, start=1):
        change["id"] = f"{prefix}-{number:03d}"
        change["update_date"] = update_date
    changes = [enrich_change(change, catalog) for change in changes]

    by_hero = build_files(changes)
    os.makedirs(args.out_dir, exist_ok=True)
    changes_path = os.path.join(args.out_dir, f"season-{args.season}-changes.json")
    heroes_path = os.path.join(args.out_dir, f"season-{args.season}-by-hero.json")
    with open(changes_path, "w", encoding="utf-8") as handle:
        json.dump(changes, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
    with open(heroes_path, "w", encoding="utf-8") as handle:
        json.dump(by_hero, handle, ensure_ascii=False, indent=1)
        handle.write("\n")

    heroes = sorted({change["hero_name_en"] for change in changes if change["hero_name_en"]})
    missing_ids = sorted(
        {str(change["hero_name_en"]) for change in changes if not change["hero_id"]}
    )
    print(f"title: {article['title']}")
    print(f"changes: {len(changes)} | heroes: {len(heroes)} | update_date: {update_date}")
    print("heroes:", ", ".join(heroes))
    if missing_ids:
        print("بدون id:", ", ".join(missing_ids))
    push_changes(changes)
    print(f"wrote {changes_path} and {heroes_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
