# hokhub-sync — سحب بيانات Honor of Kings إلى Supabase

ريبو السحب المستقل. ريبو التطبيق (`hok-hub-app`) فاضل private ومالوش أي سحب.

كل البيانات بتتسحب من هنا إلى نفس مشروع Supabase اللي التطبيق بيقرا منه:

| المصدر / السكربت | مكانه هنا | بيقفل إيه |
| --- | --- | --- |
| `sync/sync_hok_to_supabase.py` | الأبطال: الاسم والوصف والأسلوب والسكنات والفيديوهات والإحصائيات ونسبة الاختيار والتير، و`hok_feed` (محتوى الصفحة الرئيسية، بطاقات الأدلة، تعديلات الموسم) | Camp (السيرفر الرسمي) |
| `sync/hero_matchups.py` + `sync_game_data.py --matchups-only` | مواجهات الأبطال (مين بيغلب مين) | hokmeta |
| `sync/sync_game_data.py` | المعدات والأركانا والتعويذات + بيلدات وكومبوز الأبطال | hokmeta + hub-game |
| `sync/tier_list.py` | التير ليست لكل مسار → جدول `tier_lists` | Camp + الداتابيز |
| `sync/sync_codes.py` | أكواد الاسترداد → `redeem_codes` | Pocket Gamer |
| `sync/sync_skins.py` | سكنات الأبطال وأسماؤها العربية → `hero_skins` | فاندوم + الموقع الرسمي |
| `sync/translate.py` + `sync/arabic_glossary.json` | الترجمة العربية لكل نص جديد أو متغيّر (مع كاش `translations` وقاموس التصحيحات اليدوية) | Gemini/Google |
| `sync/verify_data.py` | فحص التطابق بعد السحب — أي صف مش مطابق بيفشّل التشغيل | المصادر |
| `supabase/scripts/webp_migrate.mjs` | تحويل الصور لنسخ WebP داخلية في Storage | Supabase Storage |
| `sync/patch_notes.py` + `.github/workflows/patch-notes.yml` | باتش نوتس + `patch_changes` | CMS بتاع اللعبة |

## التشغيل

- **الأسبوعي:** `.github/workflows/sync.yml`، كل اثنين 04:23 UTC (`23 4 * * 1`).
- **يدوي:** نفس الـworkflow من Actions → Run workflow:
  - `apply` سحب فعلي
  - `check` فحص بس (مفيش أي كتابة في الداتا — حتى الأكواد والسكنات مابتتشغّلش)
  - `translate` ترجمة الناقص بس
- **باتش نوتس:** workflow منفصل `patch-notes.yml` بمدخلات المقال والموسم.

## الأسرار المطلوبة (Settings → Secrets and variables → Actions)

| الاسم | ليه |
| --- | --- |
| `SUPABASE_URL` | عنوان المشروع |
| `SUPABASE_SERVICE_ROLE_KEY` | الكتابة في الجداول (سيرفس رول) |

مفيش أي مفتاح مكتوب في ملفات الريبو. أي مفتاح جديد (مزوّد ترجمة، توكن دفع
ملفات لريبو التطبيق) بيتضاف كـSecret، مش في الكود.

## ملاحظات

- باتش نوتس: الملفات اللي بيطلعها السكربت (`data/patch-notes`) هي اللي الموقع
  بيقدّمها من ريبو التطبيق (`public/data/patch-notes`)، فبتتنقل هناك كـartifact.
  الصفوف نفسها بتتكتب في `patch_changes` على طول.
- `sync/hok_api_cache.db` مش في الريبو (كاش بيتولد من جديد).
- الداتا كلها في Supabase؛ الريبو ده كود بس.

## وضعين منفصلين: apply و prune

**السحب العادي (فحص أو apply) مايحذفش أي صف ولا بيخفيه.** الصف الموجود عندنا
ومش موجود في المصدر بيفضل زي ما هو، وبيتسجل في تقرير التشغيل:

- `details.stale.<الفئة>.candidateNames` — اسم + id + سبب لكل صف.
- `details.pruneCandidates` — نفس القايمة في مكان واحد، بشكل موحّد للشاشة:

```json
{
  "id": "axe_of_torment",
  "type": "equipment | arcana | spell",
  "name": "Axe of Torment",
  "nameAr": "فأس العذاب",
  "reason": "missing_from_source | duplicate",
  "lastSeen": "2026-12-24T22:43:52+00:00",
  "duplicateOf": "axe_of_torment_copy"
}
```

`lastSeen` = آخر مرة اتشاف فيها في المصدر (`source_synced_at`). `duplicateOf` بيظهر
مع `reason = duplicate` بس. الصفوف اللي مالهاش `source_id` (أركانا الشعارات
والمعدات الموسمية) مابتظهرش في القايمة أصلًا لأنها مش مربوطة بمصدر.

وضع apply بيعمل حاجتين بس: يحدّث الحقول اللي اتغيرت، ويضيف الصفوف الجديدة.

**المسح ليه وضع لوحده، بأمر صريح وقايمة موافق عليها:**

```bash
python sync/sync_game_data.py --prune --prune-ids "axe_of_torment,foo_bar"
# أو من ملف (id في كل سطر، أو JSON array)
python sync/sync_game_data.py --prune --prune-file approved-ids.txt
```

- مايشتغلش مع `--check`، ومايشتغلش من غير قايمة.
- أي id مش في القاعدة، أو لسه موجود في المصدر، بيترفض ويتسجل سببه.
- لو المصدر مارجعش، المسح بيتوقف كله بدل ما يحذف بالغلط.
- كل مسح بيتسجل في `sync_runs` بصف `mode = prune` فيه اللي اتمسح واللي اترفض.
- في GitHub: workflow `Prune rows (approved only)` — يدوي بس، مفيش كرون.

