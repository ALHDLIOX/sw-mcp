from scripts.sw_output_summary import shape_interference


def test_filtered_interference_preserves_bounds_and_warning():
    item = {"components": [{"name": "Pin"}], "volume_mm3": 2,
            "bounds_mm": {"center": [1, 2, 3]}, "bounds_source": "interference_body"}
    result = {"items": [item, {"components": [{"name": "Bolt"}]}], "interference_count": 2,
              "marked_dirty": True, "dirty_warning": "dirty"}
    for summary, key in [(True, "top_by_volume"), (False, "items")]:
        shaped = shape_interference(result, summary_only=summary, limit=1, name_filter="pin")
        assert shaped[key] == [item]
        assert shaped["total"] == 1
        assert shaped["marked_dirty"] is True
        assert shaped["dirty_warning"] == "dirty"


def test_unknown_save_state_survives_summary_and_pagination():
    result = {"items": [], "interference_count": 0, "dirty_before": None,
              "dirty_after": True, "marked_dirty": None, "dirty_warning": "请人工核实"}
    for summary in (True, False):
        shaped = shape_interference(result, summary_only=summary, limit=1)
        assert shaped["dirty_before"] is None
        assert shaped["dirty_after"] is True
        assert shaped["marked_dirty"] is None
        assert shaped["dirty_warning"] == "请人工核实"
