"""Intentional process crash for an isolated task-recovery regression (no external model)."""
import argparse
import os
import sys
import time

from fastapi.testclient import TestClient
from metric_agent.api import create_app
from evaluate import QUESTION
from test_rag_team import TeamModel

class CrashModel(TeamModel):
    calls=0
    async def plan(self,*args):
        self.calls+=1
        if self.calls==3:os._exit(73)
        return await super().plan(*args)

parser=argparse.ArgumentParser();parser.add_argument('data');parser.add_argument('--scenario',default='standard');args=parser.parse_args()
with TestClient(create_app(args.data,CrashModel())) as client:
    response=client.post('/tasks',json={'session_id':'crash-test','question':QUESTION,'scenario':args.scenario,'team':True})
    print(response.json()['id'],flush=True)
    time.sleep(15)
raise SystemExit('The planned process crash did not happen')
