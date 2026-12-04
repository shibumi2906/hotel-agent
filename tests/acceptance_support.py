import os

import httpx
import pytest
from fastapi.testclient import TestClient

from acceptance.server import serve
from stayops.model_gateway import OpenAIGateway
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.token_budget import DailyTokenBudget
from stayops.web import create_web
from test_stage1 import TOKEN


@pytest.fixture(scope="module")
def pms_url(demo):
    with serve(create_pms(demo, TOKEN)) as url:
        yield url


@pytest.fixture
def acceptance_portal(database, pms_url):
    real = os.getenv("STAYOPS_ACCEPTANCE_MODE", "scripted") == "real"
    with httpx.Client(base_url=pms_url, timeout=3, trust_env=False) as pms, httpx.Client(timeout=8) as model:
        gateway = OpenAIGateway(model, os.environ["OPENAI_API_KEY"], os.environ["STAYOPS_OPENAI_MODEL"],
                                budget=DailyTokenBudget(database)) if real else None
        with TestClient(create_web(database, PmsClient(pms, TOKEN), gateway=gateway)) as client:
            yield client
