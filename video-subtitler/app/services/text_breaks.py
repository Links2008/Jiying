"""中英文智能断句、语义折行与防误断规则引擎（单一真相源）。

统一服务于：
1. 语音识别词级断句（speech_text.py）
2. SRT 字幕折行与双语跨时间窗切分（subtitler.py）
3. ASS 样式字幕排版与防丑陋两排（ass_composer.py）
"""
from __future__ import annotations

import re

# 句末强停顿与句中分句标点
SENTENCE_END_CHARS = "。！？!?；;."
CLAUSE_END_CHARS = "，,、：:…"
CLOSING_WRAP_CHARS = '"\'”’」』）)]}》〉'
OPENING_WRAP_CHARS = '“‘「『（([{《〈'

# 常见英文缩写（末尾点不视为句末）
_ABBREVIATIONS = frozenset({
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.",
    "st.", "mt.", "no.", "fig.", "eq.", "vs.", "etc.",
    "e.g.", "i.e.", "al.", "inc.", "ltd.", "corp.", "co.",
    "jan.", "feb.", "mar.", "apr.", "jun.", "jul.", "aug.",
    "sep.", "sept.", "oct.", "nov.", "dec.",
    "a.m.", "p.m.", "ph.d.", "u.s.", "u.k.", "u.n.",
})
_INITIALISM_RE = re.compile(r"(?:[a-z]\.)+", re.I)

# 全角显示宽度匹配（与原 _FULLW 码点区间 100% 等价）
FULLWIDTH_RE = re.compile(
    r"[\u1100-\u115f\u2e80-\ua4cf\ua960-\ua97f\uac00-\ud7ff"
    r"\uf900-\ufaff\ufe10-\ufe19\ufe30-\ufe6f\uff01-\uff60\uffe0-\uffe6]"
)

# ---- 英文语法黏着与意群规则 ----
# 严禁悬空在行尾/段尾的英文词（冠词、介词、连词、从句引导词、助动词、否定词、程度副词）
EN_NO_END = frozenset({
    # 冠词与限定词
    "a", "an", "the", "this", "that", "these", "those",
    "my", "your", "our", "their", "its", "his", "her",
    "some", "any", "no", "every", "each", "either", "neither",
    "both", "all", "such", "another", "other",
    # 介词
    "to", "of", "for", "with", "by", "from", "into", "onto",
    "in", "at", "on", "as", "about", "above", "across", "after",
    "against", "along", "among", "around", "before", "behind",
    "below", "beneath", "beside", "between", "beyond", "during",
    "except", "inside", "near", "off", "outside", "over", "per",
    "through", "throughout", "toward", "towards", "under", "underneath",
    "until", "unto", "upon", "via", "within", "without",
    # 连词与从句引导词（应在它们之前断，严禁在它们之后断）
    "and", "or", "but", "nor", "yet", "so", "because", "although",
    "though", "while", "whereas", "unless", "whether", "if",
    "when", "whenever", "where", "wherever", "since", "than", "once",
    "how", "why", "who", "whom", "whose", "which", "what",
    # 助动词、系动词、情态动词、否定词
    "is", "am", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did",
    "will", "would", "can", "could", "may", "might", "must", "shall", "should",
    "not", "don't", "doesn't", "didn't", "won't", "can't", "wouldn't",
    "shouldn't", "couldn't", "isn't", "aren't", "wasn't", "weren't",
    "haven't", "hasn't", "hadn't",
    # 程度副词
    "very", "really", "quite", "too", "pretty", "almost", "nearly",
    "just", "only", "even", "still", "also", "more", "most", "less", "least",
})

# 严禁孤立在段首/行首的英文词/单位（紧跟前词或数字）
EN_NO_START_AFTER_NUM = frozenset({
    "%", "percent", "million", "billion", "thousand", "hundred",
    "dollars", "dollar", "euros", "yuan", "pounds",
    "km", "cm", "mm", "kg", "mg", "ms", "gb", "mb", "tb", "hz", "fps",
    "seconds", "second", "minutes", "minute", "hours", "hour", "days", "day", "years", "year",
})

# 优良的英文从句/短语起始词（在它们之前断句最自然）
EN_CLAUSE_STARTERS = frozenset({
    "but", "because", "although", "though", "however", "while", "whereas",
    "unless", "whether", "when", "whenever", "where", "wherever", "since",
    "so", "then", "therefore", "otherwise", "instead", "meanwhile",
    "which", "who", "whom", "whose", "that", "from", "with", "without",
    "before", "after", "during", "until", "through", "between", "about",
    "especially", "including", "and", "or",
})

# ---- 中文语法黏着与意群规则 ----
# 严禁跑到行首/段首的中文单字助词、方位词、量词与常见尾缀
ZH_NO_START_CHARS = frozenset(
    "的地得了着过吗呢吧啊呀哇嘛哦哈啦咯呗们儿个种次件条位名里中上下内外前后间时等"
)
# 严禁出现在行尾/段尾的中文单字介词、连词、否定副词、指示代词、前缀词
ZH_NO_END_CHARS = frozenset(
    "的地得和与跟及或把被给在向从比对为让叫使将由按靠凭经沿顺朝往"
    "不没别非很太更最越都也就才再还仍刚已又挺真超蛮仅只却便并"
    "这那每各某其该本一"
)
# 严禁在末尾断开的中文双字/多字黏着前词
ZH_NO_END_WORDS = frozenset({
    "关于", "对于", "为了", "通过", "经过", "根据", "由于", "因为",
    "虽然", "尽管", "如果", "假如", "要是", "只要", "只有", "除非",
    "无论", "不管", "不仅", "不但", "而且", "并且", "但是", "不过",
    "可是", "然而", "所以", "因此", "于是", "然后", "同时", "另外",
    "已经", "正在", "一直", "总是", "没有", "不能", "不要", "不会",
    "可以", "可能", "应该", "必须", "需要", "非常", "十分", "特别",
    "比较", "更加", "这个", "那个", "这些", "那些", "一个", "一些",
    "一种", "任何", "所有", "整个", "怎么", "什么", "为什么", "如何",
    "其实", "实际上", "基本上", "主要是", "特别是", "尤其是",
})
# 严禁落在段首的中文双字尾缀/虚词
ZH_NO_START_WORDS = frozenset({
    "而已", "时候", "的话", "以后", "以前", "之后", "之前", "以来",
    "之上", "之下", "之中", "之间", "以内", "以外", "方面", "等等",
    "一样", "一般", "左右", "上下", "前后", "里面", "外面", "上面", "下面",
})
# 优良的中文分句/从句前导词（在它们之前断句非常自然）
ZH_CLAUSE_STARTERS = (
    "换句话说", "也就是说", "除此之外", "与此同时",
    "但是", "不过", "可是", "然而", "所以", "因此", "于是",
    "然后", "接着", "同时", "另外", "此外", "而且", "并且",
    "况且", "甚至", "如果", "假如", "要是", "虽然", "尽管",
    "即使", "既然", "因为", "由于", "只要", "只有", "除非",
    "无论", "不管", "否则", "不然", "事实上", "实际上",
    "比如说", "例如", "尤其是", "特别是", "主要是", "基本上",
)
# 优良的中文意群收尾词（在它们之后断句自然，前提是后续非助词/标点）
ZH_PHRASE_ENDINGS = (
    "的时候", "以后", "以前", "之后", "之前", "以来", "的话", "为止",
    "一下", "一遍", "起来", "下去", "出来", "进来", "回去", "过去",
)
# 常见中文量词/单位（紧跟数字后严禁与数字拆分）
ZH_UNITS_AFTER_NUM = frozenset(
    "个只条张件本名位次遍回趟场顿家座栋辆架艘台部块片颗粒滴杯瓶碗盘份双对套组批代级层段句行字词"
    "秒分时天日周月年岁米厘毫千公克斤两吨升度元角分万亿倍成%"
)

# 严禁拆散的英文高频双词固定搭配
EN_NO_SPLIT_PAIRS = frozenset({
    ("going", "to"), ("want", "to"), ("wants", "to"), ("wanted", "to"),
    ("need", "to"), ("needs", "to"), ("needed", "to"), ("try", "to"),
    ("trying", "to"), ("tried", "to"), ("have", "to"), ("has", "to"),
    ("had", "to"), ("used", "to"), ("able", "to"), ("ought", "to"),
    ("supposed", "to"), ("likely", "to"), ("ready", "to"), ("about", "to"),
    ("a", "lot"), ("lot", "of"), ("lots", "of"), ("kind", "of"), ("sort", "of"),
    ("out", "of"), ("up", "to"), ("due", "to"), ("because", "of"),
    ("instead", "of"), ("as", "well"), ("such", "as"), ("in", "order"),
    ("order", "to"), ("even", "though"), ("even", "if"), ("so", "that"),
    ("as", "if"), ("at", "least"), ("at", "most"), ("of", "course"),
    ("for", "example"), ("for", "instance"), ("no", "longer"), ("not", "only"),
})

# 严禁腰斩的中文高频双字词（O(1) 查表，无外置大词典依赖即可拦截绝大多数纯文本腰斩）
ZH_NO_SPLIT_BIGRAMS = frozenset(
    {w for w in (ZH_NO_END_WORDS | ZH_NO_START_WORDS) if len(w) == 2}
    | {w for w in ZH_CLAUSE_STARTERS if len(w) == 2}
    | {w for w in ZH_PHRASE_ENDINGS if len(w) == 2}
    | {
        "我们", "你们", "他们", "她们", "它们", "大家", "自己", "彼此", "别人",
        "什么", "怎么", "怎样", "哪里", "这里", "那里", "现在", "今天", "昨天",
        "明天", "今年", "去年", "明年", "时间", "问题", "方法", "方式", "系统",
        "功能", "版本", "字幕", "视频", "音频", "模型", "数据", "性能", "结果",
        "效果", "体验", "情况", "过程", "原因", "内容", "信息", "技术", "方案",
        "设计", "开发", "测试", "使用", "进行", "实现", "完成", "解决", "提升",
        "优化", "支持", "提供", "包括", "希望", "觉得", "认为", "知道", "发现",
        "看到", "听到", "开始", "继续", "结束", "重要", "主要", "完全", "直接",
        "真正", "简单", "复杂", "清楚", "明显", "自然", "中文", "英文", "双语",
        "单行", "画面", "用户", "代码", "核心", "关键", "部分", "整体", "细节",
        "边界", "条件", "逻辑", "结构", "原则", "标准", "能力", "工具", "产品",
        "项目", "工程", "架构", "模块", "服务", "接口", "网络", "人工", "智能",
        "机器", "学习", "深度", "神经", "算法", "训练", "推理", "语言", "处理",
        "识别", "翻译", "渲染", "导出", "保存", "下载", "更新", "升级", "修复",
        "注意", "避免", "保持", "保证", "确保", "考虑", "检查", "验证", "分析",
    }
)

# 轻度避尾中文高黏着动词（如 "是/有/会/能/要/想"，尽量不悬空在行尾）
ZH_SOFT_NO_END_CHARS = frozenset("是有会能要想")

# 兼容导出给 speech_text 的单 token 黏着集合
ATTACHED_LEFT = frozenset(ZH_NO_START_CHARS | ZH_NO_START_WORDS)
ATTACHED_RIGHT = frozenset(EN_NO_END | ZH_NO_END_CHARS | ZH_NO_END_WORDS)
CLAUSE_START_RE = re.compile(
    r"^(?:" + "|".join(re.escape(w) for w in ZH_CLAUSE_STARTERS) + r"|"
    r"(?:" + "|".join(sorted(EN_CLAUSE_STARTERS, key=len, reverse=True)) + r")\b)",
    re.I,
)

# 标点禁则：严禁出现在行首的避头标点、严禁出现在行尾的避尾标点
NO_LINE_START_PUNCT = frozenset("。，、；：！？…—）】」』”’》〉.,;:!?)]}%‰")
NO_LINE_END_PUNCT = frozenset("（【「『“‘《〈([{￥$€£")

_PAIR_OPEN_TO_CLOSE = {"（": "）", "【": "】", "「": "」", "『": "』", "“": "”", "‘": "’", "《": "》", "(": ")", "[": "]"}
_PAIR_CLOSE = frozenset(_PAIR_OPEN_TO_CLOSE.values())


def is_fullwidth(ch: str) -> bool:
    """判断单个字符是否为全角/东亚宽字符（显示宽度 2）。"""
    code = ord(ch)
    if code < 0x1100:
        return False
    return (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xA960 <= code <= 0xA97F
        or 0xAC00 <= code <= 0xD7FF
        or 0xF900 <= code <= 0xFAFF
        or 0xFE10 <= code <= 0xFE19
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF01 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
    )


def disp_width(text: str) -> int:
    """显示宽度：全角字符算 2、其余算 1（ASCII 快路径 + C 引擎批量计数）。"""
    if not text:
        return 0
    if text.isascii():
        return len(text)
    return len(text) + len(FULLWIDTH_RE.findall(text))


def width_prefix(text: str) -> list[int]:
    """O(N) 构造字符显示宽度前缀和，供折行与切分 O(1) 查询任意区间宽度。"""
    n = len(text)
    if text.isascii():
        return list(range(n + 1))
    prefix = [0] * (n + 1)
    acc = 0
    for idx, ch in enumerate(text):
        acc += 2 if is_fullwidth(ch) else 1
        prefix[idx + 1] = acc
    return prefix


def _ends_with_abbrev_or_ordinal(text: str) -> bool:
    """判断末尾是否为英文称谓/缩写（Dr./Mr./No./Fig.）或纯数字序号（1.），其后严禁断句。"""
    stripped = (text or "").rstrip().rstrip(CLOSING_WRAP_CHARS)
    if not stripped.endswith(".") or stripped.endswith("..."):
        return False
    last = stripped.split()[-1].lower().lstrip(OPENING_WRAP_CHARS + "\"'")
    if last in _ABBREVIATIONS or _INITIALISM_RE.fullmatch(last):
        return True
    return len(last) >= 2 and last[:-1].isdigit()


def is_sentence_finished(text: str) -> bool:
    """句末引号不妨碍断句；小数、版本号、常见称谓和字母缩写不作为句末。"""
    stripped = (text or "").rstrip().rstrip(CLOSING_WRAP_CHARS)
    if not stripped:
        return False
    if stripped.endswith(("。", "！", "？", "!", "?", "；", ";")):
        return True
    if not stripped.endswith("."):
        return False
    # 省略号 ... 视为完整句停顿；但单个小数点/版本号（如 3.14 / v2.0）或已知缩写不断句。
    if stripped.endswith("..."):
        return True
    return not _ends_with_abbrev_or_ordinal(stripped)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "_'-")


def _bracket_depths(text: str) -> list[int]:
    """计算字符串每个边界下标 i 处所处的成对括号/书名号/引号嵌套深度。"""
    n = len(text)
    depths = [0] * (n + 1)
    stack: list[str] = []
    ascii_quote_open = False
    for idx, ch in enumerate(text):
        if ch in _PAIR_OPEN_TO_CLOSE:
            stack.append(_PAIR_OPEN_TO_CLOSE[ch])
        elif ch in _PAIR_CLOSE:
            if stack and stack[-1] == ch:
                stack.pop()
        elif ch == '"':
            ascii_quote_open = not ascii_quote_open
        depths[idx + 1] = len(stack) + (1 if ascii_quote_open else 0)
    return depths


def _extract_left_en_word(text: str, cut: int) -> str:
    """提取切点左侧紧邻的英文单词（去除末尾标点，小写）。"""
    end = cut
    while end > 0 and text[end - 1].isspace():
        end -= 1
    while end > 0 and text[end - 1] in CLOSING_WRAP_CHARS + ",;:!?。，；：！？":
        end -= 1
    start = end
    while start > 0 and _is_ascii_word(text[start - 1]):
        start -= 1
    return text[start:end].lower()


def _extract_right_en_word(text: str, cut: int) -> str:
    """提取切点右侧紧邻的英文单词（去除前导开引号，小写）。"""
    n = len(text)
    start = cut
    while start < n and text[start].isspace():
        start += 1
    while start < n and text[start] in OPENING_WRAP_CHARS + "\"'":
        start += 1
    end = start
    while end < n and _is_ascii_word(text[end]):
        end += 1
    return text[start:end].lower()


def is_bad_speech_pause_cut(left_text: str, right_text: str, left_token: str, right_token: str) -> bool:
    """判断中等停顿（如 0.55~0.85s）处是否属于明显未完结的黏着词/半句，不应强行断开。"""
    left_s = left_text.rstrip()
    right_s = right_text.lstrip()
    if not left_s or not right_s:
        return False
    if is_sentence_finished(left_s) or left_s[-1] in CLAUSE_END_CHARS:
        return False
    lt = left_token.strip().strip(CLOSING_WRAP_CHARS + OPENING_WRAP_CHARS).casefold()
    rt = right_token.strip().strip(CLOSING_WRAP_CHARS + OPENING_WRAP_CHARS).casefold()
    if _ends_with_abbrev_or_ordinal(left_s):
        return True
    if lt in EN_NO_END or lt in ZH_NO_END_WORDS or (lt, rt) in EN_NO_SPLIT_PAIRS:
        return True
    if rt in ZH_NO_START_WORDS or (len(rt) == 1 and rt in ZH_NO_START_CHARS):
        return True
    if left_s[-1] in ZH_NO_END_CHARS or left_s[-1] in ZH_SOFT_NO_END_CHARS or left_s[-1] in NO_LINE_END_PUNCT:
        return True
    if right_s[0] in ZH_NO_START_CHARS or right_s[0] in NO_LINE_START_PUNCT:
        return True
    if any(left_s.endswith(w) for w in ZH_NO_END_WORDS):
        return True
    if any(right_s.startswith(w) for w in ZH_NO_START_WORDS):
        return True
    return False


def score_speech_boundary(
    left_text: str,
    right_text: str,
    left_token: str,
    right_token: str,
    gap: float,
    *,
    in_brackets: bool = False,
) -> float:
    """对 ASR 词边界进行连续语义打分，分数越高越适合作为断句点。"""
    left_s = left_text.rstrip()
    right_s = right_text.lstrip()
    if not left_s or not right_s:
        return -100.0
    score = 0.0
    # 1. 显式标点与停顿
    if is_sentence_finished(left_s):
        score += 12.0
    elif left_s[-1] in CLAUSE_END_CHARS:
        score += 7.5
    elif left_s[-1] in "）)】」』》”’":
        score += 3.5

    if gap >= 0.45:
        score += 6.5
    elif gap >= 0.30:
        score += 4.0
    elif gap >= 0.18:
        score += 2.0

    # 2. 从句/意群边界加分
    if CLAUSE_START_RE.match(right_s):
        score += 3.5
    if any(left_s.endswith(end) for end in ZH_PHRASE_ENDINGS):
        score += 2.5

    # 3. 严禁断点重罚（避免在黏着词、固定搭配、缩写、括号内、数字+单位处劈开）
    lt = left_token.strip().strip(CLOSING_WRAP_CHARS + OPENING_WRAP_CHARS).casefold()
    rt = right_token.strip().strip(CLOSING_WRAP_CHARS + OPENING_WRAP_CHARS).casefold()
    if _ends_with_abbrev_or_ordinal(left_s):
        score -= 10.0
    if (lt, rt) in EN_NO_SPLIT_PAIRS:
        score -= 7.5
    if lt in EN_NO_END or lt in ZH_NO_END_WORDS or any(left_s.endswith(w) for w in ZH_NO_END_WORDS):
        score -= 7.0
    elif left_s[-1] in ZH_NO_END_CHARS:
        score -= 5.5
    elif left_s[-1] in ZH_SOFT_NO_END_CHARS:
        score -= 3.5
    if rt in ZH_NO_START_WORDS or any(right_s.startswith(w) for w in ZH_NO_START_WORDS):
        score -= 7.0
    elif right_s[0] in ZH_NO_START_CHARS:
        score -= 6.0

    if left_s[-1] in NO_LINE_END_PUNCT or right_s[0] in NO_LINE_START_PUNCT:
        score -= 12.0
    if left_s[-1].isdigit() and (right_s[0] in ZH_UNITS_AFTER_NUM or rt in EN_NO_START_AFTER_NUM):
        score -= 8.0
    if in_brackets and left_s[-1] not in CLAUSE_END_CHARS and not is_sentence_finished(left_s):
        score -= 4.5
    return score


def score_text_cut(
    text: str,
    cut: int,
    *,
    depths: list[int] | None = None,
) -> float | None:
    """对纯文本切点 cut（0 < cut < len(text)）给出语义评分；返回 None 表示禁止在此硬切。"""
    n = len(text)
    if cut <= 0 or cut >= n:
        return None
    left_ch = text[cut - 1]
    right_ch = text[cut]

    # 严禁劈开连续英文单词、数字/小数、或把缩写号劈裂
    if _is_ascii_word(left_ch) and _is_ascii_word(right_ch):
        return None
    if left_ch == "." and right_ch.isdigit() and cut >= 2 and text[cut - 2].isdigit():
        return None
    if left_ch.isdigit() and right_ch == "." and cut + 1 < n and text[cut + 1].isdigit():
        return None

    # 找到去除切点周边空白后的真实左右端点
    l_end = cut
    while l_end > 0 and text[l_end - 1].isspace():
        l_end -= 1
    r_start = cut
    while r_start < n and text[r_start].isspace():
        r_start += 1
    if l_end == 0 or r_start >= n:
        return None

    # 标点禁则：避头标点严禁跑行首，避尾标点严禁挂行尾
    r_ch = text[r_start]
    l_ch = text[l_end - 1]
    if r_ch in NO_LINE_START_PUNCT:
        return None
    if l_ch in NO_LINE_END_PUNCT:
        return None

    # 切点本身必须具备基本词界意义：空白、标点后、或中英文交界/中文字符界
    is_space_cut = left_ch.isspace()
    is_punct_after = l_ch in SENTENCE_END_CHARS or l_ch in CLAUSE_END_CHARS or l_ch in "）)】」』》”’"
    is_cjk_boundary = _is_cjk(l_ch) or _is_cjk(r_ch)
    if not (is_space_cut or is_punct_after or is_cjk_boundary):
        return None

    left_slice = text[:l_end]
    right_slice = text[r_start:]
    score = 0.0

    # 1. 强/弱标点边界
    if is_sentence_finished(left_slice):
        score += 14.0
    elif l_ch in CLAUSE_END_CHARS:
        score += 9.5
    elif l_ch in "）)】」』》”’":
        score += 5.0
    elif is_space_cut:
        score += 3.5
    elif is_cjk_boundary:
        # 中英混排交界（如 "使用 | Python"）优于中文字符间硬切
        score += 2.2 if (_is_cjk(l_ch) != _is_cjk(r_ch)) else 0.5

    # 2. 语义从句与意群边界加分
    en_right = _extract_right_en_word(text, cut)
    en_left = _extract_left_en_word(text, cut)
    if en_right in EN_CLAUSE_STARTERS:
        score += 4.0
    elif any(right_slice.startswith(w) for w in ZH_CLAUSE_STARTERS):
        score += 5.5
    if any(left_slice.endswith(w) for w in ZH_PHRASE_ENDINGS):
        score += 3.5

    # 3. 严禁拆散的语法黏着、固定搭配、缩写与中文高频双字词腰斩重罚
    if _ends_with_abbrev_or_ordinal(left_slice):
        score -= 10.0
    if (en_left, en_right) in EN_NO_SPLIT_PAIRS and not is_punct_after:
        score -= 7.5
    if en_left and en_left in EN_NO_END and l_ch not in CLAUSE_END_CHARS and not is_sentence_finished(left_slice):
        score -= 7.5
    if en_left and en_left.isdigit() and en_right in EN_NO_START_AFTER_NUM:
        score -= 8.0
    if l_ch.isdigit() and r_ch in ZH_UNITS_AFTER_NUM:
        score -= 8.0

    # 中文黏着字词与双字词腰斩惩罚（避开标点已收尾的情况）
    if not is_punct_after:
        if (l_ch + r_ch) in ZH_NO_SPLIT_BIGRAMS:
            score -= 9.0
        if any(left_slice.endswith(w) for w in ZH_NO_END_WORDS):
            score -= 7.0
        elif l_ch in ZH_NO_END_CHARS:
            score -= 5.5
        elif l_ch in ZH_SOFT_NO_END_CHARS:
            score -= 3.5
        if any(right_slice.startswith(w) for w in ZH_NO_START_WORDS):
            score -= 7.0
        elif r_ch in ZH_NO_START_CHARS:
            score -= 6.5

    # 4. 成对括号/引号内部保护
    if depths is not None and depths[cut] > 0 and l_ch not in CLAUSE_END_CHARS and not is_sentence_finished(left_slice):
        score -= 5.0

    return score


def choose_semantic_wrap(piece: str, limit: int) -> list[str]:
    """智能语义折行（O(N) 前缀和）：优先在标点/意群/词边界均衡断行，避免误断黏着词与标点禁则。"""
    rows: list[str] = []
    rest = piece.strip()
    if not rest:
        return rows
    prefix = width_prefix(rest)
    total_len = len(rest)
    if prefix[total_len] <= limit:
        return [rest]
    depths = _bracket_depths(rest)
    pos = 0
    while pos < total_len:
        width = prefix[total_len] - prefix[pos]
        if width <= limit:
            rows.append(rest[pos:])
            return rows
        base_w = prefix[pos]
        two_line = width <= 2 * limit
        target = (width + 1) / 2.0 if two_line else float(limit)
        # 扫描当前可容纳窗口 [pos, max_end]，确保单行不超 limit
        head_end = pos + 1
        head_found = False
        max_end = total_len
        for idx in range(pos, total_len):
            w_so_far = prefix[idx + 1] - base_w
            if not head_found and w_so_far > target:
                head_end = max(pos + 1, idx)
                head_found = True
            if w_so_far > limit:
                max_end = max(pos + 1, idx)
                break
        if not head_found:
            head_end = max_end

        best_cut: int | None = None
        best_rank = float("-inf")
        min_left = target * 0.38 if two_line else limit * 0.40
        for cut in range(pos + 1, max_end + 1):
            if cut >= total_len:
                continue
            # 左端去掉尾空白后的真实宽度
            l_end = cut
            while l_end > pos and rest[l_end - 1].isspace():
                l_end -= 1
            left_w = prefix[l_end] - base_w
            if left_w < min_left:
                continue
            # 右端去掉前空白后的真实宽度
            r_start = cut
            while r_start < total_len and rest[r_start].isspace():
                r_start += 1
            if r_start >= total_len:
                continue
            right_w = prefix[total_len] - prefix[r_start]
            if two_line and right_w > limit:
                continue

            sem = score_text_cut(rest, cut, depths=depths)
            if sem is None:
                continue
            # 综合评分：语义分主导，叠加两行均衡度（偏离目标越远扣分越多）与孤儿行惩罚
            balance_penalty = abs(left_w - target) / max(limit, 1) * 6.0
            orphan_penalty = 6.0 if right_w <= 6 else (3.0 if right_w <= 10 else 0.0)
            rank = sem - balance_penalty - orphan_penalty
            if rank > best_rank:
                best_rank = rank
                best_cut = cut

        if best_cut is None:
            # 极端无任何合法边界（如 80 字符连续纯 URL/无空格字母）按显示宽度保底硬切
            best_cut = head_end
        rows.append(rest[pos:best_cut].strip())
        pos = best_cut
        while pos < total_len and rest[pos].isspace():
            pos += 1
    return rows


def choose_semantic_split(text: str, share: float, *, reserve_points: int = 0) -> tuple[str, str]:
    """按时长占比在最自然的标点/意群边界切分跨时间窗译文，避开介词/冠词/虚词悬空。"""
    text = text.strip()
    n = len(text)
    if n <= 1:
        return text, ""
    prefix = width_prefix(text)
    total_w = prefix[-1]
    target = total_w * share
    depths = _bracket_depths(text)

    # 收集全部合法切点并保留足够后续余量给 reserve_points
    scored: list[tuple[int, float]] = []
    for cut in range(1, n):
        l_end = cut
        while l_end > 0 and text[l_end - 1].isspace():
            l_end -= 1
        r_start = cut
        while r_start < n and text[r_start].isspace():
            r_start += 1
        if l_end == 0 or r_start >= n:
            continue
        sem = score_text_cut(text, cut, depths=depths)
        if sem is not None:
            scored.append((cut, sem))

    if scored:
        usable = scored[:-reserve_points] if reserve_points > 0 and len(scored) > reserve_points else scored
        # 平衡位置贴近度与语义边界质量（句末/逗号/从句引导词优先，绝不把介词留在末尾）
        best_cut, _ = max(
            usable,
            key=lambda item: item[1] - abs(prefix[item[0]] - target) / max(total_w, 1) * 18.0,
        )
        return text[:best_cut].strip(), text[best_cut:].strip()

    # 保底单字切分（如极短无词界字符串）
    acc = 0
    cut = 1
    limit = max(1, round(target))
    for i, ch in enumerate(text):
        acc += 2 if is_fullwidth(ch) else 1
        if acc > limit:
            cut = max(1, i)
            break
    cut = min(n - 1, max(1, cut))
    return text[:cut].strip(), text[cut:].strip()
