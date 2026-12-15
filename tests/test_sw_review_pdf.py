"""@brief SolidWorks PDF 矢量文字边界复核测试。"""
from pathlib import Path

import pytest

from scripts.sw_review import _import_pdf_parser, _PDF_DIMENSION_TEXT, inspect_pdf_text_layout
from scripts.sw_drawing_review import review_drawing_artifacts


def test_final_pdf_glyph_bounds_replace_native_note_extent_including_leader():
    from scripts.sw_drawing_review import _MODULE
    native_box = {'left':.05,'bottom':.10,'right':.20,'top':.25}
    structure = {'sheet_size':{'width_m':.42,'height_m':.297},
                 'notes':[{'text':'2X M3x0.5 DEPTH 6','box':native_box}]}
    notes = {'pdf':{'pages':[{'page':1,'widthPt':420,'heightPt':297}]},
             'pdf_matches':[{'text':'2X M3x0.5 DEPTH 6','page':1,'bbox_pt':[50,40,100,45]}]}
    result = _MODULE._with_rendered_note_boxes(structure,notes)
    assert result['notes'][0]['native_annotation_extent'] == native_box
    assert result['notes'][0]['box_source'] == 'pdf_vector_text'
    assert result['notes'][0]['box']['left'] == pytest.approx(.05)
    assert result['notes'][0]['box']['bottom'] == pytest.approx(.252)
    assert structure['notes'][0]['box'] == native_box


def test_pdf_vector_text_boxes_are_extracted_without_claiming_com_native(tmp_path: Path) -> None:
    """@brief PDF span 应保留真实边界来源，并识别尺寸候选。"""
    try:
        fitz = _import_pdf_parser()
    except ImportError:
        pytest.skip("PyMuPDF 未安装")
    target = tmp_path / "drawing.pdf"
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((72, 100), "DIM R10 mm", fontsize=12)
    document.save(target)
    document.close()

    report = inspect_pdf_text_layout(target)
    assert report["status"] == "review_required"
    assert report["source"] == "solidworks_pdf_vector_text"
    assert report["native_com_bounding_box_available"] is False
    assert report["text_span_count"] == 1
    assert report["numeric_text_span_count"] == 1
    assert report["pages"][0]["textSpans"][0]["bboxPt"][2] > report["pages"][0]["textSpans"][0]["bboxPt"][0]


def test_pdf_repeated_hole_dimension_is_recognised_when_diameter_is_vector(tmp_path: Path) -> None:
    """直径符号可能以矢量图元输出，文字层只剩 4X 10。"""
    fitz = _import_pdf_parser()
    target = tmp_path / "hole-dimension.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((50, 80), "4X 10", fontsize=12)
    page.insert_text((50, 120), "4X bracket", fontsize=12)
    document.save(target)
    document.close()
    spans = inspect_pdf_text_layout(target)["pages"][0]["textSpans"]
    assert next(item for item in spans if item["text"] == "4X 10")["dimensionCandidate"] is True
    assert next(item for item in spans if item["text"] == "4X bracket")["dimensionCandidate"] is False


@pytest.mark.parametrize("text", ["4X 10", "4x10", "4×Ø10", " 4 X 10.5 "])
def test_repeated_hole_text_variants_are_dimension_candidates(text):
    assert _PDF_DIMENSION_TEXT.search(text)


@pytest.mark.parametrize("text", ["4X bracket", "PART 4X 10", "4X 10 PART"])
def test_repeated_hole_text_does_not_match_unrelated_text(text):
    assert not _PDF_DIMENSION_TEXT.search(text)


@pytest.mark.parametrize("text", ["90°", "45.5°", "30 deg"])
def test_angular_dimension_candidates_do_not_require_word_boundary_after_degree(text):
    assert _PDF_DIMENSION_TEXT.search(text)


@pytest.mark.parametrize("text", ["90°C", "90°angle"])
def test_degree_inside_unrelated_unit_or_word_is_not_angular_dimension(text):
    assert not _PDF_DIMENSION_TEXT.search(text)


def test_pdf_overlapping_vector_text_is_reported(tmp_path: Path) -> None:
    """@brief 同页实际文字框重叠应返回稳定错误码。"""
    try:
        fitz = _import_pdf_parser()
    except ImportError:
        pytest.skip("PyMuPDF 未安装")
    target = tmp_path / "overlap.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((50, 80), "R10 mm", fontsize=20)
    page.insert_text((55, 80), "R12 mm", fontsize=20)
    document.save(target)
    document.close()

    report = inspect_pdf_text_layout(target)
    assert report["error_code"] == "DRAWING_PDF_TEXT_OVERLAP_RISK"
    assert report["overlaps"]
    assert report["overlaps"][0]["confirmedGeometryOverlap"] is True
    assert report["overlaps"][0]["confirmedVisualDefect"] is False


def test_pdf_frame_labels_and_single_character_markers_are_not_overlap_defects(tmp_path: Path) -> None:
    """@brief 图框分区字母/单字符页码的字体盒相交不应阻断真实图纸。"""
    fitz = _import_pdf_parser()
    target = tmp_path / "frame-labels.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((50, 80), "签    字", fontsize=12)
    page.insert_text((50, 80), "F", fontsize=15)
    page.insert_text((150, 120), "共  张", fontsize=12)
    page.insert_text((150, 120), "1", fontsize=15)
    document.save(target)
    document.close()

    report = inspect_pdf_text_layout(target)

    assert report["overlaps"] == []


def test_pdf_overlapping_vector_text_blocks_drawing_delivery(tmp_path: Path) -> None:
    """@brief PDF 已确认文字框重叠时，工程图审查不能沿其它路径放行。"""
    fitz = _import_pdf_parser()
    target = tmp_path / "overlap-delivery.pdf"
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((72, 100), "R10 mm", fontsize=20)
    page.insert_text((77, 100), "R12 mm", fontsize=20)
    document.save(target)
    document.close()
    spec = {
        "schemaVersion": "1.0", "sourceModel": "C:/cad/part.sldprt", "documentType": "part",
        "standard": "GB_T", "projection": "first_angle", "paperSize": "A3",
        "modelSizeMm": [120, 80, 12],
        "views": {"front": {}, "top": {}, "right": {}},
        "outputs": {"slddrw": True, "pdf": True, "report": True},
    }
    structure = {
        "sheets": ["Sheet1"], "sheet_size": {"width_m": 0.42, "height_m": 0.297},
        "views": [
            {"name": "Front", "box": {"left": 0.20, "bottom": 0.10, "right": 0.32, "top": 0.18}},
            {"name": "Top", "box": {"left": 0.20, "bottom": 0.08, "right": 0.32, "top": 0.095}},
            {"name": "Right", "box": {"left": 0.08, "bottom": 0.10, "right": 0.18, "top": 0.18}},
        ], "dimensions": [],
        "title_block": {"box": {"left": 0.23, "bottom": 0.01, "right": 0.40, "top": 0.06}},
    }
    result = review_drawing_artifacts(spec, structure=structure, pdf_path=target)

    assert result["status"] == "blocked"
    assert result["manual_review_required"] is True
    assert any(item["code"] == "DRAWING_PDF_TEXT_OVERLAP_RISK" for item in result["findings"])


def test_pdf_single_spaced_label_lines_are_not_overlap(tmp_path: Path) -> None:
    """@brief 剖视标签两行的字体 bbox 相交但字形不接触，不应判重叠。"""
    fitz = _import_pdf_parser()
    target = tmp_path / "section-label.pdf"
    document = fitz.open()
    page = document.new_page(width=1191, height=842)
    page.insert_text((752.7, 370.5), "SECTION A-A", fontsize=12.4)
    page.insert_text((758.9, 383.3), "SCALE 1 : 1", fontsize=12.4)
    document.save(target)
    document.close()

    report = inspect_pdf_text_layout(target)

    first, second = report["pages"][0]["textSpans"]
    assert first["bboxPt"][3] > second["bboxPt"][1]
    assert report["overlaps"] == []
    assert report["error_code"] is None


@pytest.mark.parametrize("second_origin,rotate", [((55, 85), 0), ((55, 80), 90)])
def test_pdf_offset_or_rotated_text_on_top_is_still_overlap(tmp_path: Path, second_origin, rotate) -> None:
    """@brief 基线错开或竖排文字真正压在另一段上时仍应判重叠。"""
    fitz = _import_pdf_parser()
    target = tmp_path / "stacked.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((50, 80), "SECTION A-A", fontsize=12.4)
    page.insert_text(second_origin, "SCALE 1 : 1", fontsize=12.4, rotate=rotate)
    document.save(target)
    document.close()

    assert inspect_pdf_text_layout(target)["error_code"] == "DRAWING_PDF_TEXT_OVERLAP_RISK"
