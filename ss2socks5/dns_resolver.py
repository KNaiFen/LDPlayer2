from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import math
import os
import socket


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _dns_key(host: str, family: int, socktype: int) -> tuple[str, int, int]:
    # Keep the trailing dot: absolute names bypass the system search suffix.
    try:
        return host.encode("idna").decode("ascii").lower(), family, socktype
    except UnicodeError as exc:
        raise OSError(f"invalid DNS name: {host}") from exc


def _numeric_info(host: str, family: int, socktype: int):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    actual_family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
    if family not in (socket.AF_UNSPEC, actual_family):
        raise OSError(f"address family mismatch for {host}")
    proto = socket.IPPROTO_TCP if socktype == socket.SOCK_STREAM else socket.IPPROTO_UDP
    addr = (str(ip), 0)
    if isinstance(ip, ipaddress.IPv6Address):
        host, _, zone = str(ip).partition("%")
        scope_id = (int(zone) if zone.isdecimal() else socket.if_nametoindex(zone)) if zone else 0
        addr = (host, 0, 0, scope_id)
    return [(actual_family, socktype, proto, "", addr)]


class AsyncDNSResolver:
    """Own the system DNS workers, cache and admission budget for one gateway."""

    def __init__(self) -> None:
        self._workers = _env_int("SS2SOCKS5_DNS_WORKERS", 16)
        self._max_in_flight = _env_int("SS2SOCKS5_DNS_MAX_IN_FLIGHT", 32)
        reserved = min(_env_int("SS2SOCKS5_DNS_MONITOR_RESERVED", 8), self._max_in_flight - 1)
        self._max_per_scope = _env_int("SS2SOCKS5_DNS_MAX_IN_FLIGHT_PER_PORT", 8)
        # Admission alone cannot reserve a thread in the executor's FIFO queue.
        # Keep a proportional share of the workers available to monitor probes.
        monitor_workers = min(self._workers - 1, math.ceil(self._workers * reserved / self._max_in_flight))
        self._max_business = min(self._max_in_flight - reserved, self._workers - monitor_workers)
        self._cache_size = _env_int("SS2SOCKS5_DNS_CACHE_MAXSIZE", 2048)
        try:
            ttl = float(os.environ.get("SS2SOCKS5_DNS_CACHE_TTL_SECONDS", "30"))
        except ValueError:
            ttl = 30.0
        self._cache_ttl = ttl if math.isfinite(ttl) and ttl > 0 else 30.0
        self._executor: ThreadPoolExecutor | None = None
        self._in_flight: dict[tuple[str, int, int], asyncio.Future] = {}
        self._by_scope: Counter = Counter()
        self._business = 0
        self._cache: OrderedDict = OrderedDict()
        self._counts: Counter[str] = Counter(
            queries=0, cache_hits=0, coalesced_hits=0, system_lookups=0, busy_rejects=0, timeouts=0, errors=0,
        )

    def snapshot(self) -> dict[str, int]:
        return {**self._counts, "in_flight": len(self._in_flight), "cache_size": len(self._cache)}

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._cache.clear()

    def _cached(self, key):
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires, infos = entry
        if expires <= asyncio.get_running_loop().time():
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        self._counts["cache_hits"] += 1
        return infos

    def cached_udp_ipv4(self, host: str, port: int) -> tuple[str, int] | None:
        infos = _numeric_info(host, socket.AF_INET, socket.SOCK_DGRAM)
        if infos is None:
            infos = self._cached(_dns_key(host, socket.AF_INET, socket.SOCK_DGRAM))
            # A fast-path miss is resolved by resolve(), where it is counted.
            if infos is not None:
                self._counts["queries"] += 1
        return (infos[0][4][0], port) if infos else None

    async def resolve_tcp(self, host: str, port: int, *, timeout: float, scope: object = None):
        return await self.resolve(host, port, socket.SOCK_STREAM, timeout=timeout, scope=scope)

    async def resolve_udp_ipv4(self, host: str, port: int, *, timeout: float, scope: object = None):
        infos = await self.resolve(host, port, socket.SOCK_DGRAM, family=socket.AF_INET, timeout=timeout, scope=scope)
        return infos[0][4]

    async def resolve(
        self, host: str, port: int, socktype: int, *,
        family: int = socket.AF_UNSPEC, timeout: float, scope: object = None,
    ):
        infos = _numeric_info(host, family, socktype)
        if infos is None:
            self._counts["queries"] += 1
            key = _dns_key(host, family, socktype)
            infos = self._cached(key)
            if infos is None:
                if timeout <= 0:
                    self._counts["timeouts"] += 1
                    raise TimeoutError
                future = self._in_flight.get(key)
                if future is None:
                    future = self._submit(key, scope)
                else:
                    self._counts["coalesced_hits"] += 1
                try:
                    infos = await asyncio.wait_for(asyncio.shield(future), timeout)
                except TimeoutError:
                    self._counts["timeouts"] += 1
                    raise
                if not infos:
                    raise OSError(f"no DNS addresses for {host}")
        return [(af, kind, proto, name, (addr[0], port, *addr[2:])) for af, kind, proto, name, addr in infos]

    def _submit(self, key, scope) -> asyncio.Future:
        business = scope != "monitor"
        if (
            len(self._in_flight) >= self._max_in_flight
            or self._by_scope[scope] >= self._max_per_scope
            or (business and self._business >= self._max_business)
        ):
            self._counts["busy_rejects"] += 1
            raise OSError("DNS resolver busy")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="proxy-dns")
        executor = self._executor
        loop = asyncio.get_running_loop()
        host, family, socktype = key
        self._by_scope[scope] += 1
        self._business += business

        def release() -> None:
            self._by_scope[scope] -= 1
            if not self._by_scope[scope]:
                del self._by_scope[scope]
            self._business -= business

        try:
            future = loop.run_in_executor(executor, socket.getaddrinfo, host, 0, family, socktype)
        except RuntimeError:
            release()
            raise
        self._counts["system_lookups"] += 1
        self._in_flight[key] = future

        def completed(done: asyncio.Future) -> None:
            # Callers only await a shield; cancellation never reaches this Future.
            del self._in_flight[key]
            release()
            if done.cancelled():
                return
            if done.exception() is not None or not (infos := done.result()):
                self._counts["errors"] += 1
            elif self._executor is executor:
                self._cache[key] = (loop.time() + self._cache_ttl, infos)
                if len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)

        future.add_done_callback(completed)
        return future


async def open_resolved_connection(
    host: str, port: int, *, deadline: float, local_addr: tuple[str, int] | None = None,
    resolver: AsyncDNSResolver | None = None, scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    dns = resolver if resolver is not None else AsyncDNSResolver()
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout_at(deadline):
            remote = await dns.resolve_tcp(host, port, timeout=deadline - loop.time(), scope=scope)
            local = (
                await dns.resolve_tcp(*local_addr, timeout=deadline - loop.time(), scope=scope)
                if local_addr is not None else None
            )
            if local is None:
                remote = sorted(remote, key=lambda item: 0 if item[0] == socket.AF_INET else 1)
            attempts: list[tuple[int, tuple, tuple | None]] = []
            for family, _, _, _, addr in remote:
                bindings = (item[4] for item in local if item[0] == family) if local is not None else (None,)
                for binding in bindings:
                    attempts.append((family, addr, binding))
            error: BaseException | None = None
            total_attempts = len(attempts)
            for idx, (family, addr, binding) in enumerate(attempts):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                remaining_attempts = total_attempts - idx
                attempt_timeout = (
                    remaining
                    if remaining_attempts <= 1
                    else min(remaining, max(3.0, remaining / remaining_attempts))
                )
                try:
                    async with asyncio.timeout(attempt_timeout):
                        if any(addr[2:]) or (binding is not None and any(binding[2:])):
                            # Pass IPv6 scope IDs through the numeric sockaddr;
                            # host strings containing '%' make asyncio resolve again.
                            sock = socket.socket(family, socket.SOCK_STREAM)
                            try:
                                sock.setblocking(False)
                                if binding is not None:
                                    sock.bind(binding)
                                await loop.sock_connect(sock, addr)
                                return await asyncio.open_connection(sock=sock)
                            except (Exception, asyncio.CancelledError):
                                sock.close()
                                raise
                        return await asyncio.open_connection(addr[0], addr[1], local_addr=binding)
                except (OSError, TimeoutError) as exc:
                    error = exc
            if error is not None:
                raise error
            raise OSError(f"no compatible local address for {host}")
    finally:
        if resolver is None:
            dns.close()
