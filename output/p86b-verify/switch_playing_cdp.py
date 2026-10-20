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

    async def rect(self, selector):
        return await self.js(f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return null;
          const r = el.getBoundingClientRect();
          return {{x: r.left + r.width/2, y: r.top + r.height/2}};
        }})()""")

    async def click(self, selector):
        r = await self.rect(selector)
        await self.call('Input.dispatchMouseEvent', type='mousePressed', x=r['x'], y=r['y'], button='left', clickCount=1)
        await self.call('Input.dispatchMouseEvent', type='mouseReleased', x=r['x'], y=r['y'], button='left', clickCount=1)

    async def key_space(self):
        await self.call('Input.dispatchKeyEvent', type='keyDown', key=' ', code='Space', windowsVirtualKeyCode=32, nativeVirtualKeyCode=32)
        await self.call('Input.dispatchKeyEvent', type='keyUp', key=' ', code='Space', windowsVirtualKeyCode=32, nativeVirtualKeyCode=32)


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
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dswitchplaying')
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
                  return opt.value;
                }})()""")
                for _ in range(100):
                    if await tab.js('__tsovState().project') == name:
                        break
                    await asyncio.sleep(0.1)

            print('== 1) 播 A（night-passage-texture）')
            await select('night-passage-texture')
            await tab.click('#btn-play-host')
            await asyncio.sleep(1.0)
            print('  playing=', await tab.js('__tsovState().playing'), 'sidecars=', sidecars())

            print('== 2) 直接切到 B（e4s3-demo），不停播')
            await select('e4s3-demo')
            await asyncio.sleep(1.0)
            print('  after switch: store.project=', await tab.js('__tsovState().project'),
                  'playing=', await tab.js('__tsovState().playing'),
                  'playhead=', await tab.js('__tsovState().playhead'))
            print('  sidecars=', sidecars())

            print('== 3) 按空格')
            tab.events.clear()
            await tab.key_space()
            await asyncio.sleep(1.5)
            posts = [(e['params']['request']['url'], e['params']['request'].get('postData'))
                     for e in tab.events
                     if e.get('method') == 'Network.requestWillBeSent'
                     and e['params']['request'].get('method') == 'POST'
                     and '/api/projects/' in e['params']['request'].get('url', '')]
            print('  posts=', posts)
            print('  playing=', await tab.js('__tsovState().playing'),
                  'store.project=', await tab.js('__tsovState().project'))
            print('  sidecars=', sidecars())

            print('== 4) 再按空格')
            tab.events.clear()
            await tab.key_space()
            await asyncio.sleep(1.5)
            posts = [(e['params']['request']['url'], e['params']['request'].get('postData'))
                     for e in tab.events
                     if e.get('method') == 'Network.requestWillBeSent'
                     and e['params']['request'].get('method') == 'POST'
                     and '/api/projects/' in e['params']['request'].get('url', '')]
            print('  posts=', posts)
            print('  playing=', await tab.js('__tsovState().playing'),
                  'store.project=', await tab.js('__tsovState().project'))
            print('  sidecars=', sidecars())
            try:
                await tab.click('#btn-stop')
            except Exception:
                pass
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:
            pass


asyncio.run(main())
