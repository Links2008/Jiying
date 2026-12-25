"""字幕翻译准确度增强模块：全片高频专名预发现、安全译文清洗与多维自动质检。

设计原则：
1. 纯标准库无状态函数，零冷启动导入开销、线程安全、毫秒级完成千句级扫描。
2. 所有质检防线遵循“高精准、零误杀”原则：仅拦截高置信度翻译事故（数值篡改/遗漏、
   跨语种整句照抄未译、模型元话术/译者注污染、复读机退化与极端长度失衡），
   命中后仅打回缺陷单句并给出具体修正指令，最大化翻译准确度且不浪费整批 Token。
"""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher
import re
from typing import Sequence

from .translator_numbers import missing_quantities

# 常见英语高频短词/感叹词，避免被误识别为全大写技术缩写。
_ACRONYM_STOPWORDS = frozenset({
    "A", "I", "AM", "AN", "AS", "AT", "BE", "BY", "DO", "GO", "HE", "HI", "IF", "IN",
    "IS", "IT", "ME", "MY", "NO", "OF", "OH", "OK", "ON", "OR", "PM", "SO", "TO", "TV",
    "UK", "UP", "US", "WE", "ALL", "AND", "ARE", "BIG", "BUT", "CAN", "DAY", "DID", "END",
    "FOR", "FUN", "GET", "GOD", "GOT", "HAD", "HAS", "HER", "HEY", "HIM", "HIS", "HOT",
    "HOW", "ITS", "LET", "LOL", "MAN", "MAY", "NEW", "NOT", "NOW", "OFF", "OLD", "OMG",
    "ONE", "OUR", "OUT", "OWN", "PUT", "RAN", "RUN", "SAW", "SAY", "SEE", "SHE", "THE",
    "TOO", "TOP", "TRY", "TWO", "USE", "WAS", "WAY", "WHO", "WHY", "WIN", "WON", "WOW",
    "WTF", "YES", "YET", "YOU", "HAHA", "OKAY", "YEAH", "WHAT", "THIS", "THAT", "WITH",
    "FROM", "HAVE", "THEY", "WILL", "BEEN", "MORE", "WHEN", "VERY", "JUST", "LIKE", "KNOW",
    "TIME", "GOOD", "HERE", "SOME", "THEM", "THAN", "THEN", "INTO", "ONLY", "OVER", "ALSO",
    "BACK", "WELL", "EVEN", "MUCH", "MOST", "SUCH", "EACH", "BOTH", "WAIT", "LOOK", "STOP",
    "PLAY", "PART", "LIVE", "FREE", "BEST", "FULL", "REAL", "TRUE", "NEWS", "NEXT", "LAST",
})

# 专名候选模式：全大写缩写 / 驼峰品牌词 / 带数字连字符产品型号 / 句中多词首字母大写专名。
_RE_ACRONYM = re.compile(r"(?<![A-Za-z0-9_])([A-Z]{2,8})(?![A-Za-z0-9_])")
_RE_CAMEL = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]*[a-z][A-Z][A-Za-z0-9]*)(?![A-Za-z0-9_])")
# 型号/版本候选：要求紧贴/连字符连接（如 RTX-4090 / Qwen2.5 / H100），或空格前以大写专名开头（如 Llama 3 / GPT 4o），排除普通小写动词。
_RE_MODEL_CODE = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"[A-Za-z]{1,12}[-_]\d+(?:\.\d+)?[A-Za-z]{0,4}"
    r"|[A-Z][A-Za-z]{0,11}\d+(?:\.\d+)?[A-Za-z]{0,4}"
    r"|[A-Z][A-Za-z]{1,11}\s+\d+(?:\.\d+)?[A-Za-z]{0,3}"
    r")(?![A-Za-z0-9_])"
)
_RE_MID_PROPER = re.compile(r"(?<=[a-z,;:)\]]\s)([A-Z][a-z]{2,16}(?:\s+[A-Z][a-z]{2,16}){1,2})(?![A-Za-z])")

# 控制字符与模型误塞句首编号前缀。
_RE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufeff]")

# 关键数值提取：百分比 / 小数与版本号 / 货币金额 / 4位以上大整数或年份。
_RE_PERCENT = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:,\d{3})*(?:\.\d+)?)\s*%")
_RE_DECIMAL_VER = re.compile(r"(?<![A-Za-z0-9_.])v?(\d+\.\d+(?:\.\d+)*)(?![A-Za-z0-9_.])", re.I)
_RE_CURRENCY = re.compile(r"([$€£¥￥]\s*\d+(?:,\d{3})*(?:\.\d+)?)")
_RE_LARGE_INT = re.compile(r"(?<![A-Za-z0-9_.-])(\d{4,}|\d{1,3}(?:,\d{3})+)(?![A-Za-z0-9_.-])")
_MONEY_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_DOLLAR_SCALE = {"": 1, "k": 1000, "thousand": 1000, "m": 10**6, "million": 10**6,
                 "b": 10**9, "billion": 10**9, "万": 10**4, "萬": 10**4, "亿": 10**8, "億": 10**8}
_EN_DOLLAR_AMOUNT = rf"({_MONEY_NUMBER})(?:\s*(billion|million|thousand|[bmk])\b)?"
_RE_CN_SCALED_DOLLARS = re.compile(rf"(?<![\d.,])({_MONEY_NUMBER})\s*([万萬亿億])\s*(?:美元|美金)")
_RE_EN_PREFIX_DOLLARS = re.compile(rf"(?<![\w.])(?:US\s*\$|\$|USD\s+)\s*{_EN_DOLLAR_AMOUNT}", re.I)
_RE_EN_SUFFIX_DOLLARS = re.compile(rf"(?<![\w.,]){_EN_DOLLAR_AMOUNT}\s+(?:U\.?S\.?\s+dollars?|dollars?|USD)\b", re.I)
_RE_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,8}(?:-[A-Z0-9]{1,8})*\d[A-Z0-9-]*(?![A-Za-z0-9])")

# 语种脚本与未翻译照抄检测。
_RE_URL_EMAIL = re.compile(r"https?://\S+|www\.\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+\b", re.I)
_RE_LATIN_WORD = re.compile(r"\b[A-Za-z][a-z']{1,}\b")
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_JA_KANA = re.compile(r"[\u3040-\u30ff]")
_RE_KO_HANGUL = re.compile(r"[\uac00-\ud7af]")
_RE_LATIN_LETTER = re.compile(r"[A-Za-z]")

# 模型元话术与译者注污染。
_RE_META_PREFIX = re.compile(
    r"^\s*(?:"
    r"(?:Translation|Translated(?:\s+text)?|Here\s+is\s+the\s+translation|Translator(?:'s)?\s+note|Note)\s*[:：]"
    r"|(?:译文|翻译结果|翻译如下|译者注|译注)\s*[:：]"
    r")",
    re.I,
)
_RE_META_INLINE_NOTE = re.compile(
    r"[（(]\s*(?:译注|译者注|注|Translator'?s\s+note|Note)\s*[:：][^）)]{2,}[）)]",
    re.I,
)

# 复读机检测：同一 2~16 字片段连续重复 >= 5 次，或单字连续重复 >= 7 次（排除常见笑声/叹词）。
_RE_STUTTER = re.compile(r"(.{2,16}?)\1{4,}")
_RE_SINGLE_CHAR_STUTTER = re.compile(r"([\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7afA-Za-z])\1{6,}")
_EXPRESSIVE_REPEAT_CHARS = frozenset("哈啊哦嗯唉呀嘿嘻呜哇嗷哼嘶哒啦咯嘿嘿呵")

_LATIN_LANGS = frozenset({"en", "fr", "de", "es", "pt", "it", "nl", "pl", "sv", "tr", "vi", "id"})
_CJK_TARGET_LANGS = frozenset({"zh", "ja", "ko"})

_CN_DIGITS = "零一二三四五六七八九"
_CN_ALT_DIGITS = {"零": ("零", "〇"), "二": ("二", "两", "兩")}


def extract_key_term_candidates(texts: Sequence[str], *, limit: int = 20) -> list[str]:
    """O(N) 单次遍历预扫描全片台词，提取句频 >=2 的高频专名/技术术语/型号候选（支持万句级超长视频）。"""
    if not texts or len(texts) < 2 or limit <= 0:
        return []
    scores: Counter[str] = Counter()
    doc_freq: Counter[str] = Counter()
    canonical_form: dict[str, str] = {}

    def _add(token: str, seen_in_line: set[str], weight: int = 1) -> None:
        cleaned = " ".join(token.split()).strip()
        if not 2 <= len(cleaned) <= 40:
            return
        key = cleaned.casefold()
        if key in seen_in_line:
            return
        seen_in_line.add(key)
        scores[key] += weight
        doc_freq[key] += 1
        if key not in canonical_form:
            canonical_form[key] = cleaned

    for raw in texts:
        if not isinstance(raw, str) or not raw:
            continue
        line = _RE_URL_EMAIL.sub(" ", raw)
        seen_in_line: set[str] = set()
        for m in _RE_CAMEL.finditer(line):
            _add(m.group(1), seen_in_line, weight=2)
        for m in _RE_MODEL_CODE.finditer(line):
            tok = m.group(1).strip()
            if re.fullmatch(r"(?:in|at|on|by|to|of|or|am|pm)\s+\d+", tok, re.I):
                continue
            _add(tok, seen_in_line, weight=2)
        for m in _RE_ACRONYM.finditer(line):
            tok = m.group(1)
            if tok not in _ACRONYM_STOPWORDS:
                _add(tok, seen_in_line, weight=1)
        for m in _RE_MID_PROPER.finditer(line):
            _add(m.group(1), seen_in_line, weight=2)

    ranked = [
        (df * 10 + min(scores[key], 20), canonical_form[key])
        for key, df in doc_freq.items()
        if df >= 2 and key.upper() not in _ACRONYM_STOPWORDS
    ]
    ranked.sort(key=lambda x: (-x[0], -len(x[1]), x[1]))
    chosen: list[str] = []
    chosen_lower: list[str] = []
    for _, term in ranked:
        tl = term.casefold()
        if any(tl != existing and tl in existing for existing in chosen_lower) and not term.isupper():
            continue
        chosen.append(term)
        chosen_lower.append(tl)
        if len(chosen) >= limit:
            break
    return chosen


def extract_section_term_candidates(
    texts: Sequence[str],
    *,
    section_size: int = 200,
    limit_per_section: int = 8,
    global_terms: Sequence[str] = (),
) -> dict[int, list[str]]:
    """为超长视频（如 7~8 小时多章节播客）按章节窗口预提取局部高频专名，防止后半程主题切换漂移。"""
    if len(texts) < max(300, section_size):
        return {}
    global_cf = {t.casefold() for t in global_terms}
    sections: dict[int, list[str]] = {}
    for sec_idx, start in enumerate(range(0, len(texts), section_size)):
        window = texts[start:start + section_size]
        local = extract_key_term_candidates(window, limit=limit_per_section + len(global_cf))
        # 优先保留本章节特有的新主题/新嘉宾专名；若全部已在全局词表内则回退保留本章节 Top 词。
        distinct = [t for t in local if t.casefold() not in global_cf][:limit_per_section]
        picked = distinct if distinct else local[:limit_per_section]
        if picked:
            sections[sec_idx] = picked
    return sections


def extract_section_anchors(
    texts: Sequence[str],
    *,
    section_size: int = 200,
    max_anchors: int = 2,
) -> dict[int, list[str]]:
    """为超长播客按章节提取少量开场代表句，零 API 成本提供跨小时话题锚点，且同章多批可共享前缀缓存。"""
    if len(texts) < max(600, section_size * 3) or max_anchors <= 0:
        return {}
    anchors: dict[int, list[str]] = {}
    for sec_idx, start in enumerate(range(0, len(texts), section_size)):
        window = texts[start:start + min(section_size, 24)]
        picked: list[str] = []
        for raw in window:
            cleaned = " ".join(str(raw).split())
            if len(cleaned) >= 24:
                picked.append(cleaned[:120])
                if len(picked) >= max_anchors:
                    break
        if not picked and window:
            first = " ".join(str(window[0]).split())
            if first:
                picked.append(first[:120])
        if picked:
            anchors[sec_idx] = picked
    return anchors


_RE_ENTITY_TOKEN = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]{3,28})(?![A-Za-z0-9_])")
_RE_ZH_BETWEEN_COMMA = re.compile(r"(?<=[\u4e00-\u9fff]),(?=[\u4e00-\u9fff])")
_RE_ZH_TAIL_QMARK = re.compile(r"(?<=[\u4e00-\u9fff])\?(?=[\u4e00-\u9fff…\u3000-\u303f\uff00-\uffef”’」』）]|$|\s)")
_RE_ZH_TAIL_BANG = re.compile(r"(?<=[\u4e00-\u9fff])!(?=[\u4e00-\u9fff…\u3000-\u303f\uff00-\uffef”’」』）]|$|\s)")
_RE_MULTI_DOTS = re.compile(r"\.{6,}")


def _edit_distance_le2(a: str, b: str) -> int:
    """快速判断两词编辑距离（<=2 返回精确值，>2 返回 3），纯 Python O(n) 极速短路。"""
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return 3
    if a == b:
        return 0
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * lb
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > 2:
            return 3
        prev = curr
    return prev[lb]


def _fix_latin_entity_typos(source: str, translation: str) -> str:
    """无损自动纠正模型手滑拼错的英文技术专名/品牌词（如 PyTrch -> PyTorch、DeepSeak -> DeepSeek）。"""
    if not source or not translation or not _RE_LATIN_LETTER.search(translation):
        return translation
    clean_src = _RE_URL_EMAIL.sub(" ", source)
    # 仅收集原文中具有明确驼峰/混写/大写技术特征且长度 >= 5 的专名，避免误动普通英语词。
    entities: list[str] = []
    seen_low: set[str] = set()
    for m in _RE_CAMEL.finditer(clean_src):
        tok = m.group(1)
        if len(tok) >= 5 and tok.casefold() not in seen_low:
            seen_low.add(tok.casefold())
            entities.append(tok)
    for m in _RE_ACRONYM.finditer(clean_src):
        tok = m.group(1)
        if len(tok) >= 4 and tok not in _ACRONYM_STOPWORDS and tok.casefold() not in seen_low:
            seen_low.add(tok.casefold())
            entities.append(tok)
    if not entities:
        return translation

    src_words_low = {m.group(1).casefold() for m in _RE_ENTITY_TOKEN.finditer(clean_src)}
    # 只检查原文专名尚未原样出现在译文中的项
    missing_entities = [ent for ent in entities if ent.casefold() not in translation.casefold()]
    if not missing_entities:
        return translation

    def _replace_match(m: re.Match[str]) -> str:
        word = m.group(1)
        wl = word.casefold()
        # 若该词本身出现在原文中或是纯小写短词，不改动
        if wl in src_words_low or word.islower():
            return word
        best_ent = None
        best_dist = 3
        for ent in missing_entities:
            el = ent.casefold()
            # 跳过正常复数/词形后缀（如 PyTorch -> PyTorches）
            if wl.startswith(el) and wl[len(el):] in {"s", "es", "ed", "ing"}:
                continue
            max_dist = 1 if len(ent) < 7 else 2
            # 要求首字母一致或极高相似度，彻底杜绝跨词误改
            if wl[0] != el[0] and len(ent) < 6:
                continue
            dist = _edit_distance_le2(wl, el)
            if 0 < dist <= max_dist and dist < best_dist:
                if SequenceMatcher(None, wl, el).ratio() >= 0.78:
                    best_dist = dist
                    best_ent = ent
        return best_ent if best_ent is not None else word

    return _RE_ENTITY_TOKEN.sub(_replace_match, translation)


def _polish_zh_punctuation(source: str, translation: str) -> str:
    """无损润色纯中文语境下的孤立半角标点污染，严格避开数字、英文、代码与 URL。"""
    if not _RE_CJK.search(translation):
        return translation
    out = _RE_MULTI_DOTS.sub("……", translation) if "......" not in (source or "") else translation
    out = _RE_ZH_BETWEEN_COMMA.sub("，", out)
    out = _RE_ZH_TAIL_QMARK.sub("？", out)
    out = _RE_ZH_TAIL_BANG.sub("！", out)
    return out


def sanitize_translation(text: str, *, line_number: int, source: str, tgt_lang: str = "") -> str:
    """无损安全清洗译文：去控制字符、剥离误塞句首编号、专名拼写自愈与中文孤立标点润色。"""
    if not isinstance(text, str):
        return ""
    cleaned = _RE_CONTROL.sub("", text).strip()
    if not cleaned:
        return ""
    # 仅当译文以 "N." / "N、" / "N)" / "N．" 开头且原文并非以该数字开头时剥离冗余编号。
    prefix_re = re.compile(rf"^{line_number}\s*[.、)．]\s*")
    if prefix_re.match(cleaned) and not re.match(rf"^\s*{line_number}(?:\D|$)", source or ""):
        stripped = prefix_re.sub("", cleaned, count=1).strip()
        if stripped:
            cleaned = stripped
    cleaned = _fix_latin_entity_typos(source, cleaned)
    if (tgt_lang or "").split("-")[0].casefold() == "zh":
        cleaned = _polish_zh_punctuation(source, cleaned)
    return cleaned


def _int_to_cn_variants(n: int) -> list[str]:
    """将常见整数转为中文数字常见写法，避免合法意译（如 45 -> 四十五、2025 -> 二零二五）被误杀。"""
    if n < 0:
        return []
    variants: list[str] = []
    # 逐位读法（适用于年份，如 2025 -> 二零二五 / 二〇二五）
    if 1000 <= n <= 9999:
        digits = "".join(_CN_DIGITS[int(ch)] for ch in str(n))
        variants.append(digits)
        variants.append(digits.replace("零", "〇"))
    if n < 100:
        tens, ones = divmod(n, 10)
        if tens == 0:
            variants.append(_CN_DIGITS[ones])
        elif tens == 1:
            variants.append("十" + ("" if ones == 0 else _CN_DIGITS[ones]))
            variants.append("一十" + ("" if ones == 0 else _CN_DIGITS[ones]))
        else:
            variants.append(_CN_DIGITS[tens] + "十" + ("" if ones == 0 else _CN_DIGITS[ones]))
    if n == 100:
        variants.extend(("一百", "百"))
    elif n == 1000:
        variants.extend(("一千", "1千", "1k", "1K"))
    elif n == 10000:
        variants.extend(("一万", "一萬", "1万", "1萬"))
    elif n % 100_000_000 == 0 and n >= 100_000_000:
        head = n // 100_000_000
        variants.extend((f"{head}亿", f"{head}億"))
        if head < 100:
            for hv in _int_to_cn_variants(head):
                variants.append(f"{hv}亿")
    elif n % 10_000 == 0 and n >= 10_000:
        head = n // 10_000
        variants.extend((f"{head}万", f"{head}萬"))
        if head < 100:
            for hv in _int_to_cn_variants(head):
                variants.append(f"{hv}万")
        if n % 1_000_000 == 0:
            m_head = n // 1_000_000
            variants.extend((f"{m_head}百万", f"{m_head}M", f"{m_head}m"))
            if m_head < 10:
                variants.append(f"{_CN_DIGITS[m_head]}百万")
    elif n % 1000 == 0 and n >= 1000:
        head = n // 1000
        variants.extend((f"{head}千", f"{head}k", f"{head}K"))
        if head < 10:
            variants.append(f"{_CN_DIGITS[head]}千")
    return variants


def _numeric_present_in_translation(
    num_str: str,
    translation: str,
    *,
    is_cjk_target: bool,
    is_percent: bool = False,
) -> bool:
    """检查关键数值（去千分位后）是否以阿拉伯数字、合法中文数字或量级换算形式存在于译文中。"""
    norm = num_str.replace(",", "")
    if not norm:
        return True
    tl_compact = translation.replace(",", "")
    if norm in tl_compact:
        return True
    # 常见口语百分比意译放行（如 "100% sure" -> "百分百/完全确定"，"50%" -> "一半/半数"）
    if is_percent and is_cjk_target:
        if norm in ("100", "100.0") and any(w in translation for w in ("百分百", "百分之百", "完全", "绝对", "全额", "全部")):
            return True
        if norm in ("50", "50.0") and any(w in translation for w in ("一半", "半数", "对半", "五成")):
            return True
    # 浮点去尾零等价（例如 3.0 -> 3、3.50 -> 3.5）与大单位中文换算（如 3.2 billion -> 32亿、1.5 million -> 150万）
    if "." in norm:
        trimmed = norm.rstrip("0").rstrip(".")
        if trimmed and trimmed in tl_compact:
            return True
        if is_cjk_target:
            try:
                fval = float(norm)
            except ValueError:
                fval = -1.0
            if fval > 0:
                # 3.2 billion -> 32亿 / 三十二亿；1.5 million -> 150万 / 一百五十万；2.5 thousand -> 2500 / 两千五
                for mult, units in (
                    (10, ("亿", "億")),
                    (100, ("万", "萬")),
                    (1000, ("",)),
                ):
                    scaled = round(fval * mult, 4)
                    if scaled >= 1 and abs(scaled - round(scaled)) < 1e-3:
                        iv = int(round(scaled))
                        if (str(iv) in tl_compact or any(v in translation for v in _int_to_cn_variants(iv))) and (
                            not units[0] or any(u in translation for u in units)
                        ):
                            return True
            parts = norm.split(".")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                whole = int(parts[0])
                frac_cn = "".join(_CN_DIGITS[int(c)] for c in parts[1])
                for wv in _int_to_cn_variants(whole):
                    if f"{wv}点{frac_cn}" in translation or f"{wv}點{frac_cn}" in translation:
                        return True
                if parts[1] == "5" and whole < 100:
                    for wv in _int_to_cn_variants(whole):
                        if f"{wv}个半" in translation or f"{wv}半" in translation:
                            return True
        return False

    if norm.isdigit():
        val = int(norm)
        # 检查四舍五入/量级简写（如 1500 -> 1.5千 / 1.5k, 25000 -> 2.5万, 1500000 -> 1.5百万 / 150万）
        for divisor, units in (
            (1_000_000_000, ("B", "b", "十亿", "亿", "億")),
            (100_000_000, ("亿", "億")),
            (1_000_000, ("M", "m", "百万", "百萬")),
            (10_000, ("万", "萬")),
            (1_000, ("k", "K", "千")),
        ):
            if val >= divisor:
                scaled = val / divisor
                scaled_str = f"{scaled:g}"
                if scaled_str in tl_compact and any(u in translation for u in units):
                    return True
                # 1500000 -> "150万"
                if divisor == 1_000_000 and val % 10_000 == 0 and f"{val // 10_000}万" in tl_compact:
                    return True
        if is_cjk_target:
            for variant in _int_to_cn_variants(val):
                if variant and variant in translation:
                    return True
            # 2025 -> "25年"（年份简写放行）
            if 1900 <= val <= 2099 and (f"{str(val)[2:]}年" in translation or f"'{str(val)[2:]}" in translation):
                return True
        return False
    return True


def _legacy_numeric_fidelity(source: str, translation: str, *, line_number: int, tgt_base: str) -> list[str]:
    """校验百分比、小数/版本号、货币金额与 4 位以上大数字未遗漏或被篡改。"""
    # 剥离已由 _IDENTIFIER 校验的型号（如 RTX-4090 / ISO-9001）与 URL，避免重复报警。
    cleaned_src = _RE_IDENTIFIER.sub(" ", _RE_URL_EMAIL.sub(" ", source))
    missing = []
    if tgt_base == "en" and (amounts := list(_RE_CN_SCALED_DOLLARS.finditer(cleaned_src))):
        def dollars(match):
            digits, unit = match.groups()
            return Decimal(digits.replace(",", "")) * _DOLLAR_SCALE[(unit or "").lower()]

        translated_amounts = {dollars(match) for pattern in (_RE_EN_PREFIX_DOLLARS, _RE_EN_SUFFIX_DOLLARS)
                              for match in pattern.finditer(translation)}
        missing.extend(match.group(0) for match in amounts if dollars(match) not in translated_amounts)
        cleaned_src = _RE_CN_SCALED_DOLLARS.sub(" ", cleaned_src)
    tokens: list[tuple[str, str, bool]] = []
    seen_nums: set[str] = set()

    for m in _RE_PERCENT.finditer(cleaned_src):
        num = m.group(1)
        if num not in seen_nums:
            seen_nums.add(num)
            tokens.append((m.group(0).strip(), num, True))
    for m in _RE_DECIMAL_VER.finditer(cleaned_src):
        num = m.group(1)
        if num not in seen_nums:
            seen_nums.add(num)
            tokens.append((m.group(0).strip(), num, False))
    for m in _RE_CURRENCY.finditer(cleaned_src):
        raw_tok = m.group(1).strip()
        num = re.sub(r"^[$€£¥￥]\s*", "", raw_tok)
        if num not in seen_nums:
            seen_nums.add(num)
            tokens.append((raw_tok, num, False))
    for m in _RE_LARGE_INT.finditer(cleaned_src):
        num = m.group(1)
        if num not in seen_nums:
            seen_nums.add(num)
            tokens.append((num, num, False))

    is_cjk_target = tgt_base in {"zh", "ja"}
    missing.extend(
        raw_tok for raw_tok, num, is_pct in tokens
        if not _numeric_present_in_translation(num, translation, is_cjk_target=is_cjk_target, is_percent=is_pct)
    )
    if not missing:
        return []
    return [f"第 {line_number} 条核对关键数值 " + "、".join(missing[:4])]


def _check_numeric_fidelity(source: str, translation: str, *, line_number: int,
                            src_base: str, tgt_base: str, confirmed: bool) -> list[str]:
    if {src_base, tgt_base} != {"zh", "en"}:
        return _legacy_numeric_fidelity(source, translation, line_number=line_number, tgt_base=tgt_base)
    original = _RE_IDENTIFIER.sub(" ", _RE_URL_EMAIL.sub(" ", source))
    translated = _RE_IDENTIFIER.sub(" ", _RE_URL_EMAIL.sub(" ", translation))
    missing = missing_quantities(original, translated, src_base, tgt_base)
    if not missing:
        return []
    if confirmed:
        # 校验升级不撤销同一原文检查点中以前已确认的句子。
        return _legacy_numeric_fidelity(source, translation, line_number=line_number, tgt_base=tgt_base)
    return [f"第 {line_number} 条核对关键数值 " + "、".join(missing[:4])]


def _has_target_script(text: str, tgt_base: str) -> bool:
    if tgt_base == "zh":
        return _RE_CJK.search(text) is not None
    if tgt_base == "ja":
        return (_RE_JA_KANA.search(text) is not None) or (_RE_CJK.search(text) is not None)
    if tgt_base == "ko":
        return _RE_KO_HANGUL.search(text) is not None
    if tgt_base in _LATIN_LANGS:
        return _RE_LATIN_LETTER.search(text) is not None
    return True


def _is_untranslated_copy(source: str, translation: str, *, src_base: str, tgt_base: str) -> bool:
    """高精准拦截跨文字体系整句照抄未译（严防误杀专名、代码、短词或同文字测试夹具）。"""
    if not src_base or not tgt_base or src_base == tgt_base:
        return False
    # 情况 1：拉丁语系 -> 中/日/韩
    if src_base in _LATIN_LANGS and tgt_base in _CJK_TARGET_LANGS:
        if _has_target_script(translation, tgt_base):
            return False
        stripped_src = _RE_IDENTIFIER.sub(" ", _RE_URL_EMAIL.sub(" ", source))
        plain_words = _RE_LATIN_WORD.findall(stripped_src)
        letter_count = sum(len(w) for w in plain_words)
        if len(plain_words) < 4 or letter_count < 20:
            return False
        src_norm = re.sub(r"[^a-z0-9]+", "", stripped_src.lower())
        tgt_norm = re.sub(r"[^a-z0-9]+", "", translation.lower())
        if not src_norm or not tgt_norm:
            return False
        if src_norm == tgt_norm:
            return True
        if SequenceMatcher(None, src_norm, tgt_norm).ratio() >= 0.85:
            return True
        return False

    # 情况 2：中文 -> 英文/欧语系
    if src_base == "zh" and tgt_base in _LATIN_LANGS:
        if _RE_LATIN_LETTER.search(translation):
            return False
        src_cjk = "".join(_RE_CJK.findall(source))
        tgt_cjk = "".join(_RE_CJK.findall(translation))
        if len(src_cjk) >= 8 and len(tgt_cjk) >= 8:
            if src_cjk == tgt_cjk or SequenceMatcher(None, src_cjk, tgt_cjk).ratio() >= 0.85:
                return True
    return False


def _has_meta_leak(source: str, translation: str) -> bool:
    """检测译文中是否夹带模型解释性前缀或译者注（原文自带则放行）。"""
    if _RE_META_PREFIX.search(translation) and not _RE_META_PREFIX.search(source):
        return True
    if _RE_META_INLINE_NOTE.search(translation) and not _RE_META_INLINE_NOTE.search(source):
        return True
    return False


def _is_degenerate_translation(source: str, translation: str) -> bool:
    """检测模型复读机退化或极端长度失衡。"""
    # 1. 复读机检测（多字片段 >= 5 连复读，或非叹词单字 >= 7 连复读；原文自带则放行）
    for m in _RE_STUTTER.finditer(translation):
        unit = m.group(1)
        if not unit.strip() or re.fullmatch(r"[\W\d_]+", unit):
            continue
        if len(set(unit)) == 1 and unit[0] in _EXPRESSIVE_REPEAT_CHARS:
            continue
        if unit * 4 not in source:
            return True
    for m in _RE_SINGLE_CHAR_STUTTER.finditer(translation):
        ch = m.group(1)
        if ch in _EXPRESSIVE_REPEAT_CHARS:
            continue
        if ch * 5 not in source:
            return True

    # 2. 极端长度灾难检测（仅抓明显崩溃，绝不误杀正常口语精炼）
    src_len = len(re.sub(r"\s+", "", source))
    tgt_len = len(re.sub(r"\s+", "", translation))
    if src_len >= 45 and tgt_len <= 2:
        return True
    if src_len <= 30 and tgt_len >= 240 and tgt_len >= src_len * 8:
        return True
    return False


def check_translation_quality(
    source: str,
    translation: str,
    *,
    line_number: int,
    src_lang: str,
    tgt_lang: str,
    tgt_name: str,
    confirmed: bool = False,
) -> list[str]:
    """执行 4 维精准自动质检，返回本句问题说明列表（空列表代表通过）。"""
    if not source or not translation:
        return []
    src_base = (src_lang or "").split("-")[0].casefold()
    tgt_base = (tgt_lang or "").split("-")[0].casefold()
    issues: list[str] = []

    issues.extend(_check_numeric_fidelity(source, translation, line_number=line_number,
                                          src_base=src_base, tgt_base=tgt_base, confirmed=confirmed))

    if _is_untranslated_copy(source, translation, src_base=src_base, tgt_base=tgt_base):
        issues.append(f"第 {line_number} 条疑似照抄原文未翻译，请完整译为{tgt_name}")

    if _has_meta_leak(source, translation):
        issues.append(f"第 {line_number} 条去除模型说明或译者注，仅保留纯净字幕译文")

    if _is_degenerate_translation(source, translation):
        issues.append(f"第 {line_number} 条疑似复读退化或篇幅异常失衡，请忠实简洁重译")

    return issues
