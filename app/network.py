import ipaddress
import socket
import time
from weakref import WeakValueDictionary
from threading import BoundedSemaphore, Event, Lock, Thread

import httpx

PRIVATE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
# Local TUN proxy tools (e.g. Clash/sing-box Fake-IP mode) resolve public hosts into 198.18.0.0/15.
TUN_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_host_slots = WeakValueDictionary()
_slots_lock = Lock()


def host_slots(host):
    with _slots_lock:
        slots = _host_slots.get(host)
        if slots is None:
            slots = BoundedSemaphore(4)
            _host_slots[host] = slots
            return slots
        return slots


class GuardedClient:
    """Keep an abandoned send isolated until its worker finishes."""
    def __init__(self, **kwargs):
        self.client = httpx.Client(**kwargs)
        self.lock = Lock()
        self.busy = self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __getattr__(self, name):
        return getattr(self.client, name)

    def send(self, *args, **kwargs):
        with self.lock:
            if self.closed or self.busy:
                raise httpx.PoolTimeout("上次请求尚未结束")
            self.busy = True
        try:
            return self.client.send(*args, **kwargs)
        finally:
            with self.lock:
                self.busy = False
                if self.closed:
                    self.client.close()

    def close(self):
        with self.lock:
            self.closed = True
            if not self.busy:
                self.client.close()
CHECK_INTERVAL = 0.1


class NetworkBoundary(ValueError):
    pass


class ResponseTooLarge(ValueError):
    pass


class ReadBudget:
    def __init__(self, seconds, max_bytes, cancel=None):
        self.deadline = time.monotonic() + seconds
        self.max_bytes = max_bytes
        self.cancel = cancel
        self._lock = Lock()
        self._abandoned = False
        self._socket = None

    def remaining(self):
        if self.cancel is not None:
            self.cancel()
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise httpx.ReadTimeout("响应读取超过总时限")
        return seconds

    def timeout(self, idle):
        return httpx.Timeout(min(idle, self.remaining())).as_dict()

    @staticmethod
    def _interrupt(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _trace(self, name, info):
        with self._lock:
            if name.endswith(("connect_tcp.complete", "connect_unix_socket.complete", "start_tls.complete")):
                self._socket = info["return_value"].get_extra_info("socket")
            sock = self._socket
            abandoned = self._abandoned
        if abandoned:
            self._interrupt(sock)
            raise httpx.ReadTimeout("响应读取超过总时限")

    def blocking(self, operation, *, dispose=None, host="resolver"):
        slots = host_slots(host)
        with self._lock:
            self._socket = None
        while not slots.acquire(timeout=min(CHECK_INTERVAL, self.remaining())):
            pass
        done = Event()
        result, errors = [], []

        def perform():
            try:
                value = operation()
                with self._lock:
                    abandoned = self._abandoned
                    if not abandoned:
                        result.append(value)
                if abandoned and dispose is not None:
                    dispose(value)
            except BaseException as exc:
                errors.append(exc)
            finally:
                slots.release()
                done.set()

        worker = Thread(target=perform, name="request-open", daemon=True)
        try:
            worker.start()
        except BaseException:
            slots.release()
            raise
        try:
            while not done.wait(min(CHECK_INTERVAL, self.remaining())):
                pass
            self.remaining()
        except BaseException:
            with self._lock:
                self._abandoned = True
                sock = self._socket
            self._interrupt(sock)
            if result and dispose is not None:
                dispose(result[0])
            raise
        if errors:
            raise errors[0]
        return result[0]

    def send(self, client, request, **options):
        previous_trace = request.extensions.get("trace")

        def trace(name, info):
            self._trace(name, info)
            if previous_trace is not None:
                previous_trace(name, info)

        request.extensions["trace"] = trace
        return self.blocking(lambda: client.send(request, stream=True, **options),
                             host=request.url.host, dispose=lambda response: response.close())

    def chunks(self, response):
        size = 0
        self.remaining()
        stream = getattr(response, "extensions", {}).get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None
        finished = Event()

        def watch():
            try:
                while not finished.wait(min(CHECK_INTERVAL, self.remaining())):
                    pass
            except Exception:
                if not finished.is_set():
                    self._interrupt(sock)

        if sock is not None:
            Thread(target=watch, name="response-deadline", daemon=True).start()
        try:
            for chunk in response.iter_bytes():
                self.remaining()
                size += len(chunk)
                if size > self.max_bytes:
                    raise ResponseTooLarge("响应超出大小上限")
                if chunk:
                    yield chunk
            self.remaining()
        except (httpx.TransportError, httpx.DecodingError) as exc:
            if not isinstance(exc, httpx.ReadTimeout):
                self.remaining()
            raise
        finally:
            finished.set()


def host_allowed(host, hosts):
    return any(host == allowed or host.endswith("." + allowed) for allowed in hosts)


def private_networks_for(host, config):
    overrides = config.get("private_host_networks") or {}
    if host not in overrides and host_allowed(host, config.get("private_dns_hosts", ())):
        return PRIVATE_NETWORKS
    networks = tuple(ipaddress.ip_network(cidr) for cidr in overrides.get(host, ()))
    if any(not any(network.version == block.version and network.subnet_of(block) for block in PRIVATE_NETWORKS)
           for network in networks):
        raise NetworkBoundary("私网例外只能使用 RFC 1918 或 IPv6 ULA 网段")
    return networks


def checked_addresses(host, port, private_networks):
    try:
        addresses = dict.fromkeys(ipaddress.ip_address(info[4][0])
                                  for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
    except socket.gaierror as exc:
        raise httpx.ConnectError("无法解析下载域名") from exc
    allowed = []
    for address in addresses:
        ip = getattr(address, "ipv4_mapped", None) or address
        blocked = ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or getattr(ip, "is_site_local", False)
        if not blocked and (ip.is_global or ip in TUN_FAKE_IP_NETWORK
                            or any(ip in network for network in private_networks)):
            allowed.append(address)
    if addresses and not allowed:
        raise NetworkBoundary("下载地址解析到不允许的非公网 IP")
    return allowed


class CheckedHTTPTransport(httpx.HTTPTransport):
    def __init__(self, config):
        super().__init__(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))
        self.config = config

    def handle_request(self, request):
        url = request.url
        host = url.host
        port = url.port or (443 if url.scheme == "https" else 80)
        error = httpx.ConnectError("下载域名未返回可用地址", request=request)
        for address in checked_addresses(host, port, private_networks_for(host, self.config)):
            extensions = dict(request.extensions)
            if url.scheme == "https":
                extensions["sni_hostname"] = host
            pinned = httpx.Request(request.method, url.copy_with(host=str(address)),
                                   headers=request.headers, stream=request.stream, extensions=extensions)
            try:
                return super().handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                error = exc
        raise error
