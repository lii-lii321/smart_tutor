"""
AI 解析服务：DeepSeek 文本提取 + 高德地图地理编码。
"""

import asyncio
import hashlib
import json
import logging
import re

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from config import settings
from services.calculator import calculate_info_fee
from utils.geo import haversine_distance
from utils.masking import mask_contact_info

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是一个专业的家教中介信息提取助手。从用户输入的微信聊天文本中，提取所有家教订单信息。

对于每条订单，提取以下字段：
1. raw_id: 原文编号，保留字母与数字的完整组合，去掉表情和 # 活动后缀：
   - "✨✨2026081023" → "2026081023"；"涨分🐶410" → "涨分410"
   - "华风编号1186" → "1186"；"华风编号：611（新）" → "611"
   - "成都 20262303D5" → "20262303D5"；"CD2026101302" → "CD2026101302"
   - "s7079#一对二" → "s7079"（# 后是活动/折扣标签，不属于编号）
   - "#新单 【编号】011454" → "011454"；"南京MG7139" → "MG7139"
   - 文案式发布（如"240401\n二年级辅导作业…"）首行短串即编号 → "240401"
   - 确实无编号则生成 "ITEM-01"（多条时依次 ITEM-02 递增）
2. grade_subject: 年级与科目（如 "初三数学"、"大一高数"，用原文表述）
3. requirements: 对教员的要求，合并"要求"和"性别"字段（如 "985男大学生有经验，女生"）
4. price_total: 原始薪资文本，原样保留（如 "70-100/h"、"自带价"、"100/h"）
5. base_price: 每次课（按2h标准）的最高薪资，为数字。
   - "160-200/2h" → base_price=200
   - "70-100/h" 按2h算 → base_price=200
   - "100/h" 按2h算 → base_price=200
   - "自带价" 或无法提取 → base_price=0
6. weekly_frequency: 每周上课次数（数字，默认1。从"一周N次/上N休M/共N次课"推算）
7. is_summer_vacation: 是否暑期/寒假密集单（布尔，出现"暑假/暑期/寒假/密集/8月集中"等词为true）
8. address: 地址按原文城市补全城市名：
   - 地址含成都市区县（如"郫都区""双流区"）或明确成都地标 → 补"成都市"
   - 地址含其他城市（如"自贡市""南京市""镇江市"）→ 补该城市，绝不默认成都
   - 完全没有城市线索 → 保持原样，不要猜测城市
   重要：若标注了"#线上"或"线上教学"或地址明确指出"线上"，address 设为空字符串 ""。
   "学生上门"表示学生来老师处上课，不要把这部分填为 address，应提取学生的实际住址。
9. subway_remark: 地铁/交通备注，无则为null
10. lesson_count: 总课次数（数字。从"15次/共12次课/暑假15次"提取），无则为null
11. lesson_hours: 每次课时长（数字，默认2。从"上课时长：2h/两个小时"提取）

**输出格式**（纯JSON对象，无markdown）：
{"orders":[{"raw_id":"✨✨2026081023","grade_subject":"大一高数","requirements":"数学专业研究生，女生","price_total":"自带价","base_price":0,"weekly_frequency":2,"is_summer_vacation":true,"address":"成都市郫都区","subway_remark":null,"lesson_count":15,"lesson_hours":2}]}"""


ORDER_HEADER_HINTS = ("家教", "订单")
ORDER_LABELS = {
    "address": (
        "联系地址",
        "学员地址",
        "学生地址",
        "地址",
        "住址",
        "上课地点",
        "授课地点",
        "辅导地点",
        "上课地址",
        "小区地址",
        "家庭地址",
    ),
    "grade": (
        "年级性别",
        "学生年级及性别",
        "孩子年级及性别",
        "学员年级及性别",
        "学生年级",
        "年级",
        "学生信息",
        "孩子年级",
        "年级/性别",
        "学生年级性别",
        "学生性别",
    ),
    "subject": (
        "辅导的科目及情况",
        "辅导科目及情况",
        "辅导科目",
        "补习科目",
        "需要科目",
        "需求科目",
        "学生科目",
        "科目",
        "辅导内容",
        "补习内容",
        "教学科目",
    ),
    "requirements": (
        "教员要求",
        "老师要求",
        "对老师的要求",
        "对老师要求",
        "教师要求",
        "要求",
        "老师条件",
        "教员条件",
        "学员情况",
        "学生情况",
        "学生水平",
    ),
    "time": (
        "上课时间安排",
        "时间安排",
        "补习时间",
        "上课时间",
        "上课安排",
        "授课时间",
        "可上课时间",
        "上课频率",
    ),
    "price": (
        "老师报酬",
        "薪资待遇",
        "老师薪水",
        "薪水",
        "薪资报价",
        "薪资",
        "课时费",
        "薪酬",
        "费用",
        "课酬",
        "教师待遇",
    ),
}

SOURCE_PROFILE_MARKERS = {
    "标准字段单": ("联系地址", "年级性别", "辅导科目", "时间安排", "薪资待遇"),
    "简版家教单": ("地址", "科目", "要求", "课酬"),
    "微信自然语言": ("想找", "辅导", "上门", "家教", "小时"),
}


def _detect_source_profile(raw_text: str) -> str:
    scores = {
        name: sum(1 for marker in markers if marker in raw_text)
        for name, markers in SOURCE_PROFILE_MARKERS.items()
    }
    best_name, best_score = max(scores.items(), key=lambda item: item[1])
    return best_name if best_score >= 2 else "通用微信格式"


_PRICE_DASH_VARIANTS = ("—", "–", "―", "－", "~", "～")


def _normalize_price_text(price_total: str) -> str:
    """薪资原文归一（只影响价格提取，price_total 原文保持原样入库）：
    单位口语（一小时/每小时/半个小时）、元字、全角与变体连接符（—～--）。
    所有替换以空格作边界："180元2小时"去元后是"180 2小时"而非焊成"1802小时"，
    "150-280一小时"同样不得焊成"150-2801小时"——焊接数字=价格灾难。"""
    text = str(price_total).strip().replace("元", " ")
    text = text.replace("每小时", " /1小时")
    text = text.replace("半个小时", " 0.5小时").replace("半小时", " 0.5小时")
    text = text.replace("两个小时", " 2小时").replace("两小时", " 2小时")
    text = text.replace("一个小时", " 1小时").replace("一小时", " 1小时")
    for ch in _PRICE_DASH_VARIANTS:
        text = text.replace(ch, "-")
    return re.sub(r"\s+", " ", re.sub(r"-{2,}", "-", text)).strip()


def _extract_base_price(price_total: str, lesson_hours: float = 2) -> float:
    """
    从原始薪资文本中提取每次课（按 lesson_hours 小时口径）的最高薪资。
    只处理明确按“小时/次”计价的文本；月薪/日薪/分层报价（多小时位）等
    无法单值表达的形态一律返回 0，统一留给人工确认。
    无数字的"自带价/老师报价"同样落 0，不需要专门关键词拦截。
    """
    text = _normalize_price_text(price_total)

    # 分层/分段报价（如 "本科:60/h 211:70/h"、"周中120/2h，周末140/2h"）：
    # 含多个小时位即无法折算成单值，交人工
    if (
        len(
            re.findall(
                r"\d+(?:\.\d+)?\s*/?\s*(?:\d+(?:\.\d+)?\s*)?(?:[hH]|个?小时)",
                text,
            )
        )
        > 1
    ):
        return 0.0

    # 明确按次计费：200/次、200元/次（按次单价原样采用，不折算）
    per_count = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(?:次|每次)", text)
    if per_count:
        return float(per_count.group(1))

    # 按小时区间：80/小时、70-100/h、160-200/2h（"65-70/1小时"归一后同样命中；
    # 分隔符含 ～/—/至 全半角变体）。区间取均值（2026-11-16 定案，与推荐模块
    # "区间取均值"口径一致）：纯区间价是微信群常态，按均值直接上架+地图展示，
    # 不再压人工；一对多歧义由 _pricing_ambiguities 单独拦截
    range_match = re.search(
        r"(\d+(?:\.\d+)?)\s*[~～\-—–至]{1,2}\s*(\d+(?:\.\d+)?)\s*/?\s*(?:(\d+(?:\.\d+)?)\s*)?(?:[hH]|个?小时)",
        text,
        flags=re.IGNORECASE,
    )
    if range_match:
        low = float(range_match.group(1))
        high = float(range_match.group(2))
        hours = float(range_match.group(3) or 1)
        if hours in (1, 2):
            return round((low + high) / 2 / hours * lesson_hours, 2)
        return 0.0

    # 单值小时价：斜杠可省略（"100/1小时"与"80 1小时"式自然语言均命中）
    single_match = re.search(
        r"(\d+(?:\.\d+)?)\s*/?\s*(?:(\d+(?:\.\d+)?)\s*)?(?:[hH]|个?小时)",
        text,
        flags=re.IGNORECASE,
    )
    if single_match:
        val = float(single_match.group(1))
        hours = float(single_match.group(2) or 1)
        if hours in (1, 2):
            return round(val / hours * lesson_hours, 2)
        return 0.0

    return 0.0


def _is_online_order(item: dict) -> bool:
    text = " ".join(
        str(item.get(key) or "")
        for key in ("raw_text", "grade_subject", "requirements", "address", "subway_remark")
    )
    return any(token in text for token in ("#线上", "线上教学", "线上授课", "网课", "线上"))


def _looks_like_order_text(text: str) -> bool:
    normalized = text.strip()
    if not normalized:
        return False
    order_signals = (
        "学员地址",
        "学生地址",
        "地址",
        "辅导科目",
        "补习科目",
        "需求科目",
        "学生科目",
        "科目",
        "联系地址",
        "住址",
        "年级性别",
        "学生年级",
        "时间安排",
        "上课时间安排",
        "补习时间",
        "教员要求",
        "对老师要求",
        "对老师的要求",
        "老师薪水",
        "薪资待遇",
        "老师报酬",
        "报酬",
        "薪资",
        "课时费",
        "薪酬",
        "费用",
        "学员情况",
        "学生情况",
        "孩子情况",
        "上课地点",
        "授课地点",
        "辅导地点",
        "上课地址",
        "小区地址",
        "辅导内容",
        "补习内容",
        "课酬",
        "教师待遇",
    )
    non_order_signals = ("招聘线上暑假工", "小助手", "转发家教信息")
    if any(signal in normalized for signal in non_order_signals):
        return False
    return sum(1 for signal in order_signals if signal in normalized) >= 2


def _label_value(block: str, labels: tuple[str, ...]) -> str:
    """兼容全角冒号、半角冒号、空格分隔和标签包裹符（含『』书名号式家庭单）。"""
    for line in block.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        for label in sorted(labels, key=len, reverse=True):
            pattern = rf"^[【\[#(（『\s]*{re.escape(label)}[】\]#)）』\s]*(?:[：:]\s*|\s+)(.+)$"
            match = re.match(pattern, candidate)
            if match:
                return _clean_value(match.group(1))
    return ""


def _clean_value(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" ，,。；;")


def _clean_order_id(value: str) -> str:
    value = re.sub(r"\s+", "", value)
    value = value.split("#", 1)[0]
    return value.strip(" 【】[]()（）#：:，,。；;")


def _is_order_header_line(text: str) -> bool:
    normalized = re.sub(r"\s+", "", text)
    if not normalized:
        return False
    if any(signal in normalized for signal in ("转发家教信息", "小助手", "群里转发")):
        return False
    return "家教" in normalized and re.search(r"\d{4,}", normalized) is not None


def _looks_like_header_line(text: str) -> bool:
    """广义订单头（用于分块）：原"家教+编号"规则之外，兼容真实群里更多形态——
    - 无冒号短行 + 6 位以上连续数字（如"成都 20262208D12"、"成都20262207DD2"）；
    - 独立短编号（如"hsjj0704"，无"家教"字样的历史编号习惯）。
    含冒号的行是字段内容（如"电话：183..."），永不视为标题，防止把订单内容切开。"""
    if _is_order_header_line(text):
        return True
    normalized = re.sub(r"\s+", "", text)
    if not normalized or len(normalized) > 40:
        return False
    if "：" in normalized or ":" in normalized:
        return False
    if re.search(r"\d{6,}", normalized):
        return True
    return bool(re.fullmatch(r"[A-Za-z\u4e00-\u9fa5]{0,10}\d{3,8}", normalized))


def _bracket_id_of(line: str) -> str | None:
    """行首【编号】标签（微信群转发最常见形态，如"【NIT-001】五年级 数学"）。
    两类排除：【急聘】电话：138...（括号内含冒号的字段强调行）与
    【年级性别】：新初三（括号后紧跟字段冒号的字段标签行）——后者在
    "成都家教"群里是正文结构，当编号会夺走真编号并切碎订单块。"""
    stripped = line.strip()
    match = re.match(r"^【([^】]{1,20})】(.*)$", stripped)
    if not match:
        return None
    inner, rest = match.group(1), match.group(2)
    if "：" in inner or ":" in inner:
        return None
    if "：" in rest or ":" in rest:
        return None
    return _clean_order_id(inner) or None


def _code_label_line(line: str) -> str | None:
    """"编号：CD2026110902"式编号字段行（真实群高频形态，一条消息常连贴多个编号）。
    值需含 ≥4 位连续数字（排除"编号：见群公告"类），一行一个编号才算边界；
    "编号：xxx，编号：yyy"同行多编号不切（该行是摘要体，交给 AI 语义切）。
    返回编号值；非编号行返回 None。"""
    stripped = line.strip()
    # 【编号】：xxx 括号变体（2026-11-27 小林老师格式实测）：剥掉外层括号后同规则判定
    bracketed = re.match(r"^【([^】]*)】\s*[:：]?\s*(.*)$", stripped)
    if bracketed:
        label, value = bracketed.group(1).strip(), bracketed.group(2).strip()
        if re.fullmatch(r"编\s*号", label):
            match = re.match(r"(.+)$", value)
            if match:
                inner = match.group(1).strip()
                # 行内 # 注释是元标记（#寒假预定/#月薪单），逗号注释曾把整行判成
                # 多编号行而丢块边界，正文并进上一单（2026-11-27 CDY20261111 实测）
                inner = re.split(r"[#＃]", inner, maxsplit=1)[0].strip()
                if re.search(r"[，,、/]", inner) or len(re.sub(r"\s+", "", inner)) > 30:
                    return None
                if not re.search(r"\d{4,}", inner):
                    return None
                cleaned = re.sub(r"^[^\w一-龥]+|[^\w一-龥]+$", "", inner)
                return _clean_order_id(cleaned) or None
        return None
    match = re.match(r"^编\s*号\s*[:：]\s*(.+)$", stripped)
    if not match:
        return None
    value = match.group(1).strip()
    value = re.split(r"[#＃]", value, maxsplit=1)[0].strip()
    # 同行多编号（顿号/逗号/空格分隔）不作为独立块边界
    if re.search(r"[，,、/]", value) or len(re.sub(r"\s+", "", value)) > 30:
        return None
    if not re.search(r"\d{4,}", value):
        return None
    cleaned = re.sub(r"^[^\w一-龥]+|[^\w一-龥]+$", "", value)
    return _clean_order_id(cleaned) or None


def _is_promo_or_section_line(text: str) -> bool:
    """群推广语/分区标题（如"初三英语线上单 要…女老师 @所有人"、"武侯单"、"专职单"）：
    无字段冒号、短、带"单/家教/试课/老师/@任意人"字样。这类行属于下一条订单的导语，
    分块时应作为分隔——否则会拼进上一条订单的块（曾把"线上"关键字污染给线下单）。"""
    stripped = text.strip()
    if not stripped or "：" in stripped or ":" in stripped:
        return False
    normalized = re.sub(r"\s+", "", stripped)
    if len(normalized) > 30:
        return False
    return any(k in normalized for k in ("单", "家教", "试课", "老师", "@"))


def _extract_raw_id(block: str, index: int) -> str:
    # 广义头识别优先（含"成都 20262208D12"/"hsjj0704"等真实形态，保持原行为）；
    # 【编号】标签与"编号：xxx"字段行只在前 3 行内补盲区
    header_line = next((line for line in block.splitlines() if _looks_like_header_line(line)), "")
    if header_line:
        cleaned = re.sub(r"^[^\w一-龥]+|[^\w一-龥]+$", "", header_line.strip())
        return _clean_order_id(cleaned)
    for line in block.splitlines()[:3]:
        bracket_id = _bracket_id_of(line)
        if bracket_id:
            return bracket_id
        code_id = _code_label_line(line)
        if code_id:
            return code_id
    match = re.search(r"\d{5,}", block)
    return match.group(0) if match else f"ITEM-{index:02d}"


def _extract_weekly_frequency(text: str) -> int:
    digit_match = re.search(r"(?:一周|每周|周末|开学后各周末)\D*(\d+)(?:\s*-\s*(\d+))?\s*次", text)
    if digit_match:
        return int(digit_match.group(2) or digit_match.group(1))

    chinese_digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}
    chinese_match = re.search(r"(?:一周|每周|周末)\D*([一二两三四五])\s*次", text)
    if chinese_match:
        return chinese_digits.get(chinese_match.group(1), 1)

    return 1


def _extract_lesson_hours(*texts: str) -> float:
    for text in texts:
        if not text:
            continue
        match = re.search(r"(?:每次|一次|上课|上)\s*(\d+(?:\.\d+)?)\s*(?:小时|h|H)", text)
        if match:
            return max(1.0, float(match.group(1)))
        match = re.search(r"(\d+(?:\.\d+)?)\s*(?:小时|h|H)", text)
        if match:
            return max(1.0, float(match.group(1)))
    return 2.0


def _extract_lesson_count(text: str) -> int | None:
    match = re.search(r"(?:共|总计|一共|暑假)\s*(\d+)\s*(?:次|节|课)", text)
    return int(match.group(1)) if match else None


def _parse_order_block(block: str, index: int, source_profile: str = "通用微信格式") -> dict | None:
    address = _label_value(block, ORDER_LABELS["address"])
    grade = _label_value(block, ORDER_LABELS["grade"])
    subject = _label_value(block, ORDER_LABELS["subject"])
    # 线上判定收窄：只认显式标记（#线上/线上教学/网课）或地址本身为"线上"——
    # 不再扫描整块文本：群导语（"初三英语线上单…"）拼进上一单的块时，
    # 曾把正常线下单误标为线上授课并抹掉其地址（2026-09 真实数据实测）
    is_online = (
        "#线上" in block
        or "线上教学" in block
        or "线上授课" in block
        or "网课" in block
        or bool(address and "线上" in address)
    )
    if (not address and not is_online) or (not grade and not subject):
        return None

    header_line = next((line for line in block.splitlines() if _is_order_header_line(line)), "")
    raw_id = _extract_raw_id(header_line or block, index)
    requirements = _label_value(block, ORDER_LABELS["requirements"]) or _label_value(
        block, ("学员情况", "学生情况", "孩子情况")
    )
    time_text = _label_value(block, ORDER_LABELS["time"])
    price_total = _label_value(block, ORDER_LABELS["price"])
    lesson_hours = _extract_lesson_hours(price_total, time_text, block)
    grade_subject = _clean_value(f"{grade} {subject}" if grade and subject else grade or subject)
    if not grade_subject:
        return None

    base_price = _extract_base_price(price_total, lesson_hours)
    address_value = "线上授课" if is_online else _clean_value(address).replace(".", "")
    missing_fields = []
    if not price_total:
        missing_fields.append("薪资")
    if not requirements:
        missing_fields.append("教员要求")

    return {
        "raw_id": raw_id,
        "raw_text": block.strip(),
        "grade_subject": grade_subject,
        "requirements": _clean_value(requirements),
        "price_total": _clean_value(price_total or "待定"),
        "base_price": base_price,
        "weekly_frequency": _extract_weekly_frequency(time_text or block),
        "is_summer_vacation": any(
            token in (time_text or block) for token in ("暑假", "暑期", "寒假", "8月")
        ),
        "address": address_value,
        "subway_remark": "线上授课" if is_online else None,
        "lesson_count": _extract_lesson_count(time_text or block),
        "lesson_hours": lesson_hours,
        "lng": 104.0668 if is_online else 0.0,
        "lat": 30.5728 if is_online else 0.0,
        "fuzzy_address": address_value,
        "calculated_info_fee": 0.0,
        "deposit_amount": 0.0,
        "balance_amount": 0.0,
        "needs_manual_price": base_price <= 0,
        "parser_source": source_profile,
        "parser_confidence": "high" if address and grade_subject and price_total else "medium",
        "missing_fields": missing_fields,
        "needs_manual_review": bool(missing_fields) or base_price <= 0,
    }


def _is_wechat_timestamp_line(line: str) -> bool:
    """微信群导出的发言时间戳（如"Shmily: 09-17 18:50:20"）：群成员名 + 月-日 时:分:秒。
    是天然的分组边界——不同时段的订单不得拼进同一个块。"""
    return bool(re.match(r"^\S+:\s*\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}:\d{2}", line.strip()))


def _split_labeled_order_blocks(raw_text: str) -> list[str]:
    blocks: list[tuple[str, bool]] = []
    current: list[str] | None = None
    current_is_header_started = False
    saw_header = False
    for line in raw_text.splitlines():
        stripped = line.strip()
        is_separator = (
            _looks_like_header_line(stripped)
            or _bracket_id_of(stripped) is not None
            or _code_label_line(stripped) is not None
            or _is_promo_or_section_line(stripped)
            or _is_wechat_timestamp_line(stripped)
        )
        if is_separator:
            saw_header = saw_header or _looks_like_header_line(stripped)
            if current:
                block = "\n".join(current).strip()
                if block:
                    blocks.append((block, current_is_header_started))
            current = [line]
            current_is_header_started = _looks_like_header_line(stripped)
            continue
        if current is None:
            # 无头文本（无任何标题行）也必须从首个内容行起块——
            # 此前首行被静默丢弃，整段多单会全部丢失（真实数据实测）
            if not stripped:
                continue
            current = [line]
            current_is_header_started = _looks_like_header_line(stripped)
            continue
        current.append(line)

    if current:
        block = "\n".join(current).strip()
        if block:
            blocks.append((block, current_is_header_started))

    kept: list[str] = []
    if not saw_header:
        # 无任何标题行：整段走轻量分段的兜底结果
        candidates = [block for block, _started in blocks]
        for block in candidates:
            if _looks_like_order_text(block) or re.search(
                r"(?:联系地址|学员地址|学生地址|上课地址|地址)[：:]", block
            ):
                kept.append(block)
        return kept

    for block, started_with_header in blocks:
        if _looks_like_order_text(block) or started_with_header:
            kept.append(block)
            continue
        # 散文式订单（无字段标签，仅一句"…地址：成都市…"）信号数不足会被上面的
        # 阈值丢掉——带明确地址标签的块一律保留，转 AI 补齐（AI 提不出则静默跳过）
        if re.search(r"(?:联系地址|学员地址|学生地址|上课地址|地址)[：:]", block):
            kept.append(block)
    return kept


def _parse_labeled_orders(
    raw_text: str, source_profile: str | None = None
) -> tuple[list[dict], list[str]]:
    """轻量解析：返回 (成功订单, 解析失败的块)。
    失败块通常是标签形态未覆盖的真实订单——调用方应转 AI 补齐，而不是静默丢弃。"""
    profile = source_profile or _detect_source_profile(raw_text)
    blocks = _split_labeled_order_blocks(raw_text)
    parsed: list[dict] = []
    failed: list[str] = []
    for index, block in enumerate(blocks, start=1):
        item = _parse_order_block(block, index, profile)
        if item:
            parsed.append(item)
        else:
            failed.append(block)
    return parsed, failed


def _split_wechat_text(raw_text: str, max_chars: int = 3200) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []

    for line in raw_text.splitlines():
        if re.match(r"^\S+:\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", line) and current:
            block = "\n".join(current).strip()
            if _looks_like_order_text(block):
                blocks.append(block)
            current = [line]
        else:
            current.append(line)

    tail = "\n".join(current).strip()
    if _looks_like_order_text(tail):
        blocks.append(tail)

    if not blocks and raw_text.strip():
        blocks = [raw_text.strip()]

    chunks: list[str] = []
    chunk = ""
    for block in blocks:
        if chunk and len(chunk) + len(block) + 2 > max_chars:
            chunks.append(chunk)
            chunk = block
        else:
            chunk = f"{chunk}\n\n{block}".strip()
    if chunk:
        chunks.append(chunk)

    return chunks


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    # 只对网络/传输错误重试；校验类 ValueError 是确定性结果（如文本中确实无订单），
    # 重试只会按原输入重复烧 AI 调用费，局部失败由 parse_wechat_batch 的分段循环兜住
    retry=retry_if_exception_type((json.JSONDecodeError, httpx.HTTPError)),
)
async def _deepseek_once(
    client: httpx.AsyncClient, raw_text: str, source_profile: str
) -> tuple[list[dict], list[str]]:
    # 订单原文含家长手机号/微信/QQ：出境第三方 AI 服务前先掩码。
    # 掩码原地等长替换，不影响科目/地址/薪资提取（AI 提取项均不含联系方式字段）
    resp = await client.post(
        settings.DEEPSEEK_BASE_URL,
        headers={
            "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": "deepseek-chat",
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"来源格式提示：{source_profile}。订单字段可能使用地址、上课地点、辅导地点、科目、辅导内容、课酬、老师待遇等不同叫法，请先按语义归一化，再输出 JSON。\n\n原始文本：\n{mask_contact_info(raw_text)}",
                },
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "max_tokens": 8192,
        },
    )
    resp.raise_for_status()
    data = resp.json()
    content = data["choices"][0]["message"]["content"]
    return _validate_and_parse(content, source_profile, chunk=raw_text)


async def _call_deepseek(
    raw_text: str, source_profile: str = "通用微信格式"
) -> tuple[list[dict], list[str]]:
    """调用 DeepSeek API 解析微信文本，最多重试 3 次；连接池在重试间复用。"""
    async with httpx.AsyncClient(timeout=60) as client:
        return await _deepseek_once(client, raw_text, source_profile)


def _repair_grade_subject(item: dict, chunk: str | None) -> str | None:
    """AI 漏提/提空年级科目时从原文块回补：规则提取器的年级/科目标签是确定性
    信号（价格、编号同理有兜底提取器）。回补失败才跳过该条，不再整段陪葬。"""
    if not chunk:
        return None
    block = extract_order_block(chunk, str(item.get("raw_id") or ""))
    if block is None:
        # 定位不到自身块：仅当段确定只有一单时才敢用整段——
        # 多单段的整段回补会把别的订单的科目安到本单头上
        if _looks_like_multi_order(chunk):
            return None
        block = chunk
    grade = _label_value(block, ORDER_LABELS["grade"])
    subject = _label_value(block, ORDER_LABELS["subject"])
    return _clean_value(f"{grade} {subject}" if grade and subject else grade or subject) or None


def _validate_and_parse(
    content: str, source_profile: str = "AI 兼容解析", chunk: str | None = None
) -> tuple[list[dict], list[str]]:
    """
    校验层：清洗 DeepSeek 输出 → 解析 JSON → 校验必填字段。

    段级容错（2026-10-25）：单条订单的字段问题不再抛异常——此前一条
    「年级科目为空」会让整段的其他订单全部陪葬。现在：缺字段先从原文块
    回补（规则提取器），回补不了只跳过该条并记入 notes；全部跳过才抛
    ValueError（段内确实无可导入订单）。返回 (有效订单, 段内提示)。
    """
    content = content.strip()
    if content.startswith("```"):
        lines = content.split("\n")
        lines = lines[1:] if lines[0].startswith("```") else lines
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines)

    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        # AI 输出派生自含家长联系方式的原文：落日志前先掩码，内部细节不经 422 暴露
        logger.warning("AI 返回无效 JSON：%s", mask_contact_info(content[:200]))
        raise ValueError("AI 返回了无法解析的内容，请稍后重试。") from e

    # json_object 模式强制输出对象，提取 orders/items/data 字段
    if isinstance(data, dict):
        orders = data.get("orders") or data.get("items") or data.get("data")
        if orders is None:
            for key in data:
                if isinstance(data[key], list):
                    orders = data[key]
                    break
            if orders is None:
                logger.warning(
                    "AI 返回的 JSON 中找不到订单数组：%s",
                    mask_contact_info(json.dumps(data, ensure_ascii=False)[:300]),
                )
                raise ValueError("AI 返回的内容中未包含订单，请稍后重试。")
        data = orders

    if not isinstance(data, list):
        raise ValueError("AI 返回了非预期的数据结构，预期订单数组。")

    if len(data) == 0:
        raise ValueError("AI 未从文本中识别出任何家教订单。请检查文本格式是否正确。")

    kept: list[dict] = []
    notes: list[str] = []
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            notes.append(f"第 {i + 1} 条订单格式异常，已跳过")
            continue
        # 年级科目是唯一必填：缺失/为空先从原文块回补，补不上才跳过该条
        if not (item.get("grade_subject") or "").strip():
            repaired = _repair_grade_subject(item, chunk)
            if repaired:
                item["grade_subject"] = repaired
                notes.append(f"第 {i + 1} 条订单的年级科目已从原文回补")
            else:
                notes.append(f"第 {i + 1} 条订单无法识别「年级科目」，已跳过")
                continue
        # 类型修正
        try:
            item["base_price"] = float(item.get("base_price", 0) or 0)
        except (TypeError, ValueError):
            item["base_price"] = 0.0
        item["weekly_frequency"] = int(item.get("weekly_frequency", 1) or 1)
        item["is_summer_vacation"] = bool(item.get("is_summer_vacation", False))
        item["lesson_count"] = item.get("lesson_count")  # 可为 null
        item["lesson_hours"] = float(item.get("lesson_hours", 2) or 2)
        if not item.get("address", "").strip() and _is_online_order(item):
            item["address"] = "线上授课"
        # 补全 requirements
        if not item.get("requirements"):
            item["requirements"] = ""
        # price_total 默认值
        if not item.get("price_total"):
            item["price_total"] = "待定"
        if not item.get("raw_id"):
            item["raw_id"] = f"ITEM-{i + 1:02d}"
            # 占位编号必须让中介知道是机器生成的，否则归档/成交按编号对不上时无从排查
            notes.append(
                f"第 {i + 1} 条订单原文无编号，已生成占位编号 {item['raw_id']}，"
                "建议在编辑中改为真实编号"
            )
        item.setdefault("parser_source", source_profile)
        item.setdefault("parser_confidence", "ai")
        item.setdefault("missing_fields", [])
        item.setdefault(
            "needs_manual_review",
            bool(item.get("missing_fields")) or item.get("base_price", 0) <= 0,
        )
        kept.append(item)

    if not kept:
        # 全部跳过：该段确实没有可导入订单（保持面向用户的校验失败语义）
        reason = notes[0] if notes else "未识别出有效订单"
        raise ValueError(f"{reason}。请确保文本中包含「科目年级」与「地址」信息。")

    return kept, notes


async def _geocode_request(
    client: httpx.AsyncClient, address: str, city: str | None = None
) -> tuple[float, float] | None:
    params: dict = {
        "key": settings.AMAP_API_KEY,
        "address": address,
        "output": "JSON",
    }
    if city:
        # 高德 city 参数把解析约束到目标城市：无城市前缀的地址（"成华区XX小区"）
        # 不再可能被解析到外地同名地名
        params["city"] = city
    resp = await client.get(
        settings.AMAP_GEOCODE_URL,
        params=params,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "1" or not data.get("geocodes"):
        return None
    location = data["geocodes"][0]["location"]
    lng_str, lat_str = location.split(",")
    return float(lng_str), float(lat_str)


async def geocode_address(
    address: str, client: httpx.AsyncClient | None = None, city: str | None = None
) -> tuple[float, float] | None:
    """
    调用高德地图地理编码 API，返回 (lng, lat) 或 None。可传入共享 client 复用连接池。
    city 为城市锚定（如"成都"）：作为高德 city 参数下发并把解析约束到该城市。
    同一地址的结果缓存 Redis 30 天（缓存键含城市）：编码按次计费、免费配额有限
    （5000 次/日），重复导入同址订单/教员反复改资料不应重复消耗配额。
    Redis 不可用时静默降级为直连 API。
    """
    from services.order_maintenance import get_redis_client

    cache_key = (
        "smart_tutor:geocode:" + hashlib.sha256(f"{city or ''}|{address}".encode()).hexdigest()
    )
    redis = None
    try:
        redis = await get_redis_client()
        cached = await redis.get(cache_key)
        if cached:
            lng_str, lat_str = cached.split(",")
            return float(lng_str), float(lat_str)
    except Exception:
        redis = None

    async def _call() -> tuple[float, float] | None:
        if client is not None:
            return await _geocode_request(client, address, city)
        async with httpx.AsyncClient(timeout=10) as own_client:
            return await _geocode_request(own_client, address, city)

    result = await _call()
    if result is not None and redis is not None:
        try:
            await redis.set(cache_key, f"{result[0]},{result[1]}", ex=30 * 24 * 3600)
        except Exception:
            pass
    return result


# 个人 Key 地理编码 QPS=3：Semaphore(2) 只限"同时在飞"，短地址响应快时实际
# 发起频率仍可冲到 6+ QPS 触发限流（2026-11-27 36 单批量实测 25 单静默失败
# 落 0,0 坏点）。发起间隔门阀把节奏压在 2.5 QPS 以内
_GEOCODE_MIN_INTERVAL_S = 0.40
_GEOCODE_RETRY_DELAY_S = 0.80
_geocode_gate = asyncio.Lock()
_geocode_last_start = 0.0


async def _paced_geocode(
    address: str, client: httpx.AsyncClient, city: str | None
) -> tuple[float, float] | None:
    global _geocode_last_start
    async with _geocode_gate:
        loop = asyncio.get_running_loop()
        wait = _GEOCODE_MIN_INTERVAL_S - (loop.time() - _geocode_last_start)
        if wait > 0:
            await asyncio.sleep(wait)
        _geocode_last_start = loop.time()
    return await geocode_address(address, client=client, city=city)


def _fallback_chengdu_coords(address: str) -> tuple[float, float] | None:
    """
    地理编码失败时的成都区县兜底坐标。多城市后只对成都地址兜底：
    非成都地址返回 None（调用方标记需人工复核），绝不把成都坐标安到外地单上。
    """
    if "成都" not in address:
        return None
    district_coords = {
        "锦江区": (104.1172, 30.5985),
        "青羊区": (104.0629, 30.6748),
        "金牛区": (104.0522, 30.6913),
        "武侯区": (104.0433, 30.6419),
        "成华区": (104.1019, 30.6598),
        "龙泉驿区": (104.2746, 30.5565),
        "青白江区": (104.2515, 30.8786),
        "新都区": (104.1587, 30.8235),
        "温江区": (103.8566, 30.6848),
        "双流区": (103.9236, 30.5745),
        "郫都区": (103.8878, 30.8088),
        "新津区": (103.8114, 30.4104),
        "都江堰市": (103.6471, 30.9884),
        "彭州市": (103.9577, 30.9901),
        "邛崃市": (103.4642, 30.4103),
        "崇州市": (103.6730, 30.6302),
        "简阳市": (104.5476, 30.4109),
        "金堂县": (104.4156, 30.8583),
        "大邑县": (103.5123, 30.5730),
        "蒲江县": (103.5115, 30.1996),
    }
    for district, coords in district_coords.items():
        if district in address:
            return coords
    return 104.0668, 30.5728  # 成都市中心（区县名未命中时的最后兜底）


def _looks_like_multi_order(raw_text: str) -> bool:
    """
    无头粘贴的多单启发：出现 ≥2 处地址类标签，说明文本可能包含多笔订单。
    无「家教+编号」头的多单粘贴会被轻量解析合并成一条（首标签匹配），
    此时轻量结果不可信，调用方应转 AI 解析。
    """
    return (
        len(re.findall(r"(?:联系地址|学员地址|上课地址|上课地点|辅导地点|地址)[：:]", raw_text))
        >= 2
    )


def extract_order_block(text: str, raw_id: str) -> str | None:
    """
    从可能混合多单的文本中截取 raw_id 对应订单自身的块：
    从其标题行（含单号数字）起，到下一个订单标题行前。

    用途：
    - AI 解析按合并段调用，段内可能含多单——逐单回填原文时只取自己那块，
      防止把其他订单的联系方式/要求展示给本单教员；
    - 存量数据修复（scripts/fix_legacy_raw_text.py）。
    找不到匹配块时返回 None（调用方自行回退）。
    """
    digits = re.sub(r"\D", "", raw_id or "")
    lines = text.splitlines()
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        # 块边界三类：广义头（"家教+编号"/"成都 20262208D12"式编号行，含冒号的
        # 行是字段内容永不视为标题——"编号：CDxxx"除外，见 _code_label_line）+
        # 行首【编号】标签 + "编号：xxx"字段行（一条消息连贴多编号的真实形态）
        if _looks_like_header_line(line) or _bracket_id_of(line) is not None or _code_label_line(line) is not None:
            if current:
                blocks.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current:
        blocks.append(current)

    # 优先【raw_id】精确标记匹配：无位数门槛（短编号如 NIT-003 数字仅 3 位，
    # 数字子串匹配的 ≥4 门槛会把它们全部拒掉回退整段——真实缺陷 2026-11-07）
    if raw_id:
        marker = f"【{raw_id}】"
        marker_upper = marker.upper()
        for block in blocks:
            block_text = "\n".join(block)
            if marker_upper in block_text.upper():
                return block_text.strip()

    for block in blocks:
        # 按"块的纯数字序列"匹配单号：单号含字母后缀（如 20262208D12）时，
        # 直接在原文里找数字子串会因字母插在中间而漏配
        block_digits = re.sub(r"\D", "", "".join(block))
        if len(digits) >= 4 and digits and digits in block_digits:
            return "\n".join(block).strip()
    return None


# 已知城市锚点（多城市地理编码与越界检测用）：按需扩充
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "成都": (104.0668, 30.5728),
    "南京": (118.7969, 32.0603),
    "上海": (121.4737, 31.2304),
    "武汉": (114.3054, 30.5928),
}
# 城市中心距离超过该值的编码结果视为解析到外地（拒绝录入，防地图/推荐全局污染）
_GEOCODE_MAX_DISTANCE_KM = 100.0


_PRICE_HINT_RE = re.compile(r"(元|/h|/次|/小时|价格|薪水|薪资|待遇|待定|自带价)", re.IGNORECASE)


def _assign_raw_texts_by_id_positions(items: list[dict], chunk: str) -> None:
    """AI 解析后逐单回填原文：按单号在整段中的出现位置确定性切分——
    本单原文 = 自己单号的位置 → 下一个单号的位置。单与单零污染。

    单号在整段中找不到的条目（AI 兜底号/无编号回收单）：标记整段待兜底，
    由装配段的 _resolve_item_raw_text 硬截 5000（罕见路径）。"""
    positions: list[tuple[int, dict]] = []
    for item in items:
        raw_id = str(item.get("raw_id") or "")
        pos = chunk.find(raw_id) if raw_id else -1
        if pos >= 0:
            positions.append((pos, item))
        else:
            # 定位不到（AI 兜底号/无编号单）：保留所属段——多段场景绝不回退整批文本
            item["raw_text"] = chunk

    positions.sort(key=lambda pair: pair[0])
    for idx, (pos, item) in enumerate(positions):
        end = positions[idx + 1][0] if idx + 1 < len(positions) else len(chunk)
        item["raw_text"] = chunk[pos:end].strip()


def _resolve_item_raw_text(item: dict, chunk_text: str, limit: int = 5000) -> str:
    """单条订单的原文回填（DB/接口上限 5000 字符）。

    AI 解析大段多单消息时可能不给单条原文——此前回退用整段粘贴文本，几十单
    聚合一来单条 raw_text 轻松破 5000（2026-11-27 生产实测 items.4 超限 422）。
    修正：优先 AI 给的单条原文；缺失或超限时按编号从整段裁出本单块
    （extract_order_block，存量修复同款裁切），仍失败才兜底硬截 5000。"""
    own = str(item.get("raw_text") or "").strip()
    raw_id = str(item.get("raw_id") or "")
    source = own or chunk_text
    if not own or len(source) > limit - 1:
        block = extract_order_block(source, raw_id) if raw_id else None
        if block and block.strip():
            source = block
    return source[:limit]


def _clamp_price_text(text: str, limit: int = 50) -> str:
    """课酬原文收口到 50 字符（DB String(50) 与批量导入接口上限）。

    AI 偶发把【备注】长文塞进薪资段：超长时优先抽取含价格语义的片段
    （数字+元//h//次/小时/待定价等关键词所在行），兜底硬截断；抽取的
    片段本身含价格单位，不影响 _extract_base_price 的单价识别。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    for seg in re.split(r"[，,。；;\n\r]+", text):
        seg = seg.strip()
        if seg and _PRICE_HINT_RE.search(seg):
            return seg[:limit]
    return text[:limit]


def _pricing_ambiguities(text: str) -> list[str]:
    """课酬歧义检测（确定性正则，不依赖 AI 自觉）：命中项写进 missing_fields 并
    强制待定价——机器不确定时把不确定带到人面前，而不是静默拍板。

    2026-11-16 口径收窄（用户定案，40 单实测 27 单待确认的教训）：纯区间价是
    微信群常态（如 130-140元/小时），由 _extract_base_price 取均值直接上架+地图
    展示，不再压人工；**一对多**保留强制人工——单价按人头还是合计是真业务歧义
    （2026-11-15 BQ488 一对二区间价被按上限静默精算的原始缺陷场景）。"""
    reasons: list[str] = []
    if re.search(r"一对[二三四五\d]|二对一|[两二三]名学生|多名学生", text):
        reasons.append("疑似一对多单，请确认单价按人头还是合计")
    return reasons


def _detect_city(address: str) -> str | None:
    """从地址文本中识别已知城市；无已知城市返回 None。"""
    for city in CITY_CENTERS:
        if city in address:
            return city
    return None


def _resolve_city_hint(city_hint: str | None, raw_text: str) -> str | None:
    """租户未填城市时从整段原文探测（群分区标题"成都一/成都二"自带城市线索）。
    生产实测：租户 city 为 NULL 时整批地址无城市锚，编码全国乱配 + 兜底链
    全部失效，订单成片落 0,0 坏点或飞点（2026-11-27 小林老师批量实测）。"""
    if city_hint:
        return city_hint
    return _detect_city(raw_text)


async def parse_wechat_batch(
    raw_text: str, city_hint: str | None = None
) -> tuple[list[dict], list[str]]:
    """
    主流程：
    1. 先按带 ID 的订单块做轻量解析；无头多单粘贴（轻量结果可能被合并）转 AI 解析
    2. 若完全识别失败，再回退到 AI 解析
    3. 每条订单调高德地图获取原始地理编码坐标（按城市锚定），不做随机或固定位置偏移
    4. 调用精算模块计算信息费（自带价跳过）
    5. 返回 (预览数据, 局部失败警告)；部分段解析失败时成功段照常返回，失败原因进警告

    city_hint：发布方所在城市（租户城市）。"附近/区县"式无城市前缀地址的地理编码
    以它锚定；编码结果偏离该城市中心超阈值时整单拒绝（防地图/推荐被外地坐标污染）。
    """
    source_profile = _detect_source_profile(raw_text)
    city_hint = _resolve_city_hint(city_hint, raw_text)
    parsed, failed_blocks = _parse_labeled_orders(raw_text, source_profile)
    if len(parsed) == 1 and _looks_like_multi_order(raw_text):
        # 无头多单粘贴：轻量解析按"首标签匹配"会把多单合并成一条，结果不可信，
        # 丢弃后转 AI 按语义逐单解析
        parsed = []
        failed_blocks = _split_labeled_order_blocks(raw_text)
    warnings: list[str] = []
    if not parsed:
        failed_blocks = _split_wechat_text(raw_text)

    # 轻量解析丢弃的块（标签形态未覆盖的真实订单）转 AI 补齐，而不是静默丢失；
    # 整篇无解析时也走同一通道（此时 failed_blocks 即分段结果）
    if failed_blocks:
        chunks = failed_blocks if parsed else _split_wechat_text(raw_text)
        sem = asyncio.Semaphore(3)

        async def _parse_chunk(chunk: str) -> tuple[list[dict], list[str]]:
            async with sem:
                return await _call_deepseek(chunk, source_profile)

        outcomes = await asyncio.gather(
            *(_parse_chunk(chunk) for chunk in chunks), return_exceptions=True
        )

        errors: list[str] = []
        segment_notes: list[str] = []
        for index, (chunk, outcome) in enumerate(zip(chunks, outcomes, strict=True), start=1):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, ValueError):
                    # 噪音块（轻量信号误判的非订单文本）AI 本来就提不出订单：静默跳过；
                    # 其余校验类文案面向用户，随响应提示
                    if "未" in str(outcome) and "订单" in str(outcome):
                        continue
                    errors.append(f"第 {index} 段解析失败：{outcome}")
                else:
                    # 网络/AI 服务异常细节只进日志
                    logger.error("第 %d 段 AI 解析失败", index, exc_info=outcome)
                    errors.append(f"第 {index} 段解析失败：AI 服务暂时不可用，请稍后重试。")
                continue
            # 段级容错的逐条提示（回补/跳过）随响应透出，中介知道哪些单动了手脚
            outcome_items, outcome_notes = outcome
            segment_notes.extend(f"第 {index} 段：{note}" for note in outcome_notes)
            # AI 条目不会自带原文：按单号位置确定性切分——每个单号从它出现的位置
            # 切到下一个单号，单与单之间互不污染（2026-11-27 小林老师大段多单实测：
            # 逐单裁块失败回退整段，一段 5000 字混进十几家订单，用户投诉体验崩坏）
            _assign_raw_texts_by_id_positions(outcome_items, chunk)
            parsed.extend(outcome_items)

        if errors and parsed:
            # 部分段失败：成功段照常返回，失败原因随响应提示调用方
            warnings = errors
        # 段内逐条回补/跳过的提示排在段级错误之后（错误优先被看到）
        warnings.extend(segment_notes)

    if not parsed:
        if warnings:
            raise ValueError("；".join(warnings[:3]))
        raise ValueError("未从文本中识别出任何家教订单。")

    # 批内 raw_id 去重：真实群文本同一单常被重发多次（实测单文件内重发 2-10 次），
    # 保留首条即可——重复条目既浪费地理编码配额，也会在导入端被唯一约束再次拦截
    deduped: list[dict] = []
    seen_raw_ids: set[str] = set()
    duplicated_ids: list[str] = []
    for item in parsed:
        if not isinstance(item, dict) or not item.get("grade_subject"):
            continue
        raw_id = str(item.get("raw_id") or "")
        if raw_id and raw_id in seen_raw_ids:
            duplicated_ids.append(raw_id)
            continue
        if raw_id:
            seen_raw_ids.add(raw_id)
        deduped.append(item)
    if duplicated_ids:
        preview = "、".join(duplicated_ids[:5]) + ("…" if len(duplicated_ids) > 5 else "")
        warnings.append(
            f"批内去重：跳过重复编号 {len(duplicated_ids)} 笔（{preview}），同一编号保留首条"
        )
    parsed = deduped

    if not parsed:
        if warnings:
            raise ValueError("；".join(warnings[:3]))
        raise ValueError("未从文本中识别出任何家教订单。")

    # 预过滤 + 地址补全，收集需要地理编码的条目（语义与旧逐单循环一致）
    valid_items: list[tuple[dict, bool]] = []  # (item, is_online)
    for item in parsed:
        if not isinstance(item, dict):
            continue
        if not item.get("grade_subject"):
            continue
        is_online = _is_online_order(item)
        if not item.get("address", "").strip():
            if is_online:
                item["address"] = "线上授课"
            else:
                # 此前静默 continue：真实订单缺地址会无声消失，中介以为录进去了
                warnings.append(
                    f"订单 {item.get('raw_id') or '(无编号)'} 缺地址且非线上授课，已跳过；"
                    "请补地址后重录"
                )
                continue
        # 城市锚定：AI 未补城市前缀时按租户城市补全（仅当可安全判定）
        if not is_online and city_hint and city_hint not in (item["address"] or ""):
            detected = _detect_city(item["address"])
            if detected is None:
                item["address"] = f"{city_hint}市{item['address']}"
        valid_items.append((item, is_online))

    # 地理编码并发化：复用同一连接池 + 发起间隔门阀（_paced_geocode）+ 失败退避
    # 重试，大批量粘贴不再逐单串行等待，也不触发个人 Key 的 3 QPS 限流；
    # 单条失败不影响其他条目（与旧逐单 try/except 语义一致，失败走城市锚定兜底坐标）。
    coords_map: dict[int, tuple[float, float] | None] = {}
    geocode_targets = [(idx, item) for idx, (item, online) in enumerate(valid_items) if not online]
    if geocode_targets:
        sem = asyncio.Semaphore(2)

        async def _geocode_one(
            index: int, address: str, anchor_city: str | None
        ) -> tuple[int, tuple[float, float] | None]:
            async with sem:
                try:
                    first = await _paced_geocode(address, geocode_client, anchor_city)
                    if first is not None:
                        return index, first
                    # 限流/抖动失败静默变 None 会把订单推成 0,0 坏点：退避后重试一次
                    await asyncio.sleep(_GEOCODE_RETRY_DELAY_S)
                    return index, await _paced_geocode(address, geocode_client, anchor_city)
                except Exception:
                    return index, None

        async with httpx.AsyncClient(timeout=10) as geocode_client:
            gathered = await asyncio.gather(
                *(
                    _geocode_one(idx, item["address"], _detect_city(item["address"]) or city_hint)
                    for idx, item in geocode_targets
                )
            )
        for idx, coords in gathered:
            coords_map[idx] = coords

    rejected: list[str] = []
    results = []
    for idx, (item, is_online) in enumerate(valid_items):
        # 服务端重新计算 base_price（不依赖 AI 做数学）
        lesson_hours = item.get("lesson_hours", 2) or 2
        price_total = _clamp_price_text(item.get("price_total", "") or "")
        server_base_price = _extract_base_price(price_total, lesson_hours)

        anchor_city = _detect_city(item["address"]) or city_hint
        coords = None if is_online else coords_map.get(idx)
        if coords:
            lng, lat = coords
            center = CITY_CENTERS.get(anchor_city or "")
            if center is not None:
                distance_km = haversine_distance(lng, lat, center[0], center[1]) / 1000
                if distance_km > _GEOCODE_MAX_DISTANCE_KM:
                    # 编码结果跑到锚定城市之外（如"成华区XX"被解析到外省同名地名）：
                    # 坐标污染是全局性的（地图/推荐/找单全被误导），整单拒绝录入
                    rejected.append(item.get("raw_id") or "")
                    warnings.append(
                        f"订单 {item.get('raw_id')} 地理编码偏离{anchor_city}超过"
                        f"{_GEOCODE_MAX_DISTANCE_KM:g} 公里（解析到外地同名地名），已拒绝录入；"
                        "请核对地址城市后重试"
                    )
                    continue
        elif is_online:
            # 线上单无实体位置：落租户城市中心（此前硬编码成都，外地线上单全部漂移）
            lng, lat = CITY_CENTERS.get(city_hint or "成都", (104.0668, 30.5728))
        else:
            fallback = _fallback_chengdu_coords(item["address"])
            if fallback is None:
                center = CITY_CENTERS.get(anchor_city or "")
                if center is not None:
                    # 城市中心兜底：粒度粗但城市正确，标记人工复核校准
                    lng, lat = center
                    item.setdefault("missing_fields", []).append("geocode")
                    item["needs_manual_review"] = True
                else:
                    # 无任何城市线索：宁可标人工也不安错城市坐标
                    lng, lat = 0.0, 0.0
                    item.setdefault("missing_fields", []).append("geocode")
                    item["needs_manual_review"] = True
            else:
                lng, lat = fallback

        # 课酬歧义防线（一对多）：机器不确定时不静默拍板——强制待定价进人工确认
        # 队列，理由写进 missing_fields 随解析结果透出。纯区间价已收窄为均值直采
        # （2026-11-16，_extract_base_price），不再在此拦截；一对多保留（2026-11-15
        # BQ488 一对二区间价被按上限自动精算上架的真实缺陷）
        ambiguities = _pricing_ambiguities(
            f"{price_total} {item.get('raw_text') or ''}"
        )
        if ambiguities:
            server_base_price = 0

        # 精算（自带价跳过计算，标记为待定价）
        if server_base_price > 0:
            try:
                fee = calculate_info_fee(
                    base_price=server_base_price,
                    weekly_frequency=item.get("weekly_frequency", 1),
                    is_summer_vacation=item.get("is_summer_vacation", False),
                )
            except ValueError:
                fee = {"total_info_fee": 0, "deposit": 0, "balance": 0}
        else:
            fee = {"total_info_fee": 0, "deposit": 0, "balance": 0}

        results.append(
            {
                "raw_id": item["raw_id"],
                "raw_text": _resolve_item_raw_text(item, raw_text),
                "grade_subject": item["grade_subject"],
                "requirements": item.get("requirements", ""),
                "price_total": item.get("price_total", "待定"),
                "base_price": server_base_price,
                "weekly_frequency": item.get("weekly_frequency", 1),
                "is_summer_vacation": item.get("is_summer_vacation", False),
                "address": "线上授课" if is_online else item["address"],
                "subway_remark": item.get("subway_remark") or ("线上授课" if is_online else None),
                "lesson_count": item.get("lesson_count"),
                "lesson_hours": item.get("lesson_hours", 2),
                "lng": lng,
                "lat": lat,
                "fuzzy_address": "线上授课" if is_online else item["address"],
                "calculated_info_fee": fee["total_info_fee"],
                "deposit_amount": fee["deposit"],
                "balance_amount": fee["balance"],
                "needs_manual_price": bool(item.get("needs_manual_price"))
                or server_base_price <= 0
                or fee["total_info_fee"] <= 0,
                "parser_source": item.get("parser_source") or source_profile,
                "parser_confidence": item.get("parser_confidence") or "medium",
                "missing_fields": (item.get("missing_fields") or []) + ambiguities,
                "needs_manual_review": bool(item.get("needs_manual_review"))
                or server_base_price <= 0
                or not item.get("requirements"),
            }
        )

    if not results:
        raise ValueError("AI 未识别出可导入的有效家教订单，请检查文本中是否包含地址、科目和薪资。")

    return results, warnings
