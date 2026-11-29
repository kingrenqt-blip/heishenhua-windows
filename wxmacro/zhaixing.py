"""摘星楼 50 层属性斩杀线（数据来自用户提供的属性表图片，已按原图逐层核对）。

层数属性 = 基数 × m，m 按层分段：
  1-10 层   m = L
  11-20 层  m = 10 + 3(L-10)
  21-30 层  m = 40 + 5(L-20)
  31-40 层  m = 90 + 10(L-30)
  41-50 层  m = 220 + 30(L-41)

两条斩杀线（任一成立即 100% 安全）：
  100% 闪避：自身闪避 ≥ 摘星命中 × 3（妖族 ÷2.7），摘星命中 = 2400m
  100% 不死：生命÷5 + 最低防御×2 ≥ 攻击上限（8400m）且 防爆 ≥ 暴击（1800m）
"""

HIT_BASE = 2400
ATK_BASE = 8400
CRIT_BASE = 1800


def m_of(layer):
    if 1 <= layer <= 10:
        return layer
    if 11 <= layer <= 20:
        return 10 + 3 * (layer - 10)
    if 21 <= layer <= 30:
        return 40 + 5 * (layer - 20)
    if 31 <= layer <= 40:
        return 90 + 10 * (layer - 30)
    if 41 <= layer <= 50:
        return 220 + 30 * (layer - 41)
    raise ValueError("层数必须在 1~50：%r" % layer)


def dodge_line_holds(dodge, layer, yao=False):
    m = m_of(layer)
    if yao:
        # 闪避 ≥ 2400m × 2.7，整数运算避免浮点误差
        return dodge * 10 >= HIT_BASE * m * 27
    return dodge >= HIT_BASE * m * 3


def survival_line_holds(hp, mdef, pdef, antiburst, layer):
    m = m_of(layer)
    if hp / 5.0 + min(mdef, pdef) * 2.0 < ATK_BASE * m:
        return False
    return antiburst >= CRIT_BASE * m


def max_safe_layer(stats):
    """100% 安全的最高层；m 单调递增，首次不满足即可停。"""
    best = 0
    yao = "妖" in str(stats.get("流派", ""))
    dodge = int(stats.get("闪避", 0) or 0)
    hp = int(stats.get("生命", 0) or 0)
    mdef = int(stats.get("法防", 0) or 0)
    pdef = int(stats.get("物防", 0) or 0)
    antiburst = int(stats.get("防爆", 0) or 0)
    for layer in range(1, 51):
        safe = dodge_line_holds(dodge, layer, yao) or survival_line_holds(hp, mdef, pdef, antiburst, layer)
        if not safe:
            break
        best = layer
    return best
