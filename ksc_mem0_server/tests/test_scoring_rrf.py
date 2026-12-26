"""score_and_rank / score_and_rank_multi 加权 RRF 纯函数测试。

scoring.py 仅依赖 typing/logging/标准库，用 importlib 按文件加载，绕过
mem0_ext/__init__.py 的重依赖链（memory.py → fastapi 等），使测试在最小依赖
环境下也能跑。覆盖加权 RRF 的边界与防御：
- weights=None 等权（回归保护）
- w_kw=0：仅关键字路文档被丢弃，双路文档等价纯语义
- 1:0 与纯语义单路检索结果完全一致（项目默认策略核心保证）
- 不同权重组合（1:0.25 / 0.5 / 1）行为
- keyword_results=None/空：单路语义
- 权重全 0 → 返回 []（除零防御）
- 负权重 / None 权重 → 降级纯语义（第一路1其余0）+ error 日志（不中断检索）
- weights 长度不匹配 → 降级纯语义 + error 日志
- _resolve_weights 直接单测：None/合法/长度不匹配/负值降级
- entity boost 后置乘法在加权下仍生效
- threshold 在 entity boost 之前（boost 不能救回被过滤的文档）
- 权重尺度不变：1:0 等价 100:0
"""

import importlib.util
from pathlib import Path

import pytest

_SCORING_PATH = (
    Path(__file__).resolve().parent.parent
    / "scoring.py"
)


def _load_scoring():
    """按文件加载 scoring 模块，绕过 mem0_ext/__init__ 重依赖链。"""
    spec = importlib.util.spec_from_file_location("_scoring_under_test", _SCORING_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scoring = _load_scoring()
score_and_rank = scoring.score_and_rank
score_and_rank_multi = scoring.score_and_rank_multi
_resolve_weights = scoring._resolve_weights
RRF_K = scoring.RRF_K


def _cand(mid, score, payload=None):
    """构造 candidate dict。"""
    return {"id": mid, "score": score, "payload": payload or {"data": mid}}


# ---------------------------------------------------------------------------
# 回归：weights=None 走项目默认纯语义（第0路1，其余0）
# ---------------------------------------------------------------------------

def test_weights_none_semantic_only():
    """weights=None 时按项目默认走纯语义：语义路 rank1→norm=1.0，仅关键字路文档权重0。

    与配置错降级行为一致——None（未指定权重）也用项目默认策略，不留"等权"隐性陷阱。
    """
    sem = [_cand("a", 0.9), _cand("b", 0.8)]
    kw = [_cand("a", 5.0), _cand("c", 3.0)]
    ranked = score_and_rank_multi([sem, kw], threshold=0.1, top_k=10)
    # a 语义 rank1 → norm=1.0
    a = next(r for r in ranked if r["id"] == "a")
    assert a["score"] == pytest.approx(1.0)
    # c 仅关键字路权重0 → norm=0 < 0.1 被过滤
    assert "c" not in {r["id"] for r in ranked}
    # b 仅语义 rank2 → norm = (1/(K+2))/(1/(K+1))，仍保留
    b = next(r for r in ranked if r["id"] == "b")
    assert b["score"] == pytest.approx((1.0 / (RRF_K + 2)) / (1.0 / (RRF_K + 1)))


# ---------------------------------------------------------------------------
# w_kw=0：关键字路权重 0
# ---------------------------------------------------------------------------

def test_keyword_weight_zero_drops_keyword_only_docs():
    """w_kw=0：仅在关键字路出现的文档 norm=0，被 threshold 丢弃。"""
    sem = [_cand("a", 0.9)]
    kw = [_cand("a", 5.0), _cand("only_kw", 3.0)]
    ranked = score_and_rank_multi(
        [sem, kw], threshold=0.1, top_k=10, weights=[1.0, 0.0]
    )
    ids = {r["id"] for r in ranked}
    assert "only_kw" not in ids  # 仅关键字路，权重 0 → norm=0 → 被丢弃
    assert "a" in ids


def test_keyword_weight_zero_equivalent_to_semantic_only():
    """w_kw=0 时双路文档的分数等价于纯语义单路 RRF。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 5.0), _cand("b", 3.0)]

    weighted = score_and_rank_multi(
        [sem, kw], threshold=0.0, top_k=10, weights=[1.0, 0.0]
    )
    sem_only = score_and_rank_multi([sem], threshold=0.0, top_k=10, weights=[1.0])

    w_by_id = {r["id"]: r["score"] for r in weighted}
    s_by_id = {r["id"]: r["score"] for r in sem_only}
    assert w_by_id == pytest.approx(s_by_id)


# ---------------------------------------------------------------------------
# keyword_results=None / 空：单路语义
# ---------------------------------------------------------------------------

def test_score_and_rank_keyword_none_single_source():
    """score_and_rank 收 keyword_results=None → 单路语义，max_rrf 只含 semantic_weight。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    ranked = score_and_rank(
        sem, keyword_results=None, threshold=0.0, top_k=10,
        semantic_weight=1.0, keyword_weight=0.5,
    )
    # 单路 rank1 → norm=1.0
    assert ranked[0]["id"] == "a"
    assert ranked[0]["score"] == pytest.approx(1.0)


def test_score_and_rank_keyword_empty_list_single_source():
    """keyword_results=[]（空列表）→ multi 过滤空 source，等价单路语义。"""
    sem = [_cand("a", 0.9)]
    ranked = score_and_rank(
        sem, keyword_results=[], threshold=0.0, top_k=10,
        semantic_weight=1.0, keyword_weight=0.5,
    )
    assert len(ranked) == 1
    assert ranked[0]["score"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 权重全 0 → 返回 []（除零防御）
# ---------------------------------------------------------------------------

def test_all_weights_zero_returns_empty():
    """所有权重为 0 → max_rrf=0 → 返回 []（防除零）。"""
    sem = [_cand("a", 0.9)]
    kw = [_cand("a", 5.0)]
    ranked = score_and_rank_multi(
        [sem, kw], threshold=0.0, top_k=10, weights=[0.0, 0.0]
    )
    assert ranked == []


# ---------------------------------------------------------------------------
# 负权重 / None 权重 / 长度不匹配 → 降级到纯语义（第一路1其余0）+ error 日志（不中断检索）
# ---------------------------------------------------------------------------

def test_negative_weight_falls_back_to_semantic_only(caplog):
    """负权重不抛异常中断检索，降级到纯语义（第一路权重1，其余0）并打 error 日志。

    降级后关键字路权重0：only_kw（仅关键字路）norm=0 被 threshold>0 过滤，a（语义路）保留。
    """
    sem = [_cand("a", 0.9)]
    kw = [_cand("only_kw", 5.0), _cand("a", 3.0)]
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        ranked = score_and_rank_multi(
            [sem, kw], threshold=0.1, top_k=10, weights=[-5.0, 1.0]
        )
    ids = {r["id"] for r in ranked}
    assert "a" in ids          # 语义路保留
    assert "only_kw" not in ids  # 关键字路权重0 → norm=0 < 0.1 被丢弃
    assert "negative" in caplog.text.lower()


def test_negative_weight_falls_back_even_if_source_empty(caplog):
    """负权重即使对应空 source 也降级：校验在配对过滤之前，空 source 不会吞掉错误。"""
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        ranked = score_and_rank_multi(
            [[_cand("a", 0.9)], []], threshold=0.0, top_k=10, weights=[1.0, -0.1]
        )
    assert len(ranked) == 1  # 降级纯语义，单非空 source（第0路）rank1 → norm=1.0
    assert ranked[0]["id"] == "a"
    assert "negative" in caplog.text.lower()


def test_weights_length_mismatch_falls_back_to_semantic_only(caplog):
    """权重长度 != rank_sources 长度 → 降级纯语义（第一路1其余0）+ error 日志，不中断检索。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 5.0), _cand("only_kw", 3.0)]
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        # weights 3 个但 rank_sources 2 个
        ranked = score_and_rank_multi(
            [sem, kw], threshold=0.1, top_k=10, weights=[1.0, 0.5, 0.3]
        )
    # 降级纯语义：a/b（语义路）保留，only_kw（关键字路 norm=0）被 threshold 过滤；a 语义 rank1 → norm=1.0
    ids = {r["id"] for r in ranked}
    assert "a" in ids and "b" in ids
    assert "only_kw" not in ids
    assert ranked[0]["id"] == "a"
    assert ranked[0]["score"] == pytest.approx(1.0)
    assert "length" in caplog.text.lower()


# ---------------------------------------------------------------------------
# 1:0 与纯语义单路检索结果完全一致（项目默认策略核心保证）
# ---------------------------------------------------------------------------

def test_one_zero_equivalent_to_semantic_only_multi():
    """weights=[1,0] 双路输入 与 单路纯语义 weights=[1] 语义路文档分数一致。

    项目默认 rrf_keyword_weight=0，必须保证"开两路但关键字权重0"等价"只跑语义"：
    语义路文档归一化分数不变；仅关键字路文档 norm=0，在 threshold>0 时被过滤。
    """
    sem = [_cand("a", 0.9), _cand("b", 0.7), _cand("c", 0.5)]
    kw = [_cand("a", 8.0), _cand("d", 3.0), _cand("e", 1.0)]  # d/e 仅关键字路

    # threshold=0.1：仅关键字路文档 norm=0 < 0.1 被过滤（对齐 _search_store 默认 threshold>0）
    weighted = score_and_rank_multi(
        [sem, kw], threshold=0.1, top_k=10, weights=[1.0, 0.0]
    )
    sem_only = score_and_rank_multi([sem], threshold=0.1, top_k=10, weights=[1.0])

    w_by_id = {r["id"]: r["score"] for r in weighted}
    s_by_id = {r["id"]: r["score"] for r in sem_only}
    # 语义路文档分数完全一致
    assert w_by_id == pytest.approx(s_by_id)
    # 仅关键字路文档（d/e）被丢弃（norm=0 < threshold）
    assert "d" not in w_by_id and "e" not in w_by_id


def test_one_zero_equivalent_via_score_and_rank():
    """score_and_rank(semantic_weight=1, keyword_weight=0) 等价单路语义。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 8.0), _cand("d", 3.0)]

    weighted = score_and_rank(
        sem, keyword_results=kw, threshold=0.1, top_k=10,
        semantic_weight=1.0, keyword_weight=0.0,
    )
    sem_only = score_and_rank(
        sem, keyword_results=None, threshold=0.1, top_k=10,
        semantic_weight=1.0, keyword_weight=0.0,
    )
    w_by_id = {r["id"]: r["score"] for r in weighted}
    s_by_id = {r["id"]: r["score"] for r in sem_only}
    assert w_by_id == pytest.approx(s_by_id)
    assert "d" not in w_by_id  # 仅关键字路文档 norm=0 被 threshold 过滤


# ---------------------------------------------------------------------------
# 不同权重组合（1:0.25 / 0.5 / 1）：关键字路权重越高，仅关键字文档越靠前
# ---------------------------------------------------------------------------

def test_increasing_keyword_weight_promotes_keyword_only_docs():
    """关键字权重从 0 增到 1：仅关键字路文档从被丢弃 → 出现 → 分数更高。"""
    # a 双路 rank1；b 仅语义 rank2；c 仅关键字 rank1
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 8.0), _cand("c", 6.0)]

    # 1:0：c norm=0 < 0.1 被过滤
    r0 = score_and_rank_multi([sem, kw], threshold=0.1, top_k=10, weights=[1.0, 0.0])
    assert "c" not in {r["id"] for r in r0}

    # 1:0.5：c 出现；a 双路 rank1 仍第一
    r05 = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 0.5])
    ids05 = [r["id"] for r in r05]
    assert "c" in ids05
    assert ids05[0] == "a"  # 双路 rank1 的 a 必居首

    # 1:1：a 双路 rank1 norm=1.0 最高
    r1 = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 1.0])
    assert r1[0]["id"] == "a"
    assert r1[0]["score"] == pytest.approx(1.0)

    # c 的 norm 随关键字权重升高而升高（c 为关键字路 rank2）：
    # 1:0.5 → 0.5/(K+2) / (1.5/(K+1)) ≈ 0.328；1:1 → 1/(K+2) / (2/(K+1)) ≈ 0.492
    c05 = next(r for r in r05 if r["id"] == "c")["score"]
    r1_full = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 1.0])
    c1 = next(r for r in r1_full if r["id"] == "c")["score"]
    assert c05 == pytest.approx((0.5 / (RRF_K + 2)) / (1.5 / (RRF_K + 1)))
    assert c1 == pytest.approx((1.0 / (RRF_K + 2)) / (2.0 / (RRF_K + 1)))
    assert c1 > c05


def test_weight_ratio_scale_invariant_across_combos():
    """1:0.5 与 2:1 结果一致（尺度不变，只看比例）。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 8.0), _cand("c", 6.0)]
    small = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 0.5])
    large = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[2.0, 1.0])
    s_by_id = {r["id"]: r["score"] for r in small}
    l_by_id = {r["id"]: r["score"] for r in large}
    assert s_by_id == pytest.approx(l_by_id)


# ---------------------------------------------------------------------------
# weights 长度不匹配 → 降级等权（见 test_weights_length_mismatch_falls_back_to_equal）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# entity boost 后置乘法在加权下仍生效
# ---------------------------------------------------------------------------

def test_entity_boost_applied_after_weighted_rrf():
    """entity boost 是后置乘法 final = norm*(1+boost)，与权重独立。"""
    sem = [_cand("a", 0.9), _cand("b", 0.8)]
    kw = [_cand("a", 5.0)]
    boosts = {"a": 0.5}
    ranked = score_and_rank_multi(
        [sem, kw], entity_boosts=boosts, threshold=0.0, top_k=10,
        weights=[1.0, 0.0],  # 纯语义权重，但 boost 仍作用于 a
    )
    a = next(r for r in ranked if r["id"] == "a")
    # 纯语义 a rank1 → norm=1.0，boost 0.5 → final=1.0*1.5
    assert a["score"] == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 权重尺度不变：1:0 等价 100:0
# ---------------------------------------------------------------------------

def test_weight_scale_invariance():
    """权重同乘常数 norm 不变：1:0 与 100:0 结果一致。"""
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    kw = [_cand("a", 5.0), _cand("b", 3.0)]
    small = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 0.0])
    large = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[100.0, 0.0])
    s_by_id = {r["id"]: r["score"] for r in small}
    l_by_id = {r["id"]: r["score"] for r in large}
    assert s_by_id == pytest.approx(l_by_id)


# ---------------------------------------------------------------------------
# threshold 在 entity boost 之前：boost 不能救回被 threshold 过滤的文档
# ---------------------------------------------------------------------------

def test_threshold_gates_before_entity_boost():
    """threshold 作用于 norm_score（boost 前），boost 不能把被过滤的文档救回。

    b 仅语义 rank2，单路权重下 norm = (1/(K+2)) / (1/(K+1)) ≈ 0.984；boost 0.5 后
    final ≈ 1.476。设 threshold=1.0（介于 norm 与 final 之间）：若 threshold 在 boost
    之后判，b 会过；实际 b 被丢弃——证明 threshold 在 boost 之前。
    """
    sem = [_cand("a", 0.9), _cand("b", 0.7)]
    boosts = {"b": 0.5}
    ranked = score_and_rank_multi(
        [sem], entity_boosts=boosts, threshold=1.0, top_k=10, weights=[1.0]
    )
    ids = {r["id"] for r in ranked}
    assert "a" in ids  # a rank1 norm=1.0 >= 1.0 过
    assert "b" not in ids  # b norm≈0.984 < 1.0，boost 救不回


def test_threshold_norm_changes_with_weights():
    """权重变化改变"仅单路命中"文档的 norm：切权重后原 threshold 可能不再适用。

    c 仅在关键字路 rank2：
      1:0 → 关键字权重 0，c norm=0（被丢弃）；
      1:1 → c rrf=1/(K+2)，max_rrf=2/(K+1)，norm ≈ 0.492。
    a 双路 rank1 在 1:0 与 1:1 下 norm 均为 1.0（双路贡献之和恰等于 max_rrf），
    故"双路命中"文档不受权重比例影响；只有"仅单路命中"文档的 norm 随权重变化。
    本例固化此行为，提示后续调参时重点评估 threshold 对仅单路文档的影响。
    """
    sem = [_cand("a", 0.9)]
    kw = [_cand("a", 8.0), _cand("c", 6.0)]  # a 双路 rank1；c 仅关键字 rank2
    r10 = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 0.0])
    r11 = score_and_rank_multi([sem, kw], threshold=0.0, top_k=10, weights=[1.0, 1.0])
    a10 = next(r for r in r10 if r["id"] == "a")["score"]
    a11 = next(r for r in r11 if r["id"] == "a")["score"]
    assert a10 == pytest.approx(1.0)  # 双路 rank1，权重比例不影响 norm
    assert a11 == pytest.approx(1.0)

    # c 仅关键字路 rank2：1:0 时 norm=0，1:1 时 norm≈0.492
    c11 = next((r for r in r11 if r["id"] == "c"), None)
    assert c11 is not None
    assert c11["score"] == pytest.approx((1.0 / (RRF_K + 2)) / (2.0 / (RRF_K + 1)))

    # threshold=0.45：1:0 时 c(norm=0) 不过；1:1 时 c(norm≈0.492) 过
    r10_gate = score_and_rank_multi([sem, kw], threshold=0.45, top_k=10, weights=[1.0, 0.0])
    r11_gate = score_and_rank_multi([sem, kw], threshold=0.45, top_k=10, weights=[1.0, 1.0])
    assert "c" not in {r["id"] for r in r10_gate}  # norm 0 < 0.45
    assert "c" in {r["id"] for r in r11_gate}     # norm ≈0.492 >= 0.45


# ---------------------------------------------------------------------------
# _resolve_weights 直接单测：权重校验/降级的纯函数边界
# ---------------------------------------------------------------------------

def test_resolve_weights_none_returns_semantic_only():
    """None → 项目默认纯语义（第0路1其余0），与配置错降级一致，不留等权隐性陷阱。"""
    assert _resolve_weights(None, 2) == [1.0, 0.0]
    assert _resolve_weights(None, 3) == [1.0, 0.0, 0.0]
    assert _resolve_weights(None, 0) == []


def test_resolve_weights_valid_passthrough():
    """合法权重原样返回。"""
    assert _resolve_weights([1.0, 0.5], 2) == [1.0, 0.5]
    assert _resolve_weights([1.0, 0.0], 2) == [1.0, 0.0]  # 0 合法（纯语义）


def test_resolve_weights_length_mismatch_falls_back(caplog):
    """长度不匹配 → 降级纯语义（第0路1其余0）+ error 日志。"""
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        result = _resolve_weights([1.0, 0.5, 0.3], 2)
    assert result == [1.0, 0.0]
    assert "length" in caplog.text.lower()


def test_resolve_weights_negative_falls_back(caplog):
    """含负值 → 降级纯语义 + error 日志。"""
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        result = _resolve_weights([-5.0, 1.0], 2)
    assert result == [1.0, 0.0]
    assert "negative" in caplog.text.lower()


def test_resolve_weights_none_value_falls_back(caplog):
    """含 None 值 → 降级纯语义 + error 日志。"""
    with caplog.at_level("ERROR", logger="mem0_server.mem0_ext.scoring"):
        result = _resolve_weights([1.0, None], 2)
    assert result == [1.0, 0.0]
    assert "negative" in caplog.text.lower()  # 日志文案含 negative/None


def test_resolve_weights_single_source_fallback():
    """单源降级：fallback = [1.0]。"""
    assert _resolve_weights([-1.0], 1) == [1.0]


def test_resolve_weights_zero_sources_fallback():
    """0 源降级：fallback = []（空，不会越界）。"""
    assert _resolve_weights([1.0], 0) == []
