"""Replay the reviewed, declarative screenshot plan in an isolated browser."""

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import json
import math
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


RepairMode = Literal['focus', 'wide', 'tall']
REPAIR_MODES = ('focus', 'wide', 'tall')
VIEWPORTS = {'default': (1366, 900), 'focus': (1366, 900), 'wide': (1600, 1050), 'tall': (1366, 1200)}
MAX_CAPTURE_ATTEMPTS = 3


def highlight_box(bounds, viewport):
    """Return a viewport-clamped highlight box with 10% padding around a DOM box."""
    if not bounds or bounds['width'] <= 0 or bounds['height'] <= 0:
        return None
    padding_x = min(12, bounds['width'] * 0.1)
    padding_y = min(12, bounds['height'] * 0.1)
    left = max(0, math.floor(bounds['x'] - padding_x))
    top = max(0, math.floor(bounds['y'] - padding_y))
    right = min(viewport['width'], math.ceil(bounds['x'] + bounds['width'] + padding_x))
    bottom = min(viewport['height'], math.ceil(bounds['y'] + bounds['height'] + padding_y))
    if right <= left or bottom <= top:
        return None
    return {'x': left, 'y': top, 'width': right - left, 'height': bottom - top}


def render_screenshot(source, box=None):
    with Image.open(BytesIO(source)) as image:
        if box:
            left, top = box['x'], box['y']
            right = left + box['width'] - 1
            bottom = top + box['height'] - 1
            ImageDraw.Draw(image).rectangle((left, top, right, bottom), outline='#ff0000', width=3)
        output = BytesIO()
        image.convert('RGB').save(output, format='JPEG', quality=88, subsampling=0)
        return output.getvalue()


class ManualError(Exception):
    pass


class ShotFailure(ManualError):
    pass


class UnreachableShot(ShotFailure):
    pass


class SiteLogin(BaseModel):
    model_config = ConfigDict(extra='forbid')
    username: SecretStr = Field(min_length=1, max_length=256)
    password: SecretStr = Field(min_length=1, max_length=1024)


class Click(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str = Field(min_length=1, max_length=120)
    role: str = Field(pattern=r'^(button|link|tab|menuitem|treeitem)$')

    @field_validator('label')
    @classmethod
    def read_only_label(cls, label):
        label = label.strip()
        if not label or re.search(r'删除|移除|提交|保存|注销|退出|导入|上传|发送|支付|确认|登录|授权|通过|退回|发布|delete|remove|submit|save|sign.?in|log.?in|sign.?out|upload|approve|purchase|confirm', label, re.I):
            raise ValueError('only navigation and read-only UI actions are permitted')
        return label


class Shot(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,47}$')
    pageId: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,47}$')
    operationId: str | None = Field(default=None, pattern=r'^[a-z0-9][a-z0-9_-]{0,47}$')
    title: str = Field(min_length=1, max_length=120)
    steps: list[Click] = Field(max_length=16)
    visibleText: str = Field(min_length=1, max_length=160)
    focusRole: Literal['button', 'link', 'tab', 'menuitem', 'treeitem', 'region', 'tabpanel'] | None = None
    focusLabel: str | None = Field(default=None, min_length=1, max_length=120)


def capture_origin(value):
    try:
        url = urlsplit(value)
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port
                or url.netloc != f'127.0.0.1:{url.port}' or url.username or url.password
                or '\\' in value or any(c.isspace() for c in value)):
            raise ValueError()
        return f'http://127.0.0.1:{url.port}'
    except ValueError:
        raise ManualError('截图入口须使用 http://127.0.0.1:端口 的本机测试地址。') from None


def browser_session():
    from playwright.async_api import async_playwright
    return async_playwright()


async def launch(playwright):
    from playwright.async_api import Error

    browser_path = os.getenv('MANUAL_CHROMIUM_PATH', '')
    executable = {'executable_path': browser_path} if browser_path else {'channel': 'chrome'}
    try:
        browser = await playwright.chromium.launch(
            **executable, headless=True, timeout=12000,
            chromium_sandbox=True, args=['--no-proxy-server'],
        )
    except Exception:
        raise ManualError('无法启动 Google Chrome。请安装 Chrome，或将 MANUAL_CHROMIUM_PATH 指向 Chrome 可执行文件。') from None
    is_chrome = False
    try:
        page = await browser.new_page()
        try:
            await page.goto('chrome://version/', timeout=5000)
            is_chrome = await page.evaluate(
                "navigator.userAgentData?.brands.some(item => item.brand === 'Google Chrome')"
            )
        finally:
            await page.close()
    except Error:
        is_chrome = False
    finally:
        if not is_chrome:
            await browser.close()
    if not is_chrome:
        raise ManualError('截图必须使用 Google Chrome，请检查 MANUAL_CHROMIUM_PATH。')
    return browser


def readonly_routes(origin):
    login_page = None
    login_password = None
    login_post_sent = False

    @asynccontextmanager
    async def submit_login(page, password):
        nonlocal login_page, login_password, login_post_sent
        login_page, login_password, login_post_sent = page, password, False
        try:
            yield
        finally:
            login_page, login_password = None, None

    async def restrict(route):
        nonlocal login_post_sent
        req = route.request
        try:
            same_origin = capture_origin(req.url) == origin
        except ManualError:
            same_origin = False
        if not same_origin or req.resource_type in {'websocket', 'eventsource'}:
            await route.abort()
            return

        if login_page is not None and any(value == login_password
                for _, value in parse_qsl(urlsplit(req.url).query)):
            await route.abort()
            return
        if req.method not in {'GET', 'HEAD'}:
            if (req.method != 'POST' or login_page is None or login_post_sent
                    or req.frame != login_page.main_frame):
                await route.abort()
                return
            login_post_sent = True

        try:
            # Each redirect passes through the same route checks.
            response = await route.fetch(max_redirects=0, timeout=12000)
            try:
                await route.fulfill(response=response)
            finally:
                await response.dispose()
        except Exception:
            await route.abort()

    async def block_socket(socket):
        await socket.close()

    return restrict, block_socket, submit_login


LOGIN_PATH = re.compile(r'(?:^|/|#)(?:login|log-in|signin|sign-in|sso)(?:[/?#]|$)', re.I)
LOGIN_BUTTON = re.compile(r'^\s*(?:登\s*[录陆入]|sign\s*in|log\s*in|login)\s*$', re.I)
PASSWORD_INPUT = 'input[type=password]:visible'
LOGIN_REQUIRED = '测试站点需要登录，请输入测试站点账号和密码，再点击「测试站点」。'
LOGIN_FAILED = '测试站点登录未成功，请核对账号密码及登录页面。'


def login_path(url):
    parts = urlsplit(url)
    return bool(LOGIN_PATH.search(parts.path + '#' + parts.fragment))


async def fill_login(page, passwords, login, submit_login):
    from playwright.async_api import Error

    try:
        if await passwords.count() != 1:
            raise ManualError('无法唯一定位测试站点的密码输入框。')
        password = passwords.first
        forms = page.locator('form').filter(has=password)
        scope = forms.last if await forms.count() else page
        text_inputs = scope.locator('input:is(:not([type]), [type=text], [type=email], [type=tel]):visible:enabled')
        username = text_inputs.and_(scope.locator(
            '[autocomplete=username], [autocomplete=email], [name=username i], [name=account i], [name=email i]'
        ))
        if not await username.count():
            username = text_inputs
        if await username.count() != 1:
            raise ManualError('无法唯一定位测试站点的账号输入框。')
        submit = scope.get_by_role('button', name=LOGIN_BUTTON).filter(visible=True)
        if not await submit.count():
            submit = scope.locator(':is(button[type=submit], input[type=submit]):visible')
        if await submit.count() > 1:
            raise ManualError('无法唯一定位测试站点的登录按钮。')

        secret = login.password.get_secret_value()
        await username.fill(login.username.get_secret_value(), timeout=4500)
        await password.fill(secret, timeout=4500)
        async with submit_login(page, secret):
            if await submit.count():
                await submit.click(timeout=4500)
            else:
                await password.press('Enter', timeout=4500)
            await passwords.first.wait_for(state='hidden', timeout=8000)
            if login_path(page.url):
                await page.wait_for_url(lambda url: not login_path(url), timeout=4000)
            await page.wait_for_load_state('domcontentloaded', timeout=8000)
        if await passwords.count() or login_path(page.url):
            raise ManualError(LOGIN_FAILED)
    except Error:
        raise ManualError(LOGIN_FAILED) from None


async def open_entry(browser, url, login):
    from playwright.async_api import Error, TimeoutError

    origin = capture_origin(url)
    restrict, block_socket, submit_login = readonly_routes(origin)
    context = await browser.new_context(accept_downloads=False, service_workers='block')
    try:
        await context.route('**/*', restrict)
        await context.route_web_socket('**/*', block_socket)
        page = await context.new_page()
        try:
            response = await page.goto(url, wait_until='load', timeout=16000)
        except Error:
            raise ManualError('Chrome 无法打开测试站点，请检查站点是否运行及入口地址。') from None
        if capture_origin(page.url) != origin:
            raise ManualError('测试站点登录必须在已保存的入口所在站点完成。')
        passwords = page.locator(PASSWORD_INPUT)
        if login_path(page.url) or (login and response and response.ok):
            try:
                await passwords.first.wait_for(state='visible', timeout=4000)
            except TimeoutError:
                pass
        if await passwords.count():
            if login is None:
                raise ManualError(LOGIN_REQUIRED)
            await fill_login(page, passwords, login, submit_login)
            if capture_origin(page.url) != origin:
                raise ManualError(LOGIN_FAILED)
            return page.url, await context.storage_state(indexed_db=True), await page.evaluate(
                '() => Object.entries(sessionStorage)'
            )
        if login_path(page.url) or (response and response.status == 401):
            raise ManualError(LOGIN_REQUIRED if login is None else '未找到可自动填写的测试站点登录表单。')
        if not response or not response.ok:
            raise ManualError('测试站点未返回可访问页面，请检查入口地址和站点状态。')
        return url, None, None
    finally:
        await context.close()


async def preflight(url: str, login: SiteLogin | None = None):
    try:
        async with browser_session() as playwright:
            browser = await launch(playwright)
            try:
                cdp = await browser.new_browser_cdp_session()
                version = await cdp.send('Browser.getVersion')
                await open_entry(browser, url, login)
                return str(version['product'])
            finally:
                await browser.close()
    except ManualError:
        raise
    except Exception:
        raise ManualError('未能验证 Google Chrome 的开发者工具连接。') from None


async def parallel_map(items, limit, work):
    pending = iter(enumerate(items))
    results = [None] * len(items)

    async def worker():
        for index, item in pending:
            results[index] = await work(item)

    tasks = [asyncio.create_task(worker()) for _ in range(min(limit, len(items)))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return results


class WindowPool:
    def __init__(self):
        self.active = 0
        self.condition = asyncio.Condition()

    @asynccontextmanager
    async def slot(self, limit):
        async with self.condition:
            await self.condition.wait_for(lambda: self.active < limit())
            self.active += 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()


async def capture(url: str, shots: list[Shot], folder: Path, images, report, review, skip, replan, pool, limit, login=None):
    from playwright.async_api import Error, TimeoutError

    origin = capture_origin(url)

    restrict, block_socket, _ = readonly_routes(origin)
    pending = [shot for shot in shots if shot.id not in images]
    if not pending:
        return

    async def take_image(browser, shot, mode):
        width, height = VIEWPORTS[mode]
        context = await browser.new_context(viewport={'width': width, 'height': height},
                                            accept_downloads=False, service_workers='block', storage_state=state)
        try:
            if session:
                await context.add_init_script(script=f'''
                    if (location.origin === {json.dumps(origin)}) {{
                        for (const [key, value] of {json.dumps(session)}) {{
                            if (sessionStorage.getItem(key) === null) sessionStorage.setItem(key, value);
                        }}
                    }}
                ''')
            await context.route('**/*', restrict)
            await context.route_web_socket('**/*', block_socket)
            page = await context.new_page()
            page.set_default_timeout(4500)
            try:
                response = await page.goto(entry, wait_until='domcontentloaded', timeout=16000)
            except Error:
                if not browser.is_connected():
                    raise
                raise UnreachableShot('无法打开测试站点入口。') from None
            if not response or not response.ok:
                raise UnreachableShot('测试站点没有返回可用页面。')
            if login_path(page.url) or (state is not None and await page.locator(PASSWORD_INPUT).count()):
                raise UnreachableShot('测试站点的登录会话已失效，请重新测试站点后重试。')
            for click in shot.steps:
                locator = page.get_by_role(click.role, name=click.label, exact=True)
                try:
                    await locator.click(timeout=4500)
                except TimeoutError:
                    raise UnreachableShot(f'无法点击「{click.label}」。') from None
                except Error:
                    if await locator.count() > 1:
                        raise UnreachableShot(f'「{click.label}」匹配到多个控件。') from None
                    raise
            checkpoints = [text.strip() for text in re.split(r'[；;\n]+', shot.visibleText) if text.strip()]
            if not checkpoints or len(checkpoints) > 6:
                raise ShotFailure('截图验收文字不合法。')
            targets = [page.get_by_text(text, exact=True).filter(visible=True).first for text in checkpoints]
            for checkpoint, target in zip(checkpoints, targets):
                try:
                    await target.wait_for(state='visible')
                except TimeoutError:
                    raise UnreachableShot(f'页面未显示验收文字「{checkpoint}」。') from None
            try:
                focus_target = (page.get_by_role(shot.focusRole, name=shot.focusLabel, exact=True)
                                if shot.focusRole and shot.focusLabel else targets[0])
                if await focus_target.count() != 1:
                    raise UnreachableShot('截图目标控件未能唯一定位。')
                if not await focus_target.is_visible():
                    raise UnreachableShot('截图目标控件当前不可见。')
                if mode == 'focus':
                    await focus_target.evaluate("(element) => element.scrollIntoView({block: 'center', inline: 'nearest'})")
                else:
                    await focus_target.scroll_into_view_if_needed()
                box = None
                if shot.focusRole and shot.focusLabel:
                    bounds = await focus_target.bounding_box()
                    box = highlight_box(bounds, {'width': width, 'height': height})
                    if not box:
                        raise ShotFailure('无法确定目标控件的标注区域。')
                source = await page.screenshot(type='png', scale='css', animations='disabled', timeout=6000)
                return render_screenshot(source, box)
            except TimeoutError:
                raise ShotFailure('浏览器未在规定时间内完成取景和截图。') from None
            except Error:
                if not browser.is_connected():
                    raise
                raise ShotFailure('浏览器无法为当前页面生成截图。') from None
        finally:
            await context.close()

    async def verified_image(browser, shot):
        mode = 'default'
        used_modes = set()
        for attempt in range(1, MAX_CAPTURE_ATTEMPTS + 1):
            used_modes.add(mode)
            try:
                image = await take_image(browser, shot, mode)
                approved, reason, repair = await review(shot, image, attempt, mode)
                if approved:
                    return image
                failure = ShotFailure(f'截图复核仍未通过。{reason}')
                mode = repair if repair not in used_modes else next(
                    (option for option in REPAIR_MODES if option not in used_modes), 'default')
            except ShotFailure as exc:
                failure = exc
            except Error:
                failure = ShotFailure('浏览器执行导航脚本失败。')
            if attempt == MAX_CAPTURE_ATTEMPTS:
                raise failure
            await replan(shot, str(failure), attempt)

    total = sum(path.stat().st_size for path in images.values())
    async with browser_session() as playwright:
        browser = await launch(playwright)

        async def run_shot(shot):
            nonlocal total
            async with pool.slot(limit):
                try:
                    image = await verified_image(browser, shot)
                except ShotFailure as exc:
                    await skip(shot, exc)
                    return
                total += len(image)
                if total > 38_000_000:
                    raise ManualError('截图总体积过大，请拆分项目范围后重试。')
                path = folder / f'{shot.id}.jpg'
                path.write_bytes(image)
                images[shot.id] = path
                await report(shot.title, len(images), len(shots))

        try:
            async with pool.slot(limit):
                entry, state, session = await open_entry(browser, url, login)
            await parallel_map(pending, limit(), run_shot)
        finally:
            await browser.close()
