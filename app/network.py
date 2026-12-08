import ipaddress
import socket
import time
from threading import Timer

import httpx

PRIVATE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
# Local TUN proxy tools (e.g. Clash/sing-box Fake-IP mode) resolve public hosts into 198.18.0.0/15.
TUN_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


class NetworkBoundary(ValueError):
    pass


class ResponseTooLarge(ValueError):
    pass


class ReadBudget:
    def __init__(self, seconds, max_bytes, cancel=None):
        self.deadline = time.monotonic() + seconds
        self.max_bytes = max_bytes
        self.cancel = cancel

    def remaining(self):
        if self.cancel is not None:
            self.cancel()
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise httpx.ReadTimeout("响应读取超过总时限")
        return seconds

    def timeout(self, idle):
        return httpx.Timeout(min(idle, self.remaining())).as_dict()

    def chunks(self, response):
        size = 0
        remaining = self.remaining()
        stream = getattr(response, "extensions", {}).get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None

        def end_read():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = None
        if sock is not None:
            timer = Timer(remaining, end_read)
            timer.daemon = True
            timer.start()
        try:
            for chunk in response.iter_bytes():
                self.remaining()
                size += len(chunk)
                if size > self.max_bytes:
                    raise ResponseTooLarge("响应超出大小上限")
                if chunk:
                    yield chunk
            self.remaining()
        except httpx.TransportError as exc:
            if not isinstance(exc, httpx.ReadTimeout):
                self.remaining()
            raise
        finally:
            if timer is not None:
                timer.cancel()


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
