"""
review_active 的时间预算、取消检查与大件降级（issue #4）。

纯逻辑，不依赖 COM：sw_review 在每一步之前问 ``should_run``，到时或被取消就跳过后续步骤，
由调用方照常恢复现场并返回已完成的部分。
"""
import time

# 默认总时限（秒）：要比 MCP 客户端的空闲超时（实测 300 秒）短。
DEFAULT_TIMEOUT_S = 240.0

# 零件实体数 / 装配体组件数超过阈值就降级；读数量很便宜，阈值按经验取，可按需调。
LARGE_BODY_THRESHOLD = 50
LARGE_COMPONENT_THRESHOLD = 300

# 降级后的预览：只留一个等轴测视角，分辨率减半以上。
DEGRADED_VIEWS = ("isometric",)
DEGRADED_PREVIEW_SIZE = (800, 500)
DEFAULT_PREVIEW_SIZE = (1600, 1000)


def plan_degradation(entity_count, kind, views, size=DEFAULT_PREVIEW_SIZE):
    """
    按实体数决定是否降级。

    参数:
        entity_count: 实体数（零件为实体 body 数，装配体为组件数）；None 表示读不到，不降级
        kind: "bodies" 或 "components"
        views: 调用方要求的视图序列
        size: 调用方要求的预览分辨率 (宽, 高)

    返回:
        (views, size, degraded)；degraded 为 None 或描述降级动作的 dict
    """
    threshold = LARGE_COMPONENT_THRESHOLD if kind == "components" else LARGE_BODY_THRESHOLD
    if entity_count is None or entity_count <= threshold:
        return tuple(views), tuple(size), None
    views = tuple(views)
    new_views = tuple(v for v in DEGRADED_VIEWS if v in views) or views[:1]
    new_size = (min(size[0], DEGRADED_PREVIEW_SIZE[0]), min(size[1], DEGRADED_PREVIEW_SIZE[1]))
    degraded = {
        "reason": f"{kind} 数量 {entity_count} 超过阈值 {threshold}",
        "entity_kind": kind,
        "entity_count": entity_count,
        "threshold": threshold,
        "views": list(new_views),
        "views_dropped": [v for v in views if v not in new_views],
        "preview_size": list(new_size),
    }
    return new_views, new_size, degraded


class ReviewBudget:
    """
    一次 review 的时间预算与取消检查。

    参数:
        timeout_s: 总时限（秒）；None 或 <=0 表示不限时
        cancelled: 无参可调用，返回 True 表示客户端已取消（如 threading.Event.is_set）
        progress: 可选回调 progress(已完成步数, 总步数, 步骤名)；回调出错不影响 review
        clock: 单调时钟，测试可注入
        log: 可选回调 log(消息)，取消时写一行日志
        started_at: 计时起点（与 clock 同一时钟），默认现在；传工具排队时刻即把等锁时间算进时限
    """

    def __init__(self, timeout_s=None, cancelled=None, progress=None, clock=time.monotonic, log=None, started_at=None):
        self._clock = clock
        start = clock() if started_at is None else started_at
        self._deadline = start + timeout_s if timeout_s and timeout_s > 0 else None
        self._cancelled = cancelled
        self._progress = progress
        self._log = log
        self.total = 0
        self.completed = []
        self.skipped = []
        self.stop_reason = None  # None / "timeout" / "cancelled"

    def plan(self, step_names):
        """登记步骤总数，用于进度分母。"""
        self.total = len(step_names)

    def should_run(self, step):
        """步骤开始前调用；返回 False 表示该步骤被跳过（并记入 skipped）。一旦停止，后续全部跳过。"""
        if self.stop_reason is None:
            if self._cancelled is not None and self._cancelled():
                self.stop_reason = "cancelled"
                if self._log:
                    self._log(f"review 已被客户端取消，跳过步骤 {step} 及其后续步骤")
            elif self._deadline is not None and self._clock() >= self._deadline:
                self.stop_reason = "timeout"
        if self.stop_reason is not None:
            self.skipped.append(step)
            return False
        return True

    def done(self, step):
        """步骤完成后调用：记录并发进度。"""
        self.completed.append(step)
        if self._progress:
            try:
                self._progress(len(self.completed), self.total, step)
            except Exception:
                pass

    def expired(self):
        """预算是否已用完（含已被取消）；不记录步骤，用来在动现场之前先判断。"""
        if self.stop_reason is not None:
            return True
        if self._cancelled is not None and self._cancelled():
            return True
        return self._deadline is not None and self._clock() >= self._deadline

    @property
    def partial(self):
        return bool(self.skipped)
