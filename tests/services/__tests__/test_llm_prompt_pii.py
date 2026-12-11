"""
Regression tests for daodao-ai-backend#140：送往外部 LLM 的 prompt 不得含使用者個資。

每個斷言都檢查「真的交給 LLM client 的字串」（或組 prompt 的 builder 輸出），
fixture 用獨特的 sentinel 值，確保「不在 prompt 裡」的斷言有意義。
"""

import re
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.routers.admin import playground
from src.schemas.admin.playground import PlaygroundInsightRequest
from src.services.insight.insight_service import _build_prompt, generate_for_practice

NICKNAME = "SentinelNick小島"
CUSTOM_ID = "sentinel-custom-id-140"
EMAIL = "pii-sentinel-140@example.org"
PHONE = "0912-345-678"
SLOGAN = "SLOGAN_SENTINEL_永不放棄"
POSITION = "POSITION_SENTINEL_資深設計師"
INTRO = "INTRO_SENTINEL_大家好我在某公司上班"
REAL_NAME = "REALNAME_SENTINEL_王大明"
UNKNOWN_FIELD = "UNKNOWN_FIELD_SENTINEL"
BIRTH_DATE = date(1990, 3, 17)
PLACEHOLDER = "這位學習者"

FORBIDDEN = (
    NICKNAME,
    CUSTOM_ID,
    EMAIL,
    PHONE,
    SLOGAN,
    POSITION,
    INTRO,
    REAL_NAME,
    UNKNOWN_FIELD,
    "1990-03-17",
    "1990",
)


def _user(**overrides):
    base = dict(
        id=7,
        nickname=NICKNAME,
        custom_id=CUSTOM_ID,
        email=EMAIL,
        name=REAL_NAME,
        full_name=REAL_NAME,
        personal_slogan=SLOGAN,
        professional_field="technology_ict",
        custom_position=POSITION,
        education_stage="university",
        tag_list=["閱讀", "早起"],
        birth_date=BIRTH_DATE,
        basic_info=SimpleNamespace(self_introduction=INTRO),
        contact=SimpleNamespace(email=EMAIL, phone=PHONE),
        # 未來新增、還沒被分類的欄位：allowlist 不認得就不能送
        brand_new_profile_field=UNKNOWN_FIELD,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _practice(user=None):
    return SimpleNamespace(
        id=1,
        user_id=7,
        user=user,
        title=f"跟 {NICKNAME} 一起晨間閱讀",
        practice_action=f"每天讀 10 頁，有問題寄信到 {EMAIL}",
        duration_days=30,
    )


def _checkins():
    return [
        SimpleNamespace(
            checkin_date=date(2026, 7, 1),
            mood="happy",
            note=f"今天 {NICKNAME} 讀完第一章，打給我 {PHONE}",
        ),
        SimpleNamespace(
            checkin_date=date(2026, 7, 2),
            mood="happy",
            note="今天讀完第二章，很有收穫",
        ),
    ]


def _text(parts) -> str:
    """#121 之後 builder 回傳 system／user 兩段；兩段都會送給 LLM，一起檢查"""
    return parts.system + "\n" + parts.user


def _assert_no_pii(prompt: str):
    leaked = [s for s in FORBIDDEN if s in prompt]
    assert leaked == [], f"prompt leaked: {leaked}"


# ── insight builder（admin playground 與排程共用） ───────────────────


def test_insight_prompt_with_profile_contains_no_pii_and_uses_placeholder():
    user = _user()
    prompt = _text(
        _build_prompt(
            _practice(user),
            _checkins(),
            db=None,
            user=user,
            system_prompt_override="你是成長教練。",
        )
    )
    _assert_no_pii(prompt)
    assert PLACEHOLDER in prompt
    # 洞察仍拿得到需要的最小資訊（年齡只到 5 歲區間）
    assert re.search(r"年齡區間：\d{2}-\d{2} 歲", prompt)
    assert "大學" in prompt
    assert "資訊與通訊科技" in prompt
    assert "閱讀" in prompt
    assert "今天讀完第二章，很有收穫" in prompt


def test_unknown_profile_field_and_free_text_profile_fields_are_not_forwarded():
    user = _user(professional_field="FREE_TEXT_FIELD_SENTINEL 我在台北某醫院")
    prompt = _text(
        _build_prompt(
            _practice(user),
            [],
            db=None,
            user=user,
            system_prompt_override="你是成長教練。",
        )
    )
    _assert_no_pii(prompt)
    assert "FREE_TEXT_FIELD_SENTINEL" not in prompt
    assert "某醫院" not in prompt


def test_tags_carrying_identifiers_are_dropped():
    user = _user(tag_list=["閱讀", NICKNAME, EMAIL, "x" * 80])
    prompt = _text(
        _build_prompt(
            _practice(user),
            [],
            db=None,
            user=user,
            system_prompt_override="你是成長教練。",
        )
    )
    _assert_no_pii(prompt)
    assert "x" * 80 not in prompt
    assert "閱讀" in prompt


@pytest.mark.asyncio
async def test_scheduled_insight_payload_sent_to_llm_masks_pii_in_free_text():
    """排程路徑不帶 user 參數：送給 LLM client 的字串仍不得含暱稱、email、電話"""
    user = _user()
    practice = _practice(user)
    llm_client = MagicMock()
    llm_client.generate = AsyncMock(return_value=("洞察", 0.0, {}, "fake"))
    db = MagicMock()

    with (
        patch(
            "src.services.insight.insight_service.get_checkins_for_practice",
            return_value=_checkins(),
        ),
        patch(
            "src.services.insight.insight_service.get_active_system_prompt",
            return_value="你是成長教練。",
        ),
    ):
        await generate_for_practice(db, llm_client, practice)

    sent = llm_client.generate.await_args.args[0]
    _assert_no_pii(sent)
    _assert_no_pii(llm_client.generate.await_args.kwargs["system"])
    assert PLACEHOLDER in sent
    assert "今天讀完第二章，很有收穫" in sent


# ── admin playground：prompt 與回給後台的 user_profile_used ─────────


def test_playground_insight_prompt_and_profile_used_contain_no_pii():
    user = _user()
    practice = _practice(user)
    model = SimpleNamespace(provider="fake", model_name="fake-model")
    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [
        model,
        practice,
        user,
    ]
    db.execute.return_value.fetchall.return_value = []

    with patch.object(
        playground, "get_checkins_for_practice", return_value=_checkins()
    ):
        result = playground._prepare_insight(
            PlaygroundInsightRequest(
                practice_id=1, model_id=1, system_prompt_override="你是成長教練。"
            ),
            SimpleNamespace(id=42),
            db,
        )

    prompt, profile_used = _text(result[0]), result[6]
    _assert_no_pii(prompt)
    assert PLACEHOLDER in prompt
    _assert_no_pii(repr(profile_used))
    assert set(profile_used) <= {
        "age_range",
        "education_stage",
        "professional_field",
        "interest_tags",
    }
    assert profile_used["education_stage"] == "大學"
