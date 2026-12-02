"""
智谱 GLM-4-Flash 大模型客户端。

一次请求完成：翻译 + 三档关键词提取。
关键设计（链式思考 CoT）：先让模型输出「商品本质 product_type」，
再据此决定关键词，从而区分「商品本身」与「它适配的主产品/品类大词」。

三档关键词：
- precise 精准词：直接定位【这个商品本身】的核心身份词（绝不含适配主产品/品类词）
- main    主宽词：品类 / 材质 / 适配主产品（同类品一片）
- related 相关词：标题中其余有效搜索词（数量/型号/特征/适配范围）

硬约束（用户反复强调）：
- 关键词是"看懂商品后在标题中提取的身份词"，不是删减凑碎片。
- 允许合并标题中不连续的概念（Shutter + End Caps -> Shutter End Cap），
  但每个单词都必须来自标题原文，严禁同义词替换或臆造。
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
DEFAULT_MODEL = "glm-4.7-flash"
# 4.7-Flash 高峰期常返 HTTP 429/1305（容量限流）。同 key 的老 4-Flash
# 永久免费且基本不限流，作为自动降级备胎（精准度略低，但好过离线词典）。
FALLBACK_MODEL = "glm-4-flash-250414"

_SYSTEM = (
    "你是亚马逊跨境电商选品专家，精通英文产品标题的中文翻译与三档精准关键词提炼。"
)

_PROMPT_TEMPLATE = (
    "你是亚马逊跨境电商选品专家，给卖家做两件事：把英文标题翻成中文 + 提炼买家搜索词。\n\n"

    "【铁律 —— 关键词必须是标题里连续出现的原文】\n"
    "  每个关键词都必须是**标题字符串中紧挨着连在一起的一串词**，原样照抄。\n"
    "  不许加词、不许删词、不许换词、不许调顺序、不许把隔开的词拼到一起。\n\n"
    "  以标题「...for Hunter Douglas, 4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar...」为例：\n"
    "    ✅ Vinyl Repair Kit                 —— 标题里就是连着的，照抄\n"
    "    ✅ Breezeway Slider Bar             —— 标题里就是连着的，照抄\n"
    "    ❌ Vinyl Shutter Repair Kit         —— 错！Shutter 不在这一串里，是你自己加的\n"
    "    ❌ Breezeway Slider Bar Connectors  —— 错！Connectors 不在这一串里，是你自己加的\n"
    "  再以标题「Shutter Tilt Bar End Caps」为例：\n"
    "    ✅ Tilt Bar End Caps                —— 连着的\n"
    "    ❌ Shutter End Cap                  —— 错！Shutter 和 End Caps 中间隔着 Tilt Bar，不许跳着拼\n\n"

    "【第一步：完整翻译（最高优先级，绝不能丢字段）】\n"
    "  把英文标题完整翻译成中文，**每个字段都要翻译**：\n"
    "    - 尺寸/规格（1.27in / 5-6 QT / 12 Pack）→ 必须翻译成中文（英寸/夸脱/件装）\n"
    "    - 型号/编号（602-9111 / 07 Series / IPX7）→ 翻译或保留\n"
    "    - 颜色/材质/工艺（Black / Stainless Steel / Vinyl）→ 必须翻译\n"
    "    - 场景/特征（Hot Tub / Spa / Kitchen / Pool）→ 必须翻译\n"
    "    - 品牌（Waterway / Hunter Douglas / Fluval）→ **翻译成中文**（音译或公认中文名，如 Hunter Douglas → 亨特道格拉斯）\n"
    "  顺序：尽量保持原标题的字段顺序，不要重新组织。\n\n"

    "【第二步：看懂产品】\n"
    "  先想清楚：这个商品到底是什么？是成品，还是某个成品的配件/耗材/替换件？\n"
    "  标题里常同时出现『商品本身』和『它适配的主产品』，必须分清。\n\n"

    "【第三步：三档关键词（每一条都必须是标题里连续出现的原文）】\n"
    "  - precise 精准词：定位【这个商品本身】的**核心搜索词**——买家会往搜索框里\n"
    "    敲的那种短词。**2-4 条，每条 1-4 个单词，越短越准越好**。\n"
    "    取法：找到标题里点名商品本体的那段，剥掉品牌、数量词、动词、\n"
    "    修饰语、颜色、材质和适配对象，只留核心名词短语。例如\n"
    "    \"Crl Silicone Spatula Finishing Tool\" → \"Spatula\"（剥掉材质 Silicone\n"
    "    和修饰 Finishing Tool 后只剩核心名词）；\n"
    "    \"Hot Tub Drain Valves Cap\" → \"Drain Valves Cap\"。\n"
    "    仍必须是标题里**连续出现**的原文（可以是某一段的子串），\n"
    "    但禁止整段照抄——超过 4 个词的长片段一律放 main。\n"
    "    **以下五类一律不许放进精准档**，请放到 main 或 related：\n"
    "      a) 数量词起头：4 Pack / 12 Pack / 5 Piece ...\n"
    "      b) 动词起头：Fits ... / Secures ... / Replace ... / Compatible with ... / For ...\n"
    "      c) 纯品牌名：Hunter Douglas / Eclipse / Waterway / Fluval ...\n"
    "      d) 含颜色词：Black / White / Blue / Red / Gray / Silver / Clear / Beige ...\n"
    "      e) 含材质词：Silicone / Vinyl / Stainless Steel / Plastic / Rubber /\n"
    "         Aluminum / Brass / Nylon ...\n"
    "  - main 主宽词：标题里它适配的主产品 / 品类 / 材质 / 颜色的连续片段，\n"
    "    以及被精准档剥出来的长片段。**上面 a-e 里的品牌、材质、颜色片段放这里**。2-4 条。\n"
    "  - related 相关词：标题里其余买家会搜的连续片段（型号/数量/特征/适配范围）。\n"
    "    2-4 条。上面的数量词（4 Pack）和动词片段（Fits ...）放这里。\n\n"

    "【硬约束 — 必须遵守】\n"
    "  1. 翻译：每个字段都要翻译出来（尺寸/型号/颜色/品牌），不能丢。\n"
    "  2. **每一条关键词都必须是标题里的连续原文**——这是最高优先级，违反即作废。\n"
    "  3. 精准档 = 商品本体对应的连续片段，不放适配主产品的品牌，也不放颜色和材质词。\n"
    "  4. 精准档不能为空——每条标题一定至少有 1 段能定位这个品的原文。\n"
    "  5. 三档不重复、不臆造、不跨词拼接。\n"
    "  6. **kw_zh 字段**：给三档每一条关键词配中文翻译，键=关键词英文原文，值=简短中文\n"
    "    （2-10 字，电商叫法）。品牌翻中文（如 \"Hunter Douglas\": \"亨特道格拉斯百叶窗\"），型号保留英文。\n"
    "    必须覆盖三档所有关键词，一个都不能漏。\n"
    "  7. **译文分段完整性**：标题按逗号/斜杠分成几段，译文就必须有几段——\n"
    "    每段都要翻，不许合并、不许省略、不许只译开头几段。\n\n"

    "【示例1】百叶窗端盖（注意：Vinyl Repair Kit 照抄，绝不写成 Vinyl Shutter Repair Kit）\n"
    "标题：Plantation Shutter Tilt Bar End Caps for Hunter Douglas, 4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar, Secures Control Rods, Connector Replacement, Durable Plastic, DIY Hardware Set\n"
    '输出：{{"translation":"亨特道格拉斯百叶窗倾斜杆端盖，4个装乙烯基维修套件，适配Breezeway滑动杆，固定控制杆，连接件替换，耐用塑料，DIY五金套装","product_type":"百叶窗倾斜杆端盖（配件）","precise":["Tilt Bar End Caps","Shutter Tilt Bar"],"main":["Plantation Shutter Tilt Bar End Caps","Vinyl Repair Kit","Breezeway Slider Bar","Hunter Douglas"],"related":["Connector Replacement","Secures Control Rods","4 Pack"],"kw_zh":{{"Tilt Bar End Caps":"倾斜杆端盖","Shutter Tilt Bar":"百叶窗倾斜杆","Plantation Shutter Tilt Bar End Caps":"百叶窗倾斜杆端盖","Vinyl Repair Kit":"乙烯基维修套件","Breezeway Slider Bar":"滑动杆","Hunter Douglas":"亨特道格拉斯百叶窗","Connector Replacement":"连接件替换","Secures Control Rods":"固定控制杆","4 Pack":"4件装"}}}}\n\n\n'

    "【示例2】过滤器喷嘴（商品是喷嘴，Fluval 是适配主产品品牌）\n"
    "标题：Replacement Output Nozzle for Fluval 07 Series External Aquarium Canister Filters Assembly for Fluval 107/207/307/407 Replacement Parts\n"
    '输出：{{"translation":"富华07系列外置水族箱滤桶替换出水喷嘴组件，适用于富华107/207/307/407替换部件","product_type":"过滤器替换喷嘴（配件）","precise":["Output Nozzle"],"main":["Replacement Output Nozzle","External Aquarium Canister Filters","Fluval 07 Series"],"related":["Replacement Parts","Fluval 107/207/307/407"],"kw_zh":{{"Output Nozzle":"出水喷嘴","Replacement Output Nozzle":"替换出水喷嘴","External Aquarium Canister Filters":"外置水族箱滤桶","Fluval 07 Series":"富华07系列","Replacement Parts":"替换配件","Fluval 107/207/307/407":"适用富华107/207/307/407"}}}}\n\n\n'

    "【示例3】百叶窗连接件\n"
    "标题：Shutter Clips for Vinyl Shutter Repair Parts Connectors-Cufflinks,12 Pack Shutter Rear Tilt Bar Connectors Replacement for Blinds Hunter Douglas/Eclipse, Window Shutter Repair Kit(1558 Rear Connector)\n"
    '输出：{{"translation":"百叶窗夹子，用于乙烯基百叶窗维修配件连接件-袖扣式，12件装百叶窗后倾斜杆连接件，替换亨特道格拉斯/伊克利普斯百叶窗，窗户百叶窗维修套件（1558后连接件）","product_type":"百叶窗后倾斜杆连接件（配件）","precise":["Tilt Bar Connectors","Shutter Clips"],"main":["Shutter Rear Tilt Bar Connectors","Vinyl Shutter Repair Parts","Window Shutter Repair Kit","Hunter Douglas/Eclipse"],"related":["12 Pack","1558 Rear Connector"],"kw_zh":{{"Tilt Bar Connectors":"倾斜杆连接件","Shutter Clips":"百叶窗夹子","Shutter Rear Tilt Bar Connectors":"百叶窗后倾斜杆连接件","Vinyl Shutter Repair Parts":"乙烯基百叶窗维修配件","Window Shutter Repair Kit":"百叶窗维修套件","Hunter Douglas/Eclipse":"亨特道格拉斯/伊克利普斯百叶窗","12 Pack":"12件装","1558 Rear Connector":"1558后连接件"}}}}\n\n\n'

    "【示例4】热水浴缸排水阀盖（商品是阀盖，Waterway 是适配主产品）\n"
    "标题：1.27in Hot Tub Drain Valves Cap Only fit for Waterway Pool and Spa Filters 602-9111 Black Drain Fill Valve Replace Waterway Drain Valve Replacement Parts\n"
    '输出：{{"translation":"1.27英寸热水浴缸排水阀盖，仅适用于沃特威泳池和水疗过滤器602-9111，黑色排水填充阀，更换沃特威排水阀配件","product_type":"热水浴缸排水阀盖（配件）","precise":["Drain Valves Cap"],"main":["Hot Tub Drain Valves Cap","Waterway Pool and Spa Filters","Waterway Drain Valve"],"related":["Drain Fill Valve","Replacement Parts","602-9111"],"kw_zh":{{"Drain Valves Cap":"排水阀盖","Hot Tub Drain Valves Cap":"热水浴缸排水阀盖","Waterway Pool and Spa Filters":"沃特威泳池水疗过滤器","Waterway Drain Valve":"沃特威排水阀","Drain Fill Valve":"排水填充阀","Replacement Parts":"替换配件","602-9111":"型号 602-9111"}}}}\n\n\n'

    "现在处理这条标题：\n\n"
    "{title}\n\n"
    "严格只输出一个 JSON（不要任何其它文字、不要 Markdown 代码块）：\n"
    '{{"translation": "中文译文", "product_type": "商品本质（一句话）", "precise": ["..."], "main": ["..."], "related": ["..."], "kw_zh": {{"英文关键词": "中文", ...}}}}'
)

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
    def _key(model: str, title: str) -> str:
        # 缓存键带 prompt 版本号：prompt 改进后旧缓存自动失效（否则同一标题
        # 永远命中旧的偷懒译文，新 prompt 永远不生效）
        return f"{model}::pv5::{_normalize(title)}"

    def get(self, model: str, title: str):
        k = self._key(model, title)
        with self._LOCK:
            hit = self._data.get(k)
        if isinstance(hit, dict) and hit.get("translation") and isinstance(hit.get("kws"), dict):
            return hit
        return None

    def put(self, model: str, title: str, value: dict):
        k = self._key(model, title)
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

    # ------------------------------------------------------------------
    def translate_and_keywords(self, title: str) -> tuple[str, dict[str, list[str]], dict[str, str]]:
        """返回 (中文翻译, {precise, main, related}, kw_zh 关键词中文对照)。

        任何失败都抛 LLMError，由调用方决定回退策略。
        """
        title = (title or "").strip()
        if not title:
            raise LLMError("标题为空")

        # 缓存命中：同一标题直接返回上次结果（省额度 + 输出稳定）
        cached = _LLM_CACHE.get(self.model, title)
        if cached:
            return cached["translation"], cached["kws"], cached.get("kw_zh", {})

        # 失败重试 1 次（网络抖动 / 偶发 5xx，别一次就落离线兜底）
        last_err: Exception | None = None
        content = ""
        for attempt in (1, 2):
            try:
                content = self._chat(title)
                last_err = None
                break
            except LLMError as e:
                last_err = e
                # 4.7-Flash 容量限流 → 自动降级到老 4-Flash（同 key，不限流）
                if "容量限流" in str(e) and self.model != FALLBACK_MODEL:
                    try:
                        _log(f"{self.model} 容量限流，自动降级到 {FALLBACK_MODEL}")
                        content = self._chat(title, model=FALLBACK_MODEL)
                        last_err = None
                        break
                    except LLMError as e2:
                        last_err = e2
                if attempt == 1:
                    time.sleep(1.0)
        if last_err is not None:
            _log(f"LLM 两次尝试均失败: {last_err}")
            raise last_err

        translation, kws_by_tier, kw_zh = self._parse(content, title)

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
                content2 = self._chat(title, extra_note=(
                    f"\n\n【返工】你上次的译文只有 {t_seg} 段，而标题有 {title_seg} 段。"
                    "重写：译文按标题的逗号/斜杠逐段完整翻译，一段不落，"
                    "再输出完整 JSON（其余字段要求不变）。"))
                tr2, kws2, zh2 = self._parse(content2, title)
                if tr2 and _segs(tr2) >= t_seg:
                    translation, kws_by_tier, kw_zh = tr2, kws2, zh2
            except LLMError:
                pass  # 返工失败就保留第一次结果，不阻塞主流程

        _LLM_CACHE.put(self.model, title, {
            "translation": translation, "kws": kws_by_tier, "kw_zh": kw_zh,
        })
        return translation, kws_by_tier, kw_zh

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
              extra_note: str = "") -> str:
        prompt = _PROMPT_TEMPLATE.format(title=title) + extra_note
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_err = ""
        # glm-4.7-flash 高峰期会间歇性返回 429（1305 容量限流）：
        # 带 1.5s/3s 退避重试 2 次，全部撞墙才把错误抛给上层（触发离线兜底）
        for attempt in range(3):
            try:
                r = requests.post(url, json=payload, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                raise LLMError(f"请求大模型失败: {e}") from e

            if r.status_code == 200:
                break
            if r.status_code == 429:
                last_err = f"HTTP 429: {r.text[:120]}"
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMError(f"大模型繁忙（容量限流），已重试 3 次: {last_err}")
            raise LLMError(f"大模型返回 HTTP {r.status_code}: {r.text[:200]}")

        try:
            data = r.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"解析大模型响应失败: {e}") from e

        if not content or not str(content).strip():
            raise LLMError("大模型返回空内容")
        return str(content)

    # ------------------------------------------------------------------
    def _parse(
        self, content: str, title: str
    ) -> tuple[str, dict[str, list[str]], dict[str, str]]:
        """解析模型原始输出为 (translation, {precise, main, related}, kw_zh)。

        原则（用户明确要求）：**不做任何过滤，AI 出什么就出什么**。
        唯一保留的处理：字符串化 + 去空 + 去重（同一词不重复显示）。
        历史上所有过滤（长度/词数截断、连续原文校验、词性降级、单名词过滤、
        品类白名单、精准档重排）已全部删除——每一次"过滤"都砍过 AI 的好答案。
        """
        obj = self._extract_json(content)
        translation = str(obj.get("translation", "") or "").strip()

        kws_by_tier: dict[str, list[str]] = {
            "precise": [],
            "main": [],
            "related": [],
        }
        # 全局已见词集：跨档去重（normalized），同一短语只显示一次
        global_seen: set[str] = set()

        for tier in ("precise", "main", "related"):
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

        return translation, kws_by_tier, kw_zh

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
