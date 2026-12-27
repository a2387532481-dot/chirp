"""TriBody 本地监工台 REST API 客户端。"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore


class TriBodyUnavailableError(RuntimeError):
    """TriBody 本地监工台未启动或不可达时抛出。"""


class TriBodyClient:
    """封装 http://127.0.0.1:8765 的读写接口，支持注入自定义 httpx.Client 以便单测。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        timeout: float = 8.0,
        http_client: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._http_client = http_client

    def _request_json(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if self._http_client is not None:
            try:
                resp = self._http_client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                raise TriBodyUnavailableError(
                    f"无法连接本地 TriBody 监工台（{self.base_url}）：{exc}。请确认已启动 `python -m tribody serve`。"
                ) from exc

        if httpx is not None:
            try:
                with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                    resp = client.request(method, url, params=params, json=json_body)
                    resp.raise_for_status()
                    return resp.json()
            except httpx.HTTPError as exc:
                raise TriBodyUnavailableError(
                    f"无法连接本地 TriBody 监工台（{self.base_url}）：{exc}。请确认已启动 `python -m tribody serve`。"
                ) from exc

        # 纯标准库兜底（不走系统代理，直连 localhost）
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise TriBodyUnavailableError(
                f"无法连接本地 TriBody 监工台（{self.base_url}）：{exc}。请确认已启动 `python -m tribody serve`。"
            ) from exc

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/health")

    def get_state(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/state")

    def get_tokens(self, days: int = 7) -> dict[str, Any]:
        clamped_days = max(1, min(90, int(days)))
        return self._request_json("GET", "/api/tokens", params={"days": clamped_days})

    def resolve_decision(self, decision_id: str, chosen: str) -> dict[str, Any]:
        """校验目标决策处于 pending 状态后，调用 TriBody 接口完成远程拍板。"""
        dec_id = decision_id.strip()
        choice = chosen.strip()
        if not dec_id or not choice:
            raise ValueError("决策 ID 与选择内容均不能为空。")

        state = self.get_state()
        decisions = state.get("decisions") or []
        target = next((item for item in decisions if item.get("decision_id") == dec_id), None)
        if target is None:
            raise ValueError(f"未找到决策项 `{dec_id}`，请先发送 `/决策` 查看当前待拍板列表。")
        if target.get("status") != "pending":
            existing = target.get("chosen") or "已处理"
            raise ValueError(f"决策项 `{dec_id}` 当前已非待拍板状态（已选择：{existing}）。")

        # 支持通过 1-based 序号快捷匹配候选项
        options = target.get("options") or []
        if choice.isdigit() and options:
            idx = int(choice) - 1
            if 0 <= idx < len(options):
                choice = str(options[idx])

        return self._request_json(
            "POST",
            "/api/decisions/resolve",
            json_body={"decision_id": dec_id, "chosen": choice},
        )
