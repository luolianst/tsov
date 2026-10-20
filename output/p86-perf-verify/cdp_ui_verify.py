import asyncio
import json
import time
import urllib.request
from pathlib import Path

import websockets


def http(method, path):
    req = urllib.request.Request('http://127.0.0.1:9222' + path, method=method)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=10) as r:
        return json.loads(r.read().decode())


class Tab:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.pending = {}
        self.events = []
        self.reader = None

    async def start(self):
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if 'id' in msg:
                fut = self.pending.pop(msg['id'], None)
                if fut and not fut.done():
                    fut.set_result(msg)
            else:
                self.events.append(msg)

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

    async def rect(self, selector, index=0):
        expr = f"""(() => {{
          const els = Array.from(document.querySelectorAll({json.dumps(selector)}));
          const el = els[{index}];
          if (!el) return null;
          const r = el.getBoundingClientRect();
          return {{x: r.left + r.width/2, y: r.top + r.height/2, w: r.width, h: r.height,
                   disabled: !!el.disabled, text: (el.textContent||'').trim()}};
        }})()"""
        return await self.js(expr)

    async def click_xy(self, x, y):
        for t in ('mousePressed', 'mouseReleased'):
            await self.call('Input.dispatchMouseEvent', type=t, x=x, y=y, button='left', clickCount=1)

    async def click(self, selector, index=0):
        r = await self.rect(selector, index)
        if not r:
            raise RuntimeError(f'not found: {selector}[{index}]')
        await self.click_xy(r['x'], r['y'])
        return r


async def main():
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dperfverify')
    tab_id = created['id']
    ws_url = created['webSocketDebuggerUrl']
    print('tab', tab_id)
    try:
        async with websockets.connect(ws_url, proxy=None, max_size=20_000_000) as ws:
            tab = Tab(ws)
            await tab.start()
            await tab.call('Page.enable')
            await tab.call('Runtime.enable')
            await tab.call('Network.enable')
            await tab.call('Page.reload', ignoreCache=True)

            # boot wait
            for _ in range(100):
                ok = await tab.js("typeof __tsovState === 'function' && !!document.querySelector('#btn-play-host')")
                if ok:
                    break
                await asyncio.sleep(0.2)
            print('boot ok')

            # wait for the project list
            for _ in range(100):
                n = await tab.js("(() => { const s = document.querySelector('#project-select'); return s ? s.options.length : 0; })()")
                if n:
                    break
                await asyncio.sleep(0.2)
            print('project options:', await tab.js("document.querySelector('#project-select').options.length"))

            # choose a small project
            await tab.js("""(() => {
              const sel = document.querySelector('#project-select');
              if (!sel || !sel.options.length) return null;
              const opt = Array.from(sel.options).find(o => o.value === 'night-passage-texture') || sel.options[0];
              sel.value = opt.value;
              sel.dispatchEvent(new Event('change', {bubbles: true}));
              return opt.value;
            })()""")
            for _ in range(100):
                proj = await tab.js('__tsovState().project')
                if proj == 'night-passage-texture':
                    break
                await asyncio.sleep(0.2)
            print('project', await tab.js('__tsovState().project'))
            try:
                import base64
                shot = await tab.call('Page.captureScreenshot', format='png')
                Path('output/p86-perf-verify/ui-transport.png').write_bytes(
                    base64.b64decode(shot['result']['data']))
                print('screenshot saved')
            except Exception as exc:  # noqa: BLE001
                print('screenshot failed:', exc)

            # clear network log
            tab.events.clear()

            # ---- A: click Play, check instant busy feedback ----
            t0 = time.perf_counter()
            btn = await tab.rect('#btn-play-host')
            await tab.click_xy(btn['x'], btn['y'])
            await asyncio.sleep(0.08)
            disabled = await tab.js("document.querySelector('#btn-play-host').disabled")
            label = await tab.js("(document.querySelector('#btn-play-host .btn-txt')||{}).textContent || ''")
            status = await tab.js("(document.querySelector('#status-summary')||{}).textContent || ''")
            has_pending_text = ('正在启动音频引擎' in status) or ('启动中' in label)
            print(f'A busy-state: disabled={disabled} label={label!r} status={status!r} toast={has_pending_text} (+{int((time.perf_counter()-t0)*1000)}ms)')

            # ---- B: playing becomes host ----
            started = None
            for _ in range(120):
                st = await tab.js('__tsovState().playing')
                if st == 'host':
                    started = time.perf_counter() - t0
                    break
                await asyncio.sleep(0.05)
            print(f'B click->playing: {started if started is not None else "TIMEOUT"}')

            # ---- C: M/S during playback must not trigger a wav render ----
            tab.events.clear()
            ms = None
            for i in range(6):
                r = await tab.rect('.ms:not(.solo)', i)
                if r and r['w'] > 0:
                    ms = r
                    break
            if ms is None:
                print('C no M/S button found')
            else:
                await tab.click_xy(ms['x'], ms['y'])
                await asyncio.sleep(2.0)
                urls = [e['params'].get('request', {}).get('url', '')
                        for e in tab.events if e.get('method') == 'Network.requestWillBeSent']
                posts = [u for u in urls if '/render' in u or '/batch' in u]
                print('C requests after M/S:', posts)
                print('C render triggered:', any('/render' in u for u in posts))
                # toggle back
                r2 = await tab.rect('.ms:not(.solo)', i)
                if r2:
                    await tab.click_xy(r2['x'], r2['y'])
                    await asyncio.sleep(0.6)

            # ---- D: stop ----
            t1 = time.perf_counter()
            await tab.click('#btn-stop')
            stopped = None
            for _ in range(60):
                if await tab.js('__tsovState().playing') is None:
                    stopped = time.perf_counter() - t1
                    break
                await asyncio.sleep(0.05)
            print(f'D stop->idle: {stopped if stopped is not None else "TIMEOUT"}')

            # ---- E: warm replay latency ----
            t2 = time.perf_counter()
            btn = await tab.rect('#btn-play-host')
            await tab.click_xy(btn['x'], btn['y'])
            warm = None
            for _ in range(120):
                if await tab.js('__tsovState().playing') == 'host':
                    warm = time.perf_counter() - t2
                    break
                await asyncio.sleep(0.02)
            print(f'E warm click->playing: {warm if warm is not None else "TIMEOUT"}')
            await tab.click('#btn-stop')
            await asyncio.sleep(0.5)
            print('sidecar count check (shell step next)')
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:  # noqa: BLE001
            pass
        print('tab closed')


asyncio.run(main())
