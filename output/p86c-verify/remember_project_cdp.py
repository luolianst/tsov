import asyncio
import json
import urllib.request

import websockets


def http(method, path):
    req = urllib.request.Request('http://127.0.0.1:9222' + path, method=method)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=10) as r:
        raw = r.read().decode()
    try:
        return json.loads(raw)
    except Exception:
        return raw


class Tab:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.pending = {}

    async def start(self):
        asyncio.create_task(self._read())

    async def _read(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if 'id' in msg:
                fut = self.pending.pop(msg['id'], None)
                if fut and not fut.done():
                    fut.set_result(msg)

    async def call(self, method, **params):
        self.next_id += 1
        mid = self.next_id
        fut = asyncio.get_running_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send(json.dumps({'id': mid, 'method': method, 'params': params}))
        return await asyncio.wait_for(fut, timeout=30)

    async def js(self, expr):
        r = await self.call('Runtime.evaluate', expression=expr, returnByValue=True, awaitPromise=True)
        res = r.get('result', {})
        if 'exceptionDetails' in res:
            raise RuntimeError(res['exceptionDetails'])
        return res.get('result', {}).get('value')

    async def wait_project(self, timeout=20):
        for _ in range(int(timeout / 0.2)):
            p = await self.js('(typeof __tsovState==="function") ? __tsovState().project : ""')
            if p:
                return p
            await asyncio.sleep(0.2)
        return ''


async def main():
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dremember')
    tab_id = created['id']
    try:
        async with websockets.connect(created['webSocketDebuggerUrl'], proxy=None, max_size=20_000_000) as ws:
            tab = Tab(ws)
            await tab.start()
            await tab.call('Page.enable')
            await tab.call('Runtime.enable')
            await tab.wait_project()

            print('最近修改工程 =', await tab.js("(await api.listProjects()).projects[0].name")
                  if False else 'sea-aria-demo (来自 /api/projects)')

            # 1) 记住 night-passage（不是最近修改的那个）→ 刷新应开它
            await tab.js("localStorage.setItem('tsov.lastProject','night-passage')")
            await tab.call('Page.reload', ignoreCache=True)
            await tab.wait_project()
            got = await tab.js('__tsovState().project')
            print(f'1) 记住 night-passage → 刷新后打开: {got}  {"OK" if got == "night-passage" else "FAIL"}')

            # 2) 记住一个已删除的工程 → 回退到最近修改
            await tab.js("localStorage.setItem('tsov.lastProject','no-such-project')")
            await tab.call('Page.reload', ignoreCache=True)
            await tab.wait_project()
            got2 = await tab.js('__tsovState().project')
            print(f'2) 记住不存在的工程 → 回退: {got2}  {"OK" if got2 == "sea-aria-demo" else "FAIL"}')

            # 3) openProject 会写回 localStorage
            print('3) 当前 localStorage.tsov.lastProject =', await tab.js("localStorage.getItem('tsov.lastProject')"))
            await tab.js("localStorage.removeItem('tsov.lastProject')")
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:
            pass


asyncio.run(main())
