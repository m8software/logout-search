#!/usr/bin/env python3
"""USDA FoodData Central -> serve/api/foods.json.gz: the plain foods of nutrition_answers.py.

    build_foods.py --sr FoodData_Central_sr_legacy_food_json_2018-04.json --foundation FoodData_Central_foundation_food_json_<date>.json --out foods.json.gz

Both sets are USDA's own analyses, public domain (CC0 1.0). The Branded file is the manufacturers' and is never read; restaurant
dishes and foods named after a brand are left out too, because SR Legacy is of 2018 and those recipes change.
Download from https://fdc.nal.usda.gov/download-datasets by hand when USDA publishes (Foundation: April and October).
"""
import argparse
import gzip
import json
import re

# the order of the numbers in each food's row; per 100 g
NUTRIENTS = {"calories": (1008, 2047, 2048), "protein": (1003,), "carbs": (1005, 1050), "fat": (1004, 1085), "fiber": (1079, 2033), "sugar": (2000, 1063), "saturated fat": (1258,), "sodium": (1093,),
             "potassium": (1092,), "cholesterol": (1253,), "calcium": (1087,), "iron": (1089,), "magnesium": (1090,), "vitamin c": (1162,), "caffeine": (1057,)}
SKIP = {"Baby Foods", "Fast Foods", "Restaurant Foods", "American Indian/Alaska Native Foods", "Meals, Entrees, and Side Dishes"}
BRAND = re.compile(r"\b[A-Z][A-Z'&-]{3,}\b|\b(Pillsbury|Kraft|Kellogg|Nestle|Campbell|Hormel|Keebler|Nabisco|Quaker|Silk|Gatorade|Oscar Mayer|Archway|Martha White|Mary's Gone|Goya|Glutino|Udi's|Rudi's|Schar|Van's|Andrea's)\b|®|™")
UNITS = {"RACC", "undetermined", ""}


def portions(f: dict) -> list:
    out = []
    for p in sorted(f.get("foodPortions") or [], key=lambda p: p.get("sequenceNumber") or 0):
        unit = (p.get("measureUnit") or {}).get("name") or ""
        name = " ".join(x for x in ("" if unit in UNITS else unit, p.get("modifier") or p.get("portionDescription") or "") if x).strip()
        n, g = p.get("amount") or p.get("value") or 1, p.get("gramWeight")
        if unit == "RACC" or not name or not g or n <= 0:
            continue
        out.append([name[:60], round(g / n, 2)])
    return out[:12]


def main() -> None:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--sr", required=True), a.add_argument("--foundation", required=True), a.add_argument("--out", required=True)
    a = a.parse_args()
    foods, left = [], 0
    for path, key, src in ((a.sr, "SRLegacyFoods", "s"), (a.foundation, "FoundationFoods", "f")):
        for f in json.load(open(path, encoding="utf-8"))[key]:
            name = " ".join(f["description"].split()).replace(" (Includes foods for USDA's Food Distribution Program)", "")
            if (f.get("foodCategory") or {}).get("description") in SKIP or BRAND.search(name):
                left += 1
                continue
            have = {n["nutrient"]["id"]: n.get("amount") for n in f["foodNutrients"] if n.get("nutrient") and n.get("amount") is not None}
            row = [next((round(have[i], 2) for i in ids if i in have), None) for ids in NUTRIENTS.values()]
            if row[0] is None or row[1] is None:
                left += 1
                continue
            foods.append([name, f["fdcId"], src, row, portions(f)])
    foods.sort(key=lambda f: (f[2] != "s", f[0], f[1]))
    body = json.dumps({"nutrients": list(NUTRIENTS), "foods": foods}, ensure_ascii=False, separators=(",", ":")).encode()
    with open(a.out, "wb") as w, gzip.GzipFile(fileobj=w, mode="wb", compresslevel=9, mtime=0, filename="") as z:
        z.write(body)
    print(f"{len(foods)} foods, {left} left out, {len(body)} bytes before compression")


if __name__ == "__main__":
    main()
