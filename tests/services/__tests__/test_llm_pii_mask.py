"""daodao-ai-backend#140：自由文字遮罩要擋住聯絡方式與暱稱，但不能吃掉學習內容本身"""

from datetime import date
from types import SimpleNamespace

import pytest

from src.services.llm.pii import LLM_PROFILE_ALLOWLIST, llm_safe_profile, mask_pii


@pytest.mark.parametrize(
    "secret",
    [
        "pii-sentinel-140@example.org",
        "Some.One+tag@mail.example.com",
        "0912-345-678",
        "0912345678",
        "0912 345 678",
        "+886 912 345 678",
        "02-2345-6789",
        "(02)2345-6789",
        "+1 415 555 0100",
    ],
)
def test_contact_details_are_masked(secret):
    masked = mask_pii(f"有問題聯絡 {secret} 謝謝")
    assert secret not in masked
    assert masked.startswith("有問題聯絡 ")
    assert masked.endswith(" 謝謝")


@pytest.mark.parametrize(
    "text",
    [
        "2026-07-01 讀了 30 頁",
        "連續打卡 120 天，累計 45000 字",
        "ISBN 9789571234567 這本書很好看",
        "第 3 章 2.5 小時",
    ],
)
def test_learning_content_without_pii_is_unchanged(text):
    assert mask_pii(text) == text


def test_known_identifiers_are_replaced_case_insensitively():
    masked = mask_pii("今天 Kiki 和 KIKI 都說我進步了", ["kiki"])
    assert "kiki" not in masked.lower()
    assert masked.count("這位學習者") == 2


def test_latin_identifier_is_only_replaced_as_a_whole_word():
    masked = mask_pii("an 說 plan 要 Ann 一起做，AN 也來", ["an"])
    assert masked == "這位學習者 說 plan 要 Ann 一起做，這位學習者 也來"


def test_single_character_identifier_is_not_used_to_mask():
    # 單字暱稱（例如「島」）會把一般字詞一起換掉，不拿來遮罩
    assert mask_pii("島嶼生活", ["島"]) == "島嶼生活"


def test_profile_only_returns_allowlisted_keys_for_any_user_shape():
    user = SimpleNamespace(
        nickname="SentinelNick",
        email="x@example.org",
        birth_date=date(2000, 1, 1),
        education_stage="master",
        professional_field="{law,languages}",
        tag_list=["程式"],
        some_future_column="UNKNOWN_FIELD_SENTINEL",
    )
    profile = llm_safe_profile(user, today=date(2026, 12, 10))
    assert set(profile) <= set(LLM_PROFILE_ALLOWLIST)
    assert profile == {
        "age_range": "25-29 歲",
        "education_stage": "碩士",
        "professional_field": "法律、語言",
        "interest_tags": "程式",
    }
    assert "UNKNOWN_FIELD_SENTINEL" not in repr(profile)


def test_unknown_education_stage_and_free_text_field_are_dropped():
    user = SimpleNamespace(
        education_stage="自填的學校名稱", professional_field="某某醫院護理師"
    )
    assert llm_safe_profile(user) == {}
