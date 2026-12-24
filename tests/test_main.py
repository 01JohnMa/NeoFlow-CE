"""api.main 根路由健康检查契约测试。"""

from fastapi.testclient import TestClient


class TestRootHealthContract:
    def test_root_health_returns_preflight_contract_status(self):
        """AI Center Runtime 预检要求根路径 /health 返回 status == "ok"。"""
        from api.main import app

        with TestClient(app) as client:
            root = client.get("/health")
            api_health = client.get("/api/health")
        assert root.status_code == 200
        assert root.json()["status"] == "ok"
        assert api_health.status_code == 200
        assert api_health.json()["status"] == "healthy"
