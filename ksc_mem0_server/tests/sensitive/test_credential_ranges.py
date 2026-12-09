"""Credential coverage must preserve nesting, boundaries and independent hits."""

import pytest


@pytest.mark.parametrize(
    "text,expected,hits",
    [
        ('api_key="abc token=inner"\napi_key=second', 'api_key="<已脱敏_API凭据>"\napi_key=<已脱敏_API凭据>', 2),
        ('api_key="x";token="y"', 'api_key="<已脱敏_API凭据>";token="<已脱敏_API凭据>"', 2),
        ("Bearer api_key=OnlyForTest", "Bearer <已脱敏_API凭据>", 1),
        ("Bearer x token=second", "Bearer <已脱敏_API凭据> token=<已脱敏_API凭据>", 2),
        ("api_key=x token=y", "api_key=<已脱敏_API凭据>", 1),
        ('api_key=""\napi_key=second', 'api_key=""\napi_key=<已脱敏_API凭据>', 1),
    ],
)
def test_credential_ranges_keep_existing_grammar(runtime, text, expected, hits):
    result = runtime.sanitizer.prepare_fields({"text": text}, runtime.cache.snapshot())
    assert result.fields["text"] == expected
    assert result.total_hits == hits


def test_dense_credentials_preserve_every_line_and_hit(runtime):
    text = "\n".join(f'api_key="demo-{i};token=nested"' for i in range(2000))
    result = runtime.sanitizer.prepare_fields({"text": text}, runtime.cache.snapshot())
    assert result.fields["text"] == "\n".join(['api_key="<已脱敏_API凭据>"'] * 2000)
    assert result.total_hits == 2000
