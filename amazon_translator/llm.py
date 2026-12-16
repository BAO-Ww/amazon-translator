"""
智谱 GLM-4-Flash 大模型客户端。

一次请求完成：读懂产品 + 翻译 + 四档关键词提取。
关键设计（链式思考 CoT）：先让模型「读懂产品」——这个商品是什么、
干什么用、同类/替代品买家叫它什么（product_type + similar），
再据此决定关键词，从而区分「商品本身」与「它适配的主产品/品类大词」。

v2.12.0：粘贴链接时会带上抓回来的产品介绍（五点描述/产品描述），
模型先读懂产品再干活；新增 similar 同功能搜索词档。

四档关键词：
- precise 精准词：直接定位【这个商品本身】的核心身份词（绝不含适配主产品/品类词）
- main    主宽词：品类 / 材质 / 适配主产品（同类品一片）
- related 相关词：标题中其余有效搜索词（数量/型号/特征/适配范围）
- similar 同功能词：读懂产品后，买家搜同类品会敲的**其它叫法**（允许不在标题里）

硬约束（用户反复强调）：
- precise/main/related 三档是"看懂商品后在标题中提取的身份词"，不是删减凑碎片。
- precise/main/related 每条必须来自标题原文（连续出现），严禁同义词替换或臆造；
  similar 档例外——它是基于产品理解的同功能联想词。
- 专有名词 / 型号在翻译中保留英文原文；品牌名翻译成中文（音译或公认中文名）。

接口：OpenAI 兼容 chat/completions（https://open.bigmodel.cn/api/paas/v4）。
"""
from __future__ import annotations
import re
import json
import time
import threading
import requests

DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
# v2.12.33：主力换 GLM-4.7-FlashX（同 4.7 代质量，付费档不限流、并发有保障）。
# 官方核实价 ¥0.5 输入 / ¥3 输出 每百万 tokens，单次约 ¥0.003，一个月几块钱。
# 免费档 4.7-flash 高峰期常 429/超时；慢网络下配合流式接收避免整段被掐断。
# 兜底仍是同 key 的 4-Flash（永久免费、基本不限流）。
DEFAULT_MODEL = "glm-4.7-flashx"
# 容量限流 / 超时 / 模型不可用时的自动降级备胎（精准度略低，但好过离线词典）。
FALLBACK_MODEL = "glm-4-flash-250414"

_SYSTEM = (
    "你是亚马逊跨境电商选品专家，精通英文产品标题的中文翻译与精准关键词提炼，"
    "并善于真正读懂一个产品是干什么用的。"
)

_PROMPT_TEMPLATE = (
    "你是亚马逊跨境电商选品专家，给卖家做三件事：读懂产品 + 把英文标题翻成中文 + 提炼买家搜索词。\n\n"

    "【第零步：读懂产品（最重要，一切的根基）】\n"
    "  下面可能附有这条商品的【产品介绍】（卖家写的五点描述/产品描述）。有介绍就以介绍为准；\n"
    "  没有介绍就凭标题和你的常识推理。你要想清楚下面这些问题：\n"
    "    ① 这个商品到底是什么东西？\n"
    "    ② 它是干什么用的？是成品还是配件/耗材/替换件？\n"
    "    ②b 产品的尺寸大小是多少？（从标题/介绍里找英寸/厘米/直径/容量等，如 1.27in、5-6 QT）。**英寸必须同时换算成厘米：1英寸=2.54厘米**，写成「9英寸（约22.9厘米）」。\n"    "    ③ 它具体用在哪里？（装在什么设备上、什么场景/场合下使用）\n"
    "    ④ 除了介绍里写的主要用途，还有什么地方也能用上它？（合理延伸的其它场景）\n"
    "    ⑤ 给卖家的建议：这个品适合什么人群/市场，选品或标题该突出什么卖点。\n"
    "    ⑥ 买家想要这个功能时，还会用什么别的词来搜它？（同义叫法/同类替代品的叫法）\n"
    "  标题里常同时出现『商品本身』和『它适配的主产品』，必须分清——商品本体才配进精准档。\n"
    "  understanding 字段要把①②③④⑤都写出来（where=③、more=④、advice=⑤）。\n"
    "  intro_zh：把卖家介绍逐条翻成中文（每条一行）；没有介绍材料时给空字符串。\n"
    "  ⑦ 若【产品介绍】里附有『差评（1-3星，供改善参考）』，逐条读懂客户不满，\n"
    "     写出 review_advice：给卖家的具体改善清单——每条差评对应的可落地改进点\n"
    "     （质量/尺寸/配件/说明/包装等），中文分号隔开，2-5 条；没有差评材料给空字符串。\n\n"

    "【铁律 —— precise/main/related 三档必须是标题里连续出现的原文】\n"
    "  这三档的每个关键词都必须是**标题字符串中紧挨着连在一起的一串词**，原样照抄。\n"
    "  不许加词、不许删词、不许换词、不许调顺序、不许把隔开的词拼到一起。\n"
    "  （similar 档例外：它是读懂产品后的同功能联想词，允许不在标题里。）\n\n"
    "  以标题「...for Hunter Douglas, 4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar...」为例：\n"
    "    ✅ Vinyl Repair Kit                 —— 标题里就是连着的，照抄\n"
    "    ✅ Breezeway Slider Bar             —— 标题里就是连着的，照抄\n"
    "    ❌ Vinyl Shutter Repair Kit         —— 错！Shutter 不在这一串里，是你自己加的\n"
    "    ❌ Breezeway Slider Bar Connectors  —— 错！Connectors 不在这一串里，是你自己加的\n"
    "  再以标题「Shutter Tilt Bar End Caps」为例：\n"
    "    ✅ Tilt Bar End Caps                —— 连着的\n"
    "    ❌ Shutter End Cap                  —— 错！Shutter 和 End Caps 中间隔着 Tilt Bar，不许跳着拼\n\n"

    "【第一步：完整翻译（最高优先级，绝不能丢字段）】\n"
    "  像百度翻译一样，把英文标题翻成**通顺完整的中文**，不是把单词拆开堆砌。\n"
    "  **每个字段都要翻到，一个都不能丢**：\n"
    "    - 尺寸/规格（1.27in / 5-6 QT / 12 Pack）→ 必须翻译成中文（英寸/夸脱/件装）\n"
    "    - 型号/编号（602-9111 / 07 Series / IPX7）→ 翻译或保留\n"
    "    - 颜色/材质/工艺（Black / Stainless Steel / Vinyl）→ 必须翻译\n"
    "    - 场景/特征（Hot Tub / Spa / Kitchen / Pool）→ 必须翻译\n"
    "    - 品牌（Waterway / Hunter Douglas / Fluval）→ **翻译成中文**（音译或公认中文名，如 Hunter Douglas → 亨特道格拉斯）\n"
    "    - 每个名词/修饰词都要有对应中文（Bobbin 线轴、Monofilament 单丝、Winder 绕线器、Assist 辅助…），\n"
    "      不许整词省略、不许只译开头几个词。\n"
    "  顺序：尽量保持原标题的字段顺序；按原标题的逗号/斜杠分段，用中文逗号对应。\n"
    "  以「GT Knotter Fishing Bobbin Knotter Assist, Fishing Line Monofilament FG PR Knotter, "
    "Fishings Line Winder Assist Knotting Connector Accessories」为例，译文必须逐字段对应：\n"
    "  「GT结打结器钓鱼线轴打结辅助器，钓鱼线单丝FG PR结打结器，鱼线绕线器辅助打结连接器配件」——\n"
    "  Bobbin/Monofilament/Winder/Connector 一个都不能漏。\n\n"

    "【第二步：看懂产品（服务于关键词）】\n"
    "  结合第零步的理解，确定商品本体对应的标题片段。\n\n"

    "【第三步：四档关键词】\n"
    "  - precise 精准词：**要搜到这个产品的全部相关词**——买家搜哪几个词都能命中这个品，\n"
    "    就都列进来。**目标 4-8 条，宁全勿少**（标题短、可取片段不足时有多少取多少，\n"
    "    绝不为凑数臆造）；每条 1-5 个单词，越短越准。\n"
    "    取法：从标题里把能定位商品本体的片段尽量多挑几条（每条必须是标题里连续出现的原文），\n"
    "    包括本体名词的不同叫法、关键功能/型号片段；剥掉品牌、数量词、动词、颜色、材质。\n"
    "    例如标题「GT Knotter Fishing Bobbin Knotter Assist, Fishing Line Monofilament FG PR Knotter, "
    "Fishings Line Winder Assist Knotting Connector Accessories」\n"
    "    精准词应取：[\"Fishing Bobbin Knotter\", \"Knotter Assist\", \"FG PR Knotter\", "
    "\"Line Winder Assist\", \"Knotting Connector\", \"Fishing Bobbin\"]——\n"
    "    全部是标题原文里的连续片段，覆盖了买家能搜到这个产品的各种叫法。\n"
    "    仍必须是标题里**连续出现**的原文（可以是某一段的子串），禁止自行组合或改写。\n"
    "    **以下五类一律不许放进精准档**，请放到 main 或 related：\n"
    "      a) 数量词起头：4 Pack / 12 Pack / 5 Piece ...\n"
    "      b) 动词起头：Fits ... / Secures ... / Replace ... / Compatible with ... / For ...\n"
    "      c) 纯品牌名：Hunter Douglas / Eclipse / Waterway / Fluval ...\n"
    "      d) 含颜色词：Black / White / Blue / Red / Gray / Silver / Clear / Beige ...\n"
    "      e) 含材质词：Silicone / Vinyl / Stainless Steel / Plastic / Rubber /\n"
    "         Aluminum / Brass / Nylon ...\n"
    "  - main 主宽词：**同品类 / 同类品的宽泛词**——这个商品所属品类的叫法、\n"
    "    它适配的主产品、材质/颜色的连续片段，以及被精准档剥出来的长片段。\n"
    "    **上面 a-e 里的品牌、材质、颜色片段放这里**。2-4 条。\n"
    "    **禁止把纯数量/规格词（3 PCS、4 Pack、12 Count、1.27in）放进 main——\n"
    "    那些属于 related**。例：Sharps Tongs 的 main 应是 \"Sharps Tongs\"\n"
    "    \"Sharps Container\" 这类品类词，而不是 \"3 PCS\"。\n"
    "  - related 相关词：标题里其余买家会搜的连续片段\n"
    "    （型号/数量/规格/特征/适配范围/用途片段）。2-4 条。\n"
    "    上面的数量词（3 PCS / 4 Pack）和动词片段（Fits ... / Safe pickup tool ...）放这里。\n"
    "  - similar 同功能词：你在第零步读懂了这个产品——买家想买**同样功能**的东西时，\n"
    "    除了标题里的叫法还会搜什么？给出同义叫法、同类替代品的叫法。\n"
    "    **2-4 条，每条 1-4 个英文单词，常见电商搜索叫法**；尽量给满 2 条以上，\n"
    "    覆盖不同叫法角度（功能角度 + 场景角度）。\n"
    "    这档允许不在标题里（读懂产品才想得出来），但必须是对口的真实搜索词，不许生造。\n"
    "    例：汽车杯托 Cup Holder 的买家也会搜 \"Car Cup Holder\" \"Drink Holder\"\n"
    "    \"Beverage Holder\" \"Cup Mount\"；百叶窗倾斜杆端盖的买家也会搜\n"
    "    \"Shutter Repair Kit\" \"Tilt Rod Clips\"。\n\n"

    "【硬约束 — 必须遵守】\n"
    "  1. 翻译：每个字段都要翻译出来（尺寸/型号/颜色/品牌），不能丢。\n"
    "  2. **precise/main/related 的每一条关键词都必须是标题里的连续原文**——最高优先级，违反即作废；similar 不受此限。\n"
    "  3. 精准档 = 商品本体对应的连续片段，不放适配主产品的品牌，也不放颜色和材质词。\n"
    "  4. 精准档不能为空——每条标题一定至少有 1 段能定位这个品的原文。\n"
    "  4b. **main/related/similar 每档也必须至少 1 条，绝不能空档**——没有现成片段就\n"
    "    从标题里挑最接近的连续片段补上（related/similar 实在没有才允许只有 1 条）。\n"
    "  5. 四档不重复、不生造、precise/main/related 不跨词拼接。\n"
    "  6. **kw_zh 字段**：给四档每一条关键词配中文翻译，键=关键词英文原文，值=简短中文\n"
    "    （2-10 字，电商叫法）。品牌翻中文（如 \"Hunter Douglas\": \"亨特道格拉斯百叶窗\"），型号保留英文。\n"
    "    必须覆盖四档所有关键词，一个都不能漏。\n"
    "  7. **译文分段完整性**：标题按逗号/斜杠分成几段，译文就必须有几段——\n"
    "    每段都要翻，不许合并、不许省略、不许只译开头几段。\n\n"

    "【示例1】百叶窗端盖（注意：Vinyl Repair Kit 照抄，绝不写成 Vinyl Shutter Repair Kit）\n"
    "标题：Plantation Shutter Tilt Bar End Caps for Hunter Douglas, 4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar, Secures Control Rods, Connector Replacement, Durable Plastic, DIY Hardware Set\n"
    '输出：{{"translation":"亨特道格拉斯百叶窗倾斜杆端盖，4个装乙烯基维修套件，适配Breezeway滑动杆，固定控制杆，连接件替换，耐用塑料，DIY五金套装","understanding":{{"what":"百叶窗倾斜杆端盖（塑料配件）","use":"卡在百叶窗活动倾斜杆两端，固定并连接控制杆","where":"装在室内百叶窗（Plantation/Hunter Douglas）的活动倾斜杆端部，用于窗户遮阳调节场景","size":"约7/16英寸宽×1/2英寸高（约1.1×1.3厘米，端盖尺寸）","more":"也可用于 PVC/木质百叶窗、垂直帘的倾斜杆维修，或 DIY 家居窗帘杆固定改造","advice":"适合窗饰配件卖家与家装维修人群，标题突出适配型号、尺寸（7/16英寸）和免工具安装","alt":"倾斜杆夹、百叶窗杆帽、百叶窗连接扣","intro_zh":"· 塑料端盖，免工具安装，卡入即固定\n· 适配亨特道格拉斯等主流百叶窗型号"}},"product_type":"百叶窗倾斜杆端盖（配件），固定百叶窗活动杆用","precise":["Tilt Bar End Caps","Shutter Tilt Bar","Plantation Shutter Tilt Bar","Tilt Bar","Control Rods"],"main":["Plantation Shutter Tilt Bar End Caps","Vinyl Repair Kit","Breezeway Slider Bar","Hunter Douglas"],"related":["Connector Replacement","Secures Control Rods","4 Pack"],"similar":["Shutter Repair Kit","Tilt Rod Clips","Blinds End Caps"],"kw_zh":{{"Plantation Shutter Tilt Bar":"百叶窗倾斜杆","Tilt Bar":"倾斜杆","Control Rods":"控制杆","Tilt Bar End Caps":"倾斜杆端盖","Shutter Tilt Bar":"百叶窗倾斜杆","Plantation Shutter Tilt Bar End Caps":"百叶窗倾斜杆端盖","Vinyl Repair Kit":"乙烯基维修套件","Breezeway Slider Bar":"滑动杆","Hunter Douglas":"亨特道格拉斯百叶窗","Connector Replacement":"连接件替换","Secures Control Rods":"固定控制杆","4 Pack":"4件装","Shutter Repair Kit":"百叶窗维修套件","Tilt Rod Clips":"倾斜杆夹子","Blinds End Caps":"百叶窗端盖"}}}}\n\n\n'

    "【示例2】过滤器喷嘴（商品是喷嘴，Fluval 是适配主产品品牌）\n"
    "标题：Replacement Output Nozzle for Fluval 07 Series External Aquarium Canister Filters Assembly for Fluval 107/207/307/407 Replacement Parts\n"
    '输出：{{"translation":"富华07系列外置水族箱滤桶替换出水喷嘴组件，适用于富华107/207/307/407替换部件","understanding":{{"what":"鱼缸过滤器出水喷嘴（替换配件）","use":"装在富华外置滤桶出水口，引导水流/接管","where":"用在富华 07 系列外置水族箱滤桶的出水端，鱼缸水循环过滤场景","size":"未见标注具体尺寸","more":"可延伸至其它品牌同口径滤桶、小型鱼缸水泵出水管、龟缸过滤出水改造","advice":"适合水族配件卖家，标题突出适配型号（107/207/307/407）、口径与直通水流设计","alt":"滤桶出水口、鱼缸过滤器水管接头","intro_zh":"· 替换富华 07 系列滤桶出水喷嘴\n· 直通水流设计，安装即用"}},"product_type":"过滤器替换出水喷嘴（配件），装在滤桶出水口","precise":["Output Nozzle","Replacement Output Nozzle","Nozzle","Filters Assembly","Aquarium Canister Filters"],"main":["Replacement Output Nozzle","External Aquarium Canister Filters","Fluval 07 Series"],"related":["Replacement Parts","Fluval 107/207/307/407"],"similar":["Canister Filter Nozzle","Aquarium Filter Parts","Filter Output Parts"],"kw_zh":{{"Nozzle":"喷嘴","Filters Assembly":"过滤器组件","Aquarium Canister Filters":"水族箱滤桶","Output Nozzle":"出水喷嘴","Replacement Output Nozzle":"替换出水喷嘴","External Aquarium Canister Filters":"外置水族箱滤桶","Fluval 07 Series":"富华07系列","Replacement Parts":"替换配件","Fluval 107/207/307/407":"适用富华107/207/307/407","Canister Filter Nozzle":"滤桶喷嘴","Aquarium Filter Parts":"水族箱滤器配件","Filter Output Parts":"过滤器出水配件"}}}}\n\n\n'

    "【示例3】百叶窗连接件\n"
    "标题：Shutter Clips for Vinyl Shutter Repair Parts Connectors-Cufflinks,12 Pack Shutter Rear Tilt Bar Connectors Replacement for Blinds Hunter Douglas/Eclipse, Window Shutter Repair Kit(1558 Rear Connector)\n"
    '输出：{{"translation":"百叶窗夹子，用于乙烯基百叶窗维修配件连接件-袖扣式，12件装百叶窗后倾斜杆连接件，替换亨特道格拉斯/伊克利普斯百叶窗，窗户百叶窗维修套件（1558后连接件）","understanding":{{"what":"百叶窗倾斜杆连接件（袖扣式夹子）","use":"夹住百叶窗背面倾斜杆并连接旋转杆，替代老化原厂连接件","where":"装在百叶窗背面倾斜杆上，配合 Hunter Douglas/Eclipse 百叶窗的拉绳与翻转机构使用","size":"未见标注具体尺寸","more":"可用于各式水平百叶窗、竹木百叶帘的倾斜杆修复，或窗帘改装中的连杆固定","advice":"适合窗饰维修配件卖家，标题突出兼容品牌、1558 型号与 12 件装性价比","alt":"百叶窗杆夹、百叶窗维修扣、倾斜杆固定卡","intro_zh":"· 袖扣式连接件 12 件装\n· 兼容亨特道格拉斯/伊克利普斯百叶窗"}},"product_type":"百叶窗后倾斜杆连接件（配件），替代原厂连接袖扣","precise":["Tilt Bar Connectors","Shutter Clips","Shutter Rear Tilt Bar Connectors","Rear Connector","Shutter Repair Parts"],"main":["Shutter Rear Tilt Bar Connectors","Vinyl Shutter Repair Parts","Window Shutter Repair Kit","Hunter Douglas/Eclipse"],"related":["12 Pack","1558 Rear Connector"],"similar":["Shutter Repair Clips","Blinds Connector","Tilt Bar Repair Parts"],"kw_zh":{{"Shutter Rear Tilt Bar Connectors":"百叶窗后倾斜杆连接件","Rear Connector":"后连接件","Shutter Repair Parts":"百叶窗维修配件","Tilt Bar Connectors":"倾斜杆连接件","Shutter Clips":"百叶窗夹子","Shutter Rear Tilt Bar Connectors":"百叶窗后倾斜杆连接件","Vinyl Shutter Repair Parts":"乙烯基百叶窗维修配件","Window Shutter Repair Kit":"百叶窗维修套件","Hunter Douglas/Eclipse":"亨特道格拉斯/伊克利普斯百叶窗","12 Pack":"12件装","1558 Rear Connector":"1558后连接件","Shutter Repair Clips":"百叶窗维修夹","Blinds Connector":"百叶窗连接件","Tilt Bar Repair Parts":"倾斜杆维修配件"}}}}\n\n\n'

    "【示例4】热水浴缸排水阀盖（商品是阀盖，Waterway 是适配主产品）\n"
    "标题：1.27in Hot Tub Drain Valves Cap Only fit for Waterway Pool and Spa Filters 602-9111 Black Drain Fill Valve Replace Waterway Drain Valve Replacement Parts\n"
    '输出：{{"translation":"1.27英寸热水浴缸排水阀盖，仅适用于沃特威泳池和水疗过滤器602-9111，黑色排水填充阀，更换沃特威排水阀配件","understanding":{{"what":"浴缸/泳池排水阀盖（1.27英寸）","use":"拧在浴缸排水注水阀上，防漏并保护阀芯","where":"用在热水浴缸/泳池水疗过滤器的排水注水阀口（Waterway 602-9111），泡池排水场景","size":"1.27英寸口径（约3.2厘米）","more":"也可用于同规格泳池设备排水口、按摩浴缸放水阀更换，或 spa 过滤系统维护","advice":"适合泳池水疗配件卖家，标题突出 1.27 英寸口径、适配型号与防漏密封卖点","alt":"浴缸排水口盖、水疗池放水阀盖、泳池过滤器排水盖","intro_zh":"· 适配沃特威 602-9111 排水注水阀\n· 防漏密封，黑色耐用材质"}},"product_type":"热水浴缸排水阀盖（配件），拧在排水/注水阀上","precise":["Drain Valves Cap","Hot Tub Drain Valves Cap","Drain Fill Valve","Drain Valve","602-9111"],"main":["Hot Tub Drain Valves Cap","Waterway Pool and Spa Filters","Waterway Drain Valve"],"related":["Drain Fill Valve","Replacement Parts","602-9111"],"similar":["Hot Tub Drain Cap","Spa Drain Valve Cap","Pool Filter Drain Cap"],"kw_zh":{{"Hot Tub Drain Valves Cap":"热水浴缸排水阀盖","Drain Fill Valve":"排水填充阀","602-9111":"型号602-9111","Drain Valves Cap":"排水阀盖","Hot Tub Drain Valves Cap":"热水浴缸排水阀盖","Waterway Pool and Spa Filters":"沃特威泳池水疗过滤器","Waterway Drain Valve":"沃特威排水阀","Drain Fill Valve":"排水填充阀","Replacement Parts":"替换配件","602-9111":"型号 602-9111","Hot Tub Drain Cap":"浴缸排水盖","Spa Drain Valve Cap":"水疗排水阀盖","Pool Filter Drain Cap":"泳池滤器排水盖"}}}}\n\n\n'

    "现在处理这条标题：\n\n"
    "{title}\n"
    "{info}\n"
    "严格只输出一个 JSON（不要任何其它文字、不要 Markdown 代码块）：\n"
    '{{"translation": "中文译文", "understanding": {{"what": "这个产品是什么（中文，≤20字）", "use": "干什么用（中文，一句话）", "where": "用在哪里——装在什么设备/什么场景（中文，一句话）", "size": "产品尺寸大小（中文；英寸要换算成厘米，格式如「9英寸（约22.9厘米）」；没有就写未见标注）", "more": "还能用在哪里——合理延伸的其它用途场景（中文，1-2句）", "advice": "给卖家的建议——适合什么人群/市场、标题该突出什么卖点（中文，1-2句）", "alt": "同类替代品/其它叫法（中文，顿号分隔，2-4个）", "intro_zh": "产品介绍中文翻译（逐条一行；无介绍材料给空字符串）", "review_advice": "差评改善清单——基于差评给卖家的具体可落地改进点（中文分号隔开2-5条；无差评给空字符串）"}}, "precise": ["..."], "main": ["..."], "related": ["..."], "similar": ["..."], "kw_zh": {{"英文关键词": "中文", ...}}}}'
)

# 有产品介绍时拼进 {info} 占位符的块；无介绍时传空串
_INFO_BLOCK_TEMPLATE = "\n【产品介绍】（卖家写的，先读懂它再干活）\n{info}\n"

def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# ---------------------- LLM 结果缓存 ----------------------
def _llm_cache_path():
    from .config import config_dir
    return config_dir() / "llm_cache.json"


class _LLMCache:
    """LLM 结果缓存（key = model::标题）：重复标题直接返回上次结果，
    省免费额度且保证同一标题输出稳定。LRU 上限 500 条。"""

    _LIMIT = 500
    _LOCK = threading.Lock()

    def __init__(self):
        self.path = _llm_cache_path()
        self._data: dict = {}
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
        except Exception:
            self._data = {}

    @staticmethod
    def _key(model: str, title: str, info: str = "") -> str:
        # 缓存键带 prompt 版本号：prompt 改进后旧缓存自动失效（否则同一标题
        # 永远命中旧的偷懒译文，新 prompt 永远不生效）。
        # 同标题可能来自不同链接（产品介绍不同），把介绍内容也编进键。
        import hashlib
        info_tag = hashlib.md5(_normalize(info).encode("utf-8")).hexdigest()[:8] if info else "-"
        return f"{model}::pv13::{_normalize(title)}::{info_tag}"

    def get(self, model: str, title: str, info: str = ""):
        k = self._key(model, title, info)
        with self._LOCK:
            hit = self._data.get(k)
        if isinstance(hit, dict) and hit.get("translation") and isinstance(hit.get("kws"), dict):
            return hit
        return None

    def put(self, model: str, title: str, value: dict, info: str = ""):
        k = self._key(model, title, info)
        with self._LOCK:
            if k not in self._data and len(self._data) >= self._LIMIT:
                cut = max(1, self._LIMIT // 10)
                for old in list(self._data.keys())[:cut]:
                    self._data.pop(old, None)
            self._data[k] = value
            try:
                self.path.write_text(
                    json.dumps(self._data, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass


_LLM_CACHE = _LLMCache()


class LLMError(RuntimeError):
    pass


def _log(msg: str):
    """失败路径写 app.log（导入失败/磁盘问题不影响主流程）。"""
    try:
        from .applog import setup_logger
        setup_logger().warning(msg)
    except Exception:
        pass


class LLMClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 25.0,
    ):
        if not api_key:
            raise LLMError("API key 为空")
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        # v2.12.36：流式总时长上限。流式只约束相邻两片间隔（self.timeout），
        # 若模型一片一片慢慢挤，总时长可以拖几分钟而任何超时都不触发
        # （18:09 实测：译文卡 4 分钟无任何报错日志）。60s 内没出完整结果
        # 就按超时处理 → 触发降级/离线兜底。
        self.total_timeout = 60.0

    # ------------------------------------------------------------------
    def translate_and_keywords(
        self, title: str, product_info: str = "", check_cancel=None
    ) -> tuple[str, dict[str, list[str]], dict[str, str], dict]:
        """返回 (中文翻译, {precise, main, related, similar}, kw_zh, understanding)。

        product_info：粘贴链接时抓回来的产品介绍（五点描述/产品描述），
        模型先读懂产品再翻译找词；传空串则只凭标题推理。
        任何失败都抛 LLMError，由调用方决定回退策略。
        """
        title = (title or "").strip()
        if not title:
            raise LLMError("标题为空")
        product_info = (product_info or "").strip()

        # 缓存命中：同一标题（+同一产品介绍）直接返回上次结果（省额度 + 输出稳定）
        cached = _LLM_CACHE.get(self.model, title, product_info)
        if cached:
            return (cached["translation"], cached["kws"],
                    cached.get("kw_zh", {}), cached.get("understanding", {}))

        # 失败重试 1 次（网络抖动 / 偶发 5xx，别一次就落离线兜底）
        last_err: Exception | None = None
        content = ""
        for attempt in (1, 2):
            try:
                content = self._chat(title, product_info=product_info,
                                     check_cancel=check_cancel)
                last_err = None
                break
            except LLMError as e:
                last_err = e
                msg = str(e)
                low = msg.lower()
                # v2.12.32：限流 / 超时 / 模型不可用 → 立即降级备用模型（同 key）。
                # 超时不再傻等第二次主模型尝试（原来 25s×2 白等 50 秒才落兜底）
                if (("容量限流" in msg) or ("timed out" in low)
                        or ("timeout" in low) or ("不存在" in msg)) \
                        and self.model != FALLBACK_MODEL:
                    try:
                        _log(f"{self.model} 触发降级（{msg[:80]}），自动改用 {FALLBACK_MODEL}")
                        content = self._chat(title, model=FALLBACK_MODEL,
                                             product_info=product_info,
                                             check_cancel=check_cancel)
                        last_err = None
                        break
                    except LLMError as e2:
                        last_err = e2
                if attempt == 1:
                    time.sleep(1.0)
        if last_err is not None:
            _log(f"LLM 两次尝试均失败: {last_err}")
            raise last_err

        translation, kws_by_tier, kw_zh, understanding = self._parse(content, title)

        if not translation:
            _log("LLM 未返回有效译文")
            raise LLMError("大模型未返回有效译文")
        total = sum(len(v) for v in kws_by_tier.values())
        if total == 0:
            _log("LLM 未返回有效关键词")
            raise LLMError("大模型未返回有效关键词")

        # 译文完整性自检：标题逗号/斜杠分段数 vs 译文分段数。
        # 弱模型高峰期容易偷懒只译前两段；不合格就带返工提醒重试一次。
        def _segs(s: str) -> int:
            return len([x for x in re.split(r"[,，/／、]", s or "") if x.strip()])

        t_seg, title_seg = _segs(translation), _segs(title)
        if title_seg >= 3 and t_seg < title_seg - 1:
            _log(f"译文疑似不完整（标题 {title_seg} 段 vs 译文 {t_seg} 段），返工重试")
            try:
                content2 = self._chat(title, product_info=product_info, extra_note=(
                    f"\n\n【返工】你上次的译文只有 {t_seg} 段，而标题有 {title_seg} 段。"
                    "重写：译文按标题的逗号/斜杠逐段完整翻译，一段不落，"
                    "再输出完整 JSON（其余字段要求不变）。"))
                tr2, kws2, zh2, u2 = self._parse(content2, title)
                if tr2 and _segs(tr2) >= t_seg:
                    translation, kws_by_tier, kw_zh, understanding = tr2, kws2, zh2, u2
            except LLMError:
                pass  # 返工失败就保留第一次结果，不阻塞主流程

        _LLM_CACHE.put(self.model, title, {
            "translation": translation, "kws": kws_by_tier, "kw_zh": kw_zh,
            "understanding": understanding,
        }, product_info)
        return translation, kws_by_tier, kw_zh, understanding

    # ------------------------------------------------------------------
    def ping(self) -> bool:
        """轻量连通性测试（一次 max_tokens=1 的极小请求），成功 True / 失败 False。

        HTTP 200           → True
        HTTP 429（1305 容量限流）→ True：认证已通过，只是模型忙；
          glm-4.7-flash 高峰期常返 429，把探活判成"连接失败"是误报
        HTTP 401/403       → False（key 无效）
        网络异常 / 超时     → False
        """
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "temperature": 0,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=15)
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                return True   # 容量限流 ≠ 连接失败
            return False
        except Exception:
            return False

    # ------------------------------------------------------------------
    def _chat(self, title: str, model: str | None = None,
              extra_note: str = "", product_info: str = "",
              check_cancel=None) -> str:
        info_block = _INFO_BLOCK_TEMPLATE.format(info=product_info) if product_info else ""
        prompt = _PROMPT_TEMPLATE.format(title=title, info=info_block) + extra_note
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            # v2.12.33：流式输出。慢网络下整体生成可能超过 15~25s，
            # 非流式会在"干等完整响应"时被读超时掐断；流式只要首包回来
            # 就持续有数据，read timeout 只约束相邻两片之间的间隔。
            "stream": True,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_err = ""
        # 429（1305 容量限流）带 1.5s/3s 退避重试 2 次，全部撞墙才抛给上层（触发降级/离线兜底）
        for attempt in range(3):
            # v2.12.36：用户点了取消 → 立即放弃，不再发新请求
            if check_cancel is not None and check_cancel():
                raise LLMError("任务已取消")
            try:
                r = requests.post(url, json=payload, headers=headers,
                                  timeout=self.timeout, stream=True)
            except requests.RequestException as e:
                raise LLMError(f"请求大模型失败: {e}") from e

            if r.status_code != 200:
                err_body = ""
                try:
                    r.close()
                except Exception:
                    pass
                if r.status_code == 429:
                    last_err = f"HTTP 429: {r.text[:120]}" if r.text else "HTTP 429"
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    raise LLMError(f"大模型繁忙（容量限流），已重试 3 次: {last_err}")
                raise LLMError(f"大模型返回 HTTP {r.status_code}: {err_body or r.text[:200]}")

            # 读取 SSE 流：每行 "data: {...}"，拼 delta.content
            parts: list[str] = []
            t_stream = time.monotonic()
            try:
                for raw in r.iter_lines(decode_unicode=True):
                    # v2.12.36：总时长上限 + 取消检查（逐片执行，随片生效）
                    if check_cancel is not None and check_cancel():
                        raise LLMError("任务已取消")
                    if time.monotonic() - t_stream > self.total_timeout:
                        raise LLMError(
                            f"大模型总时长超 {self.total_timeout:.0f}s（timed out）")
                    if not raw:
                        continue
                    line = raw[5:].strip() if raw.startswith("data:") else raw.strip()
                    if not line or line == "[DONE]":
                        if line == "[DONE]":
                            break
                        continue
                    try:
                        chunk = json.loads(line)
                    except ValueError:
                        continue
                    if chunk.get("error"):
                        raise LLMError(f"大模型流式返回错误: {str(chunk['error'])[:150]}")
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        parts.append(str(piece))
            except LLMError:
                raise
            except requests.RequestException as e:
                raise LLMError(f"读取大模型流失败: {e}") from e
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise LLMError(f"解析大模型流失败: {e}") from e
            finally:
                try:
                    r.close()
                except Exception:
                    pass

            content = "".join(parts)
            if content.strip():
                return content
            last_err = "大模型返回空内容"
            if attempt < 2:
                time.sleep(1.0)
        raise LLMError(last_err or "大模型多次尝试均无有效输出")

    # ------------------------------------------------------------------
    def _parse(
        self, content: str, title: str
    ) -> tuple[str, dict[str, list[str]], dict[str, str], dict]:
        """解析模型原始输出为 (translation, {precise, main, related, similar}, kw_zh, understanding)。

        原则（用户明确要求）：**precise/main/related 三档不做任何过滤，AI 出什么就出什么**。
        唯一保留的处理：字符串化 + 去空 + 去重（同一词不重复显示）。
        历史上所有过滤（长度/词数截断、连续原文校验、词性降级、单名词过滤、
        品类白名单、精准档重排）已全部删除——每一次"过滤"都砍过 AI 的好答案。
        understanding 是模型对产品的理解（是什么/干什么用/替代品），直接透传给 UI。
        """
        obj = self._extract_json(content)
        translation = str(obj.get("translation", "") or "").strip()

        kws_by_tier: dict[str, list[str]] = {
            "precise": [],
            "main": [],
            "related": [],
            "similar": [],
        }
        # 全局已见词集：跨档去重（normalized），同一短语只显示一次
        global_seen: set[str] = set()

        for tier in ("precise", "main", "related", "similar"):
            raw_kws = obj.get(tier, [])
            if not isinstance(raw_kws, list):
                continue
            for kw in raw_kws:
                kw = str(kw).strip()
                if not kw:
                    continue
                kw_norm = _normalize(kw)
                if kw_norm in global_seen:
                    continue
                global_seen.add(kw_norm)
                kws_by_tier[tier].append(kw)

        # 关键词中文对照：按归一化键匹配，只保留实际留下的关键词的映射
        kw_zh: dict[str, str] = {}
        raw_zh = obj.get("kw_zh")
        if isinstance(raw_zh, dict):
            zh_by_norm = {_normalize(str(k)): str(v).strip() for k, v in raw_zh.items()}
            for tier_kws in kws_by_tier.values():
                for kw in tier_kws:
                    zh = zh_by_norm.get(_normalize(kw))
                    if zh:
                        kw_zh[kw] = zh

        # 产品理解：{what, use, alt}，容错——模型给字符串或字段缺失都不炸
        understanding: dict = {}
        raw_u = obj.get("understanding")
        if isinstance(raw_u, dict):
            understanding = {
                "what": str(raw_u.get("what", "") or "").strip(),
                "use": str(raw_u.get("use", "") or "").strip(),
                "where": str(raw_u.get("where", "") or "").strip(),
                "size": str(raw_u.get("size", "") or "").strip(),
                "more": str(raw_u.get("more", "") or "").strip(),
                "advice": str(raw_u.get("advice", "") or "").strip(),
                "alt": str(raw_u.get("alt", "") or "").strip(),
                "intro_zh": str(raw_u.get("intro_zh", "") or "").strip(),
                "review_advice": str(raw_u.get("review_advice", "") or "").strip(),
            }
        elif isinstance(raw_u, str) and raw_u.strip():
            understanding = {"what": raw_u.strip(), "use": "", "alt": ""}
        # product_type 兜底（老格式输出）
        if not understanding.get("what"):
            pt = str(obj.get("product_type", "") or "").strip()
            if pt:
                understanding.setdefault("what", pt)

        return translation, kws_by_tier, kw_zh, understanding

    # ------------------------------------------------------------------
    @staticmethod
    def _extract_json(content: str) -> dict:
        """容错地抽取 JSON：优先整体解析，失败则抓 ```json``` 代码块，再失败抓首个 {...}。"""
        text = content.strip()

        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
        if m:
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

        _log(f"无法解析模型输出 JSON（前 300 字）: {text[:300]!r}")
        raise LLMError(f"无法从模型输出解析 JSON: {text[:200]}")
