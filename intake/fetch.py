"""Download files from contributor-registered URLs, safely.

The URLs come from untrusted datasets. Downloads:

- use https only, to public addresses (the host is resolved first and the connection is
  pinned to the checked address, so the cloud metadata endpoint, loopback and private
  networks are unreachable, also through redirects or DNS rebinding);
- follow at most five redirects, each checked the same way;
- stop at the size recorded in the annex key, and must match the key's checksum.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import time
import urllib.parse
from pathlib import Path

USER_AGENT = 'templateflow-intake-previews (+https://www.templateflow.org/intake-previews/)'
MAX_REDIRECTS = 5
#: Give up on one download after this long (seconds), however slowly data keep coming
DEADLINE = 30 * 60
_KEY = re.compile(r'^(?P<backend>[A-Z0-9]+)(?:-s(?P<size>\d+))?(?:-[a-zA-Z]\d+)*--(?P<name>.+)$')
_HASHES = {
    'MD5': ('md5', 32),
    'SHA1': ('sha1', 40),
    'SHA224': ('sha224', 56),
    'SHA256': ('sha256', 64),
    'SHA384': ('sha384', 96),
    'SHA512': ('sha512', 128),
}


class FetchError(Exception):
    """A file could not be downloaded (the message says why, for the PR comment)."""


class _Transient(FetchError):
    """A server error or rate limit: worth one more try after a pause."""


#: Seconds to wait before each retry after a server error, a rate limit or a network error
RETRY_DELAYS = (10, 30, 90)
#: After this many failures in a row, a host is skipped for the rest of the run
GIVE_UP_AFTER = 8
_STREAK: dict[str, int] = {}


def reset_hosts() -> None:
    """Forget the hosts given up on (e.g. between runs, or in tests)."""
    _STREAK.clear()


def key_checksum(key: str) -> tuple[str, str, int | None] | None:
    """``(hash algorithm, digest, size)`` from an annex key, None without a checksum.

    >>> key_checksum('MD5E-s5364658--c1676a2e98bbc5c506b0189b9b162728.nii.gz')
    ('md5', 'c1676a2e98bbc5c506b0189b9b162728', 5364658)
    >>> key_checksum('WORM-s10-m1700000000--file.nii.gz') is None
    True
    """
    match = _KEY.match(key)
    if not match:
        return None
    backend = match['backend']
    extension = backend.endswith('E') and backend[:-1] in _HASHES
    base = backend[:-1] if extension else backend
    if base not in _HASHES:
        return None
    algo, length = _HASHES[base]
    digest = match['name'].split('.', 1)[0] if extension else match['name']
    if not re.fullmatch(f'[0-9a-f]{{{length}}}', digest):
        return None
    return algo, digest, int(match['size']) if match['size'] else None


def verify(path: Path, key: str) -> bool:
    """Whether the regular file at ``path`` has the size and checksum of annex ``key``."""
    checksum = key_checksum(key)
    if checksum is None:
        return False
    algo, digest, size = checksum
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return False
    hasher = hashlib.new(algo)
    received = 0
    with os.fdopen(fd, 'rb') as handle:
        while chunk := handle.read(1 << 20):
            received += len(chunk)
            hasher.update(chunk)
    return (size is None or received == size) and hasher.hexdigest() == digest


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split('%', 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def public_address(host: str, port: int = 443) -> str:
    """One address of ``host``; every address it resolves to must be public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise FetchError(f'{host} does not resolve') from error
    addresses = sorted({info[4][0] for info in infos}, key=lambda a: ':' in a)
    if not addresses or not all(_public(a) for a in addresses):
        raise FetchError(f'{host} is not a public host')
    return addresses[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a pre-checked address, verifying the certificate of ``host``."""

    def __init__(self, host: str, address: str, timeout: float):
        self._tf_context = ssl.create_default_context()
        super().__init__(host, 443, timeout=timeout, context=self._tf_context)
        self._tf_address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._tf_address, 443), self.timeout)
        self.sock = self._tf_context.wrap_socket(sock, server_hostname=self.host)


def _target(url: str) -> urllib.parse.SplitResult:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise FetchError(f'not an https URL: {url[:200]}')
    if parts.username or parts.password or (parts.port not in (None, 443)):
        raise FetchError(f'unsupported URL: {url[:200]}')
    return parts


def _download_one(
    url: str, dest: Path, algo: str, digest: str, size: int | None, limit: int, timeout: float
) -> None:
    for _ in range(MAX_REDIRECTS + 1):
        parts = _target(url)
        address = public_address(parts.hostname)
        conn = _PinnedHTTPSConnection(parts.hostname, address, timeout)
        try:
            target = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
            conn.request(
                'GET', target, headers={'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity'}
            )
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                if not location:
                    raise FetchError(f'redirect without a location from {parts.hostname}')
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status == 429 or response.status >= 500:
                raise _Transient(f'HTTP {response.status} from {parts.hostname}')
            if response.status != 200:
                raise FetchError(f'HTTP {response.status} from {parts.hostname}')
            hasher = hashlib.new(algo)
            received = 0
            started = time.monotonic()
            partial = dest.with_name(dest.name + '.part')
            with open(partial, 'wb') as out:
                while chunk := response.read(1 << 20):
                    received += len(chunk)
                    if received > limit:
                        raise FetchError(f'larger than expected ({limit} bytes)')
                    if time.monotonic() - started > DEADLINE:
                        raise FetchError('download too slow')
                    hasher.update(chunk)
                    out.write(chunk)
            if size is not None and received != size:
                partial.unlink(missing_ok=True)
                raise FetchError(f'got {received} bytes, the annex key says {size}')
            if hasher.hexdigest() != digest:
                partial.unlink(missing_ok=True)
                raise FetchError('checksum mismatch: the file differs from the dataset')
            os.replace(partial, dest)
            return
        finally:
            conn.close()
    raise FetchError('too many redirects')


def download(
    urls: list[str],
    key: str,
    dest: Path,
    max_bytes: int,
    timeout: float = 60,
    guesses: frozenset[str] = frozenset(),
) -> str:
    """Download the content of ``key`` into ``dest`` from the first URL that works.

    ``guesses`` are URLs tried on the off chance (e.g. the conventional GIN location):
    their failures are not reported. Returns the URL used; raises ``FetchError`` (with
    every other URL's reason) otherwise.
    """
    checksum = key_checksum(key)
    if checksum is None:
        raise FetchError('its annex key has no checksum to verify the download against')
    algo, digest, size = checksum
    if size is not None and size > max_bytes:
        raise FetchError(f'too large to preview ({size / 1e9:.1f} GB)')
    if not urls:
        raise FetchError('no public URL is registered for it')
    dest.parent.mkdir(parents=True, exist_ok=True)
    reasons = []
    for url in urls:
        before = len(reasons)
        host = urllib.parse.urlsplit(url).hostname or ''
        if _STREAK.get(host, 0) >= GIVE_UP_AFTER:
            reasons.append(f'{host} kept failing: skipped in this run')
            continue
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                _download_one(url, dest, algo, digest, size, size or max_bytes, timeout)
                _STREAK[host] = 0
                return url
            except _Transient as error:
                reason = str(error)
            except FetchError as error:
                reasons.append(str(error))
                break
            except (OSError, http.client.HTTPException) as error:
                reason = f'{host}: {error}'
            # A server error, rate limit or network failure: wait and retry, unless the host
            # keeps failing (then the run moves on, and the next run retries)
            _STREAK[host] = _STREAK.get(host, 0) + 1
            if attempt == len(RETRY_DELAYS) or _STREAK[host] >= GIVE_UP_AFTER:
                reasons.append(reason)
                break
            time.sleep(RETRY_DELAYS[attempt])
        dest.with_name(dest.name + '.part').unlink(missing_ok=True)
        if url in guesses:
            del reasons[before:]
    if not reasons:
        raise FetchError('no public URL is registered for it')
    raise FetchError('; '.join(dict.fromkeys(reasons)))
