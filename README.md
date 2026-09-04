# 亚马逊翻译

> 把 **Amazon 产品英文标题** 一键翻成中文，并从标题里精准抠出可点击复制的关键词。
> 翻译风格参考必应翻译（语义直译 + 流畅表达、保留型号 / 品牌 + 大陆简体用词）。
> EXE 单文件双击即用，无需 Python 环境。

---

## 怎么用

1. **双击 `亚马逊翻译.exe`** 启动（首次启动约 2–4 秒）。
2. 把英文标题 **粘贴到左框** —— **0.6 秒后自动翻译**，右框出现中文。
3. 下方 **🔑 精准关键词** chip 区自动生成，**点击任意关键词即复制**到剪贴板（提示 "✓ 已复制"）。
4. 粘贴 **Amazon 商品链接 / 10 位 ASIN** 也会自动识别并抓取标题再翻译。
5. 也可以输入中文框反译回英文（点中间的 `⇄` 互换源/目标语言）。
6. **复制译文** 一键复制中文结果。**清空** 重置所有内容。

### 关键行为

- **粘贴即翻译**：监听 `<<Paste>>` 与 `<KeyRelease>`，600 ms 防抖后自动触发；正在翻译中再次输入会被忽略，不会打断。
- **关键词 100% 来自标题**：算法不会臆造任何词；不输出形容词 / 介词 / 弱修饰词。
- **本地缓存**：重复标题直接读 `%APPDATA%\AmazonTranslator\translation_cache.json`，命中 0 ms、零消耗 MyMemory 配额。
- **单实例锁**：重复双击图标不会开新窗口，会自动聚焦已打开的那个窗口。
- **假死看门狗（v1.2）**：后台线程每秒监控主循环心跳，若卡死超 8 秒会记录 `%APPDATA%\AmazonTranslator\hang.log` 并 `PostMessage` 轻踢窗口尝试唤醒（主要针对远程桌面/虚拟显示器下的偶发假死）。

### UI 截图（参考）
整体配色取自用户提供的放大镜图标（深蓝 `#2a4f73`），左右双栏 + chip 区，参考必应翻译的双语对照布局。

---

## 怎么打包

```bat
build.bat
```

等价命令：

```bat
python make_ico.py
python -m pip install -r requirements.txt
python -m PyInstaller --noconfirm --windowed --onefile ^
  --name 亚马逊翻译 ^
  --icon assets\icon.ico ^
  --add-data "assets\icon.png;assets" ^
  --add-data "assets\icon.ico;assets" ^
  main.py
```

产物：`dist\亚马逊翻译.exe`（约 30 MB，单文件）。

---

## 项目结构

```
.
├─ main.py                       # 入口
├─ amazon_translator\
│  ├─ __init__.py
│  ├─ translator.py               # 翻译引擎（MyMemory → Google → 必应 Edge 三档 fallback + 本地缓存）
│  ├─ keywords.py                 # 精准关键词（v2：词典驱动核心名词识别）
│  ├─ amazon_scraper.py           # URL / ASIN → 标题（requests + bs4 + lxml）
│  └─ ui.py                       # Tk + ttk 界面（自绘 chip / 圆角感 / 单实例锁 / 假死看门狗）
├─ assets\
│  ├─ icon.png                    # 用户提供的放大镜 PNG（运行期 logo / 任务栏）
│  └─ icon.ico                    # PyInstaller 图标资源
├─ make_ico.py                    # PNG → 多尺寸 ICO
├─ requirements.txt
├─ build.bat                      # 一键打包
└─ README.md
```

---

## 精准关键词算法（v2）

新版关键词算法重写后，专门解决"形容词 / 介词污染"和"动词残留在 chip"两大问题：

- **按 `,` 切短语**（`/` 不切，常用于 `14/13/12` 变体列表）；
- **剥离首尾修饰词**：
  - 头部 drop：动词（`secures` / `fits` / `compatible`）、弱形容词（`durable` / `premium` / `strong` / `slim`）、纯小数字；
  - 头部紧跟小数字的"spec 量词"（`4 person` / `10 ft` / `24 x 17`）一并剥掉；
  - 尾部 drop：场景词（`car` / `kitchen` / `for iphone`）、单位量词、末尾规格数字（`16.4ft` → 留 `light strip`）。
- **多词品牌**（`hunter douglas`）拆出来独立成 chip，避免吞产品名；
- **必须含 ≥1 个强产品名词**（`bar` / `kit` / `mount` / `cover` / `bottle` / `phone` / `tarp` 等）；纯特性词（如 `bluetooth wireless`）会被整条丢掉；
- 词典驱动的强名词 / 弱名词 / 品牌 / drop 四级分类，控制粒度；
- 打分 = 长度 + 含强名词 + 含品牌 + 靠前位置；
- 候选不足时用 **2-gram / 3-gram 子串**填充（要求子串以强名词 / 品牌结尾）；
- 输出 **top 14** 个。

### 回归测试

```bash
python keywords_test.py        # 9 个真实亚马逊标题
python keywords_test.py --strict   # 失败即非零退出
```

用例覆盖：Hunter Douglas 百叶窗、MagSafe 充电器、手机支架、卫浴水龙头垫、帐篷防水布、黑胶唱片机、不锈钢保温瓶、iPhone 保护套等。

✅ 关键词**全部**是标题里实际出现的短语，绝不臆造。

---

## 已知坑（先告诉你）

| 坑 | 说明 |
| --- | --- |
| **MyMemory 单日 5000 字匿名配额** | 软件自带**本地缓存**（`%APPDATA%\AmazonTranslator\translation_cache.json`，最多 1000 条 LRU）。重复标题直接读缓存，0 ms 返回、不消耗配额。**首次大批量翻译建议凌晨或按时段分开**。quota 用尽时自动降级到 Google + 必应 Edge。 |
| **Amazon 反爬** | `amazon.com/dp/{ASIN}` 裸 GET 经常返回 503 / 注入 `Amazon.com`/`"Spend less"` 假标题 → 软件识别并抛错提示"手动粘贴标题"。如要自动抓，需走 Playwright/Selenium + 浏览器 cookie 持久化，按需再开。 |
| **Google 免费翻译** | 用的是 Google 公开 endpoint，无 key。短文本（< 200 字符）百分百稳定，亚马逊标题通常很短。极端情况下（同 IP 频繁请求）会被临时限流，自动回退到 `deep-translator` 内置重试。 |
| **必应 Edge 接口** | 该接口无 key 时返回 401；本软件捕获后直接落到下一档，不影响主流程。 |
| **关键词提取** | 词典驱动的核心名词识别；纯本地无模型、无网络依赖。已覆盖主流亚马逊类目（家居 / 数码 / 户外 / 母婴 / 美妆 / 工具等）。少数冷门品类（如药品 / 工业零件）首次遇到可能漏词，按需补 `_STRONG_NOUN` 即可。 |
| **打包时间** | 单文件 `--onefile` 首次启动需在临时目录自解压，约 2–4 秒。如要秒开可换 `--onedir`，体积略大。 |
| **网络依赖** | 翻译 / 抓取都要联网；本地"关键词提取"和"翻译缓存"不需要网络。 |
| **图标资源** | 首次需要把 PNG 转 ICO（`make_ico.py` 已搞定多正方形 16/32/48/64/128/256）。
