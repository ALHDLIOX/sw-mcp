"""COM substitutes used only while importing offline test modules."""
from types import SimpleNamespace
from unittest.mock import patch


class Variant:
    def __init__(self, kind, value):
        self.kind = kind
        self.value = value


def offline_com():
    constants = SimpleNamespace(VT_BYREF=16384, VT_ARRAY=8192, VT_BSTR=8, VT_BOOL=11, VT_I4=3, VT_DISPATCH=9)
    client = SimpleNamespace(dynamic=SimpleNamespace(DumbDispatch=None))
    return patch("scripts.sw_preflight.import_com_dependencies", return_value=(constants, client, Variant))
