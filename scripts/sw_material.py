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
    parts = [part.strip() for part in str(raw or "").split("|")]
    if len(parts) == 1:
        return parts[0] or None, None
    if len(parts) == 3 and parts[2].isdecimal():
        parts.pop()
    return "|".join(parts[1:]) or None, parts[0] or None


def _configured_material(model, configuration):
    return com.read_com_outputs(
        model, "GetMaterialPropertyName2", (configuration,),
        com.VARIANT(com.pythoncom.VT_BYREF | com.pythoncom.VT_BSTR, ""), default=None,
    )


def read_material(model, configuration="", *, raw=None):
    """读取零件材料，在配置接口不可用时解析活动配置材料 ID。"""
    if _optional(model, "GetType") in (2, 3):
        return None, None
    name, db = _split_id(raw if raw is not None else _optional(model, "MaterialIdName"))
    try:
        current = _configured_material(model, configuration)
    except Exception:
        # 摘要查询允许降级，写入校验必须传播读取异常。
        return name, db
    if current and current[0]:
        return current[0], current[1] or db
    return name, db


def _database_key(value):
    return PureWindowsPath(value).name.casefold().removesuffix(".sldmat")


def _same_database(actual, expected):
    left, right = PureWindowsPath(actual), PureWindowsPath(expected)
    if left.root and right.root:
        return left == right
    return _database_key(actual) == _database_key(expected)


def find_database(sw, database):
    """优先使用指定路径，其次查找已注册及安装目录内的材料库。"""
    path = Path(database)
    if path.is_file() and path.suffix.lower() == ".sldmat":
        return path.resolve()
    if path.parent != Path(".") or not database.strip():
        raise ValueError(f"材料库路径无效: {database}")
    registered = _optional(sw, "GetMaterialDatabases") or ()
    paths = [Path(registered)] if isinstance(registered, str) else list(map(Path, registered))
    registered_matches = {
        path.resolve() for path in paths if path.is_file() and path.suffix.lower() == ".sldmat"
        and _database_key(path) == _database_key(database)
    }
    if len(registered_matches) > 1:
        raise ValueError(f"多个同名材料库，请指定完整路径: {sorted(map(str, registered_matches))}")
    if registered_matches:
        return registered_matches.pop()
    paths = []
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


def _verify_material(model, configuration, exact, path):
    """校验目标配置的所有可用来源，保留实测库名和原始 ID。"""
    raw_id = com.get_com_member(model, "MaterialIdName", default=None)
    configured = _configured_material(model, configuration)
    evidence = []
    if raw_id is not None:
        evidence.append(_split_id(raw_id))
    if configured is not None:
        evidence.append(configured)
    if not evidence or any(
        name != exact or (db and not _same_database(db, path))
        for name, db in evidence
    ):
        raise RuntimeError(f"材料回读校验失败，期望 {path}|{exact}，实际 {evidence}")
    database = next((db for _, db in reversed(evidence) if db), None)
    return raw_id, exact, database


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
        _verify_material(model, configuration, exact, path)
        if not com.get_com_member(model, "EditRebuild3"):
            raise RuntimeError("材料设置后重建失败")
        verified = _verify_material(model, configuration, exact, path)
        result = collect_mass_properties(model, verified_material=verified)
        result["configuration"] = configuration
        return result
    finally:
        if previous and previous != configuration and not model.ShowConfiguration2(previous):
            raise RuntimeError(f"无法恢复配置 {previous}")
