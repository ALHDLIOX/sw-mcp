"""逐项读取的只读工具共用：发现 SolidWorks 已结束就整体报错，不能返回不完整的 ok（issue #98）。"""
from __future__ import annotations

# RPC_S_SERVER_UNAVAILABLE、RPC_S_CALL_FAILED(_DNE)、RPC_E_SERVER_DIED(_DNE)、RPC_E_DISCONNECTED
RPC_HRESULTS = {0x800706BA, 0x800706BE, 0x800706BF, 0x80010007, 0x80010012, 0x80010108}
MAX_CONSECUTIVE_FAILURES = 20


class SwGoneError(RuntimeError):
    """server 的出错处理会读 code / details。"""

    code = "SW_PROCESS_GONE"

    def __init__(self, scanned, reason="SolidWorks 已结束或连接断开", error=None, probe_error=None):
        super().__init__(f"{reason}，已扫描 {scanned} 项，结果不完整；重启 SolidWorks 后重新调用")
        self.details = {"scanned": scanned}
        # 记下 pywin32 实际抛的异常，便于判断进程被杀后各调用的报错形态
        if error is not None:
            self.details["error"] = describe_com_error(error)
        if probe_error is not None:
            self.details["probe_error"] = describe_com_error(probe_error)


def describe_com_error(exc):
    """异常类型、hresult（有的话）和截短的消息。"""
    text = f"{type(exc).__name__}: {exc}"
    hresult = getattr(exc, "hresult", None)
    if isinstance(hresult, int):
        text = f"{text} (hresult 0x{hresult & 0xFFFFFFFF:08X})"
    return text[:300]


class ReadGuard:
    """每读一项调一次 ok / failed；probe 是一次便宜的文档级读取，进程没了会抛异常。

    真机上进程被杀后 pywin32 报的常是不带 hresult 的 AttributeError，所以除了看错误码还要探测。
    """

    def __init__(self, probe):
        self.probe, self.scanned, self.streak = probe, 0, 0

    def ok(self):
        self.scanned += 1
        self.streak = 0

    def failed(self, error=None):
        self.scanned += 1
        self.streak += 1
        hresult = getattr(error, "hresult", None)
        if isinstance(hresult, int) and hresult & 0xFFFFFFFF in RPC_HRESULTS:
            raise SwGoneError(self.scanned, error=error) from error
        self.check(error)
        if self.streak >= MAX_CONSECUTIVE_FAILURES:
            raise SwGoneError(self.scanned, f"连续 {self.streak} 项读取失败", error=error) from error

    def check(self, error=None):
        try:
            self.probe()
        except Exception as exc:
            raise SwGoneError(self.scanned, error=error, probe_error=exc) from exc
