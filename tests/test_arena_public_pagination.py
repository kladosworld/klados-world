"""Bounded public pagination over disposable, explicitly attested fixture records."""
import json
import pytest
from tests import test_arena_public_activity as fixtures
from tests.arena_support import attest_public_fixture
from tests.test_arena_applications import game

@pytest.fixture
def case():
    value=fixtures.PublicActivityTests('runTest');value.setUp()
    try:yield value
    finally:value.doCleanups()

def source(case,kind,identifier,key,*,clearance='cleared'):
    from psycopg.types.json import Jsonb
    text='Synthetic public fixture'
    if kind=='artifact_version':
        version=case.conn.execute('SELECT * FROM society_artifact_versions WHERE id=%s',(identifier,)).fetchone()
        text=version['title']+'\n'+version['body']
        case.conn.execute("INSERT INTO society_artifact_actions(action_key,actor_id,artifact_id,version_id,action,request_hash,tick,created_at) VALUES (%s,'alder',%s,%s,'artifact_publish','synthetic',0,%s)",(key,version['artifact_id'],identifier,case.now))
    post=case.conn.execute("INSERT INTO society_posts(author_id,tick,text,status,created_at) VALUES ('alder',0,%s,'published',%s) RETURNING id",(text,case.now)).fetchone()['id']
    attest_public_fixture(case.conn,post,case.now)
    case.conn.execute("INSERT INTO society_institution_texts(post_id,object_kind,object_id,actor_id,action,action_key,request_hash,tick,created_at,clearance,intent) VALUES (%s,%s,%s,'alder',%s,%s,'synthetic',0,%s,%s,%s)",(post,kind,identifier,'org_found' if kind=='organization' else 'artifact_publish',key,case.now,clearance,Jsonb({'public_text':text})))
    return post

def test_organizations_and_chronicle_cross_full_pages_without_duplicates(case):
    for i in range(101):
        identifier=case.conn.execute("INSERT INTO society_organizations(name,charter_text,join_policy,default_rule,created_by,created_tick,status) VALUES (%s,'Synthetic charter','open','{}','alder',0,'active') RETURNING id",(f'Fixture {i}',)).fetchone()['id']
        source(case,'organization',identifier,f'pagination:{i}')
        case.conn.execute("INSERT INTO society_org_events(org_id,kind,actor_id,tick,created_at,action_key) VALUES (%s,'founded','alder',0,%s,%s)",(identifier,case.now,f'pagination:{i}'))
    case.conn.commit()
    first=case.client.get('/api/society/organizations').json()
    assert len(first['organizations'])==100 and first['has_more']
    second=case.client.get('/api/society/organizations',params={'before_id':first['next_before_id']}).json()
    assert len(second['organizations'])==1 and not second['has_more']
    assert set(r['id'] for r in first['organizations']).isdisjoint(r['id'] for r in second['organizations'])
    cursor=None;seen=[]
    for _ in range(3):
        page=case.client.get('/api/society/feed',params=cursor or {}).json()
        seen.extend(r['id'] for r in page['events']);cursor=page['events_scope']['next_cursor']
        if not page['events_scope']['has_more']:break
    assert len(seen)==101 and len(set(seen))==101 and cursor is None
    # The same immutable timestamps use the exact id tie-breaker, not offsets.
    assert seen==sorted(seen,reverse=True)
    for params in ({'before_event':'org:1'},{'before_time':'2027-01-01T00:00:00'},{'before_time':case.now.isoformat(),'before_event':'private:1'}):
        assert case.client.get('/api/society/feed',params=params).status_code in (400,422)
    for name in ('organizations','proposals','cases','creations','applications'):
        assert case.client.get('/api/society/'+name,params={'before_id':-1}).status_code==422

def test_creations_and_applications_page_visible_versions_not_drafts(case):
    for i in range(52):
        artifact=case.conn.execute("INSERT INTO society_artifacts(created_by,created_tick,created_at) VALUES ('alder',0,%s) RETURNING id",(case.now,)).fetchone()['id']
        version=case.conn.execute("INSERT INTO society_artifact_versions(artifact_id,editor_id,title,body,tick,created_at) VALUES (%s,'alder',%s,%s,0,%s) RETURNING id",(artifact,f'Game {i}',game(),case.now)).fetchone()['id']
        source(case,'artifact_version',version,f'pagination:creation:{i}',clearance='withheld' if i==51 else 'cleared')
    case.conn.commit()
    for name in ('creations','applications'):
        first=case.client.get('/api/society/'+name).json()
        assert len(first[name])==50 and first['has_more']
        second=case.client.get('/api/society/'+name,params={'before_id':first['next_before_id']}).json()
        assert len(second[name])==1 and not second['has_more']
        assert set(r['id'] for r in first[name]).isdisjoint(r['id'] for r in second[name])
        assert 'Game 51' not in json.dumps(first)+json.dumps(second)


def test_chronicle_cursor_merges_competition_and_creation_sources():
    from arena import public_activity
    from tests import test_arena_competitions as competitions
    value=competitions.CompetitionTests('runTest');value.setUp()
    try:
        value.create()
        all_events,_=public_activity.events(value.conn,0)
        seen=[];cursor=None
        for _ in range(len(all_events)+1):
            rows,scope=public_activity.events(value.conn,0,limit=1,before=cursor)
            seen.extend(r['id'] for r in rows)
            if not scope['has_more']:break
            next_cursor=scope['next_cursor']
            from datetime import datetime
            cursor=(datetime.fromisoformat(next_cursor['before_time']),next_cursor['before_event'])
        assert len(seen)==len(set(seen)) and set(seen)=={r['id'] for r in all_events}
        assert any(i.startswith('competition:') for i in seen)
        assert any(i.startswith('creation:') for i in seen)
    finally:value.doCleanups()
