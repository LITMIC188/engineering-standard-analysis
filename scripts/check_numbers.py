#!/usr/bin/env python3
"""原文/译文参数硬校验工具（V3-03，#33）。

纯 Python 标准库 CLI，零第三方依赖。

确定性抽取原文（``source``）与译文/提炼内容（``target``）中的数值、
正负号、比较符与工程单位，按多重集（``Counter``）逐类比对；任一类
不一致都生成带 ``id`` 与 ``pdf_page`` 定位的告警，绝不静默吞掉。

无歧义等价写法先规范化再比对，避免误报：``<=`` 与 ``≤``、``>=`` 与
``≥``、``℃`` 与 ``°C``、希腊字母 ``μ`` 与微符号 ``µ``，以及
``1.5e-3`` / ``1.5×10^-3`` / ``1.5 × 10⁻³`` 等科学计数法。
单位大小写严格敏感：``MPa`` 与 ``kPa``、``MPa`` 与 ``mPa``、
``mA`` 与 ``MA`` 均判为不一致。
"""

import argparse
import json
import re
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

# 全角/异体符号到等价 ASCII 的无歧义映射（不做 NFKC，避免误伤上标等）。
_CHAR_MAP = str.maketrans(
    {
        "０": "0", "１": "1", "２": "2", "３": "3", "４": "4",
        "５": "5", "６": "6", "７": "7", "８": "8", "９": "9",
        "＋": "+", "－": "-", "−": "-", "＜": "<", "＞": ">",
        "＝": "=", "％": "%", "．": ".", "，": ",",
        " ": " ", " ": " ", " ": " ",
        "≦": "≤", "≧": "≥", "Ω": "Ω",
    }
)

_SUPERSCRIPT_MAP = str.maketrans(
    {
        "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
        "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
        "⁻": "-", "⁺": "+",
    }
)

# 数字本体：千分位、整数、小数（可无整数部分）。
_NUMBER_BODY = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d*)?|\.\d+)"

# 科学计数法：1.5e-3 / 1.5×10^-3 / 1.5 × 10⁻³ / 10^-3。
_SCIENTIFIC_RE = re.compile(
    r"(?P<mantissa>" + _NUMBER_BODY + r")\s*[×xX*]\s*10\s*"
    r"(?:\^\s*(?P<exp_caret>[+-]?\d+)|(?P<exp_super>[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))"
    r"|(?P<e_mantissa>" + _NUMBER_BODY + r")[eE](?P<e_exp>[+-]?\d+)"
    r"|(?<![\d.])10\s*(?:\^\s*(?P<pow_exp>[+-]?\d+)"
    r"|(?P<pow_super>[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))"
)

_NUMBER_RE = re.compile(
    r"(?P<number>" + _NUMBER_BODY + r")(?P<percent>\s*%)?"
)

_COMPARATOR_RE = re.compile(r"<=|>=|≤|≥|<|>")
_COMPARATOR_CANON = {"<=": "≤", ">=": "≥", "≤": "≤", "≥": "≥", "<": "<", ">": ">"}

# 正负号：紧贴数字的 + / - / ±（± 后可有空格）。前一字符为字母、数字、
# 小数点或 ^ 时不算符号，借此排除条款号连字符（如 10524-1）、
# 科学计数法指数符号（如 1.5e-3、10^-3）等非正负号用法。
_SIGN_RE = re.compile(r"(?<![0-9A-Za-z.^])(?P<sign>[+\-±])(?:(?=\d)|\s(?=\d))")

# 工程单位（大小写严格敏感）。长单位优先，避免 L/min 被拆成 L + min。
_UNITS = [
    # 复合单位
    "mL/min", "L/min", "l/min", "mL/h", "L/h", "m³/h", "m3/h",
    "mg/L", "g/L", "mol/L", "mmol/L",
    "N·m", "N*m", "kN·m", "m/s", "km/h", "mm/min", "m/min", "r/min",
    "mm²", "cm²", "m²", "mm³", "cm³", "m³",
    # 压力
    "MPa", "kPa", "mPa", "GPa", "hPa", "Pa", "mbar", "bar", "psi", "mmHg", "atm",
    # 长度
    "µm", "μm", "nm", "mm", "cm", "km",
    # 电气
    "kV", "mV", "MV", "kA", "mA", "µA", "μA", "MA",
    "kW", "mW", "MW", "kΩ", "MΩ", "mΩ", "Ω",
    "kHz", "MHz", "GHz", "Hz",
    # 温度
    "°C", "℃", "°F", "℉",
    # 力 / 质量 / 体积 / 时间 / 浓度 / 其他
    "kN", "kg", "mg", "µg", "μg", "mL", "µL", "μL",
    "ms", "µs", "μs", "ns", "min", "ppm", "ppb", "rpm", "dB", "rad", "°",
    # 单字母单位：歧义大（如英文冠词 A），仅在紧跟数值时才认，见下。
    "m", "A", "V", "W", "K", "N", "s", "h", "g", "L", "l", "t",
]
_SINGLE_LETTER_UNITS = {"m", "A", "V", "W", "K", "N", "s", "h", "g", "L", "l", "t"}

_UNIT_RE = re.compile(
    r"(?<![A-Za-zµμΩ°])("
    + "|".join(re.escape(unit) for unit in sorted(_UNITS, key=len, reverse=True))
    + r")(?![A-Za-zµμΩ°/%·])"
)


def _normalize_text(text):
    # "+/-" 与 "±"、"m3/h" 与 "m³/h" 等无歧义等价写法先统一。
    text = text.translate(_CHAR_MAP).replace("+/-", "±")
    for plain, canonical in (
        ("m3/h", "m³/h"), ("mm2", "mm²"), ("cm2", "cm²"), ("m2", "m²"),
        ("mm3", "mm³"), ("cm3", "cm³"), ("m3", "m³"),
    ):
        text = re.sub(
            r"(?<![A-Za-z])" + re.escape(plain) + r"(?![A-Za-z0-9])",
            canonical,
            text,
        )
    return text


def _canonical_decimal(value):
    """Decimal -> 无冗余零的定点字符串（15、15.0、1.5e1 均为 '15'）。"""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _scientific_value(mantissa_text, exponent):
    try:
        mantissa = Decimal(mantissa_text.replace(",", ""))
    except InvalidOperation:
        return None
    if abs(exponent) > 999:
        # 极端指数不展开，避免生成巨型字符串；保留规范化科学计数形式。
        return f"{_canonical_decimal(mantissa)}e{exponent}"
    return _canonical_decimal(mantissa * (Decimal(10) ** exponent))


def extract_numbers(text):
    """抽取数值 token 列表（百分比带 % 后缀，科学计数法已展开规范化）。"""
    tokens = []
    masked = list(text)

    for match in _SCIENTIFIC_RE.finditer(text):
        if match.group("mantissa") is not None:
            mantissa = match.group("mantissa")
            if match.group("exp_caret") is not None:
                exponent = int(match.group("exp_caret"))
            else:
                exponent = int(match.group("exp_super").translate(_SUPERSCRIPT_MAP))
        elif match.group("e_mantissa") is not None:
            mantissa = match.group("e_mantissa")
            exponent = int(match.group("e_exp"))
        else:
            mantissa = "1"
            if match.group("pow_exp") is not None:
                exponent = int(match.group("pow_exp"))
            else:
                exponent = int(match.group("pow_super").translate(_SUPERSCRIPT_MAP))
        value = _scientific_value(mantissa, exponent)
        if value is not None:
            if re.match(r"\s*%", text[match.end():]):
                value += "%"
            tokens.append(value)
            # 遮罩已消费的科学计数法，避免指数里的 10 / 3 被重复抽取。
            for index in range(match.start(), match.end()):
                masked[index] = " "

    for match in _NUMBER_RE.finditer("".join(masked)):
        try:
            value = Decimal(match.group("number").replace(",", ""))
        except InvalidOperation:
            continue
        token = _canonical_decimal(value)
        if match.group("percent"):
            token += "%"
        tokens.append(token)
    return tokens


def extract_signs(text):
    signs = []
    for match in _SIGN_RE.finditer(text):
        # 符号前（跳过空格）是数字时多为范围/运算连接符
        # （如 "5 - 10"、"5 + 10"），不算正负号。
        before = text[:match.start()].rstrip()
        if before and before[-1].isdigit():
            continue
        signs.append(match.group("sign"))
    return signs


def extract_comparators(text):
    comparators = []
    for match in _COMPARATOR_RE.finditer(text):
        token = match.group()
        # 箭头 "->" / "<-" 中的尖括号不是比较符。
        if token == ">" and match.start() > 0 and text[match.start() - 1] == "-":
            continue
        if token == "<" and text[match.end():match.end() + 1] == "-":
            continue
        comparators.append(_COMPARATOR_CANON[token])
    return comparators


def _canonical_unit(unit):
    unit = unit.replace("℃", "°C").replace("℉", "°F")
    unit = unit.replace("μ", "µ")  # 希腊 mu 与微符号等价
    unit = unit.replace("N*m", "N·m")
    return unit


def extract_units(text):
    units = []
    for match in _UNIT_RE.finditer(text):
        unit = match.group(1)
        if unit in _SINGLE_LETTER_UNITS:
            # 单字母单位必须紧跟数值（可隔空格），否则多半是英文单词/冠词。
            before = text[:match.start()].rstrip()
            if not before or not (before[-1].isdigit() or before[-1] in ".%)"):
                continue
        units.append(_canonical_unit(unit))
    return units


_EXTRACTORS = [
    ("number", "数值", extract_numbers),
    ("sign", "正负号", extract_signs),
    ("comparator", "比较符", extract_comparators),
    ("unit", "单位", extract_units),
]


def check_pair(record):
    """比对一条对照记录，返回告警列表（每类不一致一条）。"""
    source = _normalize_text(record["source"])
    target = _normalize_text(record["target"])
    warnings = []
    for category, label, extractor in _EXTRACTORS:
        source_tokens = extractor(source)
        target_tokens = extractor(target)
        source_counter = Counter(source_tokens)
        target_counter = Counter(target_tokens)
        if source_counter == target_counter:
            continue
        missing = sorted((source_counter - target_counter).elements())
        extra = sorted((target_counter - source_counter).elements())
        details = []
        if missing:
            details.append(f"译文缺少/不一致：{', '.join(missing)}")
        if extra:
            details.append(f"译文多出/不一致：{', '.join(extra)}")
        warnings.append(
            {
                "id": record.get("id", ""),
                "pdf_page": record.get("pdf_page"),
                "section": record.get("section"),
                "category": category,
                "message": f"{label}不一致（{'；'.join(details)}）",
                "source_tokens": source_tokens,
                "target_tokens": target_tokens,
            }
        )
    return warnings


def load_pairs(input_path):
    """读取并校验输入 JSON，失败时抛出 ValueError（中文报错）。"""
    path = Path(input_path)
    if not path.is_file():
        raise ValueError(f"输入文件不存在：{input_path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取输入文件：{input_path}（{exc}）") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"输入文件不是合法 JSON：{input_path}（{exc}）") from exc

    if isinstance(data, dict):
        pairs = data.get("pairs")
        if not isinstance(pairs, list):
            raise ValueError('输入 JSON 对象必须包含 "pairs" 数组')
    elif isinstance(data, list):
        pairs = data
    else:
        raise ValueError('输入 JSON 必须是 {"pairs": [...]} 或顶层数组 [...]')

    for index, record in enumerate(pairs):
        if not isinstance(record, dict):
            raise ValueError(f"第 {index + 1} 条对照记录不是 JSON 对象")
        for field in ("source", "target"):
            if field not in record:
                raise ValueError(
                    f"第 {index + 1} 条对照记录（id={record.get('id', '?')}）"
                    f"缺少必需字段 {field}"
                )
            if not isinstance(record[field], str):
                raise ValueError(
                    f"第 {index + 1} 条对照记录（id={record.get('id', '?')}）"
                    f"的 {field} 必须是字符串"
                )
    return pairs


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="check_numbers.py",
        description=(
            "原文/译文参数硬校验：确定性比对数值、正负号、比较符与工程单位"
            "（大小写敏感），不一致时输出带 id 与 pdf_page 定位的告警。"
        ),
    )
    parser.add_argument("input_json", help='待校验对照 JSON 文件路径（{"pairs": [...]} 或 [...]）')
    parser.add_argument(
        "--out",
        metavar="REPORT_JSON",
        help="可选：将 UTF-8 JSON 报告同时写入该文件",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="可选：有告警（warning_count > 0）时返回非 0 退出码（默认返回 0）",
    )
    return parser.parse_args(argv)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    args = parse_args(argv)
    try:
        pairs = load_pairs(args.input_json)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    warnings = []
    for record in pairs:
        warnings.extend(check_pair(record))

    report = {
        "ok": not warnings,
        "checked_pairs": len(pairs),
        "warning_count": len(warnings),
        "warnings": warnings,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)

    if args.out:
        out_path = Path(args.out)
        try:
            if out_path.parent and str(out_path.parent) not in ("", "."):
                out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"错误：无法写入报告文件：{args.out}（{exc}）", file=sys.stderr)
            return 1

    if args.strict and warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
