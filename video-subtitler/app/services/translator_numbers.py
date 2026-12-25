"""中英文字幕的数值、单位及币种核对。"""
from __future__ import annotations

from decimal import Decimal
import re
import unicodedata


_DIGITS = r"[-+]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
_BOUND_LEFT = r"(?<![a-z0-9_])(?<![0-9][.,])"
_BOUND_RIGHT = r"(?![a-z0-9_]|[.,][0-9])"
_EN_SMALL = dict(zip(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(),
    range(20),
))
_EN_SMALL.update(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_EN_SCALE = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9, "trillion": 10**12}
_CN_DIGITS = {**dict(zip("零一二三四五六七八九", range(10))), "〇": 0, "两": 2, "兩": 2}
_CN_SMALL = {"十": 10, "百": 100, "千": 1000}
_CN_SCALE = {"万": 10**4, "萬": 10**4, "亿": 10**8, "億": 10**8}
_SCALES = {"k": 1000, "m": 10**6, "b": 10**9, **_EN_SCALE, **_CN_SCALE,
           "千": 1000, "百万": 10**6, "百萬": 10**6, "十亿": 10**9, "十億": 10**9}


def _choices(values):
    return "|".join(re.escape(key) for key in sorted(values, key=len, reverse=True))


_WORDS = _choices(_EN_SMALL.keys() | _EN_SCALE.keys())
_EN_NUMBER = rf"(?:(?:minus|negative)\s+)?(?:{_WORDS})(?:[ -]+(?:(?:and|point)[ -]+)?(?:{_WORDS}))*"
_CN_NUMBER = r"[负負]?[零〇一二两兩三四五六七八九十百千万萬亿億]+(?:[点點][零〇一二三四五六七八九]+)?"
_SCALE = rf"(?:\s*(?P<scale>{_choices(_SCALES)}))?"
_NUMBER = rf"(?P<number>{_DIGITS}|{_CN_NUMBER}|{_EN_NUMBER})"
_MONEY_NAMES = {
    "美元": "usd", "美金": "usd", "usd": "usd", "u.s. dollars": "usd", "us dollars": "usd", "dollars": "usd",
    "u.s. dollar": "usd", "us dollar": "usd", "dollar": "usd",
    "人民币": "cny", "元人民币": "cny", "cny": "cny", "rmb": "cny", "yuan": "cny", "元": "cny",
    "欧元": "eur", "eur": "eur", "euros": "eur", "euro": "eur",
    "英镑": "gbp", "gbp": "gbp", "british pounds": "gbp", "pounds sterling": "gbp",
    "加元": "cad", "cad": "cad", "canadian dollars": "cad", "澳元": "aud", "aud": "aud",
    "australian dollars": "aud", "日元": "jpy", "jpy": "jpy", "yen": "jpy",
}
_MONEY_PREFIX = {"us$": "usd", "$": "usd", "c$": "cad", "ca$": "cad", "a$": "aud", "au$": "aud",
                 "€": "eur", "£": "gbp", "¥": "cny", "人民币": "cny",
                 **{name: _MONEY_NAMES[name] for name in ("usd", "cny", "rmb", "eur", "gbp", "cad", "aud", "jpy")}}
_UNITS = {}
for dimension, multiplier, aliases in (
    ("percent", 1, ("%","percent","per cent","百分比")),
    ("percentage points", 1, ("百分点", "个百分点", "percentage points", "percentage point", "pp")),
    ("length", 1000, ("千米", "公里", "km", "kilometer", "kilometers", "kilometre", "kilometres")),
    ("length", 1, ("米", "m", "meter", "meters", "metre", "metres")),
    ("length", "1609.344", ("英里", "mile", "miles", "mi")),
    ("length", "0.01", ("厘米", "cm", "centimeter", "centimeters", "centimetre", "centimetres")),
    ("mass", 1000, ("吨", "噸", "metric tons", "metric ton", "tonne", "tonnes")),
    ("mass", 1, ("千克", "公斤", "kg", "kilogram", "kilograms")),
    ("mass", "0.001", ("克", "gram", "grams", "g")),
    ("duration", 3600, ("小时", "小時", "hour", "hours", "hr", "hrs", "h")),
    ("duration", 60, ("分钟", "分鐘", "minute", "minutes", "min", "mins")),
    ("duration", 1, ("秒", "second", "seconds", "sec", "secs", "s")),
):
    _UNITS.update((alias, (dimension, Decimal(multiplier))) for alias in aliases)

_PREFIX_MONEY = re.compile(rf"{_BOUND_LEFT}(?P<unit>{_choices(_MONEY_PREFIX)})\s*{_NUMBER}{_SCALE}{_BOUND_RIGHT}")
_SUFFIX_MONEY = re.compile(rf"{_BOUND_LEFT}{_NUMBER}{_SCALE}\s*(?P<unit>{_choices(_MONEY_NAMES)}){_BOUND_RIGHT}")
_QUANTITY = re.compile(rf"{_BOUND_LEFT}{_NUMBER}\s*(?P<unit>{_choices(_UNITS)}){_BOUND_RIGHT}")
_PCT_PREFIX = re.compile(rf"百分之{_NUMBER}{_BOUND_RIGHT}")
_VERSION = re.compile(rf"{_BOUND_LEFT}v?([0-9]+(?:\.[0-9]+){{2,}}){_BOUND_RIGHT}")
_WRITTEN_SCALE = _choices(key for key in _SCALES if len(key) > 1 or not key.isascii())
_BARE = re.compile(rf"{_BOUND_LEFT}v?(?P<number>{_DIGITS})(?:\s*(?P<scale>{_WRITTEN_SCALE}))?{_BOUND_RIGHT}")
_BARE_CN = re.compile(rf"(?P<number>{_CN_NUMBER}){_SCALE}")


def _english_number(text: str) -> Decimal:
    words = text.replace("-", " ").split()
    sign = -1 if words[0] in {"minus", "negative"} else 1
    whole, group, fraction = 0, 0, None
    for word in words:
        if word == "point":
            fraction = ""
        elif word in _EN_SMALL:
            if fraction is None:
                group += _EN_SMALL[word]
            elif _EN_SMALL[word] < 10:
                fraction += str(_EN_SMALL[word])
        elif word == "hundred":
            group = (group or 1) * 100
        elif word in _EN_SCALE:
            if fraction:
                whole += (Decimal(group) + Decimal("0." + fraction)) * _EN_SCALE[word]
            else:
                whole += (group or 1) * _EN_SCALE[word]
            group, fraction = 0, None
    return sign * (Decimal(whole + group) + (Decimal("0." + fraction) if fraction else 0))


def _chinese_number(text: str) -> Decimal:
    sign = -1 if text.startswith(("负", "負")) else 1
    integer, _, fraction = text.lstrip("负負").replace("點", "点").partition("点")
    if all(char in _CN_DIGITS for char in integer):
        whole = int("".join(str(_CN_DIGITS[char]) for char in integer))
    else:
        whole, group, digit = 0, 0, None
        for char in integer:
            if char in _CN_DIGITS:
                digit = _CN_DIGITS[char]
            elif char in _CN_SMALL:
                group += (1 if digit is None else digit) * _CN_SMALL[char]
                digit = None
            else:
                band = group + (digit or 0)
                whole = (whole + band) * _CN_SCALE[char] if char in "亿億" else whole + band * _CN_SCALE[char]
                group, digit = 0, None
        whole += group + (digit or 0)
    tail = "".join(str(_CN_DIGITS[char]) for char in fraction)
    return sign * (Decimal(whole) + (Decimal("0." + tail) if tail else 0))


def _value(match) -> Decimal:
    number = match["number"]
    if re.fullmatch(_DIGITS, number):
        value = Decimal(number.replace(",", ""))
    elif re.fullmatch(_CN_NUMBER, number):
        value = _chinese_number(number)
    else:
        value = _english_number(number)
    return value * _SCALES.get(match.groupdict().get("scale"), 1)


def _quantities(text: str, language: str, *, reference: bool):
    text = unicodedata.normalize("NFKC", text).casefold().replace("−", "-")
    found = []
    occupied = []

    def record(match, dimension, value):
        start, end = match.span()
        if any(a < end and start < b for a, b in occupied):
            return
        occupied.append((start, end))
        found.append((match.group(), dimension, value))

    for pattern, aliases in ((_PREFIX_MONEY, _MONEY_PREFIX), (_SUFFIX_MONEY, _MONEY_NAMES)):
        for match in pattern.finditer(text):
            record(match, aliases[match["unit"]], _value(match))
    for match in _PCT_PREFIX.finditer(text):
        record(match, "percent", _value(match))
    for match in _QUANTITY.finditer(text):
        if language == "zh" and match.start() and text[match.start() - 1] == "第":
            continue
        dimension, scale = _UNITS[match["unit"]]
        record(match, dimension, _value(match) * scale)
    for match in _VERSION.finditer(text):
        record(match, "version", match[1])
    for match in _BARE.finditer(text):
        value = _value(match)
        if not reference or abs(value) >= 1000 or "." in match["number"] or match["scale"]:
            record(match, "number", value)
    if language == "zh":
        for match in _BARE_CN.finditer(text):
            prefix = text[max(0, match.start() - 1):match.start()]
            if reference and prefix in {"几", "幾", "上", "数", "數"} and match["number"][0] in "十百千万萬亿億":
                continue
            if (reference and match["number"] in {"千万", "千萬"}
                    and not text[match.end():].startswith(("人", "台", "件", "个", "個", "次", "元"))):
                continue
            value = _value(match)
            if not reference or abs(value) >= 1000 or "点" in match["number"] or "點" in match["number"]:
                record(match, "number", value)
        if not reference:
            if any(word in text for word in ("百分百", "百分之百", "全额", "绝对确定")):
                found.append(("", "percent", Decimal(100)))
            if any(word in text for word in ("一半", "半数", "对半", "五成")):
                found.append(("", "percent", Decimal(50)))
    return found


def missing_quantities(source: str, translation: str, src: str, tgt: str) -> list[str]:
    expected = _quantities(source, src, reference=True)
    if not expected:
        return []
    available = {(dimension, value) for _, dimension, value in _quantities(translation, tgt, reference=False)}
    return list(dict.fromkeys(text for text, dimension, value in expected if (dimension, value) not in available))
