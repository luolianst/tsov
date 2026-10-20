import asyncio
import json
import time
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
        return await asyncio.wait_for(fut, timeout=20)

    async def js(self, expr):
        r = await self.call('Runtime.evaluate', expression=expr, returnByValue=True, awaitPromise=True)
        res = r.get('result', {})
        if 'exceptionDetails' in res:
            raise RuntimeError(res['exceptionDetails'])
        return res.get('result', {}).get('value')

    async def click(self, selector, fx=0.5):
        r = await self.js(f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return null;
          const b = el.getBoundingClientRect();
          return {{x: b.left + b.width*{fx}, y: b.top + b.height/2}};
        }})()""")
        await self.call('Input.dispatchMouseEvent', type='mousePressed', x=r['x'], y=r['y'], button='left', clickCount=1)
        await self.call('Input.dispatchMouseEvent', type='mouseReleased', x=r['x'], y=r['y'], button='left', clickCount=1)

    async def key_space(self):
        for t in ('keyDown', 'keyUp'):
            await self.call('Input.dispatchKeyEvent', type=t, key=' ', code='Space',
                            windowsVirtualKeyCode=32, nativeVirtualKeyCode=32)


async def main():
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dspacewav')
    tab_id = created['id']
    try:
        async with websockets.connect(created['webSocketDebuggerUrl'], proxy=None, max_size=20_000_000) as ws:
            tab = Tab(ws)
            await tab.start()
            await tab.call('Page.enable')
            await tab.call('Runtime.enable')
            await tab.call('Page.reload', ignoreCache=True)
            for _ in range(100):
                if await tab.js("typeof __tsovState==='function' && !!document.querySelector('#project-select')"):
                    break
                await asyncio.sleep(0.2)
            for _ in range(100):
                if await tab.js("document.querySelector('#project-select').options.length"):
                    break
                await asyncio.sleep(0.2)
            await tab.js("""(() => {
              const sel = document.querySelector('#project-select');
              const opt = Array.from(sel.options).find(o => o.value === 'night-passage-texture');
              sel.value = opt.value;
              sel.dispatchEvent(new Event('change', {bubbles: true}));
            })()""")
            for _ in range(100):
                if await tab.js('__tsovState().project') == 'night-passage-texture':
                    break
                await asyncio.sleep(0.1)

            await tab.click('#ruler', fx=0.4)
            await asyncio.sleep(0.3)
            pos = await tab.js('__tsovState().playhead')
            print(f'定位 {pos:.3f}s')

            await tab.click('#btn-play-wav')
            for _ in range(120):
                if await tab.js('__tsovState().playing') == 'wav':
                    break
                await asyncio.sleep(0.05)
            print('试听中:', await tab.js('__tsovState().playing'),
                  'audio=', await tab.js('__tsovMeterDebug().audio'))
            await asyncio.sleep(1.0)
            print('播放中 playhead=', round(await tab.js('__tsovState().playhead'), 3))

            await tab.key_space()
            await asyncio.sleep(0.6)
            print('Space 后:', await tab.js('__tsovState().playing'),
                  'playhead=', round(await tab.js('__tsovState().playhead'), 3),
                  f'(期望≈{pos:.3f})',
                  'audio=', await tab.js('__tsovMeterDebug().audio'))
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:
            pass


asyncio.run(main())
