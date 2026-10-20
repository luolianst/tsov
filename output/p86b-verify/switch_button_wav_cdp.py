import asyncio
import json
import subprocess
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

    async def click(self, selector):
        r = await self.js(f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return null;
          const b = el.getBoundingClientRect();
          return {{x: b.left + b.width/2, y: b.top + b.height/2}};
        }})()""")
        await self.call('Input.dispatchMouseEvent', type='mousePressed', x=r['x'], y=r['y'], button='left', clickCount=1)
        await self.call('Input.dispatchMouseEvent', type='mouseReleased', x=r['x'], y=r['y'], button='left', clickCount=1)


def sidecars():
    ps = subprocess.run(
        ['powershell', '-NoProfile', '-Command',
         "Get-CimInstance Win32_Process -Filter \"Name='tsov-host.exe'\" | "
         "ForEach-Object { $_.ProcessId.ToString() + ' ' + $_.CommandLine }"],
        capture_output=True, text=True)
    out = []
    for line in ps.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, cmd = line.partition(' ')
        manifest = ''
        if '--mix-manifest' in cmd:
            manifest = cmd.split('--mix-manifest', 1)[1].strip().split('"')[1]
        out.append((pid, manifest.split('\\')[-1]))
    return out


async def main():
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dswitch2')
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

            async def select(name):
                await tab.js(f"""(() => {{
                  const sel = document.querySelector('#project-select');
                  const opt = Array.from(sel.options).find(o => o.value === {json.dumps(name)});
                  sel.value = opt.value;
                  sel.dispatchEvent(new Event('change', {{bubbles: true}}));
                }})()""")
                for _ in range(100):
                    if await tab.js('__tsovState().project') == name:
                        break
                    await asyncio.sleep(0.1)

            print('== 按钮路径：播 A → 切 B → 点宿主 ==')
            await select('night-passage-texture')
            await tab.click('#btn-play-host')
            await asyncio.sleep(0.9)
            print('  playing A=', await tab.js('__tsovState().playing'), sidecars())
            await select('e4s3-demo')
            await asyncio.sleep(0.4)
            print('  after switch: playing=', await tab.js('__tsovState().playing'),
                  'playhead=', await tab.js('__tsovState().playhead'), sidecars())
            await tab.click('#btn-play-host')
            await asyncio.sleep(1.2)
            print('  after button: playing=', await tab.js('__tsovState().playing'),
                  'project=', await tab.js('__tsovState().project'), sidecars())
            await tab.click('#btn-stop')
            await asyncio.sleep(0.4)

            print('== 试听路径：播 A 的 wav → 切 B → 音频元素应暂停 ==')
            await select('night-passage-texture')
            await tab.click('#btn-play-wav')
            await asyncio.sleep(1.5)
            print('  wav playing=', await tab.js('__tsovState().playing'),
                  'audio=', await tab.js('__tsovMeterDebug().audio'))
            await select('e4s3-demo')
            await asyncio.sleep(0.4)
            print('  after switch: playing=', await tab.js('__tsovState().playing'),
                  'audio=', await tab.js('__tsovMeterDebug().audio'))
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:
            pass


asyncio.run(main())
