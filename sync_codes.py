"""سحب أكواد الاسترداد من Pocket Gamer وتحديث جدول redeem_codes."""
import os, re, urllib.request
from supabase import create_client

def main():
    req = urllib.request.Request("https://www.pocketgamer.com/honor-of-kings-global/codes/",
                                 headers={"User-Agent": "Mozilla/5.0 HokHub-Sync"})
    html = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "ignore")
    active = html.split("Expired")[0]
    codes = sorted(set(re.findall(r"<strong>([A-Z0-9]{5,20})</strong>", active)))
    if not codes:
        print("no codes found"); return
    supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    for code in codes:
        supabase.table("redeem_codes").upsert({"code": code}).execute()
    print(len(codes), codes)

if __name__ == "__main__":
    main()
