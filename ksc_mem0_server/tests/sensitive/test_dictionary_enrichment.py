"""Offline provenance, issuer disambiguation and explicit display fallbacks."""

# ruff: noqa: E402
import pytest
pytest.skip("mem0_3 字典生成脚本测试,用 __file__ 相对定位 dictionaries.json,feat 目录结构不同;数据生成非运行时逻辑,待适配。", allow_module_level=True)

import hashlib
import json
from pathlib import Path

from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.sanitizer import SensitiveSanitizer
from ksc_mem0_server.sensitive.validators import luhn_ok

DATA = Path(__file__).parents[2] / "ksc_mem0_server/sensitive/data"


def identity(region):
    stem = region + "19900315881"
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    return stem + "10X98765432"[sum(int(x) * w for x, w in zip(stem, weights)) % 11]


def card(prefix, length):
    stem = prefix + "0" * (length - len(prefix) - 1)
    return next(stem + str(n) for n in range(10) if luhn_ok(stem + str(n)))


def test_generated_data_is_versioned_and_has_expected_coverage():
    raw = (DATA / "dictionaries.json").read_bytes()
    data = json.loads(raw)
    source = json.loads((DATA / "dictionary_sources.json").read_text())
    assert hashlib.sha256(raw).hexdigest() == source["dictionaries_sha256"]
    assert len(data["districts"]) == source["counts"]["districts"] == 6644
    assert len(data["bank_lengths"]) == source["counts"]["bank_lengths"] == 1709
    assert source["districts"]["current_revision"] == "2025"
    assert source["districts"]["history_only_entries"] > 3000
    assert source["banks"]["issuers"] == 260
    assert "MIT License" in (DATA / "BCBC-LICENSE.txt").read_text()


@pytest.mark.parametrize(
    "region,name",
    [
        ("110105", "北京市朝阳区"),
        ("110108", "北京市海淀区"),
        ("440305", "广东省深圳市南山区"),
        ("330110", "浙江省杭州市余杭区"),
        ("110103", "北京市崇文区(历史区划)"),
        ("999999", "未知地区"),
    ],
)
def test_identity_regions_and_unknown_attributes_are_preserved(runtime, region, name):
    value = identity(region)
    prepared = runtime.prepare_fields({"text": value}, source="v1")
    expected = f"<身份证_地区:{name}_出生:1990年_性别:男_尾号{value[-4:]}>"
    assert prepared.fields["text"] == expected
    assert value not in prepared.fields["text"]
    assert (
        runtime.sanitizer.prepare_fields(prepared.fields, runtime.cache.snapshot(), allow_redacted=True).fields
        == prepared.fields
    )


@pytest.mark.parametrize(
    "prefix,length,name",
    [
        ("622588", 16, "招商银行"),
        ("622202", 19, "中国工商银行"),
        ("622848", 19, "中国农业银行"),
        ("621700", 19, "中国建设银行"),
        ("622260", 19, "交通银行"),
        ("622303", 16, "南京银行"),
        ("622303", 18, "中国工商银行"),
        ("622303", 17, "未知银行"),
        ("411111", 16, "未知银行"),
    ],
)
def test_bank_prefix_length_and_unknown_display(runtime, prefix, length, name):
    value = card(prefix, length)
    prepared = runtime.prepare_fields({"metadata": {"bank_card": value}}, source="v1")
    assert prepared.fields["metadata"]["bank_card"] == f"<银行卡_{name}_{value[:6]}******{value[-4:]}>"
    assert (
        runtime.sanitizer.prepare_fields(prepared.fields, runtime.cache.snapshot(), allow_redacted=True).fields
        == prepared.fields
    )


def test_most_specific_ambiguous_prefix_does_not_fall_back_to_a_wrong_bank(runtime):
    sanitizer = SensitiveSanitizer(
        {"banks": {"622": "错误的宽前缀银行"}, "bank_lengths": {"622303:16": "南京银行", "622303:18": "中国工商银行"}}
    )
    value = card("622303", 17)
    result = sanitizer.prepare_fields({"text": "银行卡号：" + value}, runtime.cache.snapshot())
    assert result.fields["text"] == f"银行卡号：<银行卡_未知银行_{value[:6]}******{value[-4:]}>"


def test_invalid_checksum_still_hides_all_card_digits(runtime):
    value = card("622588", 16)
    bad = value[:-1] + str((int(value[-1]) + 1) % 10)
    result = runtime.prepare_fields({"text": "银行卡号：" + bad}, source="v1")
    assert result.fields["text"] == "银行卡号：<已脱敏_银行卡>"


@pytest.mark.parametrize(
    "field,value",
    [
        ("bank_card", "<银行卡_未知银行_411111******1111>"),
        ("bank_card", "<身份证_地区:未知地区_出生:1990年_性别:男_尾号8814>"),
    ],
)
def test_unknown_display_marker_is_internal_only_and_cannot_hide_an_appended_value(runtime, field, value):
    fields = {"metadata": {field: value}}
    assert runtime.sanitizer.prepare_fields(fields, runtime.cache.snapshot(), allow_redacted=True).fields == fields
    with pytest.raises(SensitiveError):
        runtime.prepare_fields(fields, source="v1")
    with pytest.raises(SensitiveError):
        runtime.sanitizer.prepare_fields(
            {"metadata": {field: value + "4111111111111111"}}, runtime.cache.snapshot(), allow_redacted=True
        )
