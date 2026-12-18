"""已打开文档列表与激活的离线测试（假 COM 对象，不连 SolidWorks）。"""
from __future__ import annotations

import types

import pytest

from scripts import sw_documents as docs


class FakeDoc:
    def __init__(self, title, path, doc_type=1, dirty=False, read_only=False):
        self.GetTitle = lambda: title
        self.GetPathName = lambda: path
        self.GetType = lambda: doc_type
        self.GetSaveFlag = lambda: dirty
        self.IsOpenedReadOnly = lambda: read_only


class FakeSW:
    """activate_land: 激活后实际落到的文档（可模拟回读不符）。"""

    def __init__(self, documents, active=None):
        self.documents = documents
        self.active = active
        self.activate_land = None
        self.activated = []
        self.opened = []

    def GetDocuments(self):
        return list(self.documents)

    @property
    def ActiveDoc(self):
        return self.active

    def ActivateDoc3(self, title, *_):
        self.activated.append(title)
        if self.activate_land is not None:
            self.active = self.activate_land
        else:
            self.active = next(d for d in self.documents if d.GetTitle() == title)


def all_top(_sw):
    """离线注入：把全部文档视为顶层（真机用 sw_connect.top_level_documents）。"""
    return {docs.normalize_path(d.GetPathName()) for d in _ALL}


A = FakeDoc("a.SLDPRT", r"C:\Work\A.SLDPRT", dirty=True)
B = FakeDoc("b.SLDASM", r"C:\Work\sub\B.SLDASM", doc_type=2, read_only=True)
_ALL = [A, B]


def test_list_fields_and_active_flag():
    result = docs.list_documents(FakeSW([A, B], active=B), top_level=all_top)
    assert result["active_path"] == r"C:\Work\sub\B.SLDASM"
    first, second = result["documents"]
    assert first == {"title": "a.SLDPRT", "path": r"C:\Work\A.SLDPRT", "type": 1,
                     "needs_rebuild": None, "dirty": True, "read_only": False, "top_level": True, "active": False}
    assert second["type"] == 2 and second["read_only"] is True and second["active"] is True


def test_list_without_active_document():
    result = docs.list_documents(FakeSW([A], active=None), top_level=all_top)
    assert result["active_path"] is None
    assert result["documents"][0]["active"] is False


def test_activate_matches_path_case_and_separator_insensitive():
    sw = FakeSW([A, B], active=A)
    result = docs.activate_document(sw, "c:/work/SUB/b.sldasm")
    assert sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["opened"] is False


def test_activate_not_open_reports_open_documents():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.DocumentNotOpenError) as info:
        docs.activate_document(sw, r"C:\Work\Other.SLDPRT")
    # 只列文件名，不暴露目录
    listing = str(info.value).split("。", 1)[1]
    assert "A.SLDPRT" in listing and r"C:\Work" not in listing
    assert sw.activated == []


def test_activate_open_if_needed_uses_open_fn():
    sw = FakeSW([A], active=A)

    def open_fn(app, path):
        app.documents.append(B)

    result = docs.activate_document(sw, r"C:\Work\sub\B.SLDASM", open_if_needed=True, open_fn=open_fn)
    assert result["opened"] is True and sw.activated == ["b.SLDASM"]


def test_activate_readback_mismatch_raises():
    sw = FakeSW([A, B], active=A)
    sw.activate_land = A
    with pytest.raises(docs.ActivationMismatchError):
        docs.activate_document(sw, r"C:\Work\sub\B.SLDASM")


def test_list_marks_assembly_component_not_top_level():
    comp = FakeDoc("c.SLDPRT", r"C:\Work\C.SLDPRT")
    sw = FakeSW([A, comp], active=A)
    result = docs.list_documents(sw, top_level=lambda _sw: {docs.normalize_path(A.GetPathName())})
    assert [d["top_level"] for d in result["documents"]] == [True, False]


def test_list_unsaved_document_matched_by_title():
    new = FakeDoc("Part1", "")
    other = FakeDoc("Part2", "")
    result = docs.list_documents(FakeSW([new, other], active=other), top_level=lambda _sw: set())
    assert [d["active"] for d in result["documents"]] == [False, True]
    assert all(d["top_level"] for d in result["documents"])


class PseudoCallableDoc(FakeDoc):
    """模拟 win32com 动态分发的“伪可调用”ActiveDoc：能被调用，但调用即报找不到成员。"""

    def __call__(self):
        raise Exception("Member not found")


def test_pseudo_callable_active_doc_is_read_as_value():
    a = PseudoCallableDoc("a.SLDPRT", r"C:\Work\A.SLDPRT")
    sw = FakeSW([a], active=a)
    assert docs.list_documents(sw, top_level=lambda _s: {docs.normalize_path(a.GetPathName())})["active_path"] == a.GetPathName()
    b = PseudoCallableDoc("b.SLDASM", r"C:\Work\B.SLDASM")
    sw = FakeSW([a, b], active=a)
    assert docs.activate_document(sw, b.GetPathName())["status"] == "ok"


def test_activate_expands_env_and_user(monkeypatch):
    # %VAR% 形式只在 Windows 的 os.path 下展开，离线用 $VAR 验证展开确实发生
    monkeypatch.setenv("SWROOT", "C:/Work")
    sw = FakeSW([A], active=None)
    assert docs.activate_document(sw, "$SWROOT/a.sldprt")["status"] == "ok"


def test_activate_retries_with_full_path_on_title_clash():
    x1 = FakeDoc("X", r"C:\Work\X.SLDPRT")
    x2 = FakeDoc("X", r"C:\Work\X.SLDASM", doc_type=2)
    sw = FakeSW([x1, x2], active=x1)

    def activate(app, name):
        app.activated.append(name)
        app.active = x1 if name == "X" else next(d for d in app.documents if d.GetPathName() == name)

    result = docs.activate_document(sw, r"C:\Work\X.SLDASM", activate=activate)
    assert sw.activated == ["X", r"C:\Work\X.SLDASM"] and result["activated_path"] == x2.GetPathName()


def test_activate_open_if_needed_but_still_missing_raises():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.ActivationMismatchError):
        docs.activate_document(sw, r"C:\Work\B.SLDASM", open_if_needed=True, open_fn=lambda app, p: None)


# ---- issue #41：按文件名激活、歧义、列表截断 ---------------------------------------

def test_activate_by_unique_file_name_case_insensitive():
    sw = FakeSW([A, B], active=A)
    result = docs.activate_document(sw, "B.sldasm")
    assert sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["activated_path"] == r"C:\Work\sub\B.SLDASM"


def test_activate_ambiguous_file_name_lists_only_matches():
    x1 = FakeDoc("x.SLDPRT", r"C:\P1\X.SLDPRT")
    x2 = FakeDoc("x.SLDPRT", r"D:\P2\x.sldprt")
    sw = FakeSW([A, x1, x2], active=A)
    with pytest.raises(docs.AmbiguousDocumentError) as info:
        docs.activate_document(sw, "x.SLDPRT")
    text = str(info.value)
    assert r"C:\P1\X.SLDPRT" in text and r"D:\P2\x.sldprt" in text and "A.SLDPRT" not in text
    assert sw.activated == []


def test_activate_unknown_file_name_not_open():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.DocumentNotOpenError):
        docs.activate_document(sw, "Other.SLDPRT")
    # 只给文件名时不能打开（没有目录）
    with pytest.raises(docs.DocumentNotOpenError, match="完整路径"):
        docs.activate_document(sw, "Other.SLDPRT", open_if_needed=True, open_fn=lambda app, p: None)
    assert sw.activated == []


def test_not_open_listing_truncated_to_ten_with_total():
    many = [FakeDoc(f"p{i}.SLDPRT", rf"C:\Work\P{i}.SLDPRT") for i in range(59)]
    sw = FakeSW(many, active=many[0])
    with pytest.raises(docs.DocumentNotOpenError) as info:
        docs.activate_document(sw, r"C:\Work\Other.SLDPRT")
    text = str(info.value)
    assert "共 59 个" in text and "P9.SLDPRT" in text and "P10.SLDPRT" not in text


def test_is_bare_file_name():
    assert docs.is_bare_file_name("a.SLDPRT")
    assert not docs.is_bare_file_name(r"C:\Work\a.SLDPRT")
    assert not docs.is_bare_file_name("sub/a.SLDPRT")
    assert not docs.is_bare_file_name("C:a.SLDPRT")


def test_activate_by_file_name_with_open_if_needed_already_open_skips_open_fn():
    sw = FakeSW([A, B], active=A)
    calls = []
    result = docs.activate_document(sw, "b.sldasm", open_if_needed=True,
                                    open_fn=lambda app, p: calls.append(p))
    assert calls == [] and sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["opened"] is False

# ---- close_documents --------------------------------------------------------

class CloseSW(FakeSW):
    """CloseDoc 会真的从列表里移除；关掉文档后前台漂到第一个文档（模拟 SolidWorks 乱切）。

    name 先按完整路径匹配，再按标题（隐藏扩展名时同名文档取列表里第一个，和真机的歧义一致）。
    blind_title=True 时无视路径、只按标题关，模拟 CloseDoc 不认路径。
    """

    def __init__(self, documents, active=None, keep_open=(), blind_title=False, fail_on=None, unload_with=None):
        super().__init__(documents, active)
        self.unload_with = unload_with or {}  # 关某文档时随之卸载的文档（装配体的组件）
        self.closed = []
        self.close_names = []
        self.keep_open = set(keep_open)
        self.blind_title = blind_title
        self.fail_on = fail_on

    def CloseDoc(self, name):
        self.close_names.append(name)
        if name == self.fail_on:
            raise RuntimeError("COM 异常")
        gone = None
        if not self.blind_title:
            gone = next((d for d in self.documents if docs.normalize_path(d.GetPathName()) == docs.normalize_path(name)), None)
        if gone is None:
            # 不认路径时按“隐藏扩展名后的标题”关：取路径的文件名主干，或直接是标题
            stem = name.replace("\\", "/").rsplit("/", 1)[-1]
            titles = {stem, stem.rsplit(".", 1)[0]}
            gone = next(d for d in self.documents if d.GetTitle() in titles)
        self.closed.append(gone.GetTitle())
        if gone.GetTitle() in self.keep_open:
            return
        self.documents.remove(gone)
        for extra in self.unload_with.get(gone.GetTitle(), ()):
            if extra in self.documents:  # 组件可能已经先单独关掉了
                self.documents.remove(extra)
        if self.documents and self.active is not None:
            self.active = self.documents[0]
        elif not self.documents:
            self.active = None


def _trio():
    a = FakeDoc("A024.SLDASM", r"C:\W\A024.SLDASM", doc_type=2)
    b = FakeDoc("wrench_up.SLDPRT", r"C:\W\wrench_up.SLDPRT", dirty=True)
    c = FakeDoc("wrench_down.SLDPRT", r"C:\W\sub\wrench_down.SLDPRT", dirty=True)
    return a, b, c


def test_close_by_path_restores_active_document():
    a, b, c = _trio()
    sw = CloseSW([b, a, c], active=a)
    result = docs.close_documents(sw, [r"c:/w/SUB/wrench_down.sldprt"])
    assert sw.closed == ["wrench_down.SLDPRT"]
    assert [d.GetTitle() for d in sw.documents] == ["wrench_up.SLDPRT", "A024.SLDASM"]
    assert result["status"] == "ok"
    assert result["closed"] == [{"title": "wrench_down.SLDPRT", "path": r"C:\W\sub\wrench_down.SLDPRT",
                                 "saved": False, "discarded_changes": True}]
    # 关闭后前台被 SolidWorks 切到 wrench_up，应切回 A024
    assert sw.activated == ["A024.SLDASM"]
    assert result["active_path"] == r"C:\W\A024.SLDASM" and result["active_restored"] is True


def test_close_by_file_name_and_multiple_targets():
    a, b, c = _trio()
    sw = CloseSW([a, b, c], active=a)
    result = docs.close_documents(sw, ["WRENCH_UP.sldprt", "wrench_down.sldprt"])
    assert sorted(sw.closed) == ["wrench_down.SLDPRT", "wrench_up.SLDPRT"]
    assert [d["title"] for d in result["closed"]] == ["wrench_up.SLDPRT", "wrench_down.SLDPRT"]
    assert sw.documents == [a]


def test_close_active_document_does_not_reactivate():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=b)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert sw.activated == [] and result["active_restored"] is False
    assert result["active_path"] == r"C:\W\A024.SLDASM"


def test_close_save_changes_saves_dirty_only():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    saved = []
    result = docs.close_documents(sw, ["wrench_up.SLDPRT", "A024.SLDASM"], save_changes=True,
                                  save=lambda m: saved.append(m.GetTitle()) or True)
    assert saved == ["wrench_up.SLDPRT"]
    assert result["closed"][0]["saved"] is True and result["closed"][0]["discarded_changes"] is False
    assert result["closed"][1]["saved"] is False and result["closed"][1]["discarded_changes"] is False


def test_close_save_failure_keeps_document_open():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"], save_changes=True, save=lambda m: False)
    assert sw.closed == [] and sw.documents == [a, b]
    assert result["status"] == "partial" and result["failed"][0]["reason"] == "保存失败，未关闭"


def test_close_without_save_discards_and_reports():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert result["closed"][0]["discarded_changes"] is True and result["closed"][0]["saved"] is False


def test_close_unresolved_target_closes_nothing():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    with pytest.raises(docs.CloseTargetError) as info:
        docs.close_documents(sw, ["wrench_up.SLDPRT", "missing.SLDPRT"])
    assert "missing.SLDPRT" in str(info.value)
    assert sw.closed == []


def test_close_not_open_listing_truncated_like_activate():
    many = [FakeDoc(f"p{i}.SLDPRT", rf"C:\Work\P{i}.SLDPRT") for i in range(59)]
    sw = CloseSW(many, active=many[0])
    with pytest.raises(docs.CloseTargetError) as info:
        docs.close_documents(sw, ["Other.SLDPRT"])
    text = str(info.value)
    assert "共 59 个" in text and "P9.SLDPRT" in text and "P10.SLDPRT" not in text
    assert sw.closed == []


def test_close_ambiguous_file_name_requires_full_path():
    x1 = FakeDoc("p.SLDPRT", r"C:\one\p.SLDPRT")
    x2 = FakeDoc("p.SLDPRT", r"C:\two\p.SLDPRT")
    sw = CloseSW([x1, x2], active=x1)
    with pytest.raises(docs.CloseTargetError, match="完整路径") as info:
        docs.close_documents(sw, ["p.SLDPRT"])
    assert r"C:\one\p.SLDPRT" in str(info.value) and r"C:\two\p.SLDPRT" in str(info.value)
    assert sw.closed == []


def test_close_still_open_is_reported_not_claimed():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a, keep_open={"wrench_up.SLDPRT"})
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert result["status"] == "partial" and result["closed"] == []
    assert result["still_open"][0]["title"] == "wrench_up.SLDPRT"
    assert "discarded_changes" not in result["still_open"][0]


def test_close_calls_on_closed_hook_and_dedupes_targets():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    hooked = []
    docs.close_documents(sw, ["wrench_up.SLDPRT", r"C:\W\wrench_up.SLDPRT"], on_closed=hooked.append)
    assert hooked == [b] and sw.closed == ["wrench_up.SLDPRT"]


def _same_title_pair():
    """隐藏扩展名：同名零件和装配体标题都是 A024。"""
    part = FakeDoc("A024", r"C:\W\A024.SLDPRT", doc_type=1, dirty=True)
    asm = FakeDoc("A024", r"C:\W\A024.SLDASM", doc_type=2, dirty=True)
    return part, asm


def test_close_passes_full_path_so_same_title_documents_are_not_mixed_up():
    part, asm = _same_title_pair()
    sw = CloseSW([asm, part], active=asm)  # 装配体排在前面：按标题关会先命中它
    result = docs.close_documents(sw, [r"C:\W\A024.SLDPRT"])
    assert sw.close_names == [r"C:\W\A024.SLDPRT"]
    assert sw.documents == [asm]
    assert [c["path"] for c in result["closed"]] == [r"C:\W\A024.SLDPRT"]
    assert result["status"] == "ok"


def test_close_stops_when_wrong_document_was_closed():
    part, asm = _same_title_pair()
    other = FakeDoc("B.SLDPRT", r"C:\W\B.SLDPRT")
    sw = CloseSW([asm, part, other], active=other, blind_title=True)  # CloseDoc 只认标题，关到装配体
    result = docs.close_documents(sw, [r"C:\W\A024.SLDPRT", r"C:\W\B.SLDPRT"])
    assert result["status"] == "partial" and "多关了" in result["error"]
    assert result["unexpectedly_closed"] == [{"title": "A024", "path": r"C:\W\A024.SLDASM"}]
    assert sw.close_names == [r"C:\W\A024.SLDPRT"]  # 没有继续关后面的 B
    assert other in sw.documents


def test_close_extensionless_name_is_not_a_file_name_match():
    part, asm = _same_title_pair()
    sw = CloseSW([asm, part], active=asm)
    with pytest.raises(docs.CloseTargetError, match="未打开"):
        docs.close_documents(sw, ["A024"])
    assert sw.close_names == []


def test_close_exception_midway_keeps_progress_and_restores_active():
    a, b, c = _trio()
    sw = CloseSW([b, c, a], active=a, fail_on=r"C:\W\sub\wrench_down.SLDPRT")
    result = docs.close_documents(sw, [r"C:\W\wrench_up.SLDPRT", r"C:\W\sub\wrench_down.SLDPRT"])
    assert result["status"] == "partial" and "COM 异常" in result["error"]
    assert [d["title"] for d in result["closed"]] == ["wrench_up.SLDPRT"]
    assert result["active_path"] == r"C:\W\A024.SLDASM" and result["active_restored"] is True


def _asm_with_components():
    asm = FakeDoc("Top.SLDASM", r"C:\W\Top.SLDASM", doc_type=2)
    c1 = FakeDoc("c1.SLDPRT", r"C:\W\c1.SLDPRT", dirty=True)
    c2 = FakeDoc("c2.SLDPRT", r"C:\W\c2.SLDPRT")
    solo = FakeDoc("solo.SLDPRT", r"C:\W\solo.SLDPRT")
    top = lambda _sw: {docs.normalize_path(asm.GetPathName()), docs.normalize_path(solo.GetPathName())}
    return asm, c1, c2, solo, top


def test_closing_assembly_lists_unloaded_components_and_continues():
    asm, c1, c2, solo, top = _asm_with_components()
    sw = CloseSW([asm, c1, c2, solo], active=solo, unload_with={"Top.SLDASM": [c1, c2]})
    result = docs.close_documents(sw, [r"C:\W\Top.SLDASM", "solo.SLDPRT"], top_level=top)
    assert result["status"] == "ok" and "error" not in result and "unexpectedly_closed" not in result
    assert [c["title"] for c in result["closed"]] == ["Top.SLDASM", "solo.SLDPRT"]  # 后续目标没被停掉
    assert result["closed"][0]["unloaded_components"] == [
        {"title": "c1.SLDPRT", "path": r"C:\W\c1.SLDPRT", "discarded_changes": True},
        {"title": "c2.SLDPRT", "path": r"C:\W\c2.SLDPRT", "discarded_changes": False},
    ]
    assert "unloaded_components" not in result["closed"][1]


def test_closing_clean_assembly_with_dirty_component_saves_it_when_asked():
    # 真机 12-12：只存装配体时组件修改被丢弃；装配体没改、组件改了也要调 save（回调连同引用文档一起存）
    asm, c1, c2, solo, top = _asm_with_components()
    sw = CloseSW([asm, c1, c2, solo], active=solo, unload_with={"Top.SLDASM": [c1, c2]})
    saved = []

    def save(model):
        saved.append(model.GetTitle())
        c1.GetSaveFlag = lambda: False
        return True

    result = docs.close_documents(sw, [r"C:\W\Top.SLDASM"], save_changes=True, save=save, top_level=top)
    assert saved == ["Top.SLDASM"]
    entry = result["closed"][0]
    assert entry["saved"] is True and entry["discarded_changes"] is False
    assert [c["discarded_changes"] for c in entry["unloaded_components"]] == [False, False]


def test_closing_clean_assembly_with_clean_components_does_not_save():
    asm, _c1, c2, solo, top = _asm_with_components()
    sw = CloseSW([asm, c2, solo], active=solo, unload_with={"Top.SLDASM": [c2]})
    saved = []
    result = docs.close_documents(sw, [r"C:\W\Top.SLDASM"], save_changes=True,
                                  save=lambda m: saved.append(m) or True, top_level=top)
    assert saved == [] and result["closed"][0]["saved"] is False


def test_close_not_open_with_no_documents_has_single_parentheses():
    sw = CloseSW([], active=None)
    with pytest.raises(docs.CloseTargetError) as info:
        docs.close_documents(sw, ["x.SLDPRT"])
    assert "已打开文档（无）" in str(info.value)


def test_closing_assembly_without_top_level_info_still_flags_unexpected():
    asm, c1, c2, solo, _top = _asm_with_components()
    sw = CloseSW([asm, c1, solo], active=solo, unload_with={"Top.SLDASM": [c1]})
    result = docs.close_documents(sw, [r"C:\W\Top.SLDASM", "solo.SLDPRT"])
    assert result["status"] == "partial" and "多关了" in result["error"]
    assert sw.close_names == [r"C:\W\Top.SLDASM"]


def test_closing_assembly_that_unloads_a_top_level_document_is_still_a_mismatch():
    asm, c1, c2, solo, top = _asm_with_components()
    sw = CloseSW([asm, c1, solo], active=solo, unload_with={"Top.SLDASM": [solo]})
    result = docs.close_documents(sw, [r"C:\W\Top.SLDASM"], top_level=top)
    assert result["status"] == "partial"
    assert result["unexpectedly_closed"] == [{"title": "solo.SLDPRT", "path": r"C:\W\solo.SLDPRT"}]


def test_close_multiple_missing_targets_list_open_documents_once():
    sw = CloseSW([A, B], active=A)
    with pytest.raises(docs.CloseTargetError) as info:
        docs.close_documents(sw, ["x.SLDPRT", "y.SLDPRT"])
    text = str(info.value)
    assert "x.SLDPRT, y.SLDPRT" in text and text.count("共 2 个") == 1


def _with_components(asm, *parts):
    """给假装配体挂上 GetComponents(False)：返回这些零件路径的组件。"""
    comps = [types.SimpleNamespace(GetPathName=(lambda p=p: p.GetPathName())) for p in parts]
    asm.GetComponents = lambda toplevel_only: list(comps)
    return asm


def _two_assemblies():
    """A 带组件 ac（没改），B 带组件 bc（改了）；A、B 都是顶层。"""
    a = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    b = FakeDoc("B.SLDASM", r"C:\W\B.SLDASM", doc_type=2)
    ac = FakeDoc("ac.SLDPRT", r"C:\W\ac.SLDPRT")
    bc = FakeDoc("bc.SLDPRT", r"C:\W\bc.SLDPRT", dirty=True)
    _with_components(a, ac)
    _with_components(b, bc)
    top = lambda _sw: {docs.normalize_path(a.GetPathName()), docs.normalize_path(b.GetPathName())}
    return a, b, ac, bc, top


def test_dirty_component_of_another_assembly_does_not_save_target():
    # 审查 PR #49：关 A 时，B 的组件改了不能让没改过的 A 被 Save3 重写
    a, b, ac, bc, top = _two_assemblies()
    sw = CloseSW([a, b, ac, bc], active=b, unload_with={"A.SLDASM": [ac]})
    saved = []
    result = docs.close_documents(sw, [r"C:\W\A.SLDASM"], save_changes=True,
                                  save=lambda m: saved.append(m.GetTitle()) or True, top_level=top)
    assert saved == [] and result["status"] == "ok"
    entry = result["closed"][0]
    assert entry["saved"] is False
    assert entry["unloaded_components"] == [{"title": "ac.SLDPRT", "path": r"C:\W\ac.SLDPRT", "discarded_changes": False}]


def test_other_assembly_component_vanishing_is_not_counted_as_unloaded():
    # 只有本装配体的组件随它卸载算正常；别的装配体的组件少了照样按多关处理
    a, b, ac, bc, top = _two_assemblies()
    sw = CloseSW([a, b, ac, bc], active=b, unload_with={"A.SLDASM": [ac, bc]})
    result = docs.close_documents(sw, [r"C:\W\A.SLDASM"], top_level=top)
    assert result["status"] == "partial"
    assert result["unexpectedly_closed"] == [{"title": "bc.SLDPRT", "path": r"C:\W\bc.SLDPRT"}]


def test_own_dirty_component_still_saves_target_with_component_ownership():
    a, b, ac, bc, top = _two_assemblies()
    ac.GetSaveFlag = lambda: True
    sw = CloseSW([a, b, ac, bc], active=b, unload_with={"A.SLDASM": [ac]})
    saved = []
    result = docs.close_documents(sw, [r"C:\W\A.SLDASM"], save_changes=True,
                                  save=lambda m: saved.append(m.GetTitle()) or True, top_level=top)
    assert saved == ["A.SLDASM"] and result["closed"][0]["saved"] is True


def test_needs_save_before_close_uses_same_rules():
    a, b, ac, bc, top = _two_assemblies()
    sw = CloseSW([a, b, ac, bc], active=a)
    assert docs.needs_save_before_close(sw, a, top_level=top) is False   # 只有 B 的组件改了
    assert docs.needs_save_before_close(sw, b, top_level=top) is True    # B 自己的组件改了
    ac.GetSaveFlag = lambda: True
    assert docs.needs_save_before_close(sw, a, top_level=top) is True
    a.GetSaveFlag = lambda: True
    assert docs.needs_save_before_close(sw, a, top_level=top, components=None) is True


def test_read_component_paths_unreadable_returns_none():
    asm = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    assert docs.read_component_paths(asm) is None  # 没有 GetComponents：退回旧判定
    part = FakeDoc("p.SLDPRT", r"C:\W\Sub\p.SLDPRT")
    _with_components(asm, part)
    assert docs.read_component_paths(asm) == {docs.normalize_path(r"C:\W\Sub\p.SLDPRT")}


class UnloadingSW(CloseSW):
    """随装配体卸载的文档 COM 对象失效：再读任何成员都抛 AttributeError（issue #64）。"""

    def CloseDoc(self, name):
        before = list(self.documents)
        super().CloseDoc(name)
        for doc in before[1:]:
            if doc not in self.documents and doc.GetType() == 1 and doc.GetTitle() not in self.closed:
                def dead(title=doc.GetTitle()):
                    raise AttributeError("GetDocuments.GetPathName")
                doc.GetPathName = doc.GetTitle = doc.GetType = doc.GetSaveFlag = dead


def _asm_a_b():
    """装配体 asm，组件 a（有自己窗口，关装配体后仍开着）、b（随装配体卸载）。"""
    asm = FakeDoc("asm.SLDASM", r"C:\W\asm.SLDASM", doc_type=2)
    a = FakeDoc("a.SLDPRT", r"C:\W\a.SLDPRT")
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    _with_components(asm, a, b)
    top = lambda _sw: {docs.normalize_path(r"C:\W\asm.SLDASM")}
    sw = UnloadingSW([asm, a, b], active=asm, unload_with={"asm.SLDASM": [b]})
    return sw, top


def test_target_unloaded_with_assembly_is_not_an_error():
    sw, top = _asm_a_b()
    result = docs.close_documents(sw, [r"C:\W\asm.SLDASM", "a.SLDPRT", "b.SLDPRT"], top_level=top)
    assert result["status"] == "ok" and "error" not in result
    assert sw.close_names == [r"C:\W\asm.SLDASM", r"C:\W\a.SLDPRT"] and sw.documents == []
    assert result["closed"][2] == {"title": "b.SLDPRT", "path": r"C:\W\b.SLDPRT",
                                   "status": "unloaded_with_assembly",
                                   "assembly": r"C:\W\asm.SLDASM", "discarded_changes": True}
    assert "status" not in result["closed"][1]


def test_components_listed_before_assembly_close_normally():
    sw, top = _asm_a_b()
    result = docs.close_documents(sw, ["b.SLDPRT", "a.SLDPRT", r"C:\W\asm.SLDASM"], top_level=top)
    assert result["status"] == "ok" and sw.closed == ["b.SLDPRT", "a.SLDPRT", "asm.SLDASM"]
    assert all("status" not in c for c in result["closed"])


def test_components_kept_by_assembly_then_unloaded_with_it_are_ok():
    # 真机 12-13（PR #70）：先关组件时它们还被装配体引用、关后仍开着，随后随装配体一起卸载
    asm = FakeDoc("asm.SLDASM", r"C:\W\asm.SLDASM", doc_type=2)
    a = FakeDoc("a.SLDPRT", r"C:\W\a.SLDPRT")
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    _with_components(asm, a, b)
    top = lambda _sw: {docs.normalize_path(r"C:\W\asm.SLDASM")}
    sw = CloseSW([a, b, asm], active=a, keep_open={"a.SLDPRT", "b.SLDPRT"},
                 unload_with={"asm.SLDASM": [a, b]})
    result = docs.close_documents(sw, ["b.SLDPRT", "a.SLDPRT", r"C:\W\asm.SLDASM"], top_level=top)
    assert result["status"] == "ok" and "still_open" not in result and sw.documents == []
    assert [c["title"] for c in result["closed"]] == ["asm.SLDASM", "b.SLDPRT", "a.SLDPRT"]
    assert result["closed"][1] == {"title": "b.SLDPRT", "path": r"C:\W\b.SLDPRT", "saved": False,
                                   "status": "unloaded_with_assembly",
                                   "assembly": r"C:\W\asm.SLDASM", "discarded_changes": True}


def test_component_kept_open_by_unrelated_reference_stays_still_open():
    sw, top = _asm_a_b()
    sw.keep_open = {"a.SLDPRT"}
    sw.unload_with = {}
    result = docs.close_documents(sw, ["a.SLDPRT"], top_level=top)
    assert result["status"] == "partial" and result["still_open"][0]["title"] == "a.SLDPRT"


def test_real_close_failure_after_assembly_is_still_partial():
    sw, top = _asm_a_b()
    sw.fail_on = r"C:\W\a.SLDPRT"
    result = docs.close_documents(sw, [r"C:\W\asm.SLDASM", "a.SLDPRT", "b.SLDPRT"], top_level=top)
    assert result["status"] == "partial" and "COM 异常" in result["error"]
    assert [c["title"] for c in result["closed"]] == ["asm.SLDASM"]
