"""零件材料库查找、设置与回读校验。"""
from __future__ import annotations

import difflib
import re
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath

if __package__:
    from . import sw_connect as com
else:
    import sw_connect as com


def _optional(obj, member):
    try:
        return com.get_com_member(obj, member)
    except Exception:
        return None


def _split_id(raw):
    db, _, name = str(raw or "").rpartition("|")
    return name.strip() or None, db.strip() or None


def _configured_material(model, configuration):
    try:
        return com.read_com_outputs(
            model, "GetMaterialPropertyName2", (configuration,),
            com.VARIANT(com.pythoncom.VT_BYREF | com.pythoncom.VT_BSTR, ""),
        )
    except Exception:
        return None


def read_material(model, configuration="", *, raw=None):
    """读取零件材料，在配置接口不可用时解析活动配置材料 ID。"""
    if _optional(model, "GetType") in (2, 3):
        return None, None
    name, db = _split_id(raw if raw is not None else _optional(model, "MaterialIdName"))
    current = _configured_material(model, configuration)
    if current and current[0]:
        return current[0], current[1] or db
    return name, db


def _database_key(value):
    return PureWindowsPath(value).name.casefold().removesuffix(".sldmat")


def find_database(sw, database):
    """优先使用指定路径，其次查找已注册及安装目录内的材料库。"""
    path = Path(database)
    if path.is_file() and path.suffix.lower() == ".sldmat":
        return path.resolve()
    if path.parent != Path(".") or not database.strip():
        raise ValueError(f"材料库路径无效: {database}")
    registered = _optional(sw, "GetMaterialDatabases") or ()
    paths = [Path(registered)] if isinstance(registered, str) else list(map(Path, registered))
    executable = _optional(sw, "GetExecutablePath")
    if executable:
        root = Path(executable)
        if root.suffix.lower() == ".exe":
            root = root.parent
        for language in ("english", "chinese-simplified"):
            paths.extend((root / "lang" / language / "sldmaterials").glob("*.sldmat"))
    for path in paths:
        if path.is_file() and path.suffix.lower() == ".sldmat" and _database_key(path) == _database_key(database):
            return path.resolve()
    raise ValueError(f"未找到材料库 {database}，请指定 .sldmat 文件路径")


def _normalize(name):
    return re.sub(r"[\s-]+", "", re.sub(r"\btype\b", "", name.casefold()))


def resolve_material(path, material):
    """精确名称优先，规范化后仍有歧义时只给出候选。"""
    names = sorted({
        node.attrib["name"] for node in ET.parse(path).iter()
        if node.tag.split("}")[-1] == "material" and node.get("name")
    })
    if material in names:
        return material
    key = _normalize(material)
    matches = [name for name in names if key and _normalize(name) == key]
    if len(matches) == 1:
        return matches[0]
    words = re.findall(r"\w+", material.casefold())
    ranked = sorted(names, key=lambda n: -sum(w in n.casefold() for w in words))
    close = difflib.get_close_matches(key, [_normalize(n) for n in ranked], n=5, cutoff=0.3)
    candidates = matches + ranked[:3] + [n for k in close for n in ranked if _normalize(n) == k] + ranked
    reason = "多个匹配" if matches else "未找到材料"
    raise ValueError(f"{reason} {material}，候选: {', '.join(list(dict.fromkeys(candidates))[:10]) or '无'}")


def set_material(sw, model, material, database="SOLIDWORKS Materials", configuration=""):
    """在目标配置中写入并核验材料，测量后恢复原活动配置。"""
    if __package__:
        from .sw_measure import collect_mass_properties
    else:
        from sw_measure import collect_mass_properties

    if com.get_com_member(model, "GetType") != 1:
        raise ValueError("仅支持零件文档")
    path = find_database(sw, database)
    exact = resolve_material(path, material)
    previous = None
    if configuration:
        manager = com.get_com_member(model, "ConfigurationManager")
        previous = com.get_com_member(com.get_com_member(manager, "ActiveConfiguration"), "Name")
        if previous != configuration and not model.ShowConfiguration2(configuration):
            raise RuntimeError(f"无法激活配置 {configuration}")
    try:
        model.SetMaterialPropertyName2(configuration, str(path), exact)
        raw_id = _optional(model, "MaterialIdName")
        raw = _split_id(raw_id)
        configured = _configured_material(model, configuration)
        evidence = ([raw] if raw_id is not None else []) + ([configured] if configured else [])
        if not evidence or any(
            name != exact or (db and _database_key(db) != _database_key(path))
            for name, db in evidence
        ):
            raise RuntimeError(f"材料回读校验失败，期望 {path.stem}|{exact}，实际 {raw}, {configured}")
        _optional(model, "EditRebuild3")
        result = collect_mass_properties(model)
        if result["material_name"] != exact:
            raise RuntimeError(f"重建后材料回读校验失败，期望 {exact}，实际 {result['material_name']}")
        result["configuration"] = configuration
        result["material_database"] = result["material_database"] or str(path)
        return result
    finally:
        if previous and previous != configuration and not model.ShowConfiguration2(previous):
            raise RuntimeError(f"无法恢复配置 {previous}")
