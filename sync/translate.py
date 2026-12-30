#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ترجمة نصوص بيانات اللعبة — مزوّد قابل للتبديل، كاش، وفحص أمانة.

الفكرة: المصدر بييجي إنجليزي، والقاعدة لازم تعرض عربي. القاموس
(`arabic_glossary.json`) مش مترجم — هو **قيد مصطلحات**: بيقول للمزوّد إن
«Movement Speed» لازم تبقى «سرعة الحركة» في كل مكان، عشان نفس المفهوم
ميتترجمش بطريقتين.

المزوّد بيتقرا من `TRANSLATE_PROVIDER` (gemini أو google)، والمفتاح من
`GEMINI_API_KEY` في البيئة أو من جدول `sync_secrets` (خدمة رول بس).

الكاش: مفتاحه sha256 للنص الإنجليزي نفسه، فالجملة بتترجم مرة واحدة ومابتتدفعش
تاني حتى لو الصف اتغيّر اسمه. صف بـ`provider='human'` هو تصحيح بشري ومابيتكتبش
فوقه أبدًا.

فحص الأمانة قبل أي كتابة: الأرقام زي ما هي، مفيش حروف لاتينية، الطول معقول،
وفيه عربي. لو فشل أي شرط، النص مابيتكتبش والصف بيتسجّل في needsTranslation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Iterable, Any, Dict, List, Optional, Tuple

ARABIC = re.compile(r"[\u0600-\u06FF]")
LATIN = re.compile(r"[A-Za-z]{2,}")
NUMBER = re.compile(r"\d+(?:\.\d+)?")
SECRET_NAME = "GEMINI_API_KEY"
DEFAULT_MODEL = os.environ.get("TRANSLATE_MODEL", "gemini-3.5-flash-lite")

# إعادة المحاولة على أخطاء المزوّد المؤقتة (429 quota، 5xx، شبكة):
# 4 محاولات لكل نداء، بفاصل 4 ثم 12 ثم 36 ثانية. النص اللي فشل بعد كده بيفضل
# في الطابور، والتشغيل اللي بعده (كل 10 دقايق جوه ساعة السماح) بيحاول تاني.
RETRY_WAITS = (4, 12, 36)
# بعد كام فشل متتالي نوقف النداءات خالص (قاطع الدائرة).
CIRCUIT_TRIP_AFTER = 5
# سلسلة المزوّدين: الأساسي (gemini/google) وبعده الاحتياطي. MyMemory مجاني
# ومابيحتاج مفتاح، فبيشتغل لما الأساسي يفشل (حصة/تعطّل/شبكة).
FALLBACK_PROVIDER = "mymemory"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"


def source_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


ROMAN_CHARS = {
    "\u2160": "1", "\u2161": "2", "\u2162": "3", "\u2163": "4", "\u2164": "5",
    "\u2165": "6", "\u2166": "7", "\u2167": "8", "\u2168": "9", "\u2169": "10",
    "\u216a": "11", "\u216b": "12",
    "\u2170": "1", "\u2171": "2", "\u2172": "3", "\u2173": "4", "\u2174": "5",
    "\u2175": "6", "\u2176": "7", "\u2177": "8", "\u2178": "9", "\u2179": "10",
    "\u217a": "11", "\u217b": "12",
}
ROMAN_WORDS = {"III": "3", "II": "2", "IV": "4", "VI": "6", "V": "5", "I": "1"}


def western_digits(text: Optional[str]) -> Optional[str]:
    """كل رقم بيتكتب لاتيني: الأرقام الهندية والرومانية بتتحول 0-9.

    الأرقام الرومانية بتتحول لما تكون واقفة لوحدها أو بين أقواس، مش جوه كلمة.
    """
    if not text:
        return text
    out = str(text).translate(ARABIC_INDIC)
    for roman, digit in ROMAN_CHARS.items():
        out = out.replace(roman, digit)
    if ARABIC.search(out):
        # الأرقام الرومانية اللاتينية بتتحول في النص العربي بس — مش في نص إنجليزي.
        out = re.sub(
            r"(?<![A-Za-z])(III|II|IV|VI|V|I)(?![A-Za-z])",
            lambda m: ROMAN_WORDS[m.group(1)],
            out,
        )
    return out


def numbers(text: str) -> List[str]:
    """الأرقام في النص — الأرقام الهندية بتتحول لاتينية قبل المقارنة."""
    return sorted(NUMBER.findall((text or "").translate(ARABIC_INDIC)))


class Translator:
    """ترجمة نص واحد مع كاش وفحص — مش بيقرر ظهور أي صف، ده شغل السحب."""

    def __init__(self, client, apply: bool, glossary: Dict[str, Any], provider: Optional[str] = None):
        self.client = client
        self.apply = apply
        self.glossary = glossary or {}
        self.provider = (provider or os.environ.get("TRANSLATE_PROVIDER") or "gemini").lower()
        self.model = DEFAULT_MODEL
        self._key: Optional[str] = None
        # كاش في الذاكرة للترجمات: بيتملى مرة واحدة بـprefetch بدل استعلام لكل نص.
        self._cache: Dict[str, Optional[Tuple[str, str]]] = {}
        self._prefetched: set = set()
        self.api_calls = 0
        self.cache_hits = 0
        self.failures: List[Dict[str, str]] = []
        # قاطع الدائرة: لو المزوّد رجّع فشل متكرر (429/5xx/شبكة) بنوقف النداءات
        # لباقي التشغيل بدل ما نستنى مهلة إعادة المحاولة لكل نص — ده اللي كان
        # بيخلي التشغيل يعلّق دقايق طويلة وقت ما الحصة تخلص.
        self.consecutive_failures = 0
        self.tripped = False

    # -- المفتاح -----------------------------------------------------------
    def key(self) -> Optional[str]:
        if self._key is None:
            value = os.environ.get("GEMINI_API_KEY") or ""
            if not value:
                try:
                    rows = (
                        self.client.table("sync_secrets")
                        .select("value")
                        .eq("name", SECRET_NAME)
                        .limit(1)
                        .execute()
                        .data
                        or []
                    )
                    value = (rows[0] or {}).get("value") or ""
                except Exception:  # noqa: BLE001 - غياب المفتاح مش خطأ قاتل
                    value = ""
            self._key = value
        return self._key or None

    def ready(self) -> bool:
        return bool(self.key())

    @staticmethod
    def _retryable(exc: BaseException) -> bool:
        """خطأ مؤقت يستاهل إعادة؟ (429/5xx/شبكة) — مش مفتاح غلط ولا رد غير أمين."""
        if isinstance(exc, urllib.error.HTTPError):
            return exc.code == 429 or exc.code >= 500
        return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))

    def _with_retries(self, call, *args):
        """بينفّذ `call` ويعيد المحاولة على الأخطاء المؤقتة بفاصل متزايد."""
        last: Optional[BaseException] = None
        for attempt in range(len(RETRY_WAITS) + 1):
            if attempt:
                time.sleep(RETRY_WAITS[attempt - 1])
            try:
                return call(*args), None
            except (urllib.error.URLError, urllib.error.HTTPError, RuntimeError, KeyError, ValueError) as exc:  # noqa: BLE001
                last = exc
                if not self._retryable(exc):
                    break
        return None, last

    # -- الكاش -------------------------------------------------------------
    def prefetch(self, digests: Iterable[str]) -> None:
        """جلب ترجمات كل النصوص المطلوبة في استعلام واحد بدل استعلام لكل نص.

        خطوة الترجمة كانت بتسأل الداتابيز عن كل نص لوحده (مئات الاستعلامات في
        التشغيل)، وده اللي كان بيطوّل الفحص. لو الاستعلام فشل بنرجع للطريقة
        القديمة (استعلام لكل نص) — التحسين أداء بس، مش تغيير دقة.
        """
        pending = [d for d in dict.fromkeys(digests) if d and d not in self._prefetched]
        if not pending:
            return
        try:
            for start in range(0, len(pending), 100):
                chunk = pending[start : start + 100]
                rows = (
                    self.client.table("translations")
                    .select("source_hash,arabic,provider")
                    .in_("source_hash", chunk)
                    .execute()
                    .data
                    or []
                )
                found = {}
                for row in rows:
                    found[row["source_hash"]] = (
                        row.get("arabic") or "",
                        row.get("provider") or "",
                    )
                for digest in chunk:
                    self._cache[digest] = found.get(digest)  # type: ignore[assignment]
                    self._prefetched.add(digest)
        except Exception as exc:  # noqa: BLE001 - الفشل بيرجّعنا للطريقة القديمة
            print(f"⚠️ تعذر جلب كاش الترجمة دفعة واحدة ({exc}) — هرجع استعلام لكل نص")
            self._prefetched.clear()
            self._cache.clear()

    def cached(self, digest: str) -> Optional[Tuple[str, str]]:
        if digest in self._prefetched:
            return self._cache.get(digest)
        try:
            rows = (
                self.client.table("translations")
                .select("arabic,provider")
                .eq("source_hash", digest)
                .limit(1)
                .execute()
                .data
                or []
            )
        except Exception:  # noqa: BLE001
            return None
        if not rows:
            self._cache[digest] = None  # type: ignore[assignment]
            self._prefetched.add(digest)
            return None
        value = (rows[0].get("arabic") or "", rows[0].get("provider") or "")
        self._cache[digest] = value
        self._prefetched.add(digest)
        return value

    def store(self, digest, text, arabic, field, table, row_id, flags) -> None:
        if not self.apply:
            return
        existing = self.cached(digest)
        self._cache[digest] = (arabic, self.provider)
        self._prefetched.add(digest)
        if existing and existing[1] == "human":
            return  # التصحيح البشري بيغلب الآلي للأبد
        try:
            self.client.table("translations").upsert(
                {
                    "source_hash": digest,
                    "source_text": text,
                    "arabic": arabic,
                    "provider": self.provider,
                    "field": field,
                    "table_name": table,
                    "row_id": row_id,
                    "flags": flags,
                },
                on_conflict="source_hash",
            ).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ تعذر تخزين ترجمة {table}.{row_id}: {exc}")

    # -- المزوّد -----------------------------------------------------------
    def _terms(self) -> Dict[str, str]:
        """كل مصطلحات القاموس مسطّحة في خريطة واحدة (en ← ar).

        القاموس متقسم أقسام (terms، stats، items، arcana، spells) — وكل قسم
        قاموس لوحده. من غير التسكين ده، التعليمات كانت بتوصل للمزوّد من غير
        أي مصطلحات، فالترجمة كانت بتسيب كلمات لاتينية زي PDEF و CDR زي ما هي.
        """
        flat: Dict[str, str] = {}
        for section in ("stats", "terms", "items", "arcana", "spells"):
            values = self.glossary.get(section)
            if not isinstance(values, dict):
                continue
            for english, arabic in values.items():
                if isinstance(english, str) and isinstance(arabic, str) and english.strip() and arabic.strip():
                    flat.setdefault(english.strip(), arabic.strip())
        return flat

    def _system_prompt(self, text: str) -> str:
        # المصطلحات اللي فعلًا موجودة في النص بس — عشان التعليمات تفضل مركزة.
        lowered = text.lower()
        found = [
            (english, arabic)
            for english, arabic in self._terms().items()
            if english.lower() in lowered
        ]
        # العبارات الأطول الأول: «Physical Defense» قبل «Defense».
        found.sort(key=lambda pair: len(pair[0]), reverse=True)
        terms = [f"{en} = {ar}" for en, ar in found]
        constraints = "; ".join(terms[:40])
        return (
            "أنت مترجم بيانات لعبة Honor of Kings إلى العربية. ترجم كما هو بلا زيادة أو نقص. "
            "اكتب كل رقم كرقم مش كلمة (2 ثانية، مش «ثانيتين»)، وحافظ على كل رقم ونسبة ومدة "
            "تبريد كما هي بالضبط. ممنوع أي حرف لاتيني في الناتج."
            + (f" المصطلحات الإلزامية: {constraints}." if constraints else "")
        )

    def _call_gemini(self, text: str) -> str:
        key = self.key()
        if not key:
            raise RuntimeError("no key")
        body = {
            "systemInstruction": {"parts": [{"text": self._system_prompt(text)}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {"arabic": {"type": "STRING"}},
                    "required": ["arabic"],
                },
            },
        }
        request = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={key}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.api_calls += 1
        payload = json.load(urllib.request.urlopen(request, timeout=60))
        raw = payload["candidates"][0]["content"]["parts"][0]["text"]
        return (json.loads(raw) or {}).get("arabic") or ""

    def _call_google_many(self, texts: List[str]) -> List[str]:
        """نفس واجهة `_call_gemini_many` لمزوّد جوجل: نداء لكل نص."""
        return [self._call_google(text) for text in texts]

    def _call_google(self, text: str) -> str:
        key = os.environ.get("GOOGLE_TRANSLATE_API_KEY") or ""
        if not key:
            raise RuntimeError("no key")
        body = {"q": [text], "source": "en", "target": "ar", "format": "text"}
        request = urllib.request.Request(
            f"https://translation.googleapis.com/language/translate/v2?key={key}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.api_calls += 1
        payload = json.load(urllib.request.urlopen(request, timeout=60))
        return payload["data"]["translations"][0]["translatedText"]

    # -- الفحص -------------------------------------------------------------
    def check(self, english: str, arabic: str) -> Dict[str, Any]:
        source_numbers = numbers(english)
        target_numbers = numbers(arabic)
        ratio = round(len(arabic) / max(1, len(english)), 2)
        flags = {
            "numbersOk": source_numbers == target_numbers,
            "sourceNumbers": source_numbers,
            "targetNumbers": target_numbers,
            "hasLatin": bool(LATIN.search(arabic)),
            "hasArabic": bool(ARABIC.search(arabic)),
            "lengthRatio": ratio,
        }
        flags["ok"] = bool(
            arabic
            and flags["numbersOk"]
            and not flags["hasLatin"]
            and flags["hasArabic"]
            and 0.35 <= ratio <= 3.0
        )
        return flags

    def _call_gemini_many(self, texts: List[str]) -> List[str]:
        """ترجمة كذا نص في نداء واحد — نفس التعليمات والفحص، بس شبكة أقل."""
        key = self.key()
        if not key:
            raise RuntimeError("no key")
        joined = " \n".join(texts)
        body = {
            "systemInstruction": {"parts": [{"text": self._system_prompt(joined)}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": json.dumps(
                                [{"n": index, "text": text} for index, text in enumerate(texts)],
                                ensure_ascii=False,
                            )
                        }
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {"n": {"type": "INTEGER"}, "arabic": {"type": "STRING"}},
                        "required": ["n", "arabic"],
                    },
                },
            },
        }
        request = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={key}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.api_calls += 1
        payload = json.loads(urllib.request.urlopen(request, timeout=90).read().decode("utf-8"))
        raw = payload["candidates"][0]["content"]["parts"][0]["text"]
        items = json.loads(raw) or []
        out = [""] * len(texts)
        for item in items:
            try:
                out[int(item["n"])] = str(item.get("arabic") or "")
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _call_mymemory(self, text: str) -> str:
        """ترجمة نص واحد عبر MyMemory (بدون مفتاح) — احتياطي لما المزوّد يفشل."""
        from urllib.parse import quote
        from urllib.request import Request, urlopen

        url = f"{MYMEMORY_URL}?q={quote(text[:480])}&langpair=en%7Car"
        request = Request(
            url,
            headers={"User-Agent": "HokHub-Sync/1.0 (+https://github.com/Tarek-Hegazy/hokhub-sync)", "Accept": "application/json"},
        )
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        status = payload.get("responseStatus")
        if status not in (200, "200"):
            raise RuntimeError(f"mymemory status {status}")
        translated = str((payload.get("responseData") or {}).get("translatedText") or "").strip()
        if not translated or translated.upper() == text.upper():
            raise RuntimeError("mymemory empty")
        return translated

    def _fallback_many(self, texts: List[str]) -> List[Optional[str]]:
        """محاولة الترجمة عبر الاحتياطي لكل نص — الفشل بيرجع None مش استثناء."""
        out: List[Optional[str]] = []
        for text in texts:
            try:
                value, _error = self._with_retries(self._call_mymemory, text)
                out.append(value)
            except Exception:  # noqa: BLE001 - الاحتياطي مش حرج
                out.append(None)
        return out

    def translate_many(self, items: List[Tuple[str, str, str, str]]) -> List[Optional[str]]:
        """[(نص، حقل، جدول، صف)] ← عربي أو None لكل واحد، بكاش وفحص زي translate."""
        results: List[Optional[str]] = [None] * len(items)
        pending: List[int] = []
        hashes = [source_hash((text or "").strip()) if (text or "").strip() else "" for text in (i[0] for i in items)]
        known: Dict[str, Tuple[str, str]] = {}
        wanted_hashes = [h for h in hashes if h]
        if wanted_hashes:
            try:
                rows = (
                    self.client.table("translations")
                    .select("source_hash,arabic,provider")
                    .in_("source_hash", wanted_hashes)
                    .execute()
                    .data
                    or []
                )
                known = {r["source_hash"]: (r.get("arabic") or "", r.get("provider") or "") for r in rows}
            except Exception:  # noqa: BLE001 - الكاش مش حرج
                known = {}
        for index, (text, _field, _table, _row) in enumerate(items):
            if not (text or "").strip():
                continue
            hit = known.get(hashes[index])
            if hit and hit[0]:
                self.cache_hits += 1
                results[index] = western_digits(hit[0])
                continue
            pending.append(index)
        if not pending:
            return results
        if not self.ready():
            for index in pending:
                _text, field, table, row = items[index]
                self.failures.append({"table": table, "row": row, "field": field, "reason": "no_key"})
            return results
        for start in range(0, len(pending), 12):
            chunk = pending[start : start + 12]
            texts = [items[i][0].strip() for i in chunk]
            arabic_list: Optional[List[Optional[str]]] = None
            error: Optional[str] = None
            if not self.tripped:
                arabic_list, error = self._with_retries(
                    self._call_gemini_many if self.provider == "gemini" else self._call_google_many,
                    texts,
                )
                if arabic_list is not None:
                    self.consecutive_failures = 0
                else:
                    self.consecutive_failures += 1
                    if self.consecutive_failures >= CIRCUIT_TRIP_AFTER:
                        self.tripped = True
                        print(f"⚠️ الترجمة: {self.provider} فشل {self.consecutive_failures} مرات ورا بعض — بنكمّل بالمترجم الاحتياطي ({FALLBACK_PROVIDER})")
            if arabic_list is None:
                # المزوّد الأساسي فشل: الاحتياطي بيحاول قبل ما نسجّل فشل.
                arabic_list = self._fallback_many(texts)
                providers = [FALLBACK_PROVIDER if value else self.provider for value in arabic_list]
                if not any(arabic_list):
                    for index in chunk:
                        _text, field, table, row = items[index]
                        self.failures.append({"table": table, "row": row, "field": field, "reason": f"provider: {error or 'unavailable'}"})
                    continue
            else:
                providers = [self.provider] * len(chunk)
            batch: List[Dict[str, Any]] = []
            for position, index in enumerate(chunk):
                arabic = arabic_list[position] if position < len(arabic_list) else None
                text, field, table, row = items[index]
                english = text.strip()
                arabic = western_digits(arabic or "")
                flags = self.check(english, arabic)
                if not flags["ok"]:
                    self.failures.append({"table": table, "row": row, "field": field, "reason": "unfaithful", **flags})
                    continue
                known_provider = (known.get(hashes[index]) or ("", ""))[1]
                if known_provider == "human":
                    continue
                batch.append(
                    {
                        "source_hash": hashes[index],
                        "source_text": english,
                        "arabic": arabic,
                        "provider": providers[position],
                        "field": field,
                        "table_name": table,
                        "row_id": row,
                        "flags": flags,
                    }
                )
                results[index] = arabic
            # نفس النص في أكتر من صف = نفس الـhash؛ لازم يتخزن مرة واحدة.
            deduped: Dict[str, Dict[str, Any]] = {}
            for entry in batch:
                deduped.setdefault(entry["source_hash"], entry)
            batch = list(deduped.values())
            if batch and self.apply:
                try:
                    self.client.table("translations").upsert(batch, on_conflict="source_hash").execute()
                except Exception as exc:  # noqa: BLE001
                    print(f"⚠️ تعذر تخزين دفعة ترجمة: {exc}")
        return results

    # -- الواجهة -----------------------------------------------------------
    def translate(self, text: str, field: str, table: str, row_id: str) -> Tuple[Optional[str], Dict[str, Any]]:
        """بيرجّع (عربي أو None، تفاصيل). None = ماترجمش بأمانة، والصف يتسجّل."""
        english = (text or "").strip()
        if not english:
            return None, {"skipped": "empty"}
        digest = source_hash(english)
        hit = self.cached(digest)
        if hit and hit[0]:
            self.cache_hits += 1
            return western_digits(hit[0]), {"cache": hit[1] or "unknown"}
        if not self.ready():
            self.failures.append({"table": table, "row": row_id, "field": field, "reason": "no_key"})
            return None, {"error": "no_key"}
        arabic, error = self._with_retries(
            self._call_gemini if self.provider == "gemini" else self._call_google, english
        )
        if arabic is None:
            self.failures.append({"table": table, "row": row_id, "field": field, "reason": f"provider: {error}"})
            return None, {"error": str(error)[:200]}
        arabic = western_digits(arabic)
        flags = self.check(english, arabic)
        if not flags["ok"]:
            self.failures.append({"table": table, "row": row_id, "field": field, "reason": "unfaithful", **flags})
            return None, flags
        self.store(digest, english, arabic, field, table, row_id, flags)
        return arabic, flags


# --------------------------------------------------------------------------
# المشي في أي شكل jsonb وإيجاد النصوص اللي لسه من غير عربي
# --------------------------------------------------------------------------
def walk_missing(node: Any, path: Tuple[Any, ...] = ()) -> List[Tuple[Tuple[Any, ...], str]]:
    """كل قاموس {en: …} من غير {ar: …} — بأي عمق (passives، benefits، إلخ)."""
    found: List[Tuple[Tuple[Any, ...], str]] = []
    if isinstance(node, dict):
        english = node.get("en")
        arabic = node.get("ar")
        if isinstance(english, str) and english.strip() and not (isinstance(arabic, str) and ARABIC.search(arabic)):
            found.append((path, english))
            return found
        for key, value in node.items():
            if isinstance(value, (dict, list)):
                found.extend(walk_missing(value, path + (key,)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, (dict, list)):
                found.extend(walk_missing(value, path + (index,)))
    return found


def set_in(node: Any, path: Tuple[Any, ...], arabic: str) -> None:
    target = node
    for step in path:
        target = target[step]
    if isinstance(target, dict):
        target["ar"] = arabic
