#!/usr/bin/env python3
"""Query region-specific Nintendo eShop game prices, using the standard library."""
import argparse, datetime as dt, json, math, os, re, sqlite3, sys, tempfile, time, unicodedata
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REGIONS = {"HK": ("zh", "HKD"), "JP": ("ja", "JPY"), "BR": ("pt", "BRL")}
PRICE = "https://api.ec.nintendo.com/v1/price"
TITLEDB = "https://raw.githubusercontent.com/blawar/titledb/master/"
RATES = "https://open.er-api.com/v6/latest/CNY"
CST = dt.timezone(dt.timedelta(hours=8))


def download(url, timeout=20, limit=4_000_000):
    with urlopen(Request(url, headers={"User-Agent": "Switch-eShop-Radar/1.0", "Accept": "application/json"}), timeout=timeout) as response:
        data = response.read(limit+1)
    if len(data) > limit:
        raise ValueError("上游返回超出预期大小")
    return json.loads(data)


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        try:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            name = f.name
        except Exception:
            Path(f.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_cache(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def normalize(value):
    return unicodedata.normalize("NFKC", str(value)).strip().casefold()


def language_label(langs):
    if isinstance(langs, str):
        langs = re.split(r"[,;/、]", langs)
    if not isinstance(langs, (list, tuple)):
        return None
    norm = [normalize(x).replace("_", "-") for x in langs]
    simp = any(x in {"zh-cn", "zh-sg", "chs", "sc", "zhcn"} or any(t in x for t in ("hans", "simplified", "简体", "簡體", "簡体")) for x in norm)
    trad = any(x in {"zh-tw", "zh-hk", "zh-mo", "cht", "tc", "zhtw"} or any(t in x for t in ("hant", "traditional", "繁体", "繁體")) for x in norm)
    generic = any(x in {"zh", "chi", "zho", "中文", "中国語", "中國語"} or "chinese" in x for x in norm)
    return "简繁" if simp and trad else "简体" if simp else "繁体" if trad else "中文（未细分）" if generic else None


def idx(raw):
    if not isinstance(raw,(dict,list)):
        raise ValueError("地区目录格式变化")
    entries = raw.items() if isinstance(raw, dict) else ((e.get("nsuId"), e) for e in raw if isinstance(e, dict))
    out = {}
    for key, e in entries:
        if not isinstance(e, dict) or e.get("isDemo"):
            continue
        nsuid = str(e.get("nsuId") or key or "")
        if not re.fullmatch(r"(?:700100|700700)\d{8}", nsuid) or not isinstance(e.get("name"), str) or not e["name"].strip():
            continue
        if (e.get("isDlc") or e.get("isDLC")) and not nsuid.startswith("700700"):
            continue
        out[nsuid] = [e["name"], language_label(e.get("languages"))]
    if not out:
        raise ValueError("地区目录没有可识别的游戏商品")
    return out


def get_catalog(region, cache, refresh):
    lang = REGIONS[region][0]
    path = cache / (region + "-index.json")
    old = read_cache(path)
    if old and not refresh and time.time()-old["fetched_at"] < 24*3600:
        return old, None
    try:
        raw = download(TITLEDB + region + "." + lang + ".json", timeout=90, limit=160_000_000)
        data = {"fetched_at": time.time(), "items": idx(raw)}
        atomic_json(path, data)
        return data, None
    except (OSError, ValueError) as e:
        if old:
            return old, "目录下载失败，使用旧缓存：" + str(e)
        raise


def rates():
    data = download(RATES)
    if data.get("result") != "success":
        raise ValueError("汇率源未返回有效结果")
    out = {}
    for _, currency in REGIONS.values():
        n = float(data["rates"][currency])
        if not math.isfinite(n) or n <= 0:
            raise ValueError("无效的 " + currency + " 汇率")
        out[currency] = 1/n
    return out, data.get("time_last_update_utc")


def timestamp(s):
    try:
        v = dt.datetime.fromisoformat(str(s).replace("Z","+00:00"))
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def amount(obj, currency):
    if not isinstance(obj,dict) or obj.get("currency",currency) != currency:
        return None
    try:
        v = float(obj.get("raw_value"))
        return v if math.isfinite(v) and v >= 0 else None
    except (TypeError,ValueError):
        return None


def eligible_lang(label, mode):
    return mode=="any" or (mode=="zh" and label is not None) or (mode=="simp" and label in ("简体","简繁")) or (mode=="trad" and label in ("繁体","简繁"))


def quote_price(item, currency, now):
    if item.get("sales_status") != "onsale":
        return None
    regular = amount(item.get("regular_price"),currency)
    if regular is None:
        return None
    disc = item.get("discount_price")
    sale = amount(disc,currency)
    start = timestamp(disc.get("start_datetime")) if isinstance(disc,dict) else None
    end = timestamp(disc.get("end_datetime")) if isinstance(disc,dict) else None
    active = sale is not None and sale < regular and (start is None or start <= now) and (end is None or now < end)
    return regular, sale if active else regular, active, end if active else None


def scan(region, args, directory, db, fx):
    lang, currency = REGIONS[region]
    catalog, warning = get_catalog(region,directory,args.refresh_catalog)
    items = catalog["items"]
    known = {n:x for n,x in items.items() if (not args.nsuid or n == args.nsuid) and (not args.game or normalize(args.game) in normalize(x[0]))}
    match = {n:x for n,x in known.items() if eligible_lang(x[1],args.language)}
    ids = list(match)
    completed = failed = priced = 0
    errors, offers = [], []
    for i in range(0,len(ids),50):
        batch = ids[i:i+50]
        try:
            payload = download(PRICE+"?"+urlencode({"country":region,"lang":lang,"ids":",".join(batch)}))
            if not isinstance(payload.get("prices"),list) or payload.get("country",region) != region:
                raise ValueError("商店返回的价格结构或地区不符")
        except (OSError,ValueError) as e:
            failed += 1
            errors.append(str(e))
            if (isinstance(e,HTTPError) and e.code in (403,429)) or (not completed and failed>=3):
                break
            time.sleep(1)
            continue
        completed += 1
        now = dt.datetime.now(dt.timezone.utc)
        local_day = now.astimezone(CST).date().isoformat()
        for item in payload["prices"]:
            if not isinstance(item,dict):
                continue
            n = str(item.get("title_id",""))
            if n not in batch:
                continue
            row = quote_price(item,currency,now)
            if row is None:
                continue
            regular, price, discounted, end = row
            priced += 1
            db.execute("INSERT INTO prices VALUES (?,?,?,?) ON CONFLICT(region,nsuid,day) DO UPDATE SET price=MIN(price,excluded.price)",(region,n,local_day,price))
            cny=price*fx
            if (not discounted and not args.include_regular) or (args.max_cny and cny>args.max_cny):
                continue
            low, days = db.execute("SELECT MIN(price),COUNT(*) FROM prices WHERE region=? AND nsuid=?",(region,n)).fetchone()
            part="bundles" if n.startswith("700700") else "titles"
            offers.append({"region":region,"nsuid":n,"name":match[n][0],"chinese":match[n][1],"currency":currency,
                "price":price,"regular":regular,"price_cny":round(cny,2),"discounted":discounted,
                "discount_percent":round((1-price/regular)*100) if discounted else 0,"ends_beijing":end.astimezone(CST).isoformat() if end else None,
                "observed_low":low if days>=2 else None,"observed_low_cny":round(low*fx,2) if days>=2 else None,
                "observation_days":days,"checked_at":now.isoformat(),"store":f"https://ec.nintendo.com/{region}/{lang}/{part}/{n}"})
        db.commit()
        if i+50<len(ids):
            time.sleep(.42)
    status = "partial" if completed and failed else "error" if failed else "ok" if ids else "no_match"
    return {"status":status,"catalog_fetched_at":dt.datetime.fromtimestamp(catalog["fetched_at"],dt.timezone.utc).isoformat(),"name_matches":len(known),"selected":len(ids),"priced":priced,"batches_ok":completed,"batches_failed":failed,"warning":warning,"errors":list(dict.fromkeys(errors))}, offers


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--regions",nargs="+",choices=list(REGIONS),default=list(REGIONS))
    g=p.add_mutually_exclusive_group()
    g.add_argument("--game",type=str)
    g.add_argument("--nsuid",type=str)
    p.add_argument("--max-cny",type=float,default=200)
    p.add_argument("--language",choices=["zh","simp","trad","any"],default="zh")
    p.add_argument("--include-regular",action="store_true")
    p.add_argument("--refresh-catalog",action="store_true")
    p.add_argument("--cache-dir",type=Path,default=Path(os.environ.get("XDG_CACHE_HOME") or Path.home()/".cache")/"switch-eshop-radar")
    p.add_argument("--limit",type=int,default=30)
    a=p.parse_args()
    if not math.isfinite(a.max_cny) or a.max_cny<0 or a.limit<1 or (a.nsuid and not re.fullmatch(r"\d{14}",a.nsuid)) or (a.game is not None and not normalize(a.game)):
        p.error("预算须非负，数量须为正，商品编号须为 14 位，关键词不能为空")
    a.cache_dir.mkdir(parents=True,exist_ok=True)
    a.regions=list(dict.fromkeys(a.regions))
    out={"regions":{},"offers":[],"fx_source":RATES}
    try:
        fx,out["fx_updated"]=rates()
    except (OSError,ValueError,KeyError,TypeError) as e:
        out["error"]="汇率获取失败："+str(e)
        print(json.dumps(out,ensure_ascii=False))
        return 1
    out["rates_to_cny"]=fx
    with sqlite3.connect(a.cache_dir/"observed-prices.sqlite3",timeout=30) as db:
        db.execute("CREATE TABLE IF NOT EXISTS prices(region TEXT, nsuid TEXT, day TEXT, price REAL, PRIMARY KEY(region,nsuid,day))")
        for region in a.regions:
            try:
                print(f"正在查询 {region}…",file=sys.stderr)
                summary,rows=scan(region,a,a.cache_dir,db,fx[REGIONS[region][1]])
                out["regions"][region]=summary
                out["offers"].extend(rows)
            except (OSError,ValueError,KeyError,TypeError) as e:
                out["regions"][region]={"status":"error","errors":[str(e)]}
    out["offers"].sort(key=lambda x:(x["price_cny"],x["region"],x["name"]))
    out["matching_offers"]=len(out["offers"])
    out["offers"]=out["offers"][:a.limit]
    print(json.dumps(out,ensure_ascii=False,indent=2))
    return int(all(t["status"]=="error" for t in out["regions"].values()))


if __name__=="__main__":
    sys.exit(main())
