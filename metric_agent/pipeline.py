"""Executable local pipeline over the project's actual public NYC311 snapshot rows."""
import argparse
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

SCENARIOS=tuple('pipeline_'+name for name in ('healthy','scope','partition','runtime','cache','missing'))
ROOT=Path(__file__).resolve().parent.parent
DAY='2024-01-17'
PUBLISHED='2024-01-18T08:00:00-05:00'


def home():
    return Path(os.getenv('METRIC_PIPELINE_ROOT') or ROOT/'.data/pipelines').resolve()


def atomic_json(path,value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(path)


def read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scope_count(db, report, version):
    where=" AND borough='QUEENS'" if version=='gov-v1' else ''
    return db.execute('SELECT COUNT(*) FROM warehouse WHERE report=?'+where,(report,)).fetchone()[0]


def artifact(folder,db,report,run_id,version):
    count=scope_count(db,report,version)
    identifier='FILE-'+uuid4().hex[:12]
    payload={'built_by':run_id,'artifact_version':version,'artifact_count':count}
    file=folder/'files'/(identifier+'.json');atomic_json(file,payload)
    db.execute('INSERT INTO artifacts VALUES (?,?,?)',(identifier,str(file.name),digest(file)))
    return identifier,count


def build(scenario,root=None,source=None):
    if scenario not in SCENARIOS:raise ValueError('Unknown pipeline scenario')
    root=Path(root or home());root.mkdir(parents=True,exist_ok=True)
    source=Path(source or ROOT/'metric_agent/data/runs.sqlite3')
    with read_db(source) as db:
        run=db.execute('SELECT run_id,day,source_sha256 FROM reports WHERE source_rows=report_rows AND day=? ORDER BY seq DESC LIMIT 1',(DAY,)).fetchone()
        if not run:raise ValueError('No complete published source batch')
        rows=db.execute('SELECT unique_key,borough FROM warehouse WHERE run_id=? ORDER BY unique_key',(run[0],)).fetchall()
    identifier=uuid4().hex
    folder=root/identifier;(folder/'files').mkdir(parents=True)
    manifest={'id':identifier,'scenario':scenario,'day':run[1],'source_run':run[0],'source_file_sha256':run[2],
              'row_count':len(rows),'source_rows_sha256':hashlib.sha256(json.dumps(rows).encode()).hexdigest(),
              'origin':'existing_local_public_nyc311_snapshot','created_at':datetime.now(UTC).isoformat()}
    with closing(sqlite3.connect(folder/'pipeline.sqlite3')) as db,db:
        db.executescript('''CREATE TABLE source_records (unique_key TEXT PRIMARY KEY,borough TEXT);
          CREATE TABLE warehouse (report TEXT,unique_key TEXT,borough TEXT,PRIMARY KEY(report,unique_key));
          CREATE TABLE runs (report TEXT PRIMARY KEY,run_id TEXT,version TEXT,count INTEGER,output TEXT);
          CREATE TABLE releases (report TEXT PRIMARY KEY,version TEXT);
          CREATE TABLE pages (report TEXT PRIMARY KEY,count INTEGER,cache_key TEXT);
          CREATE TABLE caches (cache_key TEXT PRIMARY KEY,artifact_id TEXT,count INTEGER);
          CREATE TABLE artifacts (artifact_id TEXT PRIMARY KEY,filename TEXT,sha256 TEXT);''')
        db.executemany('INSERT INTO source_records VALUES (?,?)',rows)
        for report in ('city-ops','district-weekly'):
            db.execute('INSERT INTO warehouse SELECT ?,unique_key,borough FROM source_records',(report,))
            if report=='district-weekly' and scenario=='pipeline_partition':
                db.execute("DELETE FROM warehouse WHERE report=? AND borough='QUEENS'",(report,))
            active='ops-v1' if report=='city-ops' else 'gov-v1' if scenario=='pipeline_scope' else 'gov-v2'
            version='gov-v1' if report=='district-weekly' and scenario=='pipeline_runtime' else active
            db.execute('INSERT INTO releases VALUES (?,?)',(report,active))
            current_run=report+'-CURRENT'
            current,count=artifact(folder,db,report,current_run,version)
            db.execute('INSERT INTO runs VALUES (?,?,?,?,?)',(report,current_run,version,count,current))
            delivered,delivered_count=current,count
            if report=='district-weekly' and scenario in ('pipeline_cache','pipeline_missing'):
                delivered,delivered_count=artifact(folder,db,report,report+'-PREVIOUS','gov-v1')
                if scenario=='pipeline_missing':(folder/'files'/(delivered+'.json')).unlink()
            cache_key=report+'-daily'
            db.execute('INSERT INTO caches VALUES (?,?,?)',(cache_key,delivered,delivered_count))
            db.execute('INSERT INTO pages VALUES (?,?,?)',(report,delivered_count,cache_key))
    manifest['database_sha256']=digest(folder/'pipeline.sqlite3')
    atomic_json(folder/'manifest.json',manifest)
    registry=root/'active.json';entries=json.loads(registry.read_text(encoding='utf-8')) if registry.exists() else {}
    entries[scenario]=identifier;atomic_json(registry,entries)
    return manifest


def locate(scenario=None,identifier=None,root=None):
    root=Path(root or home())
    if identifier is None:
        registry=root/'active.json'
        if not registry.exists():return None
        identifier=json.loads(registry.read_text(encoding='utf-8')).get(scenario,'')
    if not re.fullmatch('[a-f0-9]{32}',identifier):return None
    folder=root/identifier
    return folder if (folder/'manifest.json').is_file() else None


def read_record(scenario,day,report,kind,identifier='',root=None):
    folder=locate(scenario,root=root)
    if folder is None or report not in ('city-ops','district-weekly'):return None
    manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    if day!=manifest['day']:return None
    with read_db(folder/'pipeline.sqlite3') as db:
        run=db.execute('SELECT run_id,version,count,output FROM runs WHERE report=?',(report,)).fetchone()
        page=db.execute('SELECT count,cache_key FROM pages WHERE report=?',(report,)).fetchone()
        version=db.execute('SELECT version FROM releases WHERE report=?',(report,)).fetchone()[0]
        metadata={'run_id':manifest['id'],'source_rows_sha256':manifest['source_rows_sha256']}
        if kind=='report':
            missing=[row[0] for row in db.execute('SELECT s.borough FROM source_records s LEFT JOIN warehouse w '
                'ON w.report=? AND w.unique_key=s.unique_key WHERE w.unique_key IS NULL GROUP BY s.borough',(report,))]
            return {'reported_count':page[0],'published_at':PUBLISHED,'lineage':['source_records','warehouse',report],
                    'batch':{'id':run[0],'completed_at':'2024-01-18T07:10:00-05:00','missing_boroughs':missing},'_pipeline':metadata}
        if kind=='release':return {'active_version':version,'scope':['QUEENS'] if version=='gov-v1' else None,
                                   'deployed_at':'2024-01-01T00:00:00-05:00','published_at':PUBLISHED,'_pipeline':metadata}
        if kind=='execution':return {'run_id':run[0],'run_version':run[1],'run_count':run[2],'output_artifact_id':run[3]}
        if kind=='render':return {'served_count':page[0],'cache_key':page[1]}
        if kind=='cache':
            row=db.execute('SELECT artifact_id,count FROM caches WHERE cache_key=?',(identifier,)).fetchone()
            return {'artifact_id':row[0],'cached_count':row[1]} if row else None
        if kind=='artifact':
            row=db.execute('SELECT filename,sha256 FROM artifacts WHERE artifact_id=?',(identifier,)).fetchone()
            if not row:return None
            file=folder/'files'/row[0]
            if not file.is_file() or digest(file)!=row[1]:return None
            return json.loads(file.read_text(encoding='utf-8'))
    return None


def replay(report,release,day):
    metadata=report['_pipeline']
    if release.get('_pipeline')!=metadata:raise ValueError('Pipeline evidence refers to different snapshots')
    folder=locate(identifier=metadata['run_id'])
    if folder is None:raise ValueError('Pipeline source snapshot missing')
    manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    if manifest['day']!=day or manifest['source_rows_sha256']!=metadata['source_rows_sha256']:
        raise ValueError('Pipeline source snapshot changed')
    with read_db(folder/'pipeline.sqlite3') as db:
        rows=db.execute('SELECT unique_key,borough FROM source_records ORDER BY unique_key').fetchall()
        if hashlib.sha256(json.dumps(rows).encode()).hexdigest()!=metadata['source_rows_sha256']:
            raise ValueError('Pipeline source rows failed snapshot integrity check')
        counts=dict(db.execute('SELECT borough,COUNT(*) FROM source_records GROUP BY borough'))
    excluded=[area for area in counts if release['scope'] is not None and area not in release['scope']]
    unloaded=[area for area in report['batch']['missing_boroughs'] if area not in excluded]
    scope_loss=sum(counts[area] for area in excluded);partition_loss=sum(counts[area] for area in unloaded)
    return {'count':sum(counts.values())-scope_loss-partition_loss,'scope_loss':scope_loss,
            'partition_loss':partition_loss,'affected':excluded+unloaded}


def repair_copy(scenario,root=None):
    """Actually repair a disposable copy; the original pipeline is never overwritten."""
    if scenario not in ('pipeline_cache','pipeline_runtime','pipeline_partition'):raise ValueError('No defined repair for this scenario')
    original=locate(scenario,root=root)
    if original is None:raise ValueError('Build the scenario first')
    original_digest=digest(original/'pipeline.sqlite3')
    before=read_record(scenario,DAY,'district-weekly','report',root=root)['reported_count']
    with TemporaryDirectory(prefix='metric-repair-') as scratch:
        folder=Path(scratch)/original.name;shutil.copytree(original,folder)
        with closing(sqlite3.connect(folder/'pipeline.sqlite3')) as db,db:
            if scenario=='pipeline_partition':
                db.execute("INSERT OR IGNORE INTO warehouse SELECT 'district-weekly',unique_key,borough FROM source_records")
            row=db.execute("SELECT version FROM releases WHERE report='district-weekly'").fetchone()
            identifier,count=artifact(folder,db,'district-weekly','REPAIR-DRY-RUN',row[0])
            db.execute("UPDATE runs SET run_id=?,version=?,count=?,output=? WHERE report='district-weekly'",('REPAIR-DRY-RUN',row[0],count,identifier))
            key=db.execute("SELECT cache_key FROM pages WHERE report='district-weekly'").fetchone()[0]
            db.execute('UPDATE caches SET artifact_id=?,count=? WHERE cache_key=?',(identifier,count,key))
            db.execute("UPDATE pages SET count=? WHERE report='district-weekly'",(count,))
            expected=db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0]
            actual=db.execute("SELECT p.count,c.count FROM pages p JOIN caches c USING(cache_key) WHERE report='district-weekly'").fetchone()
        return {'scenario':scenario,'before':before,'after':actual[0],'source_expected':expected,
                'passed':actual[0]==actual[1]==expected,'original_unchanged':digest(original/'pipeline.sqlite3')==original_digest,
                'mode':'executed_repair_on_disposable_copy'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('build','repair-check'));parser.add_argument('--scenario',choices=SCENARIOS,required=True)
    args=parser.parse_args()
    print(json.dumps(build(args.scenario) if args.command=='build' else repair_copy(args.scenario),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
