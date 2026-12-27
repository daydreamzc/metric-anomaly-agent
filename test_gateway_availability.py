from pathlib import Path
import sys
import tempfile
import unittest
import os
from unittest.mock import patch

from fastapi.testclient import TestClient
from metric_agent.api import create_app
from metric_agent.model import ModelUnavailable
from evaluate import QUESTION


class UnavailableModel:
    def __init__(self):self.requests=[]
    async def plan(self,*args):
        self.requests.append({'error':'LocalServiceGate','category':'circuit_open','http_status':429,'sent':False})
        raise ModelUnavailable('Model service quota limited')


class AvailabilityTests(unittest.TestCase):
    def test_quota_failure_is_distinct_from_business_evidence(self):
        with patch.dict(os.environ,{'PYTHONPATH':str(Path(__file__).resolve().parent)}),tempfile.TemporaryDirectory() as folder,TestClient(create_app(folder,UnavailableModel())) as client:
            result=client.post('/chat',json={'session_id':'quota','question':QUESTION}).json()
            self.assertEqual(result['availability']['status'],'unavailable')
            self.assertEqual(result['availability']['last_error']['category'],'circuit_open')
            self.assertIsNone(result['cause']);self.assertFalse(result['tool_trace'])


if __name__=='__main__':unittest.main()
