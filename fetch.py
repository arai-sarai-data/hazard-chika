"""ハザードと地価のずれ：国土数値情報の地価公示の地点ごとに、重ねるハザードマップ（国土地理院）の
洪水浸水想定区域（想定最大規模）と土砂災害警戒区域のタイル画像の色を読み取り、
区域内の地点の価格を、同じ市区町村・同じ用途地域の区域外の地点の中央値と比べる。"""
import datetime as dt
import io
import json
import math
import re
import statistics
import time
from collections import Counter, defaultdict

from lib import oc

L01 = "https://nlftp.mlit.go.jp/ksj/gml/data/L01/L01-{yy}/L01-{yy}_GML.zip"
TILE = "https://disaportaldata.gsi.go.jp/raster/{layer}/{z}/{x}/{y}.png"
Z = 14
FLOOD = "01_flood_l2_shinsuishin_data"
SLIDES = ["05_dosekiryukeikaikuiki", "05_kyukeishakeikaikuiki", "05_jisuberikeikaikuiki"]
DEPTH = [((247, 245, 169), "0.5m未満", 0.25), ((255, 216, 192), "0.5〜3m", 1.5), ((255, 183, 183), "3〜5m", 4),
         ((255, 145, 145), "5〜10m", 7.5), ((242, 133, 201), "10〜20m", 15), ((220, 122, 220), "20m以上", 25)]
YOTO = ["1低専", "2低専", "1中専", "2中専", "1住居", "2住居", "準住居", "田園住", "近商", "商業", "準工", "工業", "工専", "都計外", "調区", "(都)", "準都計"]


def load_points():
    y = dt.date.today().year
    for yy in (y % 100, y % 100 - 1, y % 100 - 2):
        try:
            z = oc.get(L01.format(yy="%02d" % yy), cache="L01-%02d.zip" % yy, retries=2)
            break
        except oc.DataError:
            continue
    else:
        raise oc.DataError("地価公示のデータが取得できません")
    files = oc.unzip(z)
    gj = [k for k in files if k.lower().endswith(".geojson")]
    oc.check(gj, "地価公示のGeoJSONがありません: %s" % list(files)[:10])
    feats = json.loads(files[gj[0]])["features"]
    oc.check(len(feats) > 15000, "地価公示の地点が少なすぎます(%d)" % len(feats))
    keys = list(feats[0]["properties"].keys())
    def col_vals(k):
        return [f["properties"].get(k) for f in feats]
    price_k = addr_k = yoto_k = city_k = None
    # 地価公示（L01, 第3.1版以降）の公示価格は L01_008。形が違う年に備えて、数値型の列からも探す
    if "L01_008" in keys and all(isinstance(f["properties"].get("L01_008"), (int, float)) for f in feats[:200]):
        price_k = "L01_008"
    for k in keys:
        v = col_vals(k)
        nums = [oc.num(x) for x in v]
        okn = [x for x in nums if x is not None]
        if price_k is None and all(isinstance(x, (int, float)) for x in v[:200]) and len(okn) > len(v) * 0.95 and len(set(okn)) > 1000 and \
                sum(1 for x in okn if 100 <= x <= 1e8) > len(okn) * 0.95:
            price_k = k
        sv = [str(x) for x in v]
        if addr_k is None and sum(1 for s in sv if re.match(r"^(北海道|東京都|.{2,3}[府県])", s)) > len(v) * 0.9:
            addr_k = k
        if yoto_k is None and sum(1 for s in sv if s in YOTO) > len(v) * 0.5:
            yoto_k = k
        if city_k is None and sum(1 for s in sv if re.fullmatch(r"\d{5}", s)) > len(v) * 0.95:
            city_k = k
    oc.log("fields", dict(price=price_k, addr=addr_k, yoto=yoto_k, city=city_k))
    oc.check(price_k and addr_k, "価格・住所の項目を判定できません: %s" % keys[:40])
    pts = []
    for f in feats:
        p = f["properties"]
        lon, lat = f["geometry"]["coordinates"][:2]
        addr = str(p[addr_k])
        pts.append({"lat": lat, "lon": lon, "price": oc.num(p[price_k]), "addr": addr, "city": oc.city_of_address(addr),
                    "yoto": str(p[yoto_k]) if yoto_k else ""})
    return pts, "L01-%02d" % yy


def tile_xy(lat, lon, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return int(x), int(y), int((x % 1) * 256), int((y % 1) * 256)


_tiles = {}


def pixel(layer, lat, lon):
    from PIL import Image
    x, y, px, py = tile_xy(lat, lon, Z)
    key = (layer, x, y)
    if key not in _tiles:
        _tiles[key] = None           # タイルがない＝区域なし
        p = oc.RAW / "cache" / "t2" / layer / ("%d_%d.png" % (x, y))
        if p.exists():
            b = p.read_bytes()
        else:
            url = TILE.format(layer=layer, z=Z, x=x, y=y)
            b = b""
            for i in range(3):
                oc._polite(url)
                try:
                    r = oc._session.get(url, timeout=60)
                    if r.status_code == 200:
                        b = r.content
                    if r.status_code in (200, 404):
                        break
                except Exception:  # noqa
                    pass
                time.sleep(3 * (i + 1))
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b)          # 空ファイル＝タイルなし（次回は取りに行かない）
        if b:
            try:
                _tiles[key] = Image.open(io.BytesIO(b)).convert("RGBA")
            except Exception:  # noqa
                pass
        if len(_tiles) > 4000:
            _tiles.clear()
            _tiles[key] = None
    im = _tiles.get(key)
    if im is None:
        return None
    return im.getpixel((px, py))


def depth_of(rgba):
    if not rgba or rgba[3] < 128:
        return None
    best = min(DEPTH, key=lambda d: sum((a - b) ** 2 for a, b in zip(d[0], rgba[:3])))
    if sum((a - b) ** 2 for a, b in zip(best[0], rgba[:3])) > 1500:
        return None
    return best


def run():
    pts, ver = load_points()
    old = oc.WAIT
    oc.WAIT = float(__import__("os").environ.get("TILE_WAIT", "0.25"))
    for i, p in enumerate(pts):
        d = depth_of(pixel(FLOOD, p["lat"], p["lon"]))
        p["depth"], p["depth_m"] = (d[1], d[2]) if d else ("", 0)
        p["slide"] = any((pixel(l, p["lat"], p["lon"]) or (0, 0, 0, 0))[3] >= 128 for l in SLIDES)
        if i % 2000 == 0:
            oc.log("points", i, "/", len(pts))
    oc.WAIT = old
    nf = sum(1 for p in pts if p["depth_m"] >= 0.5)
    ns = sum(1 for p in pts if p["slide"])
    oc.log("flood>=0.5m", nf, "slide", ns)
    oc.check(len(pts) * 0.02 < nf < len(pts) * 0.6, "浸水想定区域内の地点の割合が想定外です(%d/%d)" % (nf, len(pts)))
    groups = defaultdict(list)
    for p in pts:
        if p["price"]:
            groups[(p["city"], p["yoto"])].append(p)
    rows = []
    for (city, yoto), g in groups.items():
        safe = [p for p in g if p["depth_m"] < 0.5 and not p["slide"]]
        if len(safe) < 3:
            continue
        for p in g:
            risk = []
            if p["depth_m"] >= 0.5:
                risk.append("浸水" + p["depth"])
            if p["slide"]:
                risk.append("土砂災害警戒区域")
            if not risk:
                continue
            # 同じ市区町村・同じ用途地域の、近い区域外の地点（3km以内の近い順に最大5地点）と比べる
            near = sorted((math.hypot((q["lat"] - p["lat"]) * 111, (q["lon"] - p["lon"]) * 91), q["price"]) for q in safe)
            near = [pr for d, pr in near if d <= 3][:5]
            if len(near) < 3:
                continue
            med = statistics.median(near)
            rows.append({"addr": p["addr"].replace("\u3000", " "), "city": city, "yoto": yoto, "price": p["price"], "med": med, "ratio": p["price"] / med,
                         "risk": "・".join(risk), "depth_m": p["depth_m"], "lat": p["lat"], "lon": p["lon"]})
    oc.check(len(rows) > 500, "比較できた区域内の地点が少なすぎます(%d)" % len(rows))
    rows.sort(key=lambda r: -r["ratio"])
    deep = sorted([r for r in rows if r["depth_m"] >= 3], key=lambda r: -r["ratio"])
    byc = defaultdict(list)
    for r in rows:
        byc[r["city"]].append(r["ratio"])
    cities = sorted([{"city": c, "ratio": statistics.median(v), "n": len(v)} for c, v in byc.items() if len(v) >= 5], key=lambda x: -x["ratio"])
    cols = [{"key": "addr", "label": "地点（所在地）", "label_en": "Location"}, {"key": "risk", "label": "区域", "label_en": "Hazard"},
            {"key": "ratio", "label": "周りの区域外との価格比", "label_en": "Price vs safe neighbours", "type": "num", "fmt": "2", "bar": True},
            {"key": "price", "label": "公示価格（円/㎡）", "label_en": "Price (JPY/m²)", "type": "num"},
            {"key": "med", "label": "区域外の中央値（円/㎡）", "label_en": "Safe median", "type": "num"}, {"key": "yoto", "label": "用途地域", "label_en": "Zoning"}]
    meth = ("国土数値情報の地価公示（%s）の各地点について、国土地理院「重ねるハザードマップ」の洪水浸水想定区域（想定最大規模）と"
            "土砂災害警戒区域（土石流・急傾斜地の崩壊・地すべり）のタイル（ズーム%d）の色をその地点で読み取りました。"
            "価格比＝区域内の地点の公示価格 ÷ 同じ市区町村・同じ用途地域で、3km以内にある浸水0.5m未満かつ土砂災害警戒区域外の地点（近い順に最大5地点、3地点以上）の価格の中央値。"
            "タイルの画素（約8m）単位の判定のため、区域の境界付近では誤ることがあります。" % (ver, Z))
    meth_en = ("Official land price points (MLIT) checked against GSI hazard tiles (max-scale flood depth, landslide warning zones). "
               "Ratio = price / median of non-hazard points with the same municipality and zoning.")
    R = [{"id": "gap", "tab": "ずれが大きい地点", "tab_en": "Biggest gaps", "title": "ハザード区域内なのに、周りの区域外より地価が高い地点",
          "title_en": "Hazard-zone land priced above its safe neighbours", "rows": rows, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "addr", "share_value": "ratio", "trend": oc.trend(rows, "city", 100, "地点", "地点")},
         {"id": "deep", "tab": "浸水3m以上", "tab_en": "Flood 3m+", "title": "想定される浸水が3m以上（2階まで浸かるおそれ）の地点の価格比",
          "title_en": "Flood depth 3m+ points", "rows": deep, "columns": cols, "method": meth, "method_en": meth_en, "share_label": "addr", "share_value": "ratio"},
         {"id": "city", "tab": "市区町村別", "tab_en": "By municipality", "title": "市区町村別 ハザード区域内の地点の価格比（中央値）",
          "title_en": "Median ratio by municipality", "desc": "1に近いほど、区域内外で価格が変わらない（リスクが価格に表れていない）。区域内の地点が5以上の市区町村。",
          "rows": cities, "method": meth, "method_en": meth_en, "share_label": "city", "share_value": "ratio",
          "columns": [{"key": "city", "label": "市区町村", "label_en": "Municipality"}, {"key": "ratio", "label": "価格比（中央値）", "label_en": "Median ratio", "type": "num", "fmt": "2", "bar": True},
                      {"key": "n", "label": "区域内の地点", "label_en": "Points", "type": "num"}]}]
    geo = {"over": {"label": "区域内で価格比が1以上の地点", "points": [[r["lat"], r["lon"], r["ratio"], r["addr"], "%s\n価格比 %.2f\n%s円/㎡" % (r["risk"], r["ratio"], format(int(r["price"]), ","))] for r in rows if r["ratio"] >= 1]},
           "deep": {"label": "浸水3m以上の地点", "points": [[r["lat"], r["lon"], r["depth_m"], r["addr"], "%s\n価格比 %.2f" % (r["risk"], r["ratio"])] for r in deep]}}
    share_eq = sum(1 for r in rows if r["ratio"] >= 0.95) / len(rows)
    meta = {"data_period": ver.replace("L01-", "20") + "年 地価公示",
            "headline": "浸水や土砂災害のおそれがある区域内の地価公示地点のうち%.0f%%は、近くの区域外の地点とほぼ同じか、それ以上の値段がついています。" % (share_eq * 100),
            "headline_en": "%.0f%% of official land-price points in flood or landslide zones are priced about the same as, or above, nearby safe points." % (share_eq * 100),
            "stats": [{"label": "浸水0.5m以上の区域内の地点", "label_en": "Points in flood zones (0.5m+)", "value": nf, "unit": "地点"},
                      {"label": "土砂災害警戒区域内の地点", "label_en": "Points in landslide zones", "value": ns, "unit": "地点"},
                      {"label": "区域内なのに周りより高い地点", "label_en": "Priced above safe neighbours", "value": sum(1 for r in rows if r["ratio"] >= 1), "unit": "地点"}],
            "sources": [{"name": "国土数値情報（地価公示）", "org": "国土交通省", "url": "https://nlftp.mlit.go.jp/ksj/", "license": "CC BY 4.0互換（出典明記）"},
                        {"name": "重ねるハザードマップ（洪水浸水想定区域・土砂災害警戒区域）", "org": "国土地理院", "url": "https://disaportal.gsi.go.jp/", "license": "出典明記で利用可"}]}
    search = [{"n": r["addr"], "s": r["city"], "k": [["区域", r["risk"]], ["価格比", "%.2f" % r["ratio"]]]} for r in rows]
    oc.write(meta, R, search=search, geo=geo)


if __name__ == "__main__":
    oc.main(run)
