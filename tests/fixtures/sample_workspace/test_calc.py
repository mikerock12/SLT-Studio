from calc import calculate_ccu_burn, clamp_context


def test_calculate_ccu_burn():
    assert calculate_ccu_burn(1.96, 30) == 0.98
    assert calculate_ccu_burn(0.0, 60) == 0.0


def test_clamp_context():
    assert clamp_context(32768, 8192) == 8192
    assert clamp_context(4096, 8192) == 4096
