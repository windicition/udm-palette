"""CSP Companion 探针。

模块之间用扁平 import（``import proto``）而不是相对 import，因为测试要能单独
跑单个模块。这里把包目录放进 sys.path 让两种跑法都成立：

    python -m probe payload        # 作为包
    python tests/test_proto.py     # 单独跑某个测试
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
