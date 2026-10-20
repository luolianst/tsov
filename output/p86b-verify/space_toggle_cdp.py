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

    async def click(self, selector, fx=0.5, fy=0.5):
        r = await self.js(f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return null;
          const b = el.getBoundingClientRect();
          return {{x: b.left + b.width*{fx}, y: b.top + b.height*{fy}}};
        }})()""")
        if not r:
            raise RuntimeError(f'missing {selector}')
        await self.call('Input.dispatchMouseEvent', type='mousePressed', x=r['x'], y=r['y'], button='left', clickCount=1)
        await self.call('Input.dispatchMouseEvent', type='mouseReleased', x=r['x'], y=r['y'], button='left', clickCount=1)

    async def key(self, key, code, vk):
        await self.call('Input.dispatchKeyEvent', type='keyDown', key=key, code=code,
                        windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)
        await self.call('Input.dispatchKeyEvent', type='keyUp', key=key, code=code,
                        windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)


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
    created = http('PUT', '/json/new?http://127.0.0.1:8790/%3Ft%3Dspace')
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
            print('project=', await tab.js('__tsovState().project'))

            # 播放轴定位到中段（点标尺 40% 处）
            await tab.click('#ruler', fx=0.40, fy=0.5)
            await asyncio.sleep(0.3)
            pos = await tab.js('__tsovState().playhead')
            print(f'1) 标尺定位到 {pos:.3f}s')

            # Space #1：播放
            await tab.key(' ', 'Space', 32)
            t0 = time.perf_counter()
            for _ in range(120):
                if await tab.js('__tsovState().playing') == 'host':
                    break
                await asyncio.sleep(0.05)
            print(f'2) Space 起播: playing={await tab.js("__tsovState().playing")} '
                  f'({time.perf_counter()-t0:.2f}s) playhead={await tab.js("__tsovState().playhead"):.3f} '
                  f'sidecars={sidecars()}')
            await asyncio.sleep(1.2)
            mid = await tab.js('__tsovState().playhead')
            print(f'   播放中 playhead={mid:.3f}')

            # Space #2：停止 + 回到起始点
            await tab.key(' ', 'Space', 32)
            await asyncio.sleep(0.8)
            back = await tab.js('__tsovState().playhead')
            print(f'3) Space 停止: playing={await tab.js("__tsovState().playing")} playhead={back:.3f} '
                  f'(期望≈{pos:.3f}, 差 {abs(back-pos)*1000:.0f}ms)')

            # 焦点在按钮上时 Space 也要生效（点宿主 → Space 停止并回起始点）
            await tab.click('#btn-play-host')
            await asyncio.sleep(1.0)
            playing = await tab.js('__tsovState().playing')
            await tab.key(' ', 'Space', 32)
            await asyncio.sleep(0.8)
            print(f'4) 按钮焦点下 Space: 起播={playing} → 停止后 playing={await tab.js("__tsovState().playing")} '
                  f'playhead={await tab.js("__tsovState().playhead"):.3f} (期望≈{pos:.3f})')
    finally:
        try:
            http('GET', f'/json/close/{tab_id}')
        except Exception:
            pass


asyncio.run(main())
