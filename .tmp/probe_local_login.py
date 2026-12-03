import asyncio
import os
from urllib.parse import unquote

import httpx
from dotenv import load_dotenv


async def main():
    load_dotenv(override=False)
    base = os.environ['PNETLAB_HOST'].rstrip('/')
    async with httpx.AsyncClient(base_url=base, timeout=10, follow_redirects=False) as client:
        page = await client.get('/')
        print('landing_status:', page.status_code)
        print('cookie_names:', sorted(client.cookies.keys()))
        headers = {}
        token = client.cookies.get('XSRF-TOKEN')
        if token:
            headers['X-XSRF-TOKEN'] = unquote(token)
        result = await client.post('/store/public/auth/login/login', headers=headers,
            json={'username': os.environ['PNETLAB_USERNAME'],
                  'password': os.environ['PNETLAB_PASSWORD'], 'html': '1', 'captcha': ''})
        print('login_status:', result.status_code)
        try:
            body = result.json()
            print('response_keys:', sorted(body))
            print('result:', body.get('result'), 'status:', body.get('status'),
                  'code:', body.get('code'))
            print('message:', str(body.get('message', ''))[:180])
            data = str(body.get('data', ''))
            for key in ('PNETLAB_PASSWORD', 'PNETLAB_ROOT_PASSWORD'):
                if os.environ.get(key):
                    data = data.replace(os.environ[key], '[REDACTED]')
            print('data:', data[:300])
        except ValueError:
            print('login_non_json:', result.headers.get('content-type'))


asyncio.run(main())
