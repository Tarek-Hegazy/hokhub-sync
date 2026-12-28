#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""هل آخر فحص لقى تغييرات؟ بيطبع `true` أو `false` — للـworkflow بس.

    python sync/check_has_changes.py camp [--max-age-minutes 30]
    python sync/check_has_changes.py game_data [--max-age-minutes 30]

بيقرا آخر صف فحص (`mode = check`) لنفس المصدر من `sync_runs`، وبيعتبره صالح
بس لو عمره أقل من المدة المحددة — عشان التشغيل المجدول مايبنيش قراره على فحص
قديم. أي فشل في القراءة بيطبع `false` وبيخرج بـ0: الأصل إن السحب مايحصلش من
غير فحص ناجح.
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timedelta, timezone


def main() -> int:
    parser = argparse.ArgumentParser(description="هل آخر فحص لقى تغييرات؟")
    parser.add_argument("source", nargs="?", default="game_data", help="camp أو game_data")
    parser.add_argument(
        "--max-age-minutes",
        type=int,
        default=30,
        help="أقصى عمر مقبول لصف الفحص بالدقايق (0 = من غير حد)",
    )
    args = parser.parse_args()

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        print("false")
        return 0

    try:
        from supabase import create_client

        client = create_client(url, key)
        rows = (
            client.table("sync_runs")
            .select("id,started_at,ok,details")
            .eq("source", args.source)
            .eq("mode", "check")
            .order("started_at", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception as exc:  # noqa: BLE001 - الفحص مش متاح = مفيش سحب
        print(f"⚠️ تعذر قراءة سجل الفحص: {exc}")
        print("false")
        return 0

    if not rows:
        print("false")
        return 0

    row = rows[0]
    if args.max_age_minutes:
        started = row.get("started_at") or ""
        try:
            when = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - when > timedelta(minutes=args.max_age_minutes):
                print(f"⚠️ آخر فحص أقدم من {args.max_age_minutes} دقيقة — مش هيتحسب")
                print("false")
                return 0
        except ValueError:
            pass

    details = row.get("details") or {}
    print("true" if details.get("hasChanges") else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
