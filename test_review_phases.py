import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch
from test_rag_team import fixture_state as original_state,fixture_service
from metric_agent import review

def fixture_state(**options):
    return {**original_state(**options),'documents':[]}


class PhaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_removes_verify_tool(self):
        offered=[]
        async def plan(instruction,context,tools):
            data=json.loads(context);offered.append({x['function']['name'] for x in tools})
            return {'tool':'verify_claim','arguments':{}} if data['verification'] is None else {
                'tool':'approve','arguments':{'verification_id':data['verification']['verification_id']}}
        service=fixture_service();service.model=SimpleNamespace(plan=plan)
        result=await review.reviewer(fixture_state(),SimpleNamespace(context=service))
        self.assertEqual(result['review_status'],'approved')
        self.assertEqual(offered,[{'verify_claim'},{'approve','request_recheck'}])
    async def test_repeated_verify_does_not_reread_or_issue_new_id(self):
        contexts=[];audit=AsyncMock(wraps=review.verify_claim)
        async def plan(instruction,context,tools):
            data=json.loads(context);contexts.append(data)
            if len(contexts)<3:return {'tool':'verify_claim','arguments':{}}
            return {'tool':'approve','arguments':{'verification_id':data['verification']['verification_id']}}
        service=fixture_service();service.model=SimpleNamespace(plan=plan)
        with patch.object(review,'verify_claim',audit):result=await review.reviewer(fixture_state(),SimpleNamespace(context=service))
        self.assertEqual(audit.await_count,1);self.assertEqual(result['review_status'],'approved')
        self.assertEqual(contexts[1]['verification']['verification_id'],contexts[2]['verification']['verification_id'])
    async def test_rejected_claim_cannot_be_approved(self):
        offered=[]
        async def plan(instruction,context,tools):
            data=json.loads(context);offered.append({x['function']['name'] for x in tools})
            return {'tool':'verify_claim','arguments':{}} if data['verification'] is None else {
                'tool':'approve','arguments':{'verification_id':data['verification']['verification_id']}}
        service=fixture_service();service.model=SimpleNamespace(plan=plan)
        result=await review.reviewer(fixture_state(cause='balanced'),SimpleNamespace(context=service))
        self.assertNotEqual(result['review_status'],'approved');self.assertEqual(offered[1],{'request_recheck'})


if __name__=='__main__':unittest.main()
