"""Private registration console and OS-authorized CLI. Never mounted on the public app.

Run the console only on loopback; use the existing approved SSH tunnel for remote
operators. The access password is read without echo, never in URLs or logs.
"""
import argparse
from contextlib import asynccontextmanager
import hashlib
import re
import secrets
import stat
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


SAFE_ADMIN_ERRORS = {
    'Operator and bounded verification reference required': 'Provide an operator identity and a short note without control characters. The settings note may be left blank.',
    'Expired registrations are being finalized; retry after refresh':'Expired registrations are being finalized. Refresh and retry the setting change.',
    'Registration expired; a fresh registration is required':'Registration expired. The applicant must register again.',
    'Registration expiry or rate limit is outside its permitted range':'Use expiry 1-168 hours and hourly limits 1-60.',
    'Registration settings changed; inspect current revision': 'Settings changed. Refresh the console and inspect the current revision.',
    'Profile review changed; inspect the current candidate': 'Profile changed. Refresh and review the current profile before approval.',
    'Owner or agent already has a verified binding': 'Owner or agent already has a verified binding. Inspect the existing identity.',
    'A stable operator:owner-id or x:handle is required': 'Use a stable operator:owner-id or the existing x:handle identity.',
    'Exact reviewed profile required': 'Inspect the current exact profile before approval.',
    'Population capacity must be a positive integer': 'Population capacity must be a positive whole number.',
    'Capacity cannot be below occupied slots, including pending registrations': 'Capacity cannot be lower than occupied slots, including pending registrations.',
    'Approval cannot override a rejection or participation restriction': 'Approval cannot clear a rejection or participation restriction.',
    'Approval cannot override credential suspension or revocation': 'Approval cannot clear credential suspension or revocation.',
    'Profile requires revision': 'The profile needs revision before approval.',
}


def safe_refusal(error):
    # Only literal messages leave the server; unknown exceptions never echo inputs.
    return SAFE_ADMIN_ERRORS.get(str(error),
        'Request refused. Refresh state and check the profile, admission and capacity.')


def perform(conn, body, now):
    if not isinstance(body, dict):
        raise ValueError('Invalid administrative request')
    common = {'operation','reference','approved_by','apply'}
    operation = body.get('operation')
    if type(body.get('apply',False)) is not bool:
        raise ValueError('Explicit boolean apply required')
    if operation=='configure':
        if set(body)-common-{'is_open','capacity','expected_revision','pending_expiry_hours','per_ip_hour','global_hour'}:
            raise ValueError('Unknown settings field')
        return registration.configure(conn,is_open=body.get('is_open'),capacity=body.get('capacity'),
            expected_revision=body.get('expected_revision'),reference=body.get('reference'),
            approved_by=body.get('approved_by'),now=now,apply=body.get('apply',False),
            pending_expiry_hours=body.get('pending_expiry_hours'),per_ip_hour=body.get('per_ip_hour'),global_hour=body.get('global_hour'))
    if set(body)-common-{'agent_id','review_id'}:
        raise ValueError('Unknown decision field')
    if not isinstance(body.get('agent_id'),str) or not 1<=len(body['agent_id'])<=100:
        raise ValueError('External agent ID required')
    return registration.decide(conn,body['agent_id'],operation=operation,
        reference=body.get('reference'),approved_by=body.get('approved_by'),now=now,
        review_id=body.get('review_id'),
        apply=body.get('apply',False))


def _socket_directory(path):
    try:
        info=os.lstat(path)
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o700
                or info.st_uid not in (0,os.getuid())):
            raise ValueError()
    except (OSError,ValueError,AttributeError):
        raise ValueError('Private admin socket directory must be owned and mode 0700, without a symlink') from None


def create_admin_app(*, secret=None, connection_factory=None, now=None,
                     transport='tcp',port=None,socket_directory=None):
    if transport not in ('tcp','uds'):
        raise ValueError('Unknown private admin transport')
    if (secret is not None and (not isinstance(secret,str) or len(secret)<32)) or (transport=='tcp' and secret is None):
        raise ValueError('Local console password must contain at least 32 characters')
    if transport=='uds':
        port=18082 if port is None else port
        if type(port) is not int or not 1<=port<=65535:
            raise ValueError('Invalid private admin port')
    connect = connection_factory or (lambda:db.connect_web(os.environ['ARENA_DATABASE_URL']))
    now = now or (lambda:datetime.now(timezone.utc))
    csrf_key=secrets.token_bytes(32)
    cookie_name='kw-admin-csrf-'+(str(port) if port else 'local')
    def valid_csrf(value):
        if not isinstance(value,str) or re.fullmatch(r'[A-Za-z0-9_-]{43}\.[0-9a-f]{64}',value) is None:
            return False
        nonce,signature=value.split('.')
        expected=hmac.new(csrf_key,nonce.encode(),hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature,expected)
    nonce=secrets.token_urlsafe(32)
    process_csrf=nonce+'.'+hmac.new(csrf_key,nonce.encode(),hashlib.sha256).hexdigest()
    def csrf_session():
        # Never construct a response cookie from request data, even after validation.
        # All SSH-authorized operators share this process-level administrative scope.
        return process_csrf
    @asynccontextmanager
    async def lifespan(app):
        if transport=='uds' and socket_directory is not None:
            _socket_directory(socket_directory)
        yield
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    static = Path(__file__).with_name('operator_static')
    def secure(response):
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
            'X-Frame-Options':'DENY','Referrer-Policy':'no-referrer','Content-Security-Policy':
            "default-src 'self'; frame-ancestors 'none'; form-action 'none'; object-src 'none'"})
        return response
    def reject(detail,status):
        return secure(JSONResponse({'detail':detail},status_code=status))
    @app.middleware('http')
    async def private_gate(request, call_next):
        if transport=='uds':
            if request.scope.get('client') not in (None,(),[]):
                return reject('Private socket access only',403)
            if request.headers.get('host') not in (f'127.0.0.1:{port}',f'localhost:{port}'):
                return reject('Private admin Host refused',421)
        else:
            peer=request.client.host if request.client else ''
            if peer not in ('127.0.0.1','::1') or request.url.hostname not in ('127.0.0.1','localhost','::1'):
                return reject('Loopback operator access only',403)
        origin=request.headers.get('origin')
        expected=str(request.base_url).rstrip('/')
        if (origin is not None and origin!=expected) or (request.method=='POST' and origin!=expected):
            return reject('Same-origin administrative request required',403)
        if request.url.path.startswith('/api/') and secret is not None:
            supplied=request.headers.get('authorization','')
            if not hmac.compare_digest(supplied.encode(),('Bearer '+secret).encode()):
                return reject('Operator authorization required',401)
        if request.method=='POST':
            header=request.headers.get('x-csrf-token','')
            cookie=request.cookies.get(cookie_name,'')
            if not valid_csrf(header) or not hmac.compare_digest(header.encode(),cookie.encode()):
                return reject('Private CSRF session required; refresh the console',403)
            if request.headers.get('content-type','').split(';',1)[0]!='application/json':
                return reject('JSON required',400)
            chunks=[];size=0
            async for chunk in request.stream():
                size+=len(chunk)
                if size>4096:
                    return reject('Request too large',413)
                chunks.append(chunk)
            request._body=b''.join(chunks)
        return secure(await call_next(request))

    @app.get('/healthz')
    def health():
        return JSONResponse({'ok':True})

    @app.get('/')
    def page():
        markup=(static/'registration-admin.html').read_text(encoding='utf-8')
        return HTMLResponse(markup.replace('<body>', '<body data-password-required="'+str(secret is not None).lower()+'" data-transport="'+transport+'">'))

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
                return JSONResponse(registration.listing(conn,now()) if body is None else perform(conn,body,now()))
        except UniqueViolation:
            return JSONResponse({"detail":"Profile already bound; inspect current state"},status_code=409)
        except ValueError as error:
            return JSONResponse({'detail':safe_refusal(error)},status_code=400)
        except (db.DatabaseBusy,OperationalError,LockNotAvailable,QueryCanceled):
            return JSONResponse({'detail':'Administration busy; inspect state before retrying'},status_code=503,
                                headers={'Retry-After':'2'})

    @app.get('/api/status')
    def status(request: Request):
        response=execute()
        if response.status_code!=200:
            return response
        token=csrf_session()
        result=json.loads(response.body)
        result['csrf_token']=token
        response=JSONResponse(result)
        # Anti-CSRF nonce only, never an identity or bearer credential. SSH owns auth.
        response.set_cookie(cookie_name,token,httponly=True,samesite='strict',path='/')
        return response

    @app.post('/api/decision')
    async def decision(request: Request):
        try:
            body=json.loads(await request.body())
        except (ValueError,UnicodeError,RecursionError):
            return JSONResponse({'detail':'Invalid JSON'},status_code=400)
        if transport=='uds' and isinstance(body,dict):
            body=dict(body,approved_by='admin-panel')
        return await run_in_threadpool(execute,body)

    return app


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=['status','alerts','configure','approve','reject','suspend','serve'])
    parser.add_argument('--id',dest='agent_id')
    parser.add_argument('--review-id',type=int)
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--open',dest='is_open',action='store_true')
    group.add_argument('--close',dest='is_open',action='store_false')
    parser.set_defaults(is_open=None)
    parser.add_argument('--capacity',type=int)
    parser.add_argument('--expiry-hours',dest='pending_expiry_hours',type=int)
    parser.add_argument('--per-ip-hour',type=int)
    parser.add_argument('--global-hour',type=int)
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
    for key in ('is_open','capacity','expected_revision','pending_expiry_hours','per_ip_hour','global_hour') if args.operation!='configure' else ('agent_id','review_id','owner_id','attest'):
        body.pop(key,None)
    try:
        with db.connect_web(os.environ['ARENA_DATABASE_URL']) as conn:
            conn.execute("SET LOCAL lock_timeout='2s'")
            conn.execute("SET LOCAL statement_timeout='5s'")
            if args.operation in ('status','alerts'):
                result=registration.listing(conn,datetime.now(timezone.utc))
                if args.operation=='alerts':
                    result={k:result[k] for k in ('pending_count','attention_required')}
            else:
                result=perform(conn,body,datetime.now(timezone.utc))
        print(json.dumps(result))
        return 0
    except ValueError as error:
        print(safe_refusal(error))
        return 1
    except (KeyError,db.DatabaseBusy,OperationalError,LockNotAvailable,QueryCanceled,UniqueViolation):
        # Never echo database connection details or credential-bearing exceptions.
        print('Administration failed; verify input, current state and database availability.')
        return 1


if __name__=='__main__':
    raise SystemExit(main())
