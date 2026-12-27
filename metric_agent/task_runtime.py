"""Durable HTTP jobs on top of LangGraph's existing SQLite checkpoints."""
import asyncio
import logging

from fastapi import Header, HTTPException

from .job_journal import JobJournal
from . import investigation


class SourceChanged(ValueError):pass


async def validate_resume(state,service):
    if not state.get('facts'):return
    facts=state['facts'];fresh={}
    order={kind:index for index,kind in enumerate(('report','release','source','batch','filter','ingestion','execution','render','cache','artifact'))}
    for key in sorted((key for key in facts if key.split('/')[1]!='replay'),key=lambda key:(order.get(key.split('/')[1],99),key)):
        report,kind,*tail=key.split('/');identifier='/'.join(tail)
        tool='lookup_nyc311_import_batch' if kind=='batch' else 'read_metric_evidence'
        args={'day':state['day'],'run_id':identifier} if kind=='batch' else {'day':state['day'],'report_id':report,'kind':kind,'identifier':identifier}
        snapshot={**state,'facts':fresh,'visible_evidence':list(fresh)}
        if investigation.authorize_read(snapshot,tool,args)!=key:raise SourceChanged('Saved source reference is no longer authorized')
        answer=await service.call(tool,args);fresh[key]=answer['record']
        if fresh[key]!=facts[key]:raise SourceChanged('Source changed since interruption: '+key)
    for key in facts:
        if key.endswith('/replay'):
            try:value=investigation.recompute({**state,'facts':fresh,'visible_evidence':list(fresh)},key.split('/')[0])
            except ValueError as exc:raise SourceChanged(str(exc)) from exc
            if value!=facts[key]:raise SourceChanged('Recomputed evidence changed since interruption: '+key)
            fresh[key]=value


class TaskRuntime:
    def __init__(self,folder,executor):
        self.store=JobJournal(folder,'task-journal');self.executor=executor;self.running=set()

    def start(self):
        for job in self.store.list():
            if job['status']=='queued':self.schedule(job['id'])

    def schedule(self,identifier,resume=False):
        if not self.store.claim(identifier,resume):return False
        task=asyncio.create_task(self.run(identifier,resume));self.running.add(task);task.add_done_callback(self.running.discard)
        return True

    async def run(self,identifier,resume):
        try:
            self.store.update(identifier,stage='restoring' if resume else 'investigating')
            result=await self.executor(self.store.get(identifier)['task'],identifier,resume)
            self.store.update(identifier,status='completed',stage='finished',result=result,error=None)
        except asyncio.CancelledError:
            self.store.update(identifier,status='interrupted',error='Service stopped; use resume to continue')
            raise
        except SourceChanged as exc:
            self.store.update(identifier,status='needs_restart',error=str(exc))
        except Exception as exc:
            def changed(error):
                if isinstance(error,SourceChanged):return error
                for child in getattr(error,'exceptions',()):
                    match=changed(child)
                    if match:return match
                return None
            source_error=changed(exc)
            if source_error:logging.getLogger(__name__).warning('Task %s needs a new investigation: %s',identifier,source_error)
            else:logging.getLogger(__name__).exception('Task %s failed during execution or resume',identifier)
            self.store.update(identifier,status='needs_restart' if source_error else 'failed',
                              error=str(source_error) if source_error else type(exc).__name__+': '+str(exc)[:500])

    async def close(self):
        for task in list(self.running):task.cancel()
        await asyncio.gather(*self.running,return_exceptions=True)
        self.store.close()


def register_tasks(app,Chat):
    @app.post('/tasks',status_code=202)
    async def submit(body:Chat,idempotency_key:str|None=Header(default=None)):
        try:job,created=app.state.tasks.store.submit(body.model_dump(),idempotency_key)
        except ValueError as exc:raise HTTPException(409,str(exc)) from None
        if created:app.state.tasks.schedule(job['id'])
        return app.state.tasks.store.get(job['id'])

    @app.get('/tasks')
    async def list_tasks():return app.state.tasks.store.list()

    @app.get('/tasks/{identifier}')
    async def get_task(identifier:str):
        job=app.state.tasks.store.get(identifier)
        if job is None:raise HTTPException(404,'Task not found')
        return job

    @app.post('/tasks/{identifier}/resume')
    async def resume_task(identifier:str):
        job=app.state.tasks.store.get(identifier)
        if job is None:raise HTTPException(404,'Task not found')
        if job['status']=='completed':return job
        if not app.state.tasks.schedule(identifier,True):raise HTTPException(409,'Only interrupted or failed tasks can resume; changed sources require a new task')
        return app.state.tasks.store.get(identifier)
