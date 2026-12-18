"""
亚马逊标题精准关键词提取 v2。

设计目标：返回的 chip 一定是产品核心名词短语，全部来自原标题。
关键过滤：
1. 按 ,| / 切成多个短语（亚马逊标题的事实结构）
2. 每个短语剥离首部的动词/弱形容词
3. 每个短语剥离尾部的弱形容词 / 使用场景词
4. 多词品牌（如 hunter douglas）拆出来独立成 chip
5. 留下的核心短语必须含 ≥1 个"强产品名词"或品牌词
6. 短语按长度 + 位置 + 含强名词加权

返回的关键词**全部**是标题里确实出现过的短语，绝不臆造。
"""
from __future__ import annotations
import re
from typing import List, Tuple

# ============================================================
# 词典
# ============================================================

# 语法功能词 + 经常做修饰用的动词 / 弱形容词
# 这些词永远不能成为 chip 的主体
_NOT_NOUN = frozenset("""
for with of in on at by from to and or but yet
the a an this that these those
than then also into onto over under up down off out
via per not no so do does did done

fits fit fitting fitted
securing secures secured secure
controls controlling controlled
connects connecting connected
replacing replaces replaced replace
attaching attaches attached attach
featuring features featured feature
including includes included include
providing provides provided provide
working works worked work
making makes made make
helping helps helped help
using uses used use
designed designing
recommended recommending recommend
compatible compatibly
perfect ideally ideal
suitable suitably
easy easily simply
strong strongly
fast quick quickly
slow slowly
slim sleek thin
heavyweight
light lightweight
portable compactable compact
durable durably
premium professionally professional
high-quality high quality
sturdy
multi-purpose multipurpose
versatile

heavy duty
person people men women kids adults baby child children infant toddler teen pet pets
long short wide deep tall
white black silver gray grey

newly new old
fresh cleanly clean
dry wet hot cold warm cool
soft hard smoothly smooth roughly rough
sharply sharp dull

more less most least few several various many
much lot lots bunch plenty

without inside outside within
no non un

""".split())

# 强产品名词 —— 一个 chip 必须至少含 1 个
# 涵盖家居 / 数码 / 户外 / 汽车 / 工具 / 厨房 / 浴室 / 宠物 / 美妆 / 母婴 / 文具 / 等
_STRONG_NOUN = frozenset("""
bar bars
kit kits
set sets
cap caps
mount mounts mounting mounted
holder holders
cover covers covering covered
strap straps strapping
rod rods
cable cables cabling
switch switches switching
panel panels
frame frames framing
valve valves
plug plugs plugging
bracket brackets
latch latches
hinge hinges
lock locks locking
handle handles
knob knobs
screw screws
bolt bolts
nut nuts
washer washers
ring rings
hook hooks
chain chains
pulley pulleys
spring springs
gasket gaskets
seal seals sealing
filter filters filtering
pump pumps pumping
motor motors
sensor sensors
battery batteries
charger chargers charging
adapter adapters
cord cords
hub hubs
dock docks docking
stand stands
base bases
tray trays
basket baskets
drawer drawers
shelf shelves shelving
rack racks racking
rail rails railing
post posts
pin pins
clip clips clipping
clamp clamps clamping
tape tapes taping
glue glues gluing
bag bags
sack sacks
pouch pouches
box boxes boxing
case cases casing
sleeve sleeves sleeving
glove gloves
shoe shoes
hat hats
scarf scarves
belt belts
buckle buckles
button buttons
zipper zippers
phone phones
tablet tablets
laptop laptops
monitor monitors
keyboard keyboards
mouse mice
printer printers
scanner scanners
camera cameras
lens lenses
tripod tripods
speaker speakers
headphone headphones
headset headsets
microphone microphones
light lights lighting lit
lamp lamps
bulb bulbs
fan fans
heater heaters heating
cooler coolers cooling
fridge fridges
oven ovens
stove stoves
microwave microwaves
dishwasher dishwashers
washer washers
dryer dryers
vacuum vacuums
hose hoses
pipe pipes piping
faucet faucets
sink sinks
toilet toilets
tile tiles
door doors
window windows
screen screens screening
fence fences fencing
gate gates
deck decks decking
pot pots
vase vases
toy toys
ball balls
rope ropes
leash leashes
collar collars
tag tags
medicine medicines
vitamin vitamins
supplement supplements
pill pills
capsule capsules
serum serums
lotion lotions
cream creams
mask masks
brush brushes brushing
comb combs
towel towels
cloth cloths
mat mats
rug rugs
carpet carpets
blanket blankets
pillow pillows
cushion cushions
sheet sheets
curtain curtains
drapes drapery drape
valance valances
headrail headrails
bottomrail bottomrails
slat slats
blind blinds
shade shades shading
shutter shutters
remote remotes controller controllers
receiver receivers
transmitter transmitters
amplifier amplifiers amplifying
router routers
modem modems
antenna antennas
impeller impellers
diaphragm diaphragms

tarp tarps tent tents
backpack backpacks
sleepingbag
compass compasses
binocular binoculars
flashlight flashlights
lantern lanterns
hammock hammocks
thermos thermoses
umbrella umbrellas

powerbank powerbanks

repair repairs repairing
replacement replacements

connector connectors connecting

extension extensions

shirt shirts t-shirt t-shirts tshirt
pants pant jeans shorts
jacket jackets coat coats
hoodie hoodies
sweater sweaters
sock socks stocking stockings

necklace necklaces earrings bracelet bracelets
watch watches



soap soaps shampoo conditioners conditioner
toothbrush toothbrushes
toothpaste
floss


bottle bottles
record records
player players
turntable turntables
earbud earbuds earphone earphones
mirror mirrors
container containers
mug mugs pitcher pitchers
cup cups
jar jars
can cans
wipes
spray sprays spraying
stroller strollers
diaper diapers
pram prams
strip strips stripping
led rgb
speaker

guard guards guarding
protector protectors protecting
defender defenders
scoop scoops
wrench wrenches
pliers
screwdriver screwdrivers
drill drills
hammer hammers
saw saws
level levels ruler rulers
sealant sealants adhesive adhesives
decal decals sticker stickers
magnet magnets
padlock padlocks
cabinet cabinets

""".split())

# 弱名词 —— 颜色 / 材质 / 通用修饰 / 使用场景类单词
# 单独看没有搜索价值，但作为产品 spec 一部分可以保留
_WEAK_NOUN = frozenset("""
black white silver gold blue red green yellow
pink purple brown gray grey beige ivory cream tan
clear transparent opaque
matte glossy polished brushed

# 材质
vinyl plastic metal wood aluminum aluminium composite
rubber silicone leather fabric cotton polyester nylon
spandex latex foam paper cardboard
glass ceramic porcelain stone marble granite
steel iron brass copper titanium zinc alloy
mesh canvas denim fleece velvet satin silk linen
abs pc pvc pe pet pmma

# 工艺 / 类型
plantation breezeway slider tilt
control wireless wired magnetic
diy hardware

# 用途 / 场景
car truck vehicle vehicles automotive
office home kitchen bathroom bedroom
garden outdoor indoor travel school
desktop wall ceiling floor table desk

# 通用词
pack piece pieces unit units
series model type kind sort style version edition
generation gen
design

# 几何 / 尺寸
round square rectangular oval cylindrical
large small medium big tiny mini micro
compact portable

# 食品相关（弱通用）
flavor flavoring

""".split())

# 品牌 / 行业术语白名单 —— 永远作为名词保留
_BRANDS = frozenset("""
magsafe diy
bluetooth usb usbc usb-c hdmi wifi nfc
amazonbasics
amazon
kindle echo alexa
firetv fire-tv

""".split())

# 多词品牌 / 行业术语（在 _split_off_brand 里处理）
_BRAND_MULTI: list[tuple[str, ...]] = [
    # 多词品牌 / 行业术语。增项要保守，避免把产品名误吃。
    ("hunter", "douglas"),
]

# 永远从尾部剥离的词（场景 / 量词 / 类型）—— 即使是 WEAK_NOUN 也强制去掉
_USE_CASE = frozenset("""
car truck vehicle vehicles
office home kitchen bathroom bedroom
garden outdoor indoor travel school
kids adults baby child children pet dog cat horse
wall ceiling floor table desk

more less most least few several various
much many lot lots bunch plenty

series model type kind sort style version edition
generation gen
design feature features alignment positioning layout
weight weights
purpose purposes function functions

iphone ipad android samsung
""".split())

# ============================================================
# 切词 / 切短语
# ============================================================

# 数字 + 小数 + 单位混排：5.3 / 12oz / 2.4G / 15w / 10x12
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)?[A-Za-z]*")
_SPLIT_RE = re.compile(r"[,]+")  # 仅按逗号切短语；"/" 多用于变体列表（14/13/12）不切
_TRIM_RE = re.compile(r'^[\s"\x27\(\)\.,:;\-\|]+|[\s"\x27\(\)\.,:;\-\|]+$')

# 纯数字 / 纯字母数字串 —— 通常没用
_TINY_NUM = re.compile(r"^\d{1,3}$")


def _tok(s: str) -> List[str]:
    return [t.lower() for t in _TOKEN_RE.findall(s) if t]


def _classify(tok: str) -> str:
    # 优先级：强名词 / 品牌 > 弱名词 > drop（强名词必须优先，否则 light/control
    # 这类既是动词又是产品名词的会被误判）
    if tok in _STRONG_NOUN:
        return "strong"
    if tok in _BRANDS:
        return "brand"
    if tok in _WEAK_NOUN:
        return "weak"
    if tok in _NOT_NOUN:
        return "drop"
    # 多词品牌（占位）
    if tok in {"hunter", "douglas"}:
        return "brand_part"
    # 数字 / 单位
    if _TINY_NUM.match(tok):
        return "tiny"
    if re.fullmatch(r"\d+(\.\d+)?[a-z]*", tok):
        return "num"
    # 4 字符以上 + 含字母 —— 倾向是名词
    if len(tok) >= 3 and re.search(r"[a-z]", tok):
        return "weak"
    # 短未知词：可能是形容词或罕见名词，默认当 drop
    return "drop"


# 短语首部 spec-modifier：紧跟在数字后面出现的单位 / 量词
# 例如 "4 person" / "4 pack" / "10 ft" —— 把它们跟数字一起剥离
_LEADING_MODIFIERS = frozenset("""
person people piece pieces pack x
ft feet foot inch inches cm mm m meter meters
oz lb lbs kg g ml liter liters l
""".split())


def _split_off_brand(tokens: List[str]) -> tuple[List[str], str]:
    """把多词品牌（如 hunter douglas）从 token 序列里拆出来。"""
    for parts in _BRAND_MULTI:
        L = len(parts)
        for i in range(len(tokens) - L + 1):
            if tokens[i:i + L] == list(parts):
                remaining = tokens[:i] + tokens[i + L:]
                return remaining, " ".join(parts)
    return tokens, None


def _core_phrase(tokens: List[str]) -> str:
    """对一个短语的 token 序列，返回最长的'非 drop 非 use-case'核心名词短语。
    要求至少含 1 个 strong 或 brand。
    """
    if not tokens:
        return ""

    # 1. 拆掉首部的 drop（动词 / 弱形容词 / 介词 / 纯小数字）
    s = 0
    while s < len(tokens) and _classify(tokens[s]) in ("drop", "tiny"):
        s += 1
    # 1b. 如果刚 drop 了 tiny 数字，再多 drop 一个紧跟的单位/量词
    # （"4 person family tent" → drop "4" 和 "person" → core 从 "family" 开始）
    if s > 0 and s < len(tokens) and tokens[s] in _LEADING_MODIFIERS:
        s += 1
    # 1c. 如果首部是 num/unit（"15w Fast..." → drop "15w"），再剥一次后续 spec-modifier
    if s < len(tokens) and _classify(tokens[s]) == "num":
        s += 1
        if s < len(tokens) and tokens[s] in _LEADING_MODIFIERS:
            s += 1

    # 2. 拆掉尾部的 drop / tiny / num / use-case（场景词 / 通用量词 / 末尾规格）
    e = len(tokens)
    while e > s and (_classify(tokens[e - 1]) in ("drop", "tiny", "num") or tokens[e - 1] in _USE_CASE):
        e -= 1

    if s >= e:
        return ""

    core = tokens[s:e]
    # 3. 必须含 strong（强产品名词）。brand-only 不够 —— 否则 "bluetooth wireless"
    # 这类纯特性描述会被误判。多词品牌（hunter douglas）已由 _split_off_brand 拆出。
    if not any(_classify(t) == "strong" for t in core):
        return ""

    # 4. 把内部残留的 drop（介词等）剔除 —— 但保留位置感
    # 例如 "shutter tilt bar end caps" 里没 drop，可直出
    cleaned = [t for t in core if _classify(t) != "drop"]
    if not cleaned:
        return ""
    if not any(_classify(t) == "strong" for t in cleaned):
        return ""
    return " ".join(cleaned)


def _extract_from_phrase(idx: int, phrase: str) -> List[Tuple[str, str, int]]:
    """对一个输入短语，返回 (candidate_phrase, kind, n_words) 列表。
    kind: 'core' / 'brand'
    """
    toks = _tok(phrase)
    if not toks:
        return []

    toks, brand = _split_off_brand(toks)
    out: List[Tuple[str, str, int]] = []
    if brand:
        out.append((brand, "brand", len(brand.split())))

    core = _core_phrase(toks)
    if core:
        out.append((core, "core", len(core.split())))
    return out


# ============================================================
# 主入口
# ============================================================

def extract_keywords(title: str, top_k: int = 14) -> List[Tuple[str, float]]:
    """返回 [(keyword, score), ...]，最多 top_k 条。

    全部来自原标题。绝不臆造。
    """
    if not title:
        return []
    title = title.strip()
    if not title:
        return []

    # 1. 切短语
    raw = _SPLIT_RE.split(title)
    phrases = [_TRIM_RE.sub("", p).strip() for p in raw if p.strip()]
    if not phrases:
        return []

    # 2. 对每个短语提取候选
    candidates: List[Tuple[str, int, str, int]] = []  # (phrase, position, kind, n_words)
    for idx, ph in enumerate(phrases):
        for cand, kind, n in _extract_from_phrase(idx, ph):
            candidates.append((cand, idx, kind, n))

    # 3. 打分
    def _score(c: str, pos: int, kind: str, n: int) -> float:
        if kind == "core":
            # 长核心短语 + 靠前 + 含强名词 / 品牌 → 高分
            s = 10.0 + 0.6 * n
            cls = [_classify(t) for t in c.split()]
            if "strong" in cls:
                s += 1.5
            if "brand" in cls:
                s += 1.0
            s += max(0.0, 1.0 - 0.18 * pos)
            return s
        if kind == "brand":
            return 6.0
        return 0.0

    scored = sorted(
        ((c, _score(c, pos, kind, n), pos, kind, n)
         for c, pos, kind, n in candidates),
        key=lambda x: (-x[1], -x[4], x[2]),  # score desc, n_words desc, position asc
    )

    # 4. 去重
    final: List[Tuple[str, float]] = []
    seen: set[str] = set()
    for c, s, _, _, _ in scored:
        if c in seen:
            continue
        seen.add(c)
        final.append((c, s))

    # 5. 不足 top_k，用核心短语的 2-gram / 3-gram 子串补充
    if len(final) < top_k:
        for c, pos, kind, n in candidates:
            if kind != "core":
                continue
            words = c.split()
            if len(words) < 3:
                continue
            added = False
            # 3-gram 子串优先（更精准）
            if len(words) >= 4:
                for i in range(len(words) - 2):
                    sub = " ".join(words[i:i + 3])
                    if sub in seen:
                        continue
                    last = sub.split()[-1]
                    if _classify(last) in ("strong", "brand"):
                        final.append((sub, 6.5 + 0.4 * 3))
                        seen.add(sub)
                        added = True
                        if len(final) >= top_k:
                            break
            if len(final) >= top_k:
                break
            # 2-gram 子串
            for i in range(len(words) - 1):
                sub = " ".join(words[i:i + 2])
                if sub in seen:
                    continue
                last = sub.split()[-1]
                if _classify(last) in ("strong", "brand"):
                    final.append((sub, 5.0 + 0.4 * 2))
                    seen.add(sub)
                    added = True
                    if len(final) >= top_k:
                        break
            if added and len(final) >= top_k:
                break

    # 6. 还不够，用单 strong / brand 单词补充
    if len(final) < top_k:
        for c, pos, kind, n in candidates:
            if kind != "core":
                continue
            for w in c.split():
                if w in seen:
                    continue
                if _classify(w) in ("strong", "brand"):
                    final.append((w, 4.0))
                    seen.add(w)
                    if len(final) >= top_k:
                        break
            if len(final) >= top_k:
                break

    return final[:top_k]


def is_verbatim(kw: str, title: str) -> bool:
    """判断关键词是否为标题原文的连续片段（精准铁律核对用）。

    v2.12.43：只标记不过滤——精准词档若出现非原文词，界面给浅色提示，
    但词本身照常显示、照常可复制，AI 的好答案一个不删。

    归一化规则（只为消除排版差异，不做词形/同义推断）：
      - 大小写统一、首尾空白
      - 连字符/下划线/斜杠/撇号 → 空格（"2-arm" ≈ "2 arm"）
      - 连续空白折叠成一个
    归一化后 kw 必须是 title 的连续子串才算原文。

    空标题返回 False（无法核对时不误导为"原文"）；空关键词返回 False。
    """
    def _norm(s: str) -> str:
        s = (s or "").strip().lower()
        s = re.sub(r"[-_/\\'’]", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    k = _norm(kw)
    t = _norm(title)
    if not k or not t:
        return False
    return k in t


def extract_keywords_display(title: str, top_k: int = 14) -> List[str]:
    return [kw for kw, _ in extract_keywords(title, top_k)]


def extract_keywords_tiered(title: str, top_k: int = 14) -> dict[str, List[str]]:
    """离线兜底：把核心关键词按分数 + 长度粗分为 3 档。

    返回 {"precise": [...], "main": [...], "related": [...]}。
    用于 LLM 不可用时的兜底渲染。
    """
    kws = extract_keywords(title, top_k=top_k)
    kws = [kw for kw, _ in kws]
    precise, main, related = [], [], []
    for i, kw in enumerate(kws):
        wc = len(kw.split())
        # 精准：top1~3 或词数 >= 2 且靠前
        if i < 2 or (wc >= 2 and i < 3 and len(precise) < 3):
            precise.append(kw)
        # 主宽：2~6 位 + 词数 1~3
        elif i < 6 and wc <= 3:
            main.append(kw)
        else:
            related.append(kw)
    # v2.12.40：最后一道兜底——提取器全军覆没（如单词标题全是停用词）时，
    # 直接用标题前几个词派生，保证四档卡不再出现整卡消失
    if not kws:
        toks = [t for t in re.split(r"[^A-Za-z0-9]+", title or "") if len(t) > 1]
        if toks:
            kws = [" ".join(toks[:3]), " ".join(toks[:2])] if len(toks) >= 2 else toks
    # 保证每档至少 1 条（防 visual 空）
    if not precise and kws:
        precise.append(kws[0])
    # v2.12.40：主宽词兜底放宽——只要有关键词就保证有 1 条（原 len(kws)>1
    # 的条件在超短标题下仍会空档，导致"主宽词"整卡消失）
    if not main and kws:
        main.append(kws[1] if len(kws) > 1 else kws[0])
    return {"precise": precise, "main": main, "related": related}