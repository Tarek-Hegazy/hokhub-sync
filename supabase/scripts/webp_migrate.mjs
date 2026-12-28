#!/usr/bin/env node
/**
 * ترحيل صور التطبيق لنسخ WebP داخلية في Supabase Storage.
 *
 * الفكرة: اسم الملف فيه هاش المحتوى (`<id>-<sha8>.webp`)، فالرابط بيتغيّر
 * أوتوماتيك لما الصورة تتغيّر، والكاش في التطبيق (lib/imageCache مربوط بالرابط)
 * بينزّل النسخة الجديدة ويشيل القديمة. الصور اللي مش متحوّلة لسه بترجع للرابط
 * الخارجي في التطبيق (image_webp_url ?? image_url).
 *
 * الاستخدام:
 *   SUPABASE_URL=... SUPABASE_SERVICE_KEY=... node supabase/scripts/webp_migrate.mjs --dry-run
 *   ... --table heroes --limit 50 --apply
 *
 * --dry-run هو الافتراضي. مفيش أي كتابة غير مع --apply.
 *
 * المحوّل: ImageMagick (convert) أو cwebp. لازم يكون واحد منهم على PATH.
 */

import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

const URL_BASE = process.env.SUPABASE_URL;
const SERVICE_KEY = process.env.SUPABASE_SERVICE_KEY;
const BUCKET = "images";
const USER_AGENT = "Mozilla/5.0 (compatible; HOK-Hub image migration)";

/** الجداول وأعمدة الصور فيها + أقصى عرض لكل نوع. */
const TARGETS = {
  heroes: [
    {
      url: "image_url",
      width: 128,
      out: "image_webp_url",
      hash: "image_hash",
      folder: "heroes/head",
    },
    {
      url: "full_image_url",
      width: 1080,
      out: "full_image_webp_url",
      hash: "full_image_hash",
      folder: "heroes/full",
    },
  ],
  equipment: [
    {
      url: "image_url",
      width: 160,
      out: "image_webp_url",
      hash: "image_hash",
      folder: "equipment",
    },
  ],
  spells: [
    { url: "image_url", width: 160, out: "image_webp_url", hash: "image_hash", folder: "spells" },
  ],
  emblems: [
    { url: "icon_url", width: 128, out: "icon_webp_url", hash: "icon_hash", folder: "emblems" },
  ],
  talents: [
    { url: "icon_url", width: 128, out: "icon_webp_url", hash: "icon_hash", folder: "talents" },
  ],
  carousel_items: [
    {
      url: "image_url",
      width: 1080,
      out: "image_webp_url",
      hash: "image_hash",
      folder: "carousel",
    },
  ],
  sections: [
    { url: "image_url", width: 320, out: "image_webp_url", hash: "image_hash", folder: "sections" },
  ],
};

// السكينز مستثناة بقصد: أونلاين بس، ممنوع كاش دائم على الجهاز.
// لو احتجنا نحوّلها مستقبلًا، تتحول لنسخ مخزّنة عندنا وتتحمّل أونلاين بس.

const args = process.argv.slice(2);
const flag = (name) => args.includes(name);
const value = (name, fallback) => {
  const i = args.indexOf(name);
  return i >= 0 && args[i + 1] ? args[i + 1] : fallback;
};

const APPLY = flag("--apply");
const DRY = !APPLY;
const ONLY = value("--table", null);
const LIMIT = Number(value("--limit", "0"));

function fail(message) {
  console.error(message);
  process.exit(1);
}

if (!URL_BASE) fail("SUPABASE_URL مطلوب");
if (APPLY && !SERVICE_KEY) fail("SUPABASE_SERVICE_KEY مطلوب مع --apply");

async function rest(path, init = {}) {
  const res = await fetch(`${URL_BASE}/rest/v1/${path}`, {
    ...init,
    headers: {
      apikey: SERVICE_KEY,
      Authorization: `Bearer ${SERVICE_KEY}`,
      "Content-Type": "application/json",
      ...(init.headers || {}),
    },
  });
  if (!res.ok) throw new Error(`${path} -> ${res.status} ${await res.text()}`);
  return res.status === 204 ? null : res.json();
}

async function download(url) {
  const res = await fetch(url, { headers: { "User-Agent": USER_AGENT } });
  if (!res.ok) throw new Error(`download ${url} -> ${res.status}`);
  return Buffer.from(await res.arrayBuffer());
}

async function toWebp(buffer, width, dir, name) {
  const src = join(dir, `${name}.src`);
  const dst = join(dir, `${name}.webp`);
  await writeFile(src, buffer);
  try {
    await execFileAsync("cwebp", [
      "-quiet",
      "-q",
      "82",
      "-resize",
      String(width),
      "0",
      src,
      "-o",
      dst,
    ]);
  } catch {
    await execFileAsync("convert", [src, "-resize", `${width}x>`, "-quality", "82", dst]);
  }
  return readFile(dst);
}

async function upload(path, body) {
  const res = await fetch(`${URL_BASE}/storage/v1/object/${BUCKET}/${path}?cacheControl=31536000`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${SERVICE_KEY}`,
      apikey: SERVICE_KEY,
      "Content-Type": "image/webp",
      "Cache-Control": "public, max-age=31536000, immutable",
      "x-upsert": "true",
    },
    body,
  });
  if (!res.ok) throw new Error(`upload ${path} -> ${res.status} ${await res.text()}`);
  return `${URL_BASE}/storage/v1/object/public/${BUCKET}/${path}`;
}

const tmp = await mkdtemp(join(tmpdir(), "hok-webp-"));
const summary = [];

try {
  for (const [table, columns] of Object.entries(TARGETS)) {
    if (ONLY && ONLY !== table) continue;
    for (const col of columns) {
      const select = ["id", col.url, col.out, col.hash].join(",");
      // لو أعمدة الهاش/اللينك الداخلي لسه مش موجودة (الـmigration ما اتنفذتش)،
      // بنكمل بالعمود الأصلي بس — كده الـdry-run يقدر يقيس قبل أي تغيير في الداتا.
      let rows;
      try {
        rows = await rest(`${table}?select=${select}&${col.url}=not.is.null&${col.out}=is.null`);
      } catch (error) {
        if (!/42703|does not exist/.test(String(error.message))) throw error;
        rows = await rest(`${table}?select=id,${col.url}&${col.url}=not.is.null`);
      }
      rows = rows.slice(0, LIMIT > 0 ? LIMIT : undefined);
      let done = 0;
      let skipped = 0;
      let before = 0;
      let after = 0;
      for (const row of rows) {
        const url = row[col.url];
        if (!url || !/^https?:/.test(url)) continue;
        try {
          const original = await download(url);
          const hash = createHash("sha256").update(original).digest("hex").slice(0, 8);
          if (row[col.hash] === hash && row[col.out]) {
            skipped += 1;
            continue;
          }
          const webp = await toWebp(original, col.width, tmp, `${table}-${row.id}`);
          // صورة صغيرة أو محسّنة أصلًا: WebP ممكن يطلع أكبر من الأصل. ساعتها
          // بنسيب الأصل شغال (fallback) بدل ما نكبر الحجم على المستخدم.
          if (webp.length >= original.length) {
            skipped += 1;
            continue;
          }
          before += original.length;
          after += webp.length;
          if (!DRY) {
            const path = `${col.folder}/${row.id}-${hash}.webp`;
            const publicUrl = await upload(path, webp);
            await rest(`${table}?id=eq.${encodeURIComponent(row.id)}`, {
              method: "PATCH",
              headers: { Prefer: "return=minimal" },
              body: JSON.stringify({ [col.out]: publicUrl, [col.hash]: hash }),
            });
          }
          done += 1;
        } catch (error) {
          console.warn(`skip ${table}.${row.id}: ${error.message}`);
        }
      }
      summary.push({
        table,
        column: col.url,
        rows: rows.length,
        converted: done,
        skipped,
        beforeKB: Math.round(before / 1024),
        afterKB: Math.round(after / 1024),
        savedPct: before ? Math.round(100 - (100 * after) / before) : 0,
        mode: DRY ? "dry-run" : "applied",
      });
    }
  }
} finally {
  await rm(tmp, { recursive: true, force: true });
}

console.table(summary);
