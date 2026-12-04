"""单节点 Pod 内存原地调额演练（FastAPI）。

包结构：
- ``schemas``：Pydantic 请求/响应模型（同时驱动 /docs 契约）。
- ``store``：内存领域状态机、节点额度记账与“模拟节点”故障注入。
- ``main``：FastAPI 路由与异常处理。
"""

__all__ = ["schemas", "store", "main"]
