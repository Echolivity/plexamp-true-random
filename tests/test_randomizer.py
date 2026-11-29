from plexamp_true_random.randomizer import fisher_yates


def test_empty_and_single_item_sequences():
    assert fisher_yates([]) == []
    assert fisher_yates([42]) == [42]


def test_shuffle_preserves_all_items():
    source = ["a", "b", "c", "d", "e"]
    result = fisher_yates(source)
    assert sorted(result) == sorted(source)
    assert source == ["a", "b", "c", "d", "e"]


def test_injected_random_source_controls_swaps():
    assert fisher_yates([0, 1, 2, 3], lambda upper: 0) == [1, 2, 3, 0]


def test_invalid_random_source_is_rejected():
    import pytest
    with pytest.raises(ValueError, match="out-of-range"):
        fisher_yates([1, 2], lambda upper: upper)
