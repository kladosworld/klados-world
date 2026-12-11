"""Private registration console and OS-authorized CLI. Never mounted on the public app.

Run the console only on loopback; use the existing approved SSH tunnel for remote
operators. The access password is read without echo, never in URLs or logs.
"""
import argparse
from datetime import datetime, timezone
import getpass
import hmac
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable, QueryCanceled, UniqueViolation
from starlette.concurrency import run_in_threadpool

from arena import db, registration


def perform(conn, body, now):
    if not isinstance(body, dict):
        raise ValueError('Invalid administrative request')
    common = {'operation','reference','approved_by','apply'}
    operation = body.get('operation')
    if type(body.get('apply',False)) is not bool:
        raise ValueError('Explicit boolean apply required')
    if operation=='configure':
        if set(body)-common-{'is_open','capacity','expected_revision'}:
            raise ValueError('Unknown settings field')
        return registration.configure(conn,is_open=body.get('is_open'),capacity=body.get('capacity'),
            expected_revision=body.get('expected_revision'),reference=body.get('reference'),
            approved_by=body.get('approved_by'),now=now,apply=body.get('apply',False))
    if set(body)-common-{'agent_id','review_id','owner_id','attest'}:
        raise ValueError('Unknown decision field')
    if not isinstance(body.get('agent_id'),str) or not 1<=len(body['agent_id'])<=100:
        raise ValueError('External agent ID required')
    return registration.decide(conn,body['agent_id'],operation=operation,
        reference=body.get('reference'),approved_by=body.get('approved_by'),now=now,
        owner_id=body.get('owner_id'),review_id=body.get('review_id'),attest=body.get('attest',False),
        apply=body.get('apply',False))


def create_admin_app(*, secret, connection_factory=None, now=None):
    if not isinstance(secret,str) or len(secret)<32:
        raise ValueError('Private console password must contain at least 32 characters')
    connect = connection_factory or (lambda:db.connect_web(os.environ['ARENA_DATABASE_URL']))
    now = now or (lambda:datetime.now(timezone.utc))
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    static = Path(__file__).with_name('operator_static')

    @app.middleware('http')
    async def private_gate(request, call_next):
        host = request.url.hostname
        peer = request.client.host if request.client else ''
        if peer not in ('127.0.0.1','::1') or host not in ('127.0.0.1','localhost','::1'):
            return JSONResponse({'detail':'Loopback operator access only'},status_code=403)
        origin = request.headers.get('origin')
        expected = str(request.base_url).rstrip('/')
        if origin is not None and origin!=expected:
            return JSONResponse({'detail':'Cross-origin requests denied'},status_code=403)
        if request.url.path.startswith('/api/'):
            supplied = request.headers.get('authorization','')
            if not hmac.compare_digest(supplied.encode(),('Bearer '+secret).encode()):
                return JSONResponse({'detail':'Operator authorization required'},status_code=401)
        if request.method=='POST':
            if request.headers.get('content-type','').split(';',1)[0]!='application/json':
                return JSONResponse({'detail':'JSON required'},status_code=400)
            chunks=[];size=0
            async for chunk in request.stream():
                size+=len(chunk)
                if size>4096:
                    return JSONResponse({'detail':'Request too large'},status_code=413)
                chunks.append(chunk)
            request._body=b''.join(chunks)
        response = await call_next(request)
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
            'Referrer-Policy':'no-referrer','Content-Security-Policy':
            "default-src 'self'; frame-ancestors 'none'; form-action 'none'; object-src 'none'"})
        return response

    @app.get('/')
    def page():
        return HTMLResponse((static/'registration-admin.html').read_text(encoding='utf-8'))

    @app.get('/admin.js')
    def script():
        return Response((static/'registration-admin.js').read_text(encoding='utf-8'),media_type='text/javascript')

    @app.get('/admin.css')
    def styles():
        return Response('body{font:16px system-ui;max-width:70rem;margin:2rem auto;padding:1rem;background:#0b0f14;color:#e5edf4}input,button{font:inherit;margin:.3rem;padding:.5rem}article{border:1px solid #456;padding:1rem;margin:1rem 0}label{display:block}button{cursor:pointer}pre{white-space:pre-wrap}p{overflow-wrap:anywhere}',media_type='text/css')

    def execute(body=None):
        try:
            with connect() as conn:
                conn.execute("SET LOCAL lock_timeout='2s'")
                conn.execute("SET LOCAL statement_timeout='5s'")
                return JSONResponse(registration.listing(conn) if body is None else perform(conn,body,now()))
        except UniqueViolation:
            return JSONResponse({"detail":"Owner or profile already bound; inspect current state"},status_code=409)
        except ValueError as error:
            return JSONResponse({'detail':str(error)},status_code=400)
        except (db.DatabaseBusy,OperationalError,LockNotAvailable,QueryCanceled):
            return JSONResponse({'detail':'Administration busy; inspect state before retrying'},status_code=503,
                                headers={'Retry-After':'2'})

    @app.get('/api/status')
    def status():
        return execute()

    @app.post('/api/decision')
    async def decision(request: Request):
        try:
            body=json.loads(await request.body())
        except (ValueError,UnicodeError,RecursionError):
            return JSONResponse({'detail':'Invalid JSON'},status_code=400)
        return await run_in_threadpool(execute,body)

    return app


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=['status','alerts','configure','approve','reject','suspend','serve'])
    parser.add_argument('--id',dest='agent_id')
    parser.add_argument('--review-id',type=int)
    parser.add_argument('--owner-id')
    parser.add_argument('--attest',action='store_true')
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--open',dest='is_open',action='store_true')
    group.add_argument('--close',dest='is_open',action='store_false')
    parser.set_defaults(is_open=None)
    parser.add_argument('--capacity',type=int)
    parser.add_argument('--expected-revision',type=int)
    parser.add_argument('--reference')
    parser.add_argument('--operator',dest='approved_by')
    parser.add_argument('--yes',dest='apply',action='store_true')
    parser.add_argument('--port',type=int,default=8765)
    args=parser.parse_args(argv)
    if args.operation=='serve':
        if not os.environ.get('ARENA_DATABASE_URL'):
            parser.error('ARENA_DATABASE_URL is required in the authorized operator environment')
        import uvicorn
        secret=getpass.getpass('Private console password (32+ characters; not stored): ')
        app=create_admin_app(secret=secret)
        uvicorn.run(app,host='127.0.0.1',port=args.port,access_log=False)
        return 0
    body=vars(args).copy();body.pop('port')
    for key in ('is_open','capacity','expected_revision') if args.operation!='configure' else ('agent_id','review_id','owner_id','attest'):
        body.pop(key,None)
    try:
        with db.connect_web(os.environ['ARENA_DATABASE_URL']) as conn:
            conn.execute("SET LOCAL lock_timeout='2s'")
            conn.execute("SET LOCAL statement_timeout='5s'")
            if args.operation in ('status','alerts'):
                result=registration.listing(conn)
                if args.operation=='alerts':
                    result={k:result[k] for k in ('pending_count','attention_required')}
            else:
                result=perform(conn,body,datetime.now(timezone.utc))
        print(json.dumps(result))
        return 0
    except ValueError as error:
        print(str(error))
        return 1
    except (KeyError,db.DatabaseBusy,OperationalError,LockNotAvailable,QueryCanceled,UniqueViolation):
        # Never echo database connection details or credential-bearing exceptions.
        print('Administration failed; verify input, current state and database availability.')
        return 1


if __name__=='__main__':
    raise SystemExit(main())
