#!/usr/bin/env python3
"""فحص تطابق بيانات اللعبة في القاعدة مع المصادر — بيتشغّل بعد كل سحب.

الغرض: السحب لو نزل نص المصدر صح، الفحص ده لازم يطلع نضيف. أي فرق هنا معناه
إما السحب مابيكتبش حاجة، أو المصدر اتغيّر، أو حد عدّل القاعدة بإيده.

بيتحقق من:
  1. المعدات: السعر وكل سمة، صف بصف، ضد hub-game (115 معدة) — والمعدات اللي
     في القاعدة ومش في المصدر بتتقال بالاسم.
  2. الأركانا والتعويذات: كل صف في المصدر موجود وظاهر وله اسم عربي.
  3. الأبطال: العدد، الاسم العربي، الصورة، ووجود بيانات مواجهة لكل بطل.
  4. المواجهات: كل id في قوائم المواجهة موجود في جدول الأبطال، مفيش بطل
     بيواجه نفسه، ومفيش تكرار.

الخروج بكود 1 لو فيه مشكلة حقيقية (صف ناقص، id غلط، سعر/سمة مختلفة)، وبكود 0
لو الداتا مطابقة. الفحص مابيكتبش أي حاجة في القاعدة.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sync_game_data as game  # noqa: E402

from supabase import create_client  # noqa: E402


def norm_value(value: Any) -> str:
    """«+1,350» و«1350» و«+1350» كلهم نفس القيمة."""
    text = str(value or "").strip().replace(",", "")
    if text.startswith("+"):
        text = text[1:]
    return text


def stat_map(attributes: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for attr in attributes or []:
        if not isinstance(attr, dict):
            continue
        name = attr.get("name")
        if isinstance(name, dict):
            label = name.get("en") or name.get("ar") or ""
        else:
            label = str(name or "")
        label = game.canonical_stat(str(label))
        if label:
            out[label] = norm_value(attr.get("value"))
    return out


def compare_items(db_rows: List[Dict[str, Any]]) -> Tuple[List[str], List[str], int]:
    """(مشاكل حقيقية، ملاحظات، عدد الصفوف المطابقة).

    المقارنة الحاكمة ضد **المصدر اللي السحب بيكتب منه** (hokmeta). hub-game
    بيتقارن كمان: بيكمّل اللي المصدر الأول ناقصه، والخلاف بين المصدرين بيتسجل
    ملاحظة للمراجعة مش مشكلة — مفيش مصدر تالت يحكم بينهم.
    """
    problems: List[str] = []
    notes: List[str] = []
    primary = game.fetch_items()
    secondary = game.fetch_hubgame_items()
    if not primary:
        problems.append("تعذر قراءة المصدر الأول للمعدات — الفحص ماقدرش يتأكد")
        return problems, notes, 0

    visible = [
        row
        for row in db_rows
        if row.get("is_visible") is not False and (row.get("name") or {}).get("en")
    ]
    by_name = {game.norm_name((row.get("name") or {}).get("en") or ""): row for row in visible}
    secondary_by_name = {game.norm_name(entry["name_en"]): entry for entry in secondary}

    def compare_row(label: str, row: Dict[str, Any], gold: Optional[int], attributes: Any, source: str) -> None:
        if gold and row.get("cost") != gold:
            problems.append(f"سعر مختلف — {label}: {source} {gold} / القاعدة {row.get('cost')}")
        wanted = stat_map(attributes)
        if not wanted:
            return
        have = stat_map(row.get("attributes"))
        if have != wanted:
            diff = []
            for key in sorted(set(wanted) | set(have)):
                if wanted.get(key) != have.get(key):
                    diff.append(f"{key}: {have.get(key, '—')} → {wanted.get(key, '—')}")
            problems.append(f"سمات مختلفة — {label}: " + " · ".join(diff))

    matched = 0
    primary_names = set()
    for entry in primary:
        key = game.norm_name(entry["name_en"])
        primary_names.add(key)
        row = by_name.get(key)
        if row is None:
            problems.append(f"معدة في المصدر ومش في القاعدة: {entry['name_en']}")
            continue
        matched += 1
        other = secondary_by_name.get(key)
        # نفس اللي السحب بيكتبه: إحصاءات المصدر الأول + اللي التاني بيقوله
        # وهو ساكت عنه.
        wanted = game.merge_source_attributes(
            game.parse_attributes(entry["description"]),
            game.parse_attributes(other["description"]) if other else None,
        )
        compare_row(entry["name_en"], row, entry["gold"], wanted, "المصدر")
        if other:
            mine = stat_map(game.parse_attributes(entry["description"]))
            theirs = stat_map(game.parse_attributes(other["description"]))
            if other["gold"] and entry["gold"] and other["gold"] != entry["gold"]:
                notes.append(f"خلاف سعر بين المصدرين — {entry['name_en']}: {entry['gold']} / {other['gold']}")
            if theirs and mine != theirs:
                notes.append(f"خلاف سمات بين المصدرين — {entry['name_en']}")

    for entry in secondary:
        key = game.norm_name(entry["name_en"])
        if key in primary_names:
            continue
        row = by_name.get(key)
        if row is None:
            problems.append(f"معدة في hub-game ومش في القاعدة: {entry['name_en']}")
            continue
        matched += 1
        compare_row(
            entry["name_en"], row, entry["gold"], game.parse_attributes(entry["description"]), "hub-game"
        )

    known = primary_names | {game.norm_name(entry["name_en"]) for entry in secondary}
    for key, row in by_name.items():
        if key not in known:
            notes.append(f"في القاعدة ومش في أي مصدر (اتساب زي ما هو): {(row.get('name') or {}).get('en')}")
    return problems, notes, matched


def check_simple_table(
    rows: List[Dict[str, Any]], source_names: List[str], label: str
) -> Tuple[List[str], List[str]]:
    problems: List[str] = []
    notes: List[str] = []
    by_name = {game.norm_name((row.get("name") or {}).get("en") or ""): row for row in rows}
    for name in source_names:
        row = by_name.get(game.norm_name(name))
        if row is None:
            problems.append(f"{label}: في المصدر ومش في القاعدة — {name}")
            continue
        if row.get("is_visible") is False:
            problems.append(f"{label}: مخفي رغم إنه في المصدر — {name}")
        if not ((row.get("name") or {}).get("ar") or "").strip():
            problems.append(f"{label}: من غير اسم عربي — {name}")
    return problems, notes


def check_heroes(rows: List[Dict[str, Any]]) -> Tuple[List[str], List[str], Dict[str, Any]]:
    problems: List[str] = []
    notes: List[str] = []
    ids = {str(row["id"]) for row in rows}
    with_matchups = 0
    for row in rows:
        hero_id = str(row["id"])
        name = row.get("name") or {}
        if not (name.get("ar") or "").strip():
            problems.append(f"بطل من غير اسم عربي: {hero_id} ({name.get('en')})")
        if not (row.get("image_url") or "").strip():
            problems.append(f"بطل من غير صورة: {hero_id}")
        good = [str(x) for x in (row.get("goodAgainstHeroIds") or [])]
        weak = [str(x) for x in (row.get("weakAgainstHeroIds") or [])]
        if good or weak:
            with_matchups += 1
        else:
            notes.append(f"بطل من غير بيانات مواجهة: {hero_id} ({name.get('en')})")
        for column, values in (("يغلبه", good), ("بيغلبه", weak)):
            if len(values) != len(set(values)):
                problems.append(f"بطل {hero_id}: تكرار في قائمة {column}")
            if hero_id in values:
                problems.append(f"بطل {hero_id}: بيواجه نفسه في قائمة {column}")
            for value in values:
                if value not in ids:
                    problems.append(f"بطل {hero_id}: id مش موجود في الأبطال ({value})")
    stats = {
        "heroes": len(rows),
        "withMatchups": with_matchups,
        "goodRelations": sum(len(row.get("goodAgainstHeroIds") or []) for row in rows),
        "weakRelations": sum(len(row.get("weakAgainstHeroIds") or []) for row in rows),
    }
    return problems, notes, stats


def main() -> int:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("❌ SUPABASE_URL و SUPABASE_SERVICE_ROLE_KEY لازم يكونوا موجودين")
        return 2
    client = create_client(url, key)
    sync = game.Sync(client, apply=False)

    all_problems: List[str] = []
    all_notes: List[str] = []

    print("=== المعدات: القاعدة ضد hub-game ===")
    equipment = sync.read_table(
        "equipment", "id,name,cost,attributes,is_visible,source_id"
    )
    problems, notes, matched = compare_items(equipment)
    print(f"متطابق: {matched} | مشاكل: {len(problems)} | ملاحظات: {len(notes)}")
    for line in problems[:40]:
        print(f"  ❌ {line}")
    for line in notes[:10]:
        print(f"  • {line}")
    all_problems += problems
    all_notes += notes

    print("\n=== الأركانا والتعويذات ===")
    arcana_source = [row["name_en"] for row in game.fetch_arcana()]
    spells_source = [row["name_en"] for row in game.fetch_spells()]
    for label, table, names in (
        ("أركانا", "talents", arcana_source),
        ("تعويذات", "spells", spells_source),
    ):
        rows = sync.read_table(table, "id,name,is_visible")
        problems, notes = check_simple_table(rows, names, label)
        print(f"{label}: المصدر {len(names)} | مشاكل: {len(problems)}")
        for line in problems[:10]:
            print(f"  ❌ {line}")
        all_problems += problems
        all_notes += notes

    print("\n=== الأبطال والمواجهات ===")
    heroes = sync.read_table(
        "heroes", "id,name,image_url,goodAgainstHeroIds,weakAgainstHeroIds"
    )
    problems, notes, stats = check_heroes(heroes)
    print(
        f"أبطال: {stats['heroes']} | لهم مواجهات: {stats['withMatchups']} | "
        f"علاقات: {stats['goodRelations']}+{stats['weakRelations']} | مشاكل: {len(problems)}"
    )
    for line in problems[:20]:
        print(f"  ❌ {line}")
    for line in notes[:10]:
        print(f"  • {line}")
    all_problems += problems
    all_notes += notes

    print("\n=== الخلاصة ===")
    if all_problems:
        print(f"❌ {len(all_problems)} مشكلة حقيقية — الداتا مش مطابقة للمصادر")
        return 1
    print(f"✅ الداتا مطابقة للمصادر ({len(all_notes)} ملاحظة، مفيش مشكلة)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
