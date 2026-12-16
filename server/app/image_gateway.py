"""Public image frontend. The only upstream is a local, private Unix socket."""
import os
import re

import httpx
from fastapi import FastAPI, Request, Response

from .publish_jobs.snapshot import image_domain

SOCKET = '/run/wvb-images/reader.sock'
HEADERS = {'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff', 'Referrer-Policy':'no-referrer'}


def allowed_hosts():
    hosts = set(os.getenv('WVB_IMAGE_HOSTS','').split(','))
    if not hosts or any(image_domain(h) != h for h in hosts):
        raise ValueError('请先配置已验证的图片域名。')
    return hosts


def application(read):
    hosts = allowed_hosts()
    app = FastAPI(openapi_url=None,docs_url=None,redoc_url=None,redirect_slashes=False)

    @app.middleware('http')
    async def no_store(request,call_next):
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    @app.api_route('/{path:path}',methods=['GET','HEAD'])
    def serve(path: str,request: Request):
        host = request.headers.get('host','')
        if (host not in hosts or len(request.headers.getlist('host')) != 1 or request.scope['query_string']
                or request.scope.get('raw_path') != ('/'+path).encode() or not re.fullmatch('images/[0-9a-f]{32}',path)):
            return Response(status_code=404,headers=HEADERS)
        try:
            result = read(host,path[7:])
        except Exception:
            return Response(status_code=503,headers=HEADERS)
        if not result:
            return Response(status_code=404,headers=HEADERS)
        data,mime = result
        return Response(data if request.method=='GET' else b'',media_type=mime,
                        headers={**HEADERS,'Content-Length':str(len(data))})
    return app


def fetch(host,gid):
    with httpx.Client(transport=httpx.HTTPTransport(uds=SOCKET),trust_env=False,timeout=30) as client:
        with client.stream('GET',f'http://reader/images/{gid}',headers={'Host':host,'Accept-Encoding':'identity'}) as result:
            if result.status_code == 404:
                return None
            mime = result.headers.get('content-type')
            if (result.status_code != 200 or mime not in ('image/png','image/jpeg','image/webp')
                    or not 0<int(result.headers['content-length'])<=2097152):
                raise ValueError
            data = bytearray()
            for chunk in result.iter_raw():
                if len(data)+len(chunk)>2097152:
                    raise ValueError
                data.extend(chunk)
            if len(data)!=int(result.headers['content-length']):
                raise ValueError
            return bytes(data),mime


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(application(fetch),host='0.0.0.0',port=8080,proxy_headers=False,access_log=False,limit_concurrency=12)
