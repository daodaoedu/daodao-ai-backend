"""
送往外部 LLM 前的個資最小化（daodao-ai-backend#140）。

原則：allowlist，不是 blocklist。只有 `LLM_PROFILE_ALLOWLIST` 列出的衍生欄位會進 prompt；
User 上新增的任何欄位，沒有加進這裡就不會被送出。

- age_range（users.birth_date）：只送 5 歲一級的年齡區間，不送生日
- education_stage（users.education_stage）：固定 enum 轉中文標籤；不在 enum 內的值丟掉
- professional_field（users.professional_field）：只接受 server PROFESSIONAL_FIELDS 分類碼
- interest_tags（users.tag_list）：興趣主題詞；限數量與長度，含 email／電話／暱稱的標籤丟掉

不送：暱稱（改用 `LEARNER_PLACEHOLDER`）、email、真實姓名、自我介紹全文、個人格言、
自訂職稱、自訂 ID、性別、所在地、聯絡資訊。

自由文字（實踐標題、目標行動、打卡筆記）是洞察本身需要的內容，不能整段拿掉；
送出前用 `mask_pii` 把 email、電話號碼，以及已知的使用者識別字串（暱稱、自訂 ID）換成佔位字。
"""

import re
from datetime import date
from typing import Any, Callable, Iterable, Optional

# 取代暱稱的通用稱呼；prompt 內不得出現使用者的真實暱稱
LEARNER_PLACEHOLDER = "這位學習者"

EMAIL_PLACEHOLDER = "[email]"
PHONE_PLACEHOLDER = "[電話]"

# 唯一的 allowlist：要多送一個欄位，必須在這裡加上並在上方表格寫理由
LLM_PROFILE_ALLOWLIST: tuple[str, ...] = (
    "age_range",
    "education_stage",
    "professional_field",
    "interest_tags",
)

PROFILE_LABELS = {
    "age_range": "年齡區間",
    "education_stage": "學習階段",
    "professional_field": "專業領域",
    "interest_tags": "標籤",
}

# 對應 daodao-storage education_stage_t
EDUCATION_STAGE_LABELS = {
    "elementary": "國小",
    "junior_high": "國中",
    "high": "高中/職",
    "associate": "專科",
    "university": "大學",
    "master": "碩士",
    "doctorate": "博士",
    "other": "其他",
}

# 對應 daodao-server src/types/user.types.ts PROFESSIONAL_FIELDS
PROFESSIONAL_FIELD_LABELS = {
    "technology_ict": "資訊與通訊科技",
    "business_management": "商業與管理",
    "arts_creative_design": "藝術、創意與設計",
    "science_research": "科學與研究",
    "engineering_manufacturing": "工程與製造",
    "health_medicine": "健康與醫學",
    "education_learning": "教育與學習",
    "social_sciences": "社會科學",
    "languages": "語言",
    "law": "法律",
    "customer_service_hospitality": "客戶服務與餐飲",
    "agriculture_environmental_sciences": "農業與環境科學",
    "others": "其他",
}

_MAX_TAGS = 10
_MAX_TAG_LEN = 30
_MIN_IDENTIFIER_LEN = 2

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# 電話：台灣手機 09xx-xxx-xxx、市話 0x-xxxx-xxxx（可帶 +886）、其他 + 開頭的國際號碼。
# 刻意不抓一般數字串，避免把日期（2026-07-01）或頁數誤遮。
_PHONE_RE = re.compile(
    r"(?<![\d+])(?:"
    r"(?:\+886[\s\-]?|0)9\d{2}[\s\-]?\d{3}[\s\-]?\d{3}"
    r"|(?:\+886[\s\-]?|0)[2-8]\d?[\s\-)]?\d{3,4}[\s\-]?\d{4}"
    r"|\+\d{1,3}[\s\-]?\d[\d\s\-]{6,}\d"
    r")(?!\d)"
)
# professional_field 可能存成 "law"、"{law,languages}"、'["law"]'
_FIELD_CODES_RE = re.compile(r"^[\s\[\]{}\"',a-z_]*$")


def mask_pii(text: Optional[str], identifiers: Iterable[Optional[str]] = ()) -> str:
    """遮罩自由文字中的 email、電話號碼與已知識別字串（暱稱、自訂 ID）"""
    if not text:
        return text or ""
    masked = _EMAIL_RE.sub(EMAIL_PLACEHOLDER, text)
    masked = _PHONE_RE.sub(PHONE_PLACEHOLDER, masked)
    # 長的先換，避免較短的識別字串先吃掉長字串的一部分
    names = sorted(
        {
            str(i).strip()
            for i in identifiers
            if i and len(str(i).strip()) >= _MIN_IDENTIFIER_LEN
        },
        key=len,
        reverse=True,
    )
    for name in names:
        pattern = re.escape(name)
        if name.isascii():
            # 英數暱稱只換完整的詞，避免暱稱「an」把 plan 換掉；中文沒有詞界，整段比對
            pattern = rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"
        masked = re.sub(pattern, LEARNER_PLACEHOLDER, masked, flags=re.IGNORECASE)
    return masked


def user_identifiers(user: Any) -> list[str]:
    """使用者可被認出的字串，用來遮罩自由文字；只讀、不送出"""
    if user is None:
        return []
    values = [getattr(user, "nickname", None), getattr(user, "custom_id", None)]
    return [v for v in values if isinstance(v, str) and v.strip()]


def _age_range(birth_date: Optional[date], today: date) -> Optional[str]:
    if not birth_date:
        return None
    age = (today - birth_date).days // 365
    if age < 0:
        return None
    bracket = (age // 5) * 5
    return f"{bracket}-{bracket + 4} 歲"


def _professional_field(value: Optional[str]) -> Optional[str]:
    if not value or not _FIELD_CODES_RE.match(value):
        return None
    codes = re.findall(r"[a-z_]+", value)
    labels = [
        PROFESSIONAL_FIELD_LABELS[c] for c in codes if c in PROFESSIONAL_FIELD_LABELS
    ]
    if not labels or len(labels) != len(codes):
        return None
    return "、".join(dict.fromkeys(labels))


def _interest_tags(
    tags: Optional[Iterable[Any]],
    identifiers: list[str],
    tag_filter: Optional[Callable[[str], bool]] = None,
) -> Optional[str]:
    if not tags:
        return None
    kept: list[str] = []
    for tag in tags:
        if not tag or (tag_filter is not None and not tag_filter(str(tag))):
            continue
        cleaned = " ".join(mask_pii(str(tag), identifiers).split())
        if not cleaned or len(cleaned) > _MAX_TAG_LEN or LEARNER_PLACEHOLDER in cleaned:
            continue
        if EMAIL_PLACEHOLDER in cleaned or PHONE_PLACEHOLDER in cleaned:
            continue
        kept.append(cleaned)
        if len(kept) >= _MAX_TAGS:
            break
    return ", ".join(kept) if kept else None


def llm_safe_profile(
    user: Any,
    today: Optional[date] = None,
    tag_filter: Optional[Callable[[str], bool]] = None,
) -> dict[str, str]:
    """
    從 User 取出可以送給外部 LLM 的最小欄位集合。
    回傳的 key 一定是 LLM_PROFILE_ALLOWLIST 的子集合。
    tag_filter：額外的標籤過濾（例如 guardrail），回 False 的標籤丟掉。
    """
    if user is None:
        return {}
    today = today or date.today()
    identifiers = user_identifiers(user)
    stage = getattr(user, "education_stage", None)
    stage = getattr(stage, "value", stage)  # 可能是 Enum
    derived = {
        "age_range": _age_range(getattr(user, "birth_date", None), today),
        "education_stage": EDUCATION_STAGE_LABELS.get(stage) if stage else None,
        "professional_field": _professional_field(
            getattr(user, "professional_field", None)
        ),
        "interest_tags": _interest_tags(
            getattr(user, "tag_list", None), identifiers, tag_filter
        ),
    }
    return {k: v for k in LLM_PROFILE_ALLOWLIST if (v := derived.get(k))}
