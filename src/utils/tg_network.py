"""Resilient transport for Telegram Bot API calls.

api.telegram.org occasionally drops attempts to open a *new* TCP connection
(a few per hundred), while already-open connections stay healthy. With the
library defaults (connect timeout 15-20 s, a fresh session per worker thread
every 10 minutes) such a drop meant the bot "went silent" for 20-30 seconds
or lost a reply.

This module:
  * reuses keep-alive connections from one shared pool and keeps one of them
    warm, so most calls never need a new connection;
  * fails a connect attempt after CONNECT_TIMEOUT seconds and retries it at
    once (always safe: nothing has reached Telegram yet);
  * retries read errors only for read-only methods such as getUpdates, so a
    message is never sent twice.
"""
import logging
import threading

import requests
from requests.adapters import HTTPAdapter
from telebot import apihelper
from urllib3.util.retry import Retry

logger = logging.getLogger('NetronicBot')

CONNECT_TIMEOUT = 3
CONNECT_RETRIES = 5
KEEPALIVE_INTERVAL = 20
POOL_SIZE = 10

# Methods without side effects: repeating them after a read error is harmless.
READ_ONLY_METHODS = {
    'getUpdates', 'getMe', 'getChat', 'getChatMember', 'getChatAdministrators',
    'getChatMemberCount', 'getFile', 'getUserProfilePhotos', 'getMyCommands',
}


def _make_session(read_retries):
    retry = Retry(
        total=None,
        connect=CONNECT_RETRIES,
        read=read_retries,
        status=0,
        other=0,
        backoff_factor=0.3,
        backoff_max=2,
        allowed_methods=None,  # connect retries are safe for POST too
        raise_on_status=False,
        respect_retry_after_header=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=1, pool_maxsize=POOL_SIZE)
    session = requests.Session()
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    return session


_send_session = _make_session(read_retries=0)
_read_session = _make_session(read_retries=2)


def _request_sender(method, url, params=None, files=None, timeout=None, proxies=None):
    connect_timeout, read_timeout = timeout if isinstance(timeout, tuple) else (timeout, timeout)
    connect_timeout = min(connect_timeout or CONNECT_TIMEOUT, CONNECT_TIMEOUT)
    api_method = url.rsplit('/', 1)[-1]
    session = _read_session if api_method in READ_ONLY_METHODS else _send_session
    return session.request(method, url, params=params, files=files,
                           timeout=(connect_timeout, read_timeout), proxies=proxies)


def _keepalive_loop(token, stop_event):
    url = f'https://api.telegram.org/bot{token}/getMe'
    while not stop_event.wait(KEEPALIVE_INTERVAL):
        try:
            _send_session.get(url, timeout=(CONNECT_TIMEOUT, 10))
        except requests.exceptions.RequestException as e:
            logger.warning(f'Telegram keep-alive failed: {type(e).__name__}')
        except Exception:  # never let the keep-alive thread die
            logger.exception('Telegram keep-alive error')


_stop_keepalive = threading.Event()


def install(bot):
    """Route all Bot API calls of `bot` through the resilient transport."""
    if apihelper.API_URL:
        logger.warning('Custom API_URL is set; keep-alive thread targets api.telegram.org only')
    apihelper.CUSTOM_REQUEST_SENDER = _request_sender
    threading.Thread(target=_keepalive_loop, args=(bot.token, _stop_keepalive),
                     name='tg-keepalive', daemon=True).start()
