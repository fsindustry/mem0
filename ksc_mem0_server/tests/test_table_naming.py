"""table_naming.normalize_table_suffix 单测(feat 分库不分表,仅归一化后缀)。"""

import pytest

from ksc_mem0_server.table_naming import normalize_table_suffix


@pytest.mark.parametrize(
    ("product_id", "expected"),
    [
        ("fb5fcdda-c30d-4f2d-a1a4-26477da08bba", "fb5fcdda_c30d_4f2d_a1a4_26477da08bba"),
        ("default", "default"),
        ("", "default"),
        (None, "default"),
        ("my-product", "my_product"),
        ("prod_123", "prod_123"),
    ],
)
def test_normalize_table_suffix(product_id, expected):
    assert normalize_table_suffix(product_id) == expected


def test_normalize_table_suffix_replaces_all_hyphens():
    assert normalize_table_suffix("a-b-c") == "a_b_c"
