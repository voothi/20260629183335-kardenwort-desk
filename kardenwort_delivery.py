"""Explicit stage sinks and authenticated producer handoff."""
import ipaddress
import json
from contextvars import ContextVar
from contextlib import contextmanager
import urllib.request

from kardenwort_secrets import resolve_secret

_PRODUCER_INGRESS = ContextVar("producer_ingress", default=False)


def format_http_host(host: str) -> str:
    text = str(host or "").strip()
    if not text:
        return "127.0.0.1"
    if text.startswith("[") and text.endswith("]"):
        return text
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return text
    return f"[{text}]" if addr.version == 6 else text


@contextmanager
def controller_producer():
    token = _PRODUCER_INGRESS.set(True)
    try:
        yield
    finally:
        _PRODUCER_INGRESS.reset(token)


def delivery_sinks(config, diskless=False):
    if diskless:
        return ('controller',)
    if config is None:
        return ('desktop_file',)
    if config.getboolean('server', 'diskless_updates', fallback=False):
        return ('controller',)
    backend = config.get('storage', 'backend', fallback='sqlite')
    default = 'controller' if backend == 'sqlite' else 'desktop_file'
    mode = config.get('server', 'update_delivery', fallback=default)
    modes = {'controller': ('controller',), 'desktop_file': ('desktop_file',),
             'mixed': ('controller', 'desktop_file')}
    if mode not in modes:
        raise ValueError('Unknown update delivery mode')
    return modes[mode]


def normalize_loopback_connect_host(raw_host: str) -> str:
    host = str(raw_host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if host in ("", "0.0.0.0"):
        return "127.0.0.1"
    return "::1" if host == "::" else host


def _build_stage_request(config, session_zid, payload, base_dir=None):
    raw_host = config.get('server', 'host', fallback='127.0.0.1')
    formatted_host = format_http_host(normalize_loopback_connect_host(raw_host))
    port = config.getint('server', 'controller_port', fallback=config.getint('server', 'port', fallback=18335))
    token = resolve_secret(config, 'server', 'api_key', base_dir=base_dir)
    return urllib.request.Request(
        f'http://{formatted_host}:{port}/internal/stage',
        method='POST',
        data=json.dumps({'session_zid': session_zid, 'event': payload}).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'X-API-Token': token},
    )


def deliver_stage(config, session_zid, payload, dispatcher, base_dir=None):
    if dispatcher.controller_owned or not _PRODUCER_INGRESS.get():
        dispatcher.publish(session_zid, payload)
        return
    request = _build_stage_request(config, session_zid, payload, base_dir=base_dir)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            if response.status != 200:
                raise RuntimeError('Controller rejected stage delivery')
    except Exception as exc:
        raise RuntimeError('Committed stage could not be delivered to controller') from exc
