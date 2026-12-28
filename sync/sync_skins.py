"""سحب سكنات الأبطال من فاندوم + الأسماء العربية من الموقع الرسمي، وتحديث عمود hero_skins فقط.
لا يلمس أي عمود يدوي (builds/combo/tips/videos). الترجمة العربية الموجودة في قاعدة البيانات لا تُمسح."""
import json, os, re, time, urllib.parse, urllib.request
from supabase import create_client

HEADERS = {"User-Agent": "HokHub-Sync/1.0"}

def get_json(url):
    req = urllib.request.Request(url, headers=HEADERS)
    return json.load(urllib.request.urlopen(req, timeout=60))

def main():
    supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    heroes = supabase.table("heroes").select("id,name,hero_skins").execute().data
    # الأسماء العربية الرسمية
    ar = get_json("https://world.honorofkings.com/zlkdatasys/yuzhouzhan/ar/pfjs.json")["pflbzt_5151"]
    en = get_json("https://world.honorofkings.com/zlkdatasys/yuzhouzhan/en/pfjs.json")["pflbzt_5151"]
    armap = {}
    for a, e in zip(ar, en):
        for hid in e["pfjsgy_4147"].split(","):
            armap[(hid, e["btpfjs_7484"].lower())] = a["btpfjs_7484"]
    for hero in heroes:
        name_en = (hero.get("name") or {}).get("en")
        if not name_en:
            continue
        existing = {s.get("name_en"): s.get("name_ar") for s in (hero.get("hero_skins") or [])}
        url = ("https://honor-of-kings.fandom.com/api.php?action=query&prop=images&format=json&imlimit=500&titles="
               + urllib.parse.quote(name_en))
        try:
            data = get_json(url)
        except Exception as exc:
            print("skip", name_en, exc); continue
        files = []
        for page in data.get("query", {}).get("pages", {}).values():
            for im in page.get("images", []):
                title = im["title"][5:]
                m = re.match(r"^" + re.escape(name_en) + r" \((.+)\)\.(jpg|png)$", title)
                if m:
                    files.append((m.group(1), title))
        if not files:
            continue
        urls = {}
        for i in range(0, len(files), 40):
            chunk = [f for _, f in files[i:i + 40]]
            q = urllib.parse.urlencode({"action": "query", "prop": "imageinfo", "iiprop": "url",
                                        "format": "json", "titles": "|".join("File:" + f for f in chunk)})
            d = get_json("https://honor-of-kings.fandom.com/api.php?" + q)
            for p in d["query"]["pages"].values():
                if "imageinfo" in p:
                    urls[p["title"][5:]] = p["imageinfo"][0]["url"]
            time.sleep(0.3)
        skins = [{"name_en": n, "name_ar": existing.get(n) or armap.get((str(hero["id"]), n.lower()), ""),
                  "url": urls.get(f, "")} for n, f in files if urls.get(f)]
        if skins:
            supabase.table("heroes").update({"hero_skins": skins}).eq("id", hero["id"]).execute()
            print(hero["id"], name_en, len(skins))
        time.sleep(0.2)

if __name__ == "__main__":
    main()
