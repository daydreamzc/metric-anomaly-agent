import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch


from fastapi.testclient import TestClient
from metric_agent import evidence, rules
from metric_agent.api import create_app
from metric_agent.pipeline import build, locate, read_record, repair_copy, SCENARIOS
from test_rag_team import TeamModel
from evaluate import QUESTION


def wait(client,identifier):
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        job=client.get('/tasks/'+identifier).json()
        if job['status'] not in ('running','queued'):return job
        time.sleep(.03)
    raise AssertionError('Task did not reach a terminal state')


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.folder=TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.env=patch.dict(os.environ,{'METRIC_PIPELINE_ROOT':self.folder.name});self.env.start();self.addCleanup(self.env.stop)

    def test_real_snapshot_runs_all_scenarios(self):
        expected={'pipeline_healthy':'balanced','pipeline_scope':'scope','pipeline_partition':'partition',
                  'pipeline_runtime':'runtime_version','pipeline_cache':'previous_artifact','pipeline_missing':None}
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                manifest=build(scenario);self.assertEqual(manifest['row_count'],11689)
                facts={}
                for report in ('city-ops','district-weekly'):
                    for kind in ('report','release','execution','render'):
                        facts[f'{report}/{kind}']=read_record(scenario,evidence.DAY,report,kind)
                    page=facts[f'{report}/render'];key=page['cache_key']
                    cache=read_record(scenario,evidence.DAY,report,'cache',key);facts[f'{report}/cache/{key}']=cache
                    identifier=cache['artifact_id'];facts[f'{report}/artifact/{identifier}']=read_record(scenario,evidence.DAY,report,'artifact',identifier)
                state={'facts':facts,'day':evidence.DAY,'report_ids':['city-ops','district-weekly']}
                values=rules.replays(state)
                state['conflicts']=[report for report,value in values.items() if value['count']!=facts[f'{report}/report']['reported_count']]
                result=rules.classify_cross(state,values)
                self.assertEqual(result['cause'],expected[scenario])
                self.assertEqual(result['status'],'confirmed' if expected[scenario] else 'insufficient_evidence')

    def test_repairs_actually_execute_on_copies(self):
        for scenario in ('pipeline_cache','pipeline_runtime','pipeline_partition'):
            build(scenario);result=repair_copy(scenario)
            self.assertTrue(result['passed']);self.assertTrue(result['original_unchanged'])
            self.assertEqual(result['after'],11689);self.assertLess(result['before'],result['after'])

    def test_snapshot_mutation_is_detected(self):
        build('pipeline_cache');report=read_record('pipeline_cache',evidence.DAY,'district-weekly','report')
        release=read_record('pipeline_cache',evidence.DAY,'district-weekly','release')
        original_replay=evidence.replay(report,release,evidence.DAY)
        folder=locate('pipeline_cache')
        from contextlib import closing
        with closing(sqlite3.connect(folder/'pipeline.sqlite3')) as db,db:db.execute("UPDATE source_records SET borough='CHANGED' WHERE unique_key=(SELECT MIN(unique_key) FROM source_records)")
        with self.assertRaisesRegex(ValueError,'integrity'):evidence.replay(report,release,evidence.DAY)
        from metric_agent.task_runtime import validate_resume,SourceChanged
        from types import SimpleNamespace
        async def call(tool,args):
            value=read_record('pipeline_cache',args['day'],args['report_id'],args['kind'],args.get('identifier',''))
            return {'record':value,'status':'ok'}
        state={'day':evidence.DAY,'scope':{'intent':'cross','day':evidence.DAY,'report_ids':['district-weekly']},
               'facts':{'district-weekly/report':report,'district-weekly/release':release,'district-weekly/replay':original_replay}}
        with self.assertRaises(SourceChanged):asyncio.run(validate_resume(state,SimpleNamespace(call=call)))

    def test_real_mcp_pipeline_review_and_task_export(self):
        build('pipeline_cache')
        with TemporaryDirectory() as data,TestClient(create_app(data,TeamModel())) as client:
            job=client.post('/tasks',json={'session_id':'pipeline','question':QUESTION,'scenario':'pipeline_cache','team':True}).json()
            final=wait(client,job['id'])
            self.assertEqual(final['status'],'completed',final.get('error'))
            self.assertEqual(final['result']['cause'],'previous_artifact')
            self.assertEqual(final['result']['review']['status'],'approved')
            self.assertTrue(any('/artifact/' in key for key in final['result']['citations']))


class TaskRecoveryTests(unittest.TestCase):
    def test_idempotency_and_completed_task_survives_restart(self):
        with TemporaryDirectory() as data:
            payload={'session_id':'dedupe','question':QUESTION}
            with TestClient(create_app(data,TeamModel())) as client:
                first=client.post('/tasks',json=payload,headers={'Idempotency-Key':'same-key'}).json()
                again=client.post('/tasks',json=payload,headers={'Idempotency-Key':'same-key'}).json()
                self.assertEqual(first['id'],again['id'])
                self.assertEqual(client.post('/tasks',json={**payload,'question':'another'},headers={'Idempotency-Key':'same-key'}).status_code,409)
                self.assertEqual(wait(client,first['id'])['status'],'completed')
            with TestClient(create_app(data,TeamModel())) as client:
                self.assertEqual(client.get('/tasks/'+first['id']).json()['status'],'completed')
                self.assertEqual(client.post('/tasks/'+first['id']+'/resume').json()['status'],'completed')

    def test_hard_process_crash_resumes_without_repeating_completed_actions(self):
        with TemporaryDirectory() as data:
            result=subprocess.run([sys.executable,'-B',str(Path(__file__).with_name('crash_metric_worker.py')),data],
                                  cwd=str(Path(__file__).resolve().parent),capture_output=True,text=True,timeout=25)
            self.assertEqual(result.returncode,73,result.stderr)
            with TestClient(create_app(data,TeamModel())) as client:
                job=client.get('/tasks').json()[0];self.assertEqual(job['status'],'interrupted')
                self.assertEqual(client.post('/tasks/'+job['id']+'/resume').status_code,200)
                final=wait(client,job['id']);self.assertEqual(final['status'],'completed',final.get('error'))
                actions=[row['tool'] for row in final['result']['decisions']]
                self.assertEqual(actions.count('set_investigation_scope'),1)
                self.assertEqual(final['result']['cause'],'scope')

    def test_changed_pipeline_sources_block_resume(self):
        with TemporaryDirectory() as root,TemporaryDirectory() as data,patch.dict(os.environ,{'METRIC_PIPELINE_ROOT':root}):
            build('pipeline_cache')
            result=subprocess.run([sys.executable,'-B',str(Path(__file__).with_name('crash_metric_worker.py')),data,'--scenario','pipeline_cache'],
                                  cwd=str(Path(__file__).resolve().parent),capture_output=True,text=True,timeout=25)
            self.assertEqual(result.returncode,73,result.stderr)
            build('pipeline_cache')
            with TestClient(create_app(data,TeamModel())) as client:
                job=client.get('/tasks').json()[0];client.post('/tasks/'+job['id']+'/resume')
                final=wait(client,job['id']);self.assertEqual(final['status'],'needs_restart',final)
                self.assertIsNone(final['result'])


if __name__=='__main__':unittest.main()
