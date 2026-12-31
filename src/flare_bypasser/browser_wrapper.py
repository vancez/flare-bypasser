import os
import sys
import typing
import asyncio
import uuid
import shutil
import logging
import time
import urllib.parse

import cv2

import zendriver_flare_bypasser as zendriver

XVFB_DISPLAY = None
logger = logging.getLogger(__name__)


"""
Trivial wrapper for browser (driver).
Allow to localize driver operations implementation and requirements,
and simplify migration to other driver.
In zendriver(nodriver) we use _reliable_call_driver for calls as workaround for problem:
sometimes, chrome don't reply on CDP call and zendriver hangs on reply waiting.
"""


class BrowserWrapper(object):
  _zendriver_driver: zendriver.Browser = None
  _stopped_process: asyncio.subprocess.Process = None
  _page: zendriver.Tab = None
  _debug_execution_time: bool
  _enable_lost_cdp_workaround: bool
  _select_call_timeout: float = 2  # < 2 seconds

  class FakePosition(object):
    center = None

    def __init__(self, center):
      self.center = tuple(float(x) for x in center)
      # < zendriver expect here only json serializable types

  class FakeNode(object):
    attributes = None
    # Attributes for working __repr__:
    node_name = ''
    child_node_count = None
    node_type = 0

  class FakeElement(zendriver.Element):
    _position = None

    def __init__(self, page: zendriver.Tab, center_coords):
      super(BrowserWrapper.FakeElement, self).__init__(
        BrowserWrapper.FakeNode(),  # zendriver.cdp.dom.Node
        page  # zendriver.Tab
      )
      self._position = BrowserWrapper.FakePosition(center_coords)

    def _make_attrs(self):  # override for exclude exception on __init__
      pass

    # overrides for call only cdp click send in zendriver.Element.mouse_click
    async def get_position(self):
      return self._position

    async def flash(self, duration: typing.Union[float, int] = 0.5):
      pass

  def __init__(
    self, zendriver_driver: zendriver.Browser, user_data_dir: str = None,
    debug_execution_time: bool = True,
    enable_lost_cdp_workaround: bool = True
  ):
    self._zendriver_driver = zendriver_driver
    self._user_data_dir = user_data_dir
    self._debug_execution_time = debug_execution_time
    self._enable_lost_cdp_workaround = enable_lost_cdp_workaround

  def __del__(self):
    if self._user_data_dir:
      shutil.rmtree(self._user_data_dir, ignore_errors=True)

  @staticmethod
  def start_xvfb_display():
    if sys.platform != 'win32':
      global XVFB_DISPLAY
      if XVFB_DISPLAY is None:
        from xvfbwrapper import Xvfb
        XVFB_DISPLAY = Xvfb()
        XVFB_DISPLAY.start()

  @staticmethod
  async def create(proxy: bool = None, disable_gpu: bool = False, headless: bool = False):
    user_data_dir = os.path.join("/tmp", str(uuid.uuid4()))  # < Each created chrome should be isolated.
    BrowserWrapper.start_xvfb_display()
    browser_args = [
      "--disable-features=PrivacySandboxSettings4",
    ]
    if proxy:
      browser_args.append("--proxy-server=" + proxy)
    if disable_gpu:
      browser_args += [
        "--disable-gpu",
        # "--disable-software-rasterizer",
      ]
    if sys.platform == 'win32' or headless:
      browser_args += ["--headless"]

    browser_args += ["--user-data-dir=" + user_data_dir]
    # Disable certificates checking
    # browser_args += ["--ignore-certificate-errors", "--ignore-urlfetcher-cert-requests"]
    try:
      config = zendriver.Config(
        sandbox=False,
        browser_args=browser_args
      )
      zendriver_driver = await zendriver.Browser.create(config)
      return BrowserWrapper(zendriver_driver, user_data_dir = user_data_dir)
    except BaseException:
      shutil.rmtree(user_data_dir, ignore_errors=True)
      raise

  # Get original driver page impl - can be used only in user command specific implementations
  def get_driver(self) -> zendriver.Tab:
    return self._page

  async def get_outputs(self):
    try:
      if self._zendriver_driver:  # < driver isn't stopped
        stdout_bytes, stderr_bytes = await self._zendriver_driver.communicate()
      elif self._stopped_process:  # < driver stopped, read output of stopped process
        stdout_bytes, stderr_bytes = await self._stopped_process.communicate()
      else:
        return None
      return [stdout_bytes, stderr_bytes]
    except Exception:
      return None

  async def current_url(self):
    return self._page.url

  async def close(self):
    self._page = None
    if self._zendriver_driver:
      self._stopped_process = await self._zendriver_driver.stop()
      self._zendriver_driver = None
    if self._user_data_dir:
      shutil.rmtree(self._user_data_dir, ignore_errors=True)
      self._user_data_dir = None

  # return (title, loaded flag)
  async def title(self) -> typing.Tuple[str, bool]:
    # Fast title lookup.
    # zendriver.Tab.select fetches the whole DOM tree (DOM.getDocument(depth=-1,
    # pierce=True)) to create Element objects: on big pages whole tree
    # serialization is slow, it can exceed the select timeout and then a fully
    # loaded page looks like an unloaded one ("Page isn't loaded" in bypasser).
    # Title always lives in <head> of the main document, so query it by cheap
    # CDP calls: document -> querySelector('title') -> text child.
    async def get_title_text():
      doc = await self._page.send(zendriver.cdp.dom.get_document(depth=1))
      title_node_id = await self._page.send(
        zendriver.cdp.dom.query_selector(doc.node_id, 'title'))
      if not title_node_id:  # < no title element
        return None
      title_node = await self._page.send(
        zendriver.cdp.dom.describe_node(node_id=title_node_id, depth=1))
      return ''.join(
        child.node_value for child in (title_node.children or [])
        if child.node_type == 3  # < text node
      )

    try:
      res = await asyncio.wait_for(
        self._reliable_call_driver(
          get_title_text,
          call_name='title:query'
        ),
        self._select_call_timeout  # < title can hangs on page loading (no CDP response), repeat title call in bypasser
      )
      return (res, True)
    except zendriver.core.connection.ProtocolException as e:
      if "could not find node with given id" in str(e).lower():
        # DOM tree changed in runtime
        return (None, True)
      if "dom agent hasn't been enabled" in str(e).lower():
        # Ignore "DOM agent isn't enabled" on DOM.disable
        return (None, True)
      raise e from e
    except asyncio.TimeoutError as e:
      if "time ran out while waiting for " in str(e).lower():
        # < zendriver timeout on element waiting
        return (None, True)
      # external timeout: page isn't loaded
      return (None, False)

  async def select_count(self, css_selector):
    try:
      return len(
        await asyncio.wait_for(
          self._reliable_call_driver(
            zendriver.Tab.select_all,  # < self._page.select_all(css_selector, timeout=0)
            self._page,
            css_selector,
            timeout=0,
            call_name="select_count(" + str(css_selector) + "):select_all"
          ),
          self._select_call_timeout  # < select can hangs on page loading (no CDP response), repeat select call in bypasser
        )
      )
      # < Select without waiting.
    except zendriver.core.connection.ProtocolException as e:
      if "could not find node with given id" in str(e).lower():
        # DOM tree changed in runtime
        return 0
      if "dom agent hasn't been enabled" in str(e).lower():
        # Ignore "DOM agent isn't enabled" on DOM.disable
        return 0
      raise e from e
    except asyncio.TimeoutError:
      return 0

  # Shadow DOM aware iframe search.
  # Tab.select_all/query_selector_all use DOM.querySelectorAll(document_node_id, selector):
  # it doesn't traverse shadow roots, and node ids can become stale
  # ("Could not find node with given id") when DOM changes in runtime.
  # Here we request the whole tree once (pierce=True includes shadow roots,
  # both open and closed) and walk it in python: no node id round-trips.
  async def get_iframes(self, url_substrs: typing.List[str] = None) -> typing.List[dict]:
    root = await self._reliable_call_driver(
      # < fresh cdp command per fork (generator can be consumed only once)
      lambda: self._page.send(zendriver.cdp.dom.get_document(depth=-1, pierce=True)),
      timeout_step=5,  # < whole tree serialization is slow, don't fork too early
      call_name='get_iframes:get_document'
    )
    res = []
    stack = [(root, None)]  # < (node, shadow root type of enclosing shadow root)
    while stack:
      node, shadow_root_type = stack.pop()
      if node.node_name == 'IFRAME':
        attrs = node.attributes or []
        attr_dict = dict(zip(attrs[0::2], attrs[1::2]))
        src = attr_dict.get('src', '')
        if url_substrs is None or any(s.lower() in src.lower() for s in url_substrs):
          res.append({
            'src': src,
            'frame_id': str(node.frame_id) if node.frame_id else None,
            'backend_node_id': int(node.backend_node_id) if node.backend_node_id else None,
            'in_shadow_root': shadow_root_type is not None,
            'shadow_root_type': shadow_root_type.value if shadow_root_type else None,
          })
      for child in (node.children or []):
        stack.append((child, shadow_root_type))
      if node.content_document is not None:  # < same-origin iframe content
        stack.append((node.content_document, shadow_root_type))
      for shadow_root in (node.shadow_roots or []):
        stack.append((shadow_root, shadow_root.shadow_root_type or shadow_root_type))
    return res

  # Presence check by frame tree: it's filled for all frames regardless of
  # shadow DOM nesting (including closed shadow roots) and doesn't use node ids.
  async def has_frame_url(self, url_substrs: typing.List[str]) -> bool:
    frame_tree = await self._reliable_call_driver(
      lambda: self._page.send(zendriver.cdp.page.get_frame_tree()),
      call_name='has_frame_url:get_frame_tree'
    )

    def walk(tree) -> bool:
      url = (tree.frame.url or '').lower()
      if any(s.lower() in url for s in url_substrs):
        return True
      return any(walk(child) for child in (tree.child_frames or []))

    return walk(frame_tree)

  async def get(self, url):
    # we work only with one page - close all tabs (excluding first - this close browser)
    for tab_i, tab in enumerate(self._zendriver_driver.tabs):
      if tab_i > 0:
        await tab.close()
    self._page = await self._reliable_call_driver(
      zendriver.Browser.get,
      self._zendriver_driver,  # < self._zendriver_driver.get(url)
      url,
      call_name=("get(" + url + ")"),
      timeout_step=5
    )

  async def click_coords(self, coords):
    # Specific workaround for zendriver
    # click by coordinates without no driver patching.
    fake_node = BrowserWrapper.FakeElement(self._page, coords)
    await self._reliable_call_driver(
      BrowserWrapper.FakeElement.mouse_click,  # < fake_node.mouse_click()
      fake_node,
      call_name='click_coords:mouse_click'
    )

  async def get_user_agent(self):
    return await self._reliable_call_driver(
      zendriver.Tab.evaluate,  # < self._page.evaluate("window.navigator.userAgent")
      self._page,
      "navigator.userAgent",
      call_name='get_user_agent:evaluate'
    )

  async def get_dom(self):
    for i in range(3):
      try:
        res_dom = await self._reliable_call_driver(
          zendriver.Tab.get_content,  # < self._page.get_content()
          self._page,
          call_name='get DOM'
        )
      except zendriver.core.connection.ProtocolException as e:
        if "could not find node with given id" in str(e).lower() and i != 2:
          # DOM tree changed in runtime, repeat with fresh document
          continue
        raise e from e
      return (res_dom if res_dom is not None else "")  # zendriver return None sometimes (on error)

  async def get_screenshot(self):  # Return screenshot as cv2 image (numpy array)
    tmp_file_path = None
    try:
      while True:
        try:
          tmp_file_path = os.path.join("/tmp", str(uuid.uuid4()) + ".jpg")
          await self._reliable_call_driver(
            zendriver.Tab.save_screenshot,  # < self._page.save_screenshot(tmp_file_path)
            self._page,
            tmp_file_path,
            call_name='get_screenshot:save_screenshot'
          )
          return cv2.imread(tmp_file_path)
        except zendriver.core.connection.ProtocolException as e:
          if "not finished loading yet" not in str(e):
            raise e from e
        await asyncio.sleep(1)
    finally:
      if tmp_file_path is not None and os.path.exists(tmp_file_path):
        os.remove(tmp_file_path)

  async def save_screenshot(self, image_path):
    while True:
      try:
        await self._reliable_call_driver(
          zendriver.Tab.save_screenshot,  # < self._page.save_screenshot(image_path)
          self._page,
          image_path,
          call_name='save_screenshot:save_screenshot'
        )
        return
      except zendriver.core.connection.ProtocolException as e:
        if "not finished loading yet" not in str(e):
          raise
      await asyncio.sleep(1)

  async def set_cookies(self, cookies: list[dict]):
    # convert {"name": "...", "value": "...", ...} to array of http.cookiejar.Cookie
    set_cookies = []
    for c in cookies:
      add_cookie = zendriver.CookieParam(
        name=c.get('name', None),
        value=c.get('value', None),
        source_port=c.get('port', 443),
        domain=c.get('domain', None),
        path=c.get('path', None),
        secure=c.get('secure', False),
        expires=(float(c['expires']) if 'expires' in c and c['expires'] is not None else None),  #< push only float to zendriver.
        same_site=c.get('same_site', None)
      )
      set_cookies.append(add_cookie)
    await self._reliable_call_driver(
      getattr(self._zendriver_driver.cookies.__class__, 'set_all'),
      # < self._zendriver_driver.cookies.set_all(set_cookies)
      self._zendriver_driver.cookies,
      set_cookies,
      call_name='set_cookies:set_all'
    )

  # Storage.getCookies is sent as raw CDP command: zendriver cdp Cookie parser
  # requires 'sameParty' field that is absent in new Chrome versions (it raises
  # KeyError inside the connection listener - the listener stops and all next
  # CDP calls hang). Raw result is parsed by wrapper code.
  @staticmethod
  def _storage_get_cookies_cdp():
    result = yield {
      'method': 'Storage.getCookies',
      'params': {},
    }
    return result

  async def _get_cookies_raw(self) -> typing.List[dict]:
    result = await self._reliable_call_driver(
      lambda: self._page.send(BrowserWrapper._storage_get_cookies_cdp()),
      call_name='get_cookies:raw'
    )
    return ((result or {}).get('cookies') or [])

  async def has_cookies(self, names: typing.List[str]) -> bool:
    # Check that all passed cookies are present (for example: ["cf_clearance"]).
    cookies = await self._get_cookies_raw()
    present_names = set(cookie.get('name') for cookie in cookies)
    return all(name in present_names for name in names)

  async def get_cookies(self) -> list[dict]:
    # return list of dict have format: {"name": "...", "value": "..."}
    res = []
    for cookie in await self._get_cookies_raw():
      res.append({
        "name": cookie.get('name'),
        "value": cookie.get('value'),
        "port": cookie.get('port'),
        "domain": cookie.get('domain'),
        "path": cookie.get('path'),
        "secure": cookie.get('secure')
      })
    return res

  # localStorage is scoped by security origin: <scheme>://<host>(:<port>)
  # with default ports omitted (same format chrome uses in DOMStorage.StorageId).
  @staticmethod
  def _origin_from_url(url: str) -> typing.Optional[str]:
    try:
      parsed = urllib.parse.urlsplit(url or '')
      port = parsed.port
    except Exception:
      return None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
      return None  # < about:blank, data:, chrome-error, ...
    default_port = 80 if parsed.scheme == 'http' else 443
    if port is None or port == default_port:
      return parsed.scheme + '://' + parsed.hostname
    return parsed.scheme + '://' + parsed.hostname + ':' + str(port)

  # Raw CDP commands for DOMStorage (no page js execution: js can be blocked
  # on some pages after solve, and localStorage must not depend on page state).
  @staticmethod
  def _dom_storage_get_items_cdp(origin: str):
    result = yield {
      'method': 'DOMStorage.getDOMStorageItems',
      'params': {
        'storageId': {'securityOrigin': origin, 'isLocalStorage': True},
      },
    }
    return result

  @staticmethod
  def _dom_storage_set_item_cdp(origin: str, key: str, value: str):
    result = yield {
      'method': 'DOMStorage.setDOMStorageItem',
      'params': {
        'storageId': {'securityOrigin': origin, 'isLocalStorage': True},
        'key': key,
        'value': value,
      },
    }
    return result

  async def _current_origin(self) -> typing.Optional[str]:
    # Page.url from target info can be empty/stale, ask frame tree instead:
    # page cdp domain, no js execution and no node ids.
    frame_tree = await self._reliable_call_driver(
      lambda: self._page.send(zendriver.cdp.page.get_frame_tree()),
      call_name='current_origin:get_frame_tree'
    )
    frame_url = frame_tree.frame.url if frame_tree is not None and frame_tree.frame else ''
    return BrowserWrapper._origin_from_url(frame_url)

  async def get_local_storage(self) -> typing.Dict[str, str]:
    # return localStorage items of the current page origin as {key: value}
    try:
      origin = await self._current_origin()
    except zendriver.core.connection.ProtocolException as e:
      logger.debug("get_local_storage origin: " + str(e))
      return {}
    if origin is None:
      return {}
    try:
      result = await self._reliable_call_driver(
        # < fresh cdp command per fork (generator can be consumed only once)
        lambda: self._page.send(
          BrowserWrapper._dom_storage_get_items_cdp(origin)),
        call_name='get_local_storage:getDOMStorageItems'
      )
    except zendriver.core.connection.ProtocolException as e:
      # Storage isn't available for origin (for example: page isn't loaded yet)
      logger.debug("get_local_storage: " + str(e))
      return {}
    return {
      entry[0]: entry[1] for entry in ((result or {}).get('entries') or [])
    }

  async def set_local_storage(self, items: typing.Dict[str, typing.Any]) -> bool:
    # Set localStorage items for the current page origin.
    # Page of the target origin should be opened already (localStorage is origin
    # scoped), open it again after set for make items visible to site js.
    # Return False if storage can't be used for the current page (about:blank, ...).
    origin = await self._current_origin()
    if origin is None:
      return False

    async def set_all():
      for key, value in items.items():
        await self._page.send(
          BrowserWrapper._dom_storage_set_item_cdp(origin, str(key), str(value)))

    await self._reliable_call_driver(
      set_all, call_name='set_local_storage:setDOMStorageItem')
    return True

  # Wrap call that allow to repeat driver call after timeout_step
  # Used as workaround for case when chrome don't response on CDP request
  # Can be disabled by enable_lost_cdp_workaround flag
  async def _reliable_call_driver(
    self, task_fun, *args, call_name = None, timeout_step = 1, **kwargs
  ):
    if self._debug_execution_time:
      start_time = time.time()
      logger.debug(
        "to call '" + (call_name if call_name else BrowserWrapper._parse_call(task_fun)) +
        "'"
      )
    finished = False
    try:
      if self._enable_lost_cdp_workaround:
        # for understand why we pass lambda to _deffered_call, see _deffered_call description
        res = await BrowserWrapper._wait_first([
          BrowserWrapper._call_zendriver_async(task_fun, *args, fork_i = 0, call_name = call_name, **kwargs),
          BrowserWrapper._deffered_call(
            lambda: BrowserWrapper._call_zendriver_async(task_fun, *args, fork_i = 1, call_name = call_name, **kwargs),
            timeout_step
          ),
          BrowserWrapper._deffered_call(
            lambda: BrowserWrapper._call_zendriver_async(task_fun, *args, fork_i = 2, call_name = call_name, **kwargs),
            2 * timeout_step
          )
        ])
      else:
        res = await task_fun(*args, **kwargs)
      finished = True
    finally:
      if self._debug_execution_time:
        logger.debug(
          "'" + (call_name if call_name else BrowserWrapper._parse_call(task_fun)) +
          "' " + ("finished" if finished else "exception") + ", execution time: " +
          "{:.3f}".format(time.time() - start_time) + " sec"
        )
    return res

  @staticmethod
  async def _call_zendriver_async(
    fun: typing.Callable[typing.Any, typing.Awaitable], *args, fork_i = 0, call_name = None,
    **kwargs
  ):
    try:
      logger.debug(
        "call '" + (call_name if call_name else BrowserWrapper._parse_call(fun)) +
        "': fork #" + str(fork_i) + " started"
      )
      max_tries = 5
      for i in range(max_tries):
        try:
          return await fun(*args, **kwargs)
        except TypeError as e:
          if "target must be set to" in str(e) and i != max_tries - 1:
            # handle exceptions like: TypeError: target must be set to a 'TargetInfo' but got 'NoneType
            # it can appears in zendriver.connection.update_target on all operations,
            # (as result of runtime DOM changes or on page loading)
            continue
          raise
    finally:
      logger.debug(
        "call '" + (call_name if call_name else BrowserWrapper._parse_call(fun)) +
        "': fork #" + str(fork_i) + " finished"
      )

  @staticmethod
  def _parse_call(task):
    res = str(task)
    if res.startswith("<") and res.endswith(">"):
      res = res[1:][:-1]
    if res.startswith("coroutine object "):
      res = res[17:]
    index = res.find(" at 0x")
    if index >= 1:
      res = res[:index]
    return res

  # task is function, that will return coro, this allow to
  # avoid "coroutine ... was never awaited" warning
  # (we create coro only before it await)
  @staticmethod
  async def _deffered_call(task: typing.Callable[typing.Any, typing.Awaitable], timeout: float):
    if timeout > 0:
      await asyncio.sleep(timeout)
    task_coro = task()
    return await task_coro

  @staticmethod
  async def _wait_first(tasks):
    task_features = [asyncio.ensure_future(t) for t in tasks]
    try:
      finished, _ = await asyncio.wait(
        task_features, return_when = asyncio.FIRST_COMPLETED
      )
      return await next(iter(finished))
    finally:
      # Cancel and wait ALL forks: on cancellation (asyncio.wait_for in title/select)
      # pending forks are not assigned to to_cancel_tasks and continue work in background:
      # duplicate Browser.get navigations and DOM.getDocument calls cause
      # "Could not find node with given id" and hangs on next calls.
      for t in task_features:
        if not t.done():
          t.cancel()
        try:  # Wait task after cancel for avoid "Task exception was never retrieved" and other ...
          await t
        except BaseException:
          pass
