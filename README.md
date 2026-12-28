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
