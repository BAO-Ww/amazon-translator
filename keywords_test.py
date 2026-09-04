"""
关键词精准度回归测试。

用法：
    python keywords_test.py            # 跑全部用例
    python keywords_test.py --strict   # 严格模式：所有"期望"关键词必须出现
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from amazon_translator.keywords import extract_keywords_display

# 真实亚马逊标题 + 用户期望的"精准"关键词（必须是产品核心名词短语，全在标题里）
CASES = [
    {
        "title": (
            "Plantation Shutter Tilt Bar End Caps for Hunter Douglas, "
            "4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar, "
            "Secures Control Rods, Connector Replacement, "
            "Durable Plastic, DIY Hardware Set"
        ),
        "must_include": [
            "plantation shutter tilt bar end caps",
            "vinyl repair kit",
            "breezeway slider bar",
            "control rods",
            "connector replacement",
            "diy hardware set",
            "hunter douglas",
        ],
        "must_exclude": [
            "durable plastic",
            "tilt end",
            "secures control rods",
            "fits breezeway",
        ],
    },
    {
        "title": (
            "MagSafe Charger, 15W Fast Wireless Charging for iPhone 14/13/12 Series, "
            "Compatible with MagSafe Cases, Strong Magnetic Alignment, Slim Design"
        ),
        "must_include": ["magsafe charger", "magsafe cases", "wireless charging"],
        "must_exclude": [
            "slim design",
            "strong magnetic alignment",
            "compatible with",
            "15w fast",
            "12 series",
        ],
    },
    {
        "title": "Magnetic Phone Mount for Car, Dashboard Cell Phone Holder, 360 Rotation",
        "must_include": ["magnetic phone mount", "dashboard cell phone holder", "phone holder"],
        "must_exclude": ["360 rotation"],
    },
    {
        "title": "Bathroom Faucet Mat, Silicone Splash Guard for Sink, 24 x 17",
        "must_include": ["bathroom faucet mat", "silicone splash guard"],
        "must_exclude": ["24 x 17", "24 x", "x 17"],
    },
    {
        "title": "Heavy Duty Camping Tarp, 10x12 FT Waterproof, 4 Person Family Tent Footprint",
        "must_include": ["camping tarp", "family tent footprint", "family tent"],
        "must_exclude": ["heavy duty", "heavy duty camping", "10x12 ft", "4 person"],
    },
    {
        "title": "Vinyl Record Player Turntable with Speakers, Bluetooth Wireless, 3 Speed",
        "must_include": ["vinyl record player turntable speakers", "record player", "turntable speakers"],
        "must_exclude": ["bluetooth wireless", "3 speed"],
    },
    {
        "title": "Stainless Steel Insulated Water Bottle, 32oz, BPA Free, Keeps Drinks Cold 24 Hours",
        "must_include": ["stainless steel insulated water bottle", "water bottle"],
        "must_exclude": ["32oz", "bpa free", "keeps drinks", "24 hours"],
    },
    {
        "title": "LED Light Strip 16.4ft, RGB Color Changing, Remote Control, Music Sync, for Bedroom",
        "must_include": ["led light strip", "remote control"],
        "must_exclude": ["music sync", "for bedroom"],
    },
    {
        "title": "iPhone 15 Pro Max Case, MagSafe Compatible, Silicone, Military Grade Drop Protection",
        "must_include": ["max case", "case"],
        "must_exclude": ["military grade drop protection"],
    },
]


def run(strict=False):
    ok = 0
    fail = 0
    for i, case in enumerate(CASES, 1):
        title = case["title"]
        kws = extract_keywords_display(title, top_k=14)
        kws_set = set(kws)

        missing = [w for w in case["must_include"] if w not in kws_set]
        bad = [w for w in case["must_exclude"] if w in kws_set]

        status = "PASS" if not missing and not bad else "FAIL"
        if status == "PASS":
            ok += 1
        else:
            fail += 1

        print(f"\n[{status}] Case {i}: {title[:70]}...")
        print(f"   chips({len(kws)}): {kws}")
        if missing:
            print(f"   ❌ missing: {missing}")
        if bad:
            print(f"   ❌ should exclude: {bad}")
        if strict and status == "FAIL":
            raise SystemExit(1)
    print(f"\n=== 总结 ===  通过 {ok} / 失败 {fail}  / 共 {len(CASES)}")
    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    run(strict="--strict" in sys.argv)