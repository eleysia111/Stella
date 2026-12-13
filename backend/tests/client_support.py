from __future__ import annotations

import httpx
from fastapi.testclient import TestClient as _TestClient


class RoleAwareTestClient(_TestClient):
    """在保留默认角色参数的同时，不覆盖请求自身的查询参数。"""

    def __init__(self, app, *, default_query_params: dict[str, str], **kwargs):
        self._default_query_params = httpx.QueryParams(default_query_params)
        super().__init__(app, **kwargs)
        self.params = httpx.QueryParams()

    def build_request(self, method, url, *args, params=None, **kwargs):
        query = self._default_query_params.merge(httpx.QueryParams(httpx.URL(url).query))
        if params is not None:
            query = query.merge(params)
        return super().build_request(method, url, *args, params=query, **kwargs)
