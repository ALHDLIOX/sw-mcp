# Reusable associative drawing workflow

Use this path for an existing SLDPRT with explicit dimensions, standard views and a simple title block. The generic DrawingSpec path remains available for legacy templates/BOM. Image interpretation and deciding dimension intent remain agent work; execution is declarative and repeatable.

## 剖视图（section_views）

配方可选字段 `section_views`，每项：`label`（1–2 个大写字母，如 "B"）、`parent`（Front/Top/Right，Isometric 不行）、`cut`（`orientation` 为 `vertical`/`horizontal` 指切线在父视图上的方向，`positionMm` 是切线的模型坐标，mm：竖直线取图纸水平轴对应的模型轴，Front→X、Top→X、Right→Z；水平线取图纸竖直轴，Front→Y、Top→Z、Right→Y）、`direction`（看向哪边：竖直线用 `left`/`right`，水平线用 `up`/`down`）、`positionMm`（剖视图在图纸上的位置；剖视和父视图对齐，竖直切线的要和父视图同一高度、水平切线的要同一列，不在对齐线上 SolidWorks 会挪回去，出图报错）、可选 `scale`（默认随父视图）、可选 `name`（默认 `Section_<label>`；只在配方里当别名用，SolidWorks 2024 不让改剖视的视图名，图里实际叫 `Section View B-B`，返回的 `section_views[].sw_view_name` 是这个实际名字）。

执行器按第一角投影（Front 右=+X 上=+Y，Top 右=+X 上=-Z，Right 右=-Z 上=+Y）把模型坐标投影到父视图，在其中画贯穿轮廓的切线，再用 `CreateSectionViewAt5` 建剖视。模型范围始终取零件实测包围盒；配方可选的 `modelBoundsMm`（`{"min":[x,y,z],"max":[x,y,z]}`）只用来核对，与实测相差超过 0.5 mm 就报错。切线两端各伸出轮廓 4 mm，走向统一（竖线自下而上、横线自左向右）。切线落在模型范围外时，在建图前报错并写出模型范围。示例见 `examples/peek_bracket_section.json`。本版尚未在真机验证，剖视图暂不参与尺寸标注和自动审查。

## 模型坐标目标与带指引线的注释

notes 可加 `leader`：`{"view": 视图名, "pointMm": [x,y,z]}`（箭头指向一个模型点）或 `{"view": 视图名, "edge": {"startMm": [...], "endMm": [...]}}`（指向一条直线边），坐标是模型坐标，mm；`view` 可以是 Front/Top/Right，也可以是配方里的剖视图名（`name`，默认 `Section_<label>`）。`positionMm` 仍是文字在图纸上的位置。`leader` 不能和 `entity`/`view` 同用；原有的 `entity` 附着方式不变。

执行器把目标按该视图的投影轴投到图纸坐标，再把零件的顶点、直线边、正对视图的圆同样投影，取图纸距离最近的实体，选中后插入注释，箭头附着在它上面。剖视图的轴由父视图、切线方向和看向推出（看向 d 取父视图对应轴的正/负向，右 = d × 上），且只认切线看向一侧的实体。点目标取最近的顶点、边或圆周；边目标要求两端都对上一条直线边（正反向都行）。

**投影检查**：容差内（默认 0.5 mm 图纸距离，配方顶层 `projectionToleranceMm` 可改）找不到实体就报错，并列出最近的 3 个候选（类型、图纸坐标、距离），不会静默选错。剖视图里的剖面线是切出来的，不是零件的边，目前找不到；要标就选剖视图里仍可见的零件边或顶点。正交视图里前后重合的实体（图纸距离都是 0）按模型三维距离到给定坐标最近的取，所以配方里的深度坐标有用。出图前还会用 `IView.ModelToViewTransform` 核对一次投影的轴向、翻转和比例，对不上直接报错；接口调不通时记为 skipped（返回值的 `projection_crosscheck`）继续。有 `section_views` 时先建剖视图再加注释。示例见 `examples/peek_bracket_section.json` 的最后一条 note。

### 尺寸按模型坐标选实体

`dimensions` 的每项用 `targets`（1–2 个）代替 `entities`（二选一）：`{"pointMm": [x,y,z]}` 是模型点，`{"edge": {"startMm": [...], "endMm": [...]}}` 是直线边。`view` 可以是 Front/Top/Right 或剖视图名。`kind` 可选 `horizontal`、`vertical`、`aligned`（`aligned` 也可用于 `entities`；直径只能用 `entities`）。组合：点到点（两个 `pointMm`）、点到边、边到边、单条边的长度。

点目标只认顶点（不会悄悄贴到旁边的边上），边目标要求两端都对上同一条直线边；两个目标落在同一个实体上会报错。投影检查与注释指引线相同：容差内（默认 0.5 mm 图纸距离，`projectionToleranceMm` 可改）找不到就报错，列出最近的 3 个候选，信息里带尺寸 id。`expectedMm` 仍会和 SolidWorks 实测值核对，选错实体时数值对不上也会报错。返回的 `created_dimensions[].targets` 回读每个目标选到了什么实体（类型、图纸坐标、距离）。示例见 `examples/peek_bracket_section.json` 的 `F_BASE_STEP`、`F_RIB_TO_STEP`。

## Run

```powershell
python scripts/draw_from_recipe.py --recipe examples/peek_bracket_drawing.json --validate-only
python scripts/draw_from_recipe.py --recipe examples/peek_bracket_drawing.json --model C:\parts\PEEK_CONNECTING_BRACKET.SLDPRT --out-dir C:\deliveries\bracket-01 --version 2024
```

MCP: `solidworks_generate_drawing_from_recipe(recipe_path, output_dir, source_model?, version?)`. It calls the same runner under the server's CAD lock. Use a fresh output folder; neither entry point overwrites an existing run. Missing source/geometry or mismatched dimensions fail with a report instead of an automatic retry loop.

`examples/peek_bracket_drawing.json` is a portable 12-dimension example. `--model` paths are relative to the calling shell; `sourceModel` inside a recipe is relative to that JSON. Units are mm in model coordinates and sheet coordinates. Change the JSON rather than copying COM code. The formal schema is `schemas/native_drawing_recipe.schema.json`.

## Contract

- `views`: Front, Top, Right, optionally Isometric; explicit sheet positions, shared scale and requested native center-mark counts.
- `dimensions`: stable ID, view, horizontal/vertical/diameter kind, model entity descriptors, position and expected value. Select lines by their two 3D endpoints, vertices by position and circles by center/radius. Missing geometry stops before drawing creation. No `Edge1` indexes or pixel selection.
- `notes`: literal text, sheet anchor and optional view/entity for an attached leader. Explain un-dimensioned modeling allowances as assumptions; do not invent manufacturing tolerances.
- `titleBlock`: literal part name, drawing number, material and date. Scale and sheet number are generated. The native six-field title block has no file-name/property links or signature grid.

The runner holds one owned `SolidWorksSession`: open source read-only, create drawing, add native associative dimensions, save, insert/read center marks, save and reopen drawing, re-read every dimension ID/value, export PDF, check PDF glyph bounds/layout, render PNG. User-owned documents and shared instances remain open. Source model is never edited. Machine `pass` still requires inspecting the final PNG before user delivery.

## SW2024 pitfalls now handled centrally

1. View positions require `VT_ARRAY | VT_R8`, then actual position readback. Use the existing `_set_view_center` helper, not tuple property setters. Ratio/position fields are not interchangeable.
2. Independent standard views are all Type 7. Map by `GetOrientationName`; do not require projected Type 4 views to recognize Top/Right.
3. `swDwgPaperA3size=8`; 6 is A4. An A3 format file used to mask this error. The runner starts without an inherited format and validates actual sheet width/height/projection.
4. Simple titles start from an empty native sheet format and use fixed literal fields. Do not shrink arbitrary linked descriptions to fit a default ISO signature grid.
5. SW2024 center-mark readback needs `GetFirstCenterMark` fallback; save before insertion and count the actual entities after reopening.
6. `INote.GetExtent` can include an attached leader. Keep that native extent, but use matched final-PDF text bounds for text collisions. A leader intentionally ending on a hole is not text overlaid on that view.
7. Use actual Unicode `Ø` in diameter prefixes; never deliver a PDF displaying unresolved `<MOD-DIAM>` tokens.
8. In native threads, set profile/size, then `PitchOverride=True`, then `Pitch`. A setter before enabling override may silently leave a 10-mm default. This is fixed in the threaded-hole subskill; verify pitch/depth again after model save/reopen.

Full geometry API checks remain distinct from layout: a matching number alone cannot validate a hole's thread, through state or manufacturing process. The original bracket is review-only because material, finish, tolerances and the extra 1-mm tap-drill allowance are undefined by its source drawing.

## Native regression

`python tests/solidworks_drawing_recipe_regression.py --model C:\parts\PEEK_CONNECTING_BRACKET.SLDPRT --out-dir C:\deliveries\recipe-regression --version 2024` exercises the real stdio MCP entry, saved native dimension values, PDF text matches, the unchanged source-model hash, and downloading the exported PDF by artifact URI/SHA-256. It is opt-in and excluded from ordinary pytest because it needs licensed SolidWorks and the matching source model. Fake/unit tests do not stand in for this native result.

Native acceptance on 2026-10-27, SW2024 SP05: the bracket recipe passed via both CLI and stdio MCP, with 12 saved/reopened native dimensions, 12 final-PDF text matches, four top and two front center marks, no layout findings, unchanged input model, and a verified PDF artifact round trip. The rendered simple-title drawing was visually inspected. This is one bounded fixture, not a claim that arbitrary drawings or SW versions are fully validated.
