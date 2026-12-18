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
