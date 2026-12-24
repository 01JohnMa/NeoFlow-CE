"""核算模型列出的算式：数字、日期、中文大写金额的加减乘除和比较。

模型只负责把要比的两边写出来，结果由程序算（ADR-0050）。用十进制，不用浮点。
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, DivisionByZero, InvalidOperation, localcontext

OPERATORS = ("=", "!=", "<", "<=", ">", ">=")
MAX_EXPRESSION_CHARS = 500

_ALIASES = {"==": "=", "≠": "!=", "<>": "!=", "≤": "<=", "≥": ">=", "＝": "="}
_DIGITS = {char: value for value, chars in enumerate(
    ("零〇", "壹一", "贰二两", "叁三", "肆四", "伍五", "陆六", "柒七", "捌八", "玖九")) for char in chars}
_UNITS = {"拾": 10, "十": 10, "佰": 100, "百": 100, "仟": 1000, "千": 1000}
_CAPITAL = "零〇壹贰两叁肆伍陆柒捌玖拾佰仟一二三四五六七八九十百千万亿元圆角分整正"
_TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<date>\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?(?!\d))"
    r"|(?P<month>\d{4}(?:[-/]\d{1,2}(?![\d.,%])|\s*年(?:\s*\d{1,2}\s*月)?))"
    r"|(?P<span>\d+)\s*(?P<unit>个工作日|工作日|个月|个自然日|自然日|日历日|天|日|周|月|年)"
    r"|(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)\s*(?P<percent>%|‰)?\s*(?P<scale>亿|万)?\s*(?:元|圆)?"
    rf"|(?P<capital>[{_CAPITAL}]+)"
    r"|(?P<op>[-+*/()])"
    r")"
)


class CalculationError(ValueError):
    """算式读不懂或两边不能比；str(exc) 是给模型和用户看的原因。"""


@dataclass(frozen=True)
class _Span:
    """一段时间。月和年的天数随起点变，工作日还隔着周末和假期，都不折算成固定天数。"""

    days: int = 0
    months: int = 0
    workdays: int = 0

    def range(self) -> tuple[int, int | None]:
        """最少和最多合多少个自然日；含工作日时最多多少天说不准。"""
        low = self.days + self.workdays + self.months * 365 // 12 - (3 if self.months else 0)
        high = self.days + (self.months * 366 + 11) // 12 + (3 if self.months else 0)
        return low, None if self.workdays else high


def operator(op: str) -> str:
    """统一成 OPERATORS 里的写法。"""
    op = _ALIASES.get(str(op).strip(), str(op).strip())
    if op not in OPERATORS:
        raise CalculationError(f"比较符号只能是 {' '.join(OPERATORS)}")
    return op


def evaluate(left: str, op: str, right: str) -> bool:
    """``left op right`` 是否成立。"""
    op = operator(op)
    left, right = _as_percent(left, right), _as_percent(right, left)
    try:
        a, b = _value(left), _value(right)
    except OverflowError as exc:
        raise CalculationError(f"「{left}」或「{right}」超出了能算的范围") from exc
    # “到期日减签订日”是天数，可以直接和“30 天”或 30 比。
    if isinstance(a, _Span) and isinstance(b, Decimal):
        b = _whole_days(b, right)
    elif isinstance(b, _Span) and isinstance(a, Decimal):
        a = _whole_days(a, left)
    if type(a) is not type(b):
        raise CalculationError(f"「{left}」和「{right}」不是同一种量，不能比较")
    if isinstance(a, _Span):
        return _compare_spans(a, op, b)
    if op in ("=", "!=") and isinstance(a, Decimal):
        slack = max(_percent_slack(left, right), _percent_slack(right, left))
        if slack and abs(a - b) <= slack:
            return op == "="
        # 乘除的结果写出来时常按位数舍入，相等按写好的那个数的小数位比；加减和大小比较一律精确。
        for written, computed in ((left, right), (right, left)):
            places = _decimal_places(written)
            if places is not None and re.search(r"[*/×÷]", unicodedata.normalize("NFKC", str(computed))):
                a, b = round(a, places), round(b, places)
                break
    return {"=": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def describe_difference(left: str, right: str) -> str:
    """一个不成立的等式写给人看：两边各是多少。"""
    def side(text: str, other: str) -> str:
        if not re.search(r"[-+*/×÷]", unicodedata.normalize("NFKC", text)):
            return text
        value = _value(_as_percent(text, other))
        if not isinstance(value, Decimal):
            return text
        percent = "%" in unicodedata.normalize("NFKC", text)
        number = f"{round(value * 100 if percent else value, 2):,f}"
        return f"{text} 算得 {number.rstrip('0').rstrip('.') if '.' in number else number}{'%' if percent else ''}"
    return f"{side(left, right)}，不等于 {side(right, left)}"


def _as_percent(text: str, other: str) -> str:
    """「96 / 640 * 100」和「15%」相比时，前者说的也是百分数，去掉多乘的 100。"""
    if not re.fullmatch(r"\s*\d+(?:\.\d+)?\s*[%％]\s*", str(other)):
        return text
    return re.sub(r"(?<=[\d)）])\s*[*×]\s*100\s*[%％]?\s*$", "", str(text)) if re.search(r"[/÷]", str(text)) else text


def _percent_slack(text: str, total: str) -> Decimal:
    """几个带小数的占比相加时，舍入误差最多有多少：38.7% + 34.9% + 26.3% 合计 99.9%，不算和 100% 不符。

    写到小数位的占比几乎都是舍入来的，每个最多差末位的一半；整数的百分数（如付款比例）按精确值。
    漏写 % 的，只认都带小数、合计正好写作 100 的。
    """
    number = r"\s*(\d+(?:\.\d+)?)\s*"
    text, total = (unicodedata.normalize("NFKC", str(value)) for value in (text, total))
    if re.fullmatch(rf"{number}%(?:\s*\+{number}%)+\s*", text):
        scale = 2
    elif re.fullmatch(r"\s*100(?:\.0+)?\s*", total) and re.fullmatch(r"\s*\d+\.\d+(?:\s*\+\s*\d+\.\d+)+\s*", text):
        scale = 0
    else:
        return Decimal(0)
    return sum((Decimal(5).scaleb(-len(places) - 1 - scale) for places in re.findall(r"\.(\d+)", text)), Decimal(0))


def _whole_days(value: Decimal, text: str) -> _Span:
    if value != value.to_integral_value():
        raise CalculationError(f"「{text}」不是整数天，不能和时长比较")
    return _Span(days=int(value))


def _compare_spans(a: _Span, op: str, b: _Span) -> bool:
    """单位相同直接比；不同时只在怎么折算结论都一样时回答，如 45 天一定超过 1 个月。"""
    if op in ("=", "!="):
        if a == b:
            return op == "="
        if (a.months, a.workdays) == (b.months, b.workdays):
            return op == "!="
    elif (a.months, a.workdays) == (b.months, b.workdays):
        return {"<": a.days < b.days, "<=": a.days <= b.days, ">": a.days > b.days, ">=": a.days >= b.days}[op]
    elif (a.days, a.workdays) == (b.days, b.workdays):
        return {"<": a.months < b.months, "<=": a.months <= b.months, ">": a.months > b.months, ">=": a.months >= b.months}[op]
    elif (a.days, a.months) == (b.days, b.months):
        return {"<": a.workdays < b.workdays, "<=": a.workdays <= b.workdays,
                ">": a.workdays > b.workdays, ">=": a.workdays >= b.workdays}[op]
    (low_a, high_a), (low_b, high_b) = a.range(), b.range()
    if high_a is not None and high_a < low_b:
        return op in ("<", "<=", "!=")
    if high_b is not None and high_b < low_a:
        return op in (">", ">=", "!=")
    raise CalculationError("这两个时长的单位不同，长短要看从哪天起算，请写成日期加时长")


def _decimal_places(text: str) -> int | None:
    """单独写好的一个数精确到第几位小数，38.7% 是 3；算式和写不到个位的数（30万）返回 None，按精确值比。"""
    match = re.fullmatch(r"\s*[\d,]+(?:\.(\d+))?\s*(%|‰)?\s*(亿|万)?\s*(?:元|圆)?\s*",
                         unicodedata.normalize("NFKC", str(text)))
    if not match:
        return None
    places = len(match[1] or "") + {"%": 2, "‰": 3}.get(match[2], 0) - {"万": 4, "亿": 8}.get(match[3], 0)
    return places if places >= 0 else None


def _value(text: str):
    source = unicodedata.normalize("NFKC", str(text)).replace("×", "*").replace("÷", "/").replace("−", "-")
    for mark in ("人民币", "¥", "￥", "$", "€", "RMB", "CNY", "USD"):
        source = source.replace(mark, "")
    source = source.strip()
    if not source or len(source) > MAX_EXPRESSION_CHARS:
        raise CalculationError("算式是空的或太长")
    tokens = _tokenize(source, text)
    try:
        with localcontext() as context:
            context.prec = 50
            value, rest = _sum(tokens)
    except (DivisionByZero, InvalidOperation) as exc:
        raise CalculationError(f"「{text}」算不出来") from exc
    if rest:
        raise CalculationError(f"「{text}」不是一个完整的算式")
    return value


def _tokenize(source: str, original: str) -> list:
    tokens = []
    position = 0
    while position < len(source):
        match = _TOKEN.match(source, position)
        if not match:
            if not source[position:].strip():
                break
            raise CalculationError(f"「{original}」里有读不懂的部分：{source[position:position + 20]}")
        position = match.end()
        tokens.append(_token(match, original))
    return tokens


def _token(match: re.Match, original: str):
    if match["date"]:
        year, month, day = (int(part) for part in re.findall(r"\d+", match["date"]))
        try:
            return date(year, month, day)
        except ValueError as exc:
            raise CalculationError(f"「{match['date'].strip()}」不是有效的日期") from exc
    if match["month"]:
        text = match["month"]
        if re.search(r"[-/]", text) and not 1 <= int(re.split(r"[-/]", text)[1]) <= 12:
            raise CalculationError(f"「{text}」的减号两边要加空格")
        raise CalculationError(f"「{text}」看不出是哪一天：日期写到日，减法在减号两边加空格")
    if match["span"]:
        count, unit = int(match["span"]), match["unit"]
        if count > 100_000:
            raise CalculationError(f"「{original}」里的时长太长")
        if unit.endswith("工作日"):
            return _Span(workdays=count)
        if unit in ("个月", "月"):
            return _Span(months=count)
        if unit == "年":
            return _Span(months=count * 12)
        return _Span(days=count * 7 if unit == "周" else count)
    if match["number"]:
        number = Decimal(match["number"].replace(",", ""))
        if match["percent"]:
            number /= 100 if match["percent"] == "%" else 1000
        return number * {"万": 10_000, "亿": 100_000_000}.get(match["scale"], 1)
    if match["capital"]:
        return _capital_amount(match["capital"], original)
    return match["op"]


def _capital_amount(text: str, original: str) -> Decimal:
    """中文大写金额 → 数字，如「壹佰贰拾万零伍佰元整」。"""
    billions = thousands = section = Decimal(0)  # 亿以上、万到亿之间、万以下
    digit: int | None = None
    unit = 10  # 当前这个数字前面最近的单位；百以上后面直接跟个位（一百二）读法不定
    fraction = Decimal(0)

    def settle() -> int:
        if digit and unit > 10:
            raise CalculationError(f"「{text}」的读法不确定，请改写成阿拉伯数字")
        return digit or 0

    for char in text:
        if char in _DIGITS:
            if digit:
                raise CalculationError(f"「{text}」不是金额的写法，请改写成阿拉伯数字")
            digit = _DIGITS[char]
            if not digit:
                unit = 10
        elif char in _UNITS:
            unit = _UNITS[char]
            section += (digit or 1) * unit
            digit = None
        elif char == "万":
            thousands += (section + settle()) * 10_000
            section, digit, unit = Decimal(0), None, 10_000
        elif char == "亿":
            billions += (thousands + section + settle()) * 100_000_000
            thousands, section, digit, unit = Decimal(0), Decimal(0), None, 100_000_000
        elif char in "元圆":
            section += settle()
            digit, unit = None, 10
        elif char in "角分":
            fraction += Decimal(digit or 0) / (10 if char == "角" else 100)
            digit = None
    value = billions + thousands + section + settle() + fraction
    if not any(char in _DIGITS or char in _UNITS for char in text):
        raise CalculationError(f"「{original}」里的「{text}」不是金额")
    return value


def _sum(tokens: list):
    value, rest = _product(tokens)
    while rest and rest[0] in ("+", "-"):
        op = rest[0]
        other, rest = _product(rest[1:])
        value = _add(value, other, op)
    return value, rest


def _product(tokens: list):
    value, rest = _factor(tokens)
    while rest and rest[0] in ("*", "/"):
        op = rest[0]
        other, rest = _factor(rest[1:])
        if not (isinstance(value, Decimal) and isinstance(other, Decimal)):
            raise CalculationError("只有数字能相乘、相除")
        value = value * other if op == "*" else value / other
    return value, rest


def _factor(tokens: list):
    if not tokens:
        raise CalculationError("算式不完整")
    head, rest = tokens[0], tokens[1:]
    if head == "(":
        value, rest = _sum(rest)
        if not rest or rest[0] != ")":
            raise CalculationError("括号不配对")
        return value, rest[1:]
    if head in ("+", "-"):
        value, rest = _factor(rest)
        if not isinstance(value, Decimal):
            raise CalculationError("只有数字能带正负号")
        return (-value if head == "-" else value), rest
    if isinstance(head, str):
        raise CalculationError("算式不完整")
    return head, rest


def _add(value, other, op: str):
    sign = 1 if op == "+" else -1
    if isinstance(value, Decimal) and isinstance(other, Decimal):
        return value + sign * other
    if isinstance(value, _Span) and isinstance(other, _Span):
        return _Span(value.days + sign * other.days, value.months + sign * other.months,
                     value.workdays + sign * other.workdays)
    if isinstance(value, date) and isinstance(other, _Span):
        if other.workdays:
            raise CalculationError("工作日要看节假日安排，算不出是哪一天")
        return _shift(value, sign * other.months) + timedelta(days=sign * other.days)
    if isinstance(value, date) and isinstance(other, date) and op == "-":
        return _Span(days=(value - other).days)
    raise CalculationError("日期只能加减时长，或两个日期相减")


def _shift(start: date, months: int) -> date:
    """加减月份；目标月没有这一天时取月末。"""
    index = start.year * 12 + start.month - 1 + months
    year, month = divmod(index, 12)
    if not 1 <= year <= 9999:
        raise CalculationError("日期超出范围")
    return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))
