"""Nutrition of a plain food: "calories in a banana", "how much protein in 2 eggs", "caffeine in coffee".

    parse(q) -> {"want": nutrient or "", "n": amount, "unit": "" | "g" | "cup" | ..., "food": words} or None
    card(asked) -> an info card, or None when the food or the amount is not certain

The numbers are the U.S. Department of Agriculture's own analyses (FoodData Central: SR Legacy and Foundation Foods, public domain),
in foods.json.gz beside this file, built by tools/build_foods.py. Nothing is fetched. Rules:
  * USDA's names are fine-grained ("Chicken, broilers or fryers, breast, meat only, cooked, roasted"), so the everyday names are written
    out by hand in COMMON. Any other food needs its exact name ("eggplant", "papaya"). In doubt: no card
  * the card names USDA's own entry, so the reader sees that "rice" meant white rice, cooked
  * no dish of a restaurant or a brand: the analyses are of 2018 and recipes change
  * figures only, never advice
"""
from __future__ import annotations

import gzip
import json
import os
import re
import threading

import info_card

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "foods.json.gz")
SOURCE = "USDA FoodData Central"
SHOWN = ("calories", "protein", "carbs", "fat", "fiber", "sugar", "sodium")
UNIT = {"calories": "", "sodium": "mg", "potassium": "mg", "cholesterol": "mg", "calcium": "mg", "iron": "mg", "magnesium": "mg", "vitamin c": "mg", "caffeine": "mg"}

# everyday name(s) | USDA's name | the portion meant when none is given (the start of USDA's portion name)
COMMON = """
banana|Bananas, raw|medium
apple|Apples, raw, with skin|medium
orange|Oranges, raw, all commercial varieties|fruit
strawberries|Strawberries, raw|cup, halves
blueberries|Blueberries, raw|cup
raspberries|Raspberries, raw|cup
blackberries|Blackberries, raw|cup
grapes|Grapes, red or green (European type, such as Thompson seedless), raw|cup
watermelon|Watermelon, raw|cup
pineapple|Pineapple, raw, all varieties|cup
mango|Mangos, raw|cup
peach|Peaches, yellow, raw|medium
pear|Pears, raw|medium
kiwi,kiwi fruit|Kiwifruit, green, raw|fruit
grapefruit|Grapefruit, raw, pink and red, all areas|fruit
lemon|Lemons, raw, without peel|fruit
lime|Limes, raw|fruit
cherries|Cherries, sweet, raw|cup, with pits
plum|Plums, raw|fruit
avocado|Avocados, raw, all commercial varieties|avocado
raisins|Raisins, dark, seedless|
egg|Egg, whole, raw, fresh|large
boiled egg,hard boiled egg|Egg, whole, cooked, hard-boiled|large
fried egg|Egg, whole, cooked, fried|large
scrambled egg|Egg, whole, cooked, scrambled|large
poached egg|Egg, whole, cooked, poached|large
egg white|Egg, white, raw, fresh|large
egg yolk|Egg, yolk, raw, fresh|large
chicken breast,grilled chicken breast,chicken|Chicken, broilers or fryers, breast, meat only, cooked, roasted|
chicken thigh|Chicken, broilers or fryers, thigh, meat only, cooked, roasted|
chicken wing|Chicken, broilers or fryers, wing, meat and skin, cooked, roasted|
ground beef,hamburger meat|Beef, ground, 80% lean meat / 20% fat, patty, cooked, broiled|
lean ground beef|Beef, ground, 90% lean meat / 10% fat, patty, cooked, broiled|
turkey breast,turkey|Turkey, whole, breast, meat only, cooked, roasted|
bacon,slice of bacon|Pork, cured, bacon, pre-sliced, cooked, pan-fried|slice
ham|Ham, sliced, regular (approximately 11% fat)|slice
salmon|Fish, salmon, Atlantic, farmed, cooked, dry heat|
wild salmon|Fish, salmon, Atlantic, wild, cooked, dry heat|
tilapia|Fish, tilapia, cooked, dry heat|fillet
cod|Fish, cod, Atlantic, cooked, dry heat|
tuna,canned tuna,can of tuna|Fish, tuna, light, canned in water, drained solids|can
shrimp|Crustaceans, shrimp, cooked|
tofu|Tofu, firm, prepared with calcium sulfate and magnesium chloride (nigari)|
rice,white rice,cooked rice|Rice, white, long-grain, regular, enriched, cooked|cup
brown rice|Rice, brown, long-grain, cooked|cup
pasta,spaghetti|Pasta, cooked, enriched, without added salt|cup spaghetti not packed
quinoa|Quinoa, cooked|cup
couscous|Couscous, cooked|cup
oatmeal|Cereals, oats, regular and quick, unenriched, cooked with water (includes boiling and microwaving), without salt|cup
oats,rolled oats|Cereals, oats, regular and quick, not fortified, dry|cup
bread,white bread|Bread, white, commercially prepared (includes soft bread crumbs)|slice
whole wheat bread|Bread, whole-wheat, commercially prepared|slice
bagel|Bagels, plain, enriched, with calcium propionate (includes onion, poppy, sesame)|bagel
flour tortilla,tortilla|Tortillas, ready-to-bake or -fry, flour, refrigerated|tortilla medium
corn tortilla|Tortillas, ready-to-bake or -fry, corn|tortilla
potato,baked potato|Potatoes, baked, flesh and skin, without salt|potato medium
boiled potato|Potatoes, boiled, cooked without skin, flesh, without salt|medium
sweet potato,baked sweet potato|Sweet potato, cooked, baked in skin, flesh, without salt|medium
broccoli|Broccoli, raw|cup chopped
cooked broccoli,steamed broccoli|Broccoli, cooked, boiled, drained, without salt|cup, chopped
carrot|Carrots, raw|medium
spinach|Spinach, raw|cup
cooked spinach|Spinach, cooked, boiled, drained, without salt|cup
tomato|Tomatoes, red, ripe, raw, year round average|medium
cucumber|Cucumber, with peel, raw|cucumber
onion|Onions, raw|medium
bell pepper,red bell pepper|Peppers, sweet, red, raw|medium
green bell pepper|Peppers, sweet, green, raw|medium
cauliflower|Cauliflower, raw|cup
kale|Kale, raw|cup
asparagus|Asparagus, raw|cup
mushrooms|Mushrooms, white, raw|cup, pieces
celery|Celery, raw|stalk, medium
zucchini|Squash, summer, zucchini, includes skin, raw|medium
cabbage|Cabbage, raw|cup, chopped
garlic,garlic clove,clove of garlic|Garlic, raw|clove
corn,ear of corn,corn on the cob,sweet corn|Corn, sweet, yellow, cooked, boiled, drained, without salt|ear medium
edamame|Edamame, frozen, prepared|cup
black beans|Beans, black, mature seeds, cooked, boiled, without salt|cup
kidney beans|Beans, kidney, all types, mature seeds, cooked, boiled, without salt|cup
chickpeas,garbanzo bean|Chickpeas (garbanzo beans, bengal gram), mature seeds, cooked, boiled, without salt|cup
lentils|Lentils, mature seeds, cooked, boiled, without salt|cup
almonds|Nuts, almonds|oz
walnuts|Nuts, walnuts, english|oz
cashews|Nuts, cashew nuts, raw|oz
peanuts|Peanuts, all types, dry-roasted, without salt|oz
pistachios|Nuts, pistachio nuts, raw|oz
pecans|Nuts, pecans|oz
chia seeds|Seeds, chia seeds, dried|oz
peanut butter|Peanut butter, smooth style, with salt|2 tbsp
almond butter|Nuts, almond butter, plain, without salt added|tbsp
hummus|Hummus, commercial|tbsp
milk,whole milk,glass of milk|Milk, whole, 3.25% milkfat, with added vitamin D|cup
2% milk,2 milk|Milk, reduced fat, fluid, 2% milkfat, with added vitamin A and vitamin D|cup
1% milk,1 milk,low fat milk|Milk, lowfat, fluid, 1% milkfat, with added vitamin A and vitamin D|cup
skim milk,fat free milk|Milk, nonfat, fluid, with added vitamin A and vitamin D (fat free or skim)|cup
greek yogurt|Yogurt, Greek, plain, nonfat|container
yogurt,plain yogurt|Yogurt, plain, whole milk|cup
cheddar,cheddar cheese,cheese|Cheese, cheddar|slice (1 oz)
mozzarella,mozzarella cheese|Cheese, mozzarella, whole milk|oz
cottage cheese|Cheese, cottage, creamed, large or small curd|cup, small curd
cream cheese|Cheese, cream|tbsp
feta,feta cheese|Cheese, feta|oz
butter|Butter, salted|tbsp
olive oil|Oil, olive, salad or cooking|tablespoon
coconut oil|Oil, coconut|tbsp
mayonnaise,mayo|Salad dressing, mayonnaise, regular|tbsp
ketchup|Catsup|tbsp
sugar,white sugar,table sugar|Sugars, granulated|tsp
brown sugar|Sugars, brown|tsp packed
honey|Honey|tbsp
maple syrup|Syrups, maple|tbsp
popcorn|Snacks, popcorn, air-popped|cup
milk chocolate|Candies, milk chocolate|bar (1.55 oz)
dark chocolate|Chocolate, dark, 70-85% cacao solids|oz
vanilla ice cream,ice cream|Ice creams, vanilla|serving 1/2 cup
coffee,black coffee,cup of coffee|Beverages, coffee, brewed, prepared with tap water|cup (8 fl oz)
decaf coffee,decaf|Beverages, coffee, brewed, prepared with tap water, decaffeinated|cup (8 fl oz)
espresso,shot of espresso|Beverages, coffee, brewed, espresso, restaurant-prepared|fl oz
tea,black tea,cup of tea|Beverages, tea, black, brewed, prepared with tap water|cup (8 fl oz)
green tea|Beverages, tea, green, brewed, regular|cup
cola,can of cola|Beverages, carbonated, cola, regular|can or bottle (12 fl oz)
orange juice|Orange juice, raw|cup
apple juice|Apple juice, canned or bottled, unsweetened, without added ascorbic acid|cup
beer,can of beer|Alcoholic beverage, beer, regular, all|can
light beer|Alcoholic beverage, beer, light|can or bottle
red wine,glass of red wine|Alcoholic beverage, wine, table, red|serving (5 fl oz)
white wine,glass of white wine|Alcoholic beverage, wine, table, white|serving (5 fl oz)
"""

_N = {"calories": "calories?|cals?|kcals?", "protein": "proteins?", "carbs": "carbs?|carbohydrates?|net carbs", "saturated fat": "saturated fats?", "fat": "fats?", "fiber": "fib(?:er|re)", "sugar": "sugars?", "sodium": "sodium",
      "potassium": "potassium", "cholesterol": "cholesterol", "calcium": "calcium", "iron": "iron", "magnesium": "magnesium", "vitamin c": "vitamin c", "caffeine": "caffeine",
      "": "nutrition(?:al)?(?: facts?| info(?:rmation)?| values?| content)?|nutrients|macros"}
_ANY = "|".join(v for v in _N.values())
_TAIL = "|".join(_N[k] for k in ("calories", "protein", "carbs", "fiber", "caffeine", ""))            # "milk sugar", "egg iron" and "fish oil fat" are other things
_RX = [re.compile(p) for p in (
    rf"(?:(?:what (?:is|are)|whats|show me) (?:the )?|how (?:many|much) |amount of |number of |total )?(?:grams of |g of |mg of )?(?P<n>{_ANY})(?: (?:is|are))?(?: there)? (?:in|of|for|from) (?P<x>.+)",
    rf"how (?:many|much) (?:grams of |g of |mg of )?(?P<n>{_ANY}) (?:does|do|is|are) (?P<x>.+?) (?:have|has|contain|got)",
    rf"(?P<x>.+?) (?P<n>{_TAIL})",
)]
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "dozen": 12, "half": .5, "1/2": .5, "1/4": .25, "3/4": .75}
_UNITS = {"g": "g", "gram": "g", "grams": "g", "gm": "g", "kg": "kg", "oz": "oz", "ounce": "oz", "ounces": "oz", "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb", "cup": "cup", "cups": "cup",
          "tbsp": "tbsp", "tablespoon": "tbsp", "tablespoons": "tbsp", "tsp": "tsp", "teaspoon": "tsp", "teaspoons": "tsp", "slice": "slice", "slices": "slice", "small": "small", "medium": "medium", "large": "large"}
_GRAMS = {"g": 1.0, "kg": 1000.0, "oz": 28.35, "lb": 453.6}
_SAY = {"g": "g", "kg": "kg", "oz": "oz", "lb": "lb"}


def singular(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if re.search(r"(?:tomato|potato|mango|avocado|peach|radish|sandwich)es$", w):
        return w[:-2]
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")) and w not in ("hummus", "couscous", "asparagus", "molasses", "swiss") else w


def _words(s: str) -> str:
    return " ".join(singular(w) for w in re.findall(r"[a-z0-9%/]+", s.lower()))


def parse(q: str) -> dict | None:
    t = " ".join(re.sub(r"[^a-z0-9%./' -]", " ", (q or "").lower().replace("’", "'").replace("-", " ")).split()).rstrip(" .")
    if len(t) > 80:
        return None
    for rx in _RX:
        m = rx.fullmatch(t)
        if not m:
            continue
        want = next(k for k, v in _N.items() if re.fullmatch(v, m["n"]))
        w = re.sub(r"(\d)(g|kg|oz|lb|tbsp|tsp)\b", r"\1 \2", m["x"]).split()
        n, unit, counted = 1.0, "", False
        if w and w[0] in ("the", "some", "raw", "fresh"):
            w = w[1:]
        if w and w[0] in ("1", "2") and " ".join(w[1:]) == "milk":          # "calories in 2 milk" is the 2% kind
            pass
        elif w and (w[0] in _NUM or re.fullmatch(r"\d{1,4}(?:\.\d+)?", w[0])):
            n, counted = float(_NUM.get(w[0]) or w[0]), True
            w = w[1:]
            if w and w[0] in ("a", "an") and n == .5:
                w = w[1:]
        if w and w[0] in _UNITS and len(w) > 1:
            unit, w = _UNITS[w[0]], w[1:]
            if w[0] == "of" and len(w) > 1:
                w = w[1:]
        if not w or not 0 < n <= 5000:
            return None
        return {"want": want, "n": n, "unit": unit, "counted": counted, "food": _words(" ".join(w))}
    return None


_data = None
_lock = threading.Lock()
_QUALITY = {"raw", "fresh", "all", "variety", "commercial", "fruit", "nut", "seed", "fish", "spice", "with", "skin", "without", "salt", "cooked", "boiled", "drained"}


def _load() -> dict:
    """{everyday name: (USDA row, the portion meant, the name to show)}; read once, on the first question about a food."""
    global _data
    if _data is None:
        with _lock:
            if _data is None:
                with gzip.open(FILE) as f:
                    d = json.load(f)
                rows, names = {}, {}
                for f in d["foods"]:
                    rows.setdefault(f[0].lower(), f)
                for f in d["foods"]:                             # an exact name: every word of USDA's that is not a quality of it, and no other
                    for drop in (_QUALITY, {"raw"}):
                        key = " ".join(w for w in _words(f[0]).split() if w not in drop)
                        if key and f[0].lower().endswith(", raw") and f[2] == "s":
                            names.setdefault(key, (f, "", f[0].split(",")[0]))
                for line in COMMON.strip().splitlines():
                    said, usda, portion = line.split("|")
                    for s in said.split(","):
                        names[_words(s)] = (rows[usda.lower()], portion, said.split(",")[0])
                _data = {"nutrients": d["nutrients"], "names": names}
    return _data


def _plain(p: str) -> str:
    """"medium (7\\" to 7-7/8\\" long)" -> "medium"; "cup (8 fl oz)" keeps its size, "cup spaghetti not packed" is a cup."""
    p = re.sub(r"\s*\((?![^)]*oz)[^)]*\)?", "", p).replace("tablespoon", "tbsp").replace("teaspoon", "tsp")
    p = re.sub(r",? (?:NS as to .*|yields|spaghetti.*|not packed|whole)$", "", p)
    return re.sub(r"^serving \(?(.*?)\)?$", r"\1", p).strip(" ,")


def _say(n: float, portion: str, name: str) -> str:
    """(2, "slice", "bacon") -> "2 slices"; (1, "avocado", "avocado") -> "1 whole"; a half is 1/2."""
    num = {.25: "1/4", .5: "1/2", .75: "3/4"}.get(n) or f"{n:g}"
    p = " ".join(w for w in portion.split() if _words(w) not in _words(name).split()) or "whole"
    p = {"fruit": "whole"}.get(p, p)
    if p[0].isdigit():                                           # "5 fl oz", "1/2 cup"
        return p if n == 1 else f"{num} x {p}"
    if n > 1:
        p = re.sub(r"^(cup|slice|fillet|can|container|bar|clove|stalk|ear|piece)\b", r"\1s", p)
    return num if p == "whole" and n < 1 else f"{num} {p}"


def amount(asked: dict, food: list, usual: str, name: str) -> tuple[float, str] | None:
    """(grams, how to say it), or None when USDA gives no weight for what was asked."""
    n, unit, portions = asked["n"], asked["unit"], food[4]
    num = f"{n:g}"
    if unit in _GRAMS:
        return n * _GRAMS[unit], f"{num} {_SAY[unit]}"
    if unit:
        same = {"tbsp": r"tbsp|tablespoon", "tsp": r"tsp|teaspoon"}.get(unit, unit)
        hit = next((p for p in portions if usual and p[0].startswith(usual) and re.match(rf"(?:{same})\b", p[0])), None) or next((p for p in portions if re.search(rf"(?:^|\s)(?:{same})\b", p[0])), None)
        if hit is None and unit == "cup" and any(re.match(r"fl oz\b", p[0]) for p in portions):
            hit = ["cup", 8 * next(p[1] for p in portions if re.match(r"fl oz\b", p[0]))]
        return (n * hit[1], _say(n, _plain(hit[0]), name)) if hit else None
    if usual[:2] == "2 ":                                        # peanut butter is eaten two spoons at a time
        usual, n = usual[2:], n if asked["counted"] else 2.0
    hit = next((p for p in portions if usual and p[0].startswith(usual)), None)
    if hit is None and usual == "oz":
        hit = ["oz", 28.35]
    if hit is not None:
        if asked["counted"] and n != 1 and re.match(r"cup|oz|fl oz|tbsp|tablespoon|tsp|serving", hit[0]):
            return None                                         # "3 almonds", "10 strawberries": not three ounces
        return n * hit[1], _say(n, _plain(hit[0]), name)
    return None if asked["counted"] and n != 1 else (100.0, "100 g")


def _figure(v: float, name: str) -> str:
    u = UNIT.get(name, "g")
    return f"{v:,.0f}" if not u else f"{v:,.0f} {u}" if v >= 10 or u == "mg" and v >= 1 else f"{v:.1f} {u}" if v >= .05 else f"0 {u}"


def card(asked: dict) -> dict | None:
    d = _load()
    found = d["names"].get(asked["food"])
    if found is None:
        return None
    food, usual, name = found
    got = amount(asked, food, usual, name)
    if got is None:
        return None
    grams, said = got
    per = dict(zip(d["nutrients"], food[3]))
    want = asked["want"]
    if want and per.get(want) is None:
        return None
    order = ([want] if want else []) + [k for k in SHOWN if k != want]
    rows = [info_card.row(k, _figure(per[k] * grams / 100, k)) for k in order if per.get(k) is not None][:7]
    weigh = "" if re.fullmatch(r"[\d.]+ g", said) else f" ({grams:,.0f} g)"
    title = f"{name[:1].upper() + name[1:]}, {said}{weigh}"
    note = f"USDA's entry: {food[0]}. " + (f"Per 100 g: {per['calories']:,.0f} calories. " if grams != 100 else "") + "Averages; yours will differ."
    return info_card.card("nutrition", title, rows, SOURCE, f"https://fdc.nal.usda.gov/food-details/{food[1]}/nutrients", note)
