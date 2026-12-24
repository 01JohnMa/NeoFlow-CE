import time
import json
import jwt
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from api.main import app
from api.routes import extract as route
from config.settings import settings
from api.dependencies.auth import invalidate_profile_cache
