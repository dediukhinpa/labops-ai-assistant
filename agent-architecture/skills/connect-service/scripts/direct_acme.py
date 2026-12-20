#!/usr/bin/env python3
"""Сертификат для страницы возврата: свой маленький клиент ACME v2 (tls-alpn-01).

Только стандартная библиотека и команда openssl. certbot не подходит: он не умеет
tls-alpn-01 (нужен без порта 80), а для сертификата на IP требуется версия 5.4+.

Порядок: готовый сертификат с остатком больше суток берётся без сети. Иначе — имя из
обратной записи DNS (если оно годится), при любой неудаче — IP-адрес с профилем
shortlived (6 дней). Неудача по имени запоминается на сутки, полная — на час, чтобы не
тратить общую квоту Let's Encrypt (fornex.cloud нет в Public Suffix List).

Порт 443 открывает и закрывает вызывающий (direct_page.open_port): здесь он только
отвечает на проверку и остаётся открытым.

Ручная проба на staging (печатает только имя, срок и издателя):
    python3 direct_acme.py --staging
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import ipaddress
import json
import logging
import os
import re
import select
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from direct_page import MAX_PER_ADDRESS, address_key
from direct_store import ensure_dir

log = logging.getLogger("direct_acme")

# Боевой каталог Let's Encrypt — константа; staging и Pebble передаются параметром функции.
LETSENCRYPT_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
STAGING_DIRECTORY = "https://acme-staging-v02.api.letsencrypt.org/directory"

# Сроки (секунды).
REUSE_MARGIN = 24 * 3600          # остаток, при котором готовый сертификат ещё годится
NAME_FAIL_MEMORY = 24 * 3600      # неудача по имени
ALL_FAIL_MEMORY = 3600            # полная неудача
TOTAL_BUDGET = 45.0               # общий срок ensure_certificate (родитель ждёт 60 с)
NAME_BUDGET = 25.0               # из них не больше — попытке по имени (IP нужен остаток)
HTTP_TIMEOUT = 15.0
DNS_TIMEOUT = 8.0
POLL_INTERVAL = 0.5
OPENSSL_TIMEOUT = 20.0
LOCK_WAIT = 5.0
MIN_VALID_LEFT = 3600             # свежий сертификат должен жить хотя бы столько
CLOCK_SKEW = 600
STALE_WORK_AGE = 3600

MAX_RESPONSE = 1024 * 1024
BAD_NONCE_ATTEMPTS = 5
SHORTLIVED_PROFILE = "shortlived"
ALPN_PROTOCOL = "acme-tls/1"
ACME_IDENTIFIER_OID = "1.3.6.1.5.5.7.1.31"
CHALLENGE_TYPE = "tls-alpn-01"
CHALLENGE_HANDSHAKE_TIMEOUT = 5.0
CHALLENGE_TICK = 0.3
CHALLENGE_MAX_CONNECTIONS = 64    # больше, чем у страницы: вытеснения здесь нет
USER_AGENT = "mcp-connect/1"
PROBE_ADDRESS = "8.8.8.8"         # UDP connect без отправки: узнаём исходящий интерфейс
PROBE_PORT = 53

DIR_MODE = 0o700
FILE_MODE = 0o600
STATE_FILE = "state.json"
CERT_FILE = "cert.pem"
KEY_FILE = "key.pem"
ACCOUNT_KEY_FILE = "account.key"
LOCK_FILE = ".lock"
WORK_PREFIX = ".work-"

LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
BAD_SUFFIXES = (".arpa", ".local", ".localhost", ".invalid", ".internal", ".localdomain")
PEM_RE = re.compile(
    rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+?-----END CERTIFICATE-----\r?\n?")


class AcmeError(Exception):
    """Сертификат получить не удалось; текст короткий и без секретов."""


class AcmeRefused(AcmeError):
    """Сам сервер ACME отказал (ответ 4xx) или проверка не пройдена.

    Только такой отказ запоминается (сутки по имени, час целиком): сбой сети, DNS, openssl
    или истёкший срок — временные, и запоминать их значило бы выключить прямое подключение
    из-за минутного обрыва.
    """


@dataclass(frozen=True)
class Certificate:
    """Готовый сертификат: цепочка и ключ лежат в файлах 0600.

    Attributes:
        host: имя (или IP), на которое выпущен сертификат.
        cert: путь к цепочке PEM.
        key: путь к закрытому ключу PEM.
        not_after: срок окончания, unix-время.
        issuer: издатель (CN или O).
        kind: "name" или "ip".
    """

    host: str
    cert: Path
    key: Path
    not_after: float = 0.0
    issuer: str = ""
    kind: str = ""


@dataclass(frozen=True)
class CertInfo:
    """Разобранный сертификат: то, что проверяем перед использованием."""

    not_before: float
    not_after: float
    issuer: str
    sans: tuple[str, ...]
    pubkey: str


# ── Окружение хоста (шов для тестов) ─────────────────────────────────────────
class HostInfo:
    """Сведения о хосте: адрес, обратная и прямая запись DNS, /etc/hosts."""

    def local_ip(self) -> str:
        """Публичный IPv4 исходящего интерфейса.

        Raises:
            AcmeError: адреса нет или он не глобальный (NAT, частная сеть).
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((PROBE_ADDRESS, PROBE_PORT))  # пакет не уходит
                address = sock.getsockname()[0]
            parsed = ipaddress.ip_address(address)
        except (OSError, ValueError) as exc:
            raise AcmeError("не удалось определить адрес сервера") from exc
        if not parsed.is_global:
            raise AcmeError("адрес сервера не публичный (за NAT?) — сертификат на IP невозможен")
        return str(parsed)

    def reverse_name(self, address: str) -> str | None:
        """Имя из обратной записи DNS или None."""
        return _bounded(lambda: socket.gethostbyaddr(address)[0])

    def forward_addresses(self, name: str) -> list[str]:
        """IPv4-адреса имени (пусто, если не разрешается)."""
        infos = _bounded(lambda: socket.getaddrinfo(name, None, socket.AF_INET))
        return sorted({str(info[4][0]) for info in infos}) if infos else []

    def hosts_loopback(self, name: str) -> bool:
        """True, если /etc/hosts сопоставляет имя адресу loopback."""
        try:
            lines = Path("/etc/hosts").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return False
        for line in lines:
            fields = line.split("#", 1)[0].split()
            if len(fields) >= 2 and name in (f.lower() for f in fields[1:]):
                try:
                    if ipaddress.ip_address(fields[0]).is_loopback:
                        return True
                except ValueError:
                    continue
        return False


def _bounded(call: Any) -> Any:
    """Вызов DNS с жёстким пределом времени (gethostbyaddr своего таймаута не имеет)."""
    box: list[Any] = []

    def run() -> None:
        try:
            box.append(call())
        except (OSError, UnicodeError):
            box.append(None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(DNS_TIMEOUT)
    return box[0] if box else None


def valid_hostname(name: str) -> bool:
    """Проверяет, что имя похоже на FQDN, на который можно выпустить сертификат."""
    name = name.strip().lower().rstrip(".")
    if not name or len(name) > 253 or name.endswith(BAD_SUFFIXES):
        return False
    labels = name.split(".")
    if len(labels) < 2 or not all(LABEL_RE.match(label) for label in labels):
        return False
    if labels[-1].isdigit():  # «1.2.3.4» — это IP, а не имя
        return False
    return True


def find_hostname(net: HostInfo, address: str) -> tuple[str | None, str]:
    """Имя для сертификата: обратная запись + прямая запись на этот же IP.

    Returns:
        (имя или None, причина отказа).
    """
    raw = net.reverse_name(address)
    if not raw:
        return None, "нет обратной записи DNS"
    name = raw.strip().lower().rstrip(".")
    if not valid_hostname(name):
        return None, "обратная запись не похожа на имя домена"
    addresses = net.forward_addresses(name)
    if address in addresses:
        return name, ""
    if addresses and all(ipaddress.ip_address(a).is_loopback for a in addresses) \
            and net.hosts_loopback(name):
        return name, ""
    return None, "прямая запись имени не ведёт на этот IP"


# ── openssl ──────────────────────────────────────────────────────────────────
def _openssl(args: list[str], data: bytes | None = None) -> bytes:
    """Запускает openssl; при сбое — AcmeError с первой строкой диагностики."""
    try:
        proc = subprocess.run(
            ["openssl", *args], input=data, capture_output=True, timeout=OPENSSL_TIMEOUT,
            check=False, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcmeError("openssl недоступен") from exc
    if proc.returncode != 0:
        first = proc.stderr.decode("utf-8", "replace").strip().splitlines()[:1]
        raise AcmeError(f"openssl {args[0]} не удался: {first[0] if first else '?'}")
    return proc.stdout


def b64u(data: bytes) -> str:
    """base64url без заполнения."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def new_ec_key() -> bytes:
    """Новый закрытый ключ P-256 в PEM."""
    return _openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout"])


def jwk_of(key_file: Path) -> dict[str, str]:
    """Публичный JWK (EC P-256) из файла ключа."""
    der = _openssl(["ec", "-in", str(key_file), "-pubout", "-outform", "DER"])
    point = der[-65:]
    if len(point) != 65 or point[0] != 4:
        raise AcmeError("неожиданный формат ключа")
    return {"crv": "P-256", "kty": "EC", "x": b64u(point[1:33]), "y": b64u(point[33:])}


def thumbprint(jwk: dict[str, str]) -> str:
    """Отпечаток ключа аккаунта (RFC 7638)."""
    canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode("ascii")
    return b64u(hashlib.sha256(canonical).digest())


def der_to_raw(sig: bytes) -> bytes:
    """Подпись ECDSA из DER (SEQUENCE{INTEGER r, INTEGER s}) в r||s по 32 байта."""
    def read_len(buf: bytes, pos: int) -> tuple[int, int]:
        first = buf[pos]
        if first < 0x80:
            return first, pos + 1
        count = first & 0x7F
        return int.from_bytes(buf[pos + 1:pos + 1 + count], "big"), pos + 1 + count

    try:
        if sig[0] != 0x30:
            raise ValueError
        _length, pos = read_len(sig, 1)
        parts = []
        for _ in range(2):
            if sig[pos] != 0x02:
                raise ValueError
            size, pos = read_len(sig, pos + 1)
            parts.append(int.from_bytes(sig[pos:pos + size], "big"))
            pos += size
    except (IndexError, ValueError) as exc:
        raise AcmeError("неожиданный формат подписи") from exc
    return parts[0].to_bytes(32, "big") + parts[1].to_bytes(32, "big")


def sign_es256(key_file: Path, data: bytes) -> bytes:
    """Подпись ES256 в формате JWS (r||s)."""
    return der_to_raw(_openssl(["dgst", "-sha256", "-sign", str(key_file)], data))


def _extension_config(section: str, san: str, digest_hex: str | None = None) -> str:
    """Минимальный конфиг openssl: не зависим от /etc/ssl/openssl.cnf."""
    lines = ["[req]", "distinguished_name = dn", "prompt = no", f"{section} = v3", "[dn]",
             "[v3]", f"subjectAltName = {san}"]
    if digest_hex is not None:
        lines.append(f"{ACME_IDENTIFIER_OID} = critical,DER:0420{digest_hex}")
    return "\n".join(lines) + "\n"


def san_of(identifier: dict[str, str]) -> str:
    """Запись subjectAltName для идентификатора ACME."""
    prefix = "IP" if identifier["type"] == "ip" else "DNS"
    return f"{prefix}:{identifier['value']}"


def make_csr(key_file: Path, identifier: dict[str, str], work: Path) -> bytes:
    """CSR в DER для идентификатора."""
    config = work / "csr.cnf"
    _write(config, _extension_config("req_extensions", san_of(identifier)).encode())
    return _openssl(["req", "-new", "-key", str(key_file), "-config", str(config), "-subj", "/",
                     "-outform", "DER"])


def make_challenge_cert(key_file: Path, identifier: dict[str, str], key_auth: str,
                        work: Path) -> Path:
    """Самоподписанный сертификат с расширением acmeIdentifier для tls-alpn-01."""
    digest = hashlib.sha256(key_auth.encode("ascii")).hexdigest()
    config, out = work / "challenge.cnf", work / "challenge.pem"
    _write(config, _extension_config("x509_extensions", san_of(identifier), digest).encode())
    _openssl(["req", "-x509", "-new", "-key", str(key_file), "-config", str(config),
              "-subj", "/", "-days", "2", "-sha256", "-out", str(out)])
    return out


def _parse_time(text: str) -> float:
    return float(calendar.timegm(time.strptime(" ".join(text.split()), "%b %d %H:%M:%S %Y GMT")))


def inspect_certificate(pem: bytes) -> CertInfo:
    """Разбирает первый сертификат PEM: сроки, издатель, имена, открытый ключ.

    Raises:
        AcmeError: не удалось разобрать.
    """
    out = _openssl(["x509", "-noout", "-startdate", "-enddate", "-issuer",
                    "-ext", "subjectAltName", "-pubkey"], pem).decode("utf-8", "replace")
    try:
        start = re.search(r"^notBefore=(.+)$", out, re.M)
        end = re.search(r"^notAfter=(.+)$", out, re.M)
        issuer_line = re.search(r"^issuer=(.+)$", out, re.M)
        pub = re.search(r"-----BEGIN PUBLIC KEY-----.+?-----END PUBLIC KEY-----", out, re.S)
        assert start and end and pub
        issuer = ""
        if issuer_line:
            cn = re.search(r"\bCN\s*=\s*([^,]+)", issuer_line.group(1))
            org = re.search(r"\bO\s*=\s*([^,]+)", issuer_line.group(1))
            issuer = (cn or org).group(1).strip() if (cn or org) else issuer_line.group(1).strip()
        sans = tuple(m.group(2).lower() for m in
                     re.finditer(r"(DNS|IP Address):\s*([^\s,]+)", out))
        return CertInfo(_parse_time(start.group(1)), _parse_time(end.group(1)), issuer, sans,
                        pub.group(0))
    except (AssertionError, ValueError) as exc:
        raise AcmeError("не удалось разобрать сертификат") from exc


def public_key_of(key_file: Path) -> str:
    """Открытый ключ (PEM) по закрытому."""
    return _openssl(["pkey", "-in", str(key_file), "-pubout"]).decode("ascii").strip()


# ── Файлы ────────────────────────────────────────────────────────────────────
def _write(path: Path, data: bytes) -> None:
    """Запись файла 0600 без гонки по правам."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def atomic_write(path: Path, data: bytes) -> None:
    """Атомарная запись: временный файл 0600 → fsync → rename → fsync каталога."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def prepare_dir(tls_dir: Path) -> None:
    """Каталог 0700, наш и не симлинк; остатки прежних прерванных запусков убираются."""
    # Недостающие родители тоже 0700 (mkdir(parents=True) дал бы им права по umask).
    ensure_dir(tls_dir)
    info = tls_dir.lstat()
    if not tls_dir.is_dir() or tls_dir.is_symlink() or info.st_uid != os.geteuid():
        raise AcmeError("каталог сертификатов не наш или это ссылка")
    os.chmod(tls_dir, DIR_MODE)
    for old in tls_dir.glob(f"{WORK_PREFIX}*"):
        try:
            if old.is_dir() and not old.is_symlink() \
                    and time.time() - old.stat().st_mtime > STALE_WORK_AGE:
                shutil.rmtree(old)
        except OSError:
            continue


class _Lock:
    """flock на файле каталога: один выпуск за раз."""

    def __init__(self, tls_dir: Path, deadline: "Deadline") -> None:
        import fcntl
        self._fcntl = fcntl
        self.fd = os.open(tls_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, FILE_MODE)
        end = time.monotonic() + min(LOCK_WAIT, deadline.remaining())
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    raise AcmeError("сертификат уже выпускает другой процесс") from None
                time.sleep(0.2)

    def release(self) -> None:
        os.close(self.fd)


def load_state(tls_dir: Path) -> dict[str, Any]:
    """Читает state.json; при порче — пусто (хуже не будет: только лишняя попытка)."""
    try:
        data = json.loads((tls_dir / STATE_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(tls_dir: Path, state: dict[str, Any]) -> None:
    atomic_write(tls_dir / STATE_FILE, json.dumps(state).encode("utf-8"))


# ── Сеть ACME ────────────────────────────────────────────────────────────────
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Перенаправления запрещены: ответ 3xx становится ошибкой."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        return None


class Deadline:
    """Общий срок операции."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def remaining(self) -> float:
        left = self.end - time.monotonic()
        if left <= 0:
            raise AcmeError("вышло время на получение сертификата")
        return left


class _Acme:
    """Клиент одного каталога ACME: nonce, JWS, аккаунт, заказ."""

    def __init__(self, directory: str, ca_file: str | None, account_key: Path,
                 deadline: Deadline) -> None:
        parts = urlsplit(directory)
        if parts.scheme != "https" or not parts.hostname:
            raise AcmeError("каталог ACME должен быть https-адресом")
        self.netloc = parts.netloc.lower()
        self.directory_url = directory
        self.deadline = deadline
        self.account_key = account_key
        self.jwk = jwk_of(account_key)
        ctx = ssl.create_default_context(cafile=ca_file)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx),
            _NoRedirect)
        self.nonce: str | None = None
        self.kid: str | None = None
        self.urls: dict[str, str] = {}

    def check_url(self, url: Any) -> str:
        """Адрес из ответа ACME: только https и тот же хост, что у каталога."""
        if not isinstance(url, str):
            raise AcmeError("в ответе ACME нет адреса")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc.lower() != self.netloc:
            raise AcmeError("в ответе ACME адрес другого хоста")
        return url

    def request(self, method: str, url: str, body: bytes | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        """Один HTTP-запрос: без прокси и перенаправлений, размер и время ограничены."""
        self.check_url(url)
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("User-Agent", USER_AGENT)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        timeout = min(HTTP_TIMEOUT, self.deadline.remaining())
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                status, head, raw = resp.status, resp.headers, resp.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            status, head = exc.code, exc.headers
            try:
                raw = exc.read(MAX_RESPONSE + 1)
            except OSError:
                raw = b""
        except (urllib.error.URLError, OSError, ssl.SSLError, ValueError) as exc:
            raise AcmeError(f"сервер ACME недоступен ({type(exc).__name__})") from exc
        if len(raw) > MAX_RESPONSE:
            raise AcmeError("слишком большой ответ ACME")
        lowered = {key.lower(): value for key, value in head.items()}
        if "replay-nonce" in lowered:
            self.nonce = lowered["replay-nonce"]
        return status, lowered, raw

    def get_json(self, url: str) -> dict[str, Any]:
        status, _head, raw = self.request("GET", url)
        if status != 200:
            raise AcmeError(f"каталог ACME ответил {status}")
        return _json(raw)

    def fresh_nonce(self) -> str:
        if self.nonce is None:
            self.request("HEAD", self.urls["newNonce"])
        nonce, self.nonce = self.nonce, None
        if not nonce:
            raise AcmeError("сервер ACME не выдал nonce")
        return nonce

    def post(self, url: str, payload: Any, *, use_jwk: bool = False,
             accept: str | None = None) -> tuple[int, dict[str, str], bytes]:
        """POST с подписью JWS; badNonce — повтор в пределах срока."""
        for _attempt in range(BAD_NONCE_ATTEMPTS):
            protected: dict[str, Any] = {"alg": "ES256", "nonce": self.fresh_nonce(), "url": url}
            if use_jwk:
                protected["jwk"] = self.jwk
            else:
                protected["kid"] = self.kid
            head64 = b64u(json.dumps(protected, separators=(",", ":")).encode())
            body64 = "" if payload is None else b64u(
                json.dumps(payload, separators=(",", ":")).encode())
            signature = sign_es256(self.account_key, f"{head64}.{body64}".encode("ascii"))
            envelope = json.dumps({"protected": head64, "payload": body64,
                                   "signature": b64u(signature)}).encode()
            headers = {"Content-Type": "application/jose+json"}
            if accept:
                headers["Accept"] = accept
            status, head, raw = self.request("POST", url, envelope, headers)
            if status >= 400:
                problem = _problem(raw)
                if problem.endswith(":badNonce"):
                    continue
                error = AcmeRefused if status < 500 else AcmeError
                raise error(f"ACME отказал ({status}): {problem}")
            return status, head, raw
        raise AcmeError("сервер ACME не принял nonce")

    def start(self) -> None:
        """Каталог и аккаунт."""
        meta = self.get_json(self.directory_url)
        for name in ("newNonce", "newAccount", "newOrder"):
            self.urls[name] = self.check_url(meta.get(name))
        _status, head, _raw = self.post(self.urls["newAccount"],
                                        {"termsOfServiceAgreed": True}, use_jwk=True)
        self.kid = self.check_url(head.get("location"))


def _json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AcmeError("ответ ACME не JSON") from exc
    if not isinstance(data, dict):
        raise AcmeError("ответ ACME неожиданного вида")
    return data


def _problem(raw: bytes) -> str:
    """Короткое описание ошибки ACME: тип без подробностей."""
    try:
        data = json.loads(raw.decode("utf-8"))
        return str(data.get("type", "?"))[:120]
    except (ValueError, UnicodeDecodeError, AttributeError):
        return "?"


# ── Ответ на проверку tls-alpn-01 ────────────────────────────────────────────
class _ChallengeServer:
    """Отвечает на проверку на уже открытом сокете и не закрывает его.

    Любое рукопожатие получает сертификат проверки: SNI не сверяется (для IP проверяющий
    шлёт имя вида 4.3.2.1.in-addr.arpa), смысл имеет только ALPN acme-tls/1.
    """

    def __init__(self, listener: socket.socket, cert: Path, key: Path) -> None:
        self.listener = listener
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.set_alpn_protocols([ALPN_PROTOCOL])
        self.ctx.load_cert_chain(str(cert), str(key))
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.previous_timeout: float | None = None
        # Открытые рукопожатия по адресам: предел адреса тот же, что у страницы возврата.
        self.lock = threading.Lock()
        self.per_address: dict[str, int] = {}
        self.total = 0

    def __enter__(self) -> "_ChallengeServer":
        self.previous_timeout = self.listener.gettimeout()
        self.listener.settimeout(CHALLENGE_TICK)
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop.set()
        self.thread.join(CHALLENGE_TICK * 4)
        self.listener.settimeout(self.previous_timeout)

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                ready, _w, _x = select.select([self.listener], [], [], CHALLENGE_TICK)
                if not ready:
                    continue
                conn, addr = self.listener.accept()
            except (OSError, ValueError):
                continue
            key = address_key(str(addr[0])) if addr else ""
            with self.lock:
                if (self.total >= CHALLENGE_MAX_CONNECTIONS
                        or self.per_address.get(key, 0) >= MAX_PER_ADDRESS):
                    key = ""  # сверх предела: закрываем сразу, потока не заводим
                else:
                    self.per_address[key] = self.per_address.get(key, 0) + 1
                    self.total += 1
            if not key:
                conn.close()
                continue
            threading.Thread(target=self._handshake, args=(conn, key), daemon=True).start()

    def _handshake(self, conn: socket.socket, key: str) -> None:
        try:
            conn.settimeout(CHALLENGE_HANDSHAKE_TIMEOUT)
            tls = self.ctx.wrap_socket(conn, server_side=True)
            tls.close()
        except (OSError, ssl.SSLError):
            try:
                conn.close()
            except OSError:
                pass
        finally:
            with self.lock:
                self.per_address[key] -= 1
                self.total -= 1


# ── Выпуск ───────────────────────────────────────────────────────────────────
def _expect_status(status: int, ok: tuple[int, ...], what: str) -> None:
    if status not in ok:
        raise AcmeError(f"{what}: неожиданный ответ {status}")


def _issue(listener: socket.socket, tls_dir: Path, identifier: dict[str, str], directory: str,
           ca_file: str | None, budget: float) -> Certificate:
    """Один выпуск на один идентификатор; результат записывается в tls_dir атомарно."""
    deadline = Deadline(budget)
    work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=tls_dir))
    try:
        account_key = tls_dir / ACCOUNT_KEY_FILE
        if not account_key.exists():
            atomic_write(account_key, new_ec_key())
        acme = _Acme(directory, ca_file, account_key, deadline)
        acme.start()
        key_file = work / "key.pem"
        _write(key_file, new_ec_key())
        csr = make_csr(key_file, identifier, work)

        order_payload: dict[str, Any] = {"identifiers": [identifier]}
        if identifier["type"] == "ip":
            order_payload["profile"] = SHORTLIVED_PROFILE
        status, head, raw = acme.post(acme.urls["newOrder"], order_payload)
        _expect_status(status, (201,), "создание заказа")
        order = _json(raw)
        order_url = acme.check_url(head.get("location"))
        finalize = acme.check_url(order.get("finalize"))
        authz_urls = [acme.check_url(u) for u in order.get("authorizations", [])]
        if not authz_urls:
            raise AcmeError("в заказе нет проверок")

        for authz_url in authz_urls:
            _complete_authorization(acme, authz_url, identifier, listener, key_file, work, deadline)

        status, _head, raw = acme.post(finalize, {"csr": b64u(csr)})
        _expect_status(status, (200,), "завершение заказа")
        order = _json(raw)
        while order.get("status") in ("processing", "ready", "pending"):
            if order.get("status") != "processing" and order.get("status") != "ready":
                raise AcmeError("заказ не готов")
            deadline.remaining()
            time.sleep(POLL_INTERVAL)
            _status, _head, raw = acme.post(order_url, None)
            order = _json(raw)
        if order.get("status") != "valid":
            raise AcmeRefused(f"заказ завершился статусом {str(order.get('status'))[:20]}")
        cert_url = acme.check_url(order.get("certificate"))
        _status, _head, chain = acme.post(cert_url, None,
                                          accept="application/pem-certificate-chain")
        return _install(tls_dir, key_file, chain, identifier)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _complete_authorization(acme: _Acme, authz_url: str, identifier: dict[str, str],
                            listener: socket.socket, key_file: Path, work: Path,
                            deadline: Deadline) -> None:
    """Проходит проверку tls-alpn-01 для одного идентификатора."""
    _status, _head, raw = acme.post(authz_url, None)
    authz = _json(raw)
    if authz.get("status") == "valid":
        return
    if authz.get("status") != "pending":
        raise AcmeRefused(f"проверка в статусе {str(authz.get('status'))[:20]}")
    challenge = next((c for c in authz.get("challenges", [])
                      if isinstance(c, dict) and c.get("type") == CHALLENGE_TYPE), None)
    if challenge is None:
        raise AcmeRefused("сервер не предлагает tls-alpn-01")
    token = challenge.get("token")
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise AcmeError("странный token проверки")
    challenge_url = acme.check_url(challenge.get("url"))
    key_auth = f"{token}.{thumbprint(acme.jwk)}"
    cert = make_challenge_cert(key_file, identifier, key_auth, work)
    with _ChallengeServer(listener, cert, key_file):
        acme.post(challenge_url, {})
        while True:
            deadline.remaining()
            time.sleep(POLL_INTERVAL)
            _status, _head, raw = acme.post(authz_url, None)
            state = _json(raw).get("status")
            if state == "valid":
                return
            if state != "pending" and state != "processing":
                raise AcmeRefused(f"проверка не пройдена ({str(state)[:20]})")


def _install(tls_dir: Path, key_file: Path, chain: bytes,
             identifier: dict[str, str]) -> Certificate:
    """Проверяет полученную цепочку и кладёт её вместе с ключом в tls_dir."""
    blocks = PEM_RE.findall(chain)
    if not blocks:
        raise AcmeError("в ответе нет сертификата")
    info = inspect_certificate(blocks[0])
    now = time.time()
    want = identifier["value"].lower()
    if info.sans != (want,):
        raise AcmeError("в сертификате не те имена")
    if info.not_after - now < MIN_VALID_LEFT or info.not_before - now > CLOCK_SKEW:
        raise AcmeError("в сертификате неверный срок")
    if info.pubkey.strip() != public_key_of(key_file):
        raise AcmeError("сертификат выпущен не на наш ключ")
    key_path, cert_path = tls_dir / KEY_FILE, tls_dir / CERT_FILE
    atomic_write(key_path, key_file.read_bytes())
    atomic_write(cert_path, b"".join(b if b.endswith(b"\n") else b + b"\n" for b in blocks))
    return Certificate(identifier["value"], cert_path, key_path, info.not_after, info.issuer,
                       "ip" if identifier["type"] == "ip" else "name")


def _reusable(tls_dir: Path, state: dict[str, Any], address: str,
              require_hostname: bool) -> Certificate | None:
    """Готовый сертификат, пригодный без сети: срок > суток, тот же адрес, ключ к нему."""
    meta = state.get("cert")
    cert_path, key_path = tls_dir / CERT_FILE, tls_dir / KEY_FILE
    if not isinstance(meta, dict) or meta.get("ip") != address:
        return None
    if require_hostname and meta.get("kind") != "name":
        return None
    try:
        info = inspect_certificate(cert_path.read_bytes())
        if info.not_after - time.time() <= REUSE_MARGIN:
            return None
        if meta.get("host", "").lower() not in info.sans:
            return None
        if info.pubkey.strip() != public_key_of(key_path):
            return None
    except (OSError, AcmeError):
        return None
    return Certificate(str(meta["host"]), cert_path, key_path, info.not_after, info.issuer,
                       str(meta.get("kind", "")))


def ensure_certificate(listener: socket.socket, tls_dir: Path | str, *,
                       require_hostname: bool = False, directory: str = LETSENCRYPT_DIRECTORY,
                       ca_file: str | None = None, net: HostInfo | None = None) -> Certificate:
    """Возвращает действующий сертификат для страницы возврата, при нужде выпускает новый.

    Args:
        listener: слушающий сокет порта 443; на время проверки отвечает на неё, не закрывается.
        tls_dir: каталог сертификатов (создаётся 0700).
        require_hostname: нужен именно сертификат на имя (Airtable, ClickUp принимают только
            адрес возврата с именем); на IP не откатываемся.
        directory: каталог ACME; боевой Let's Encrypt по умолчанию, staging/Pebble — явно.
        ca_file: доверенный корень для каталога (только Pebble); обычно None.
        net: сведения о хосте; подменяется только в тестах.

    Returns:
        Certificate(host, cert, key, ...).

    Raises:
        AcmeError: не вышло; текст короткий, без секретов.
    """
    tls = Path(tls_dir)
    net = net or HostInfo()
    total = Deadline(TOTAL_BUDGET)  # ожидание блокировки тоже входит в общий срок
    prepare_dir(tls)
    lock = _Lock(tls, total)
    try:
        return _ensure_locked(listener, tls, require_hostname, directory, ca_file, net, total)
    finally:
        lock.release()


def _ensure_locked(listener: socket.socket, tls: Path, require_hostname: bool, directory: str,
                   ca_file: str | None, net: HostInfo, total: "Deadline") -> Certificate:
    address = net.local_ip()
    state = load_state(tls)
    cached = _reusable(tls, state, address, require_hostname)
    if cached is not None:
        return cached
    now = time.time()
    failed = state.get("all_fail")
    if isinstance(failed, dict) and failed.get("until", 0) > now and failed.get("ip") == address \
            and bool(failed.get("require_hostname")) == require_hostname:
        raise AcmeError("недавняя попытка не удалась; повтор позже")

    reasons: list[str] = []
    name_fail = state.get("name_fail")
    name_blocked = isinstance(name_fail, dict) and name_fail.get("until", 0) > now \
        and name_fail.get("ip") == address
    host: str | None = None
    name_refused = bool(name_blocked)  # отказ по имени уже помнится: час памяти обновляем
    if name_blocked:
        reasons.append("по имени недавно не вышло")
    else:
        host, why = find_hostname(net, address)
        if host is None:
            reasons.append(why)
    if host is not None:
        identifier = {"type": "dns", "value": host}
        try:
            cert = _issue(listener, tls, identifier, directory, ca_file,
                          min(NAME_BUDGET, total.remaining()))
            return _remember(tls, state, cert, address)
        except AcmeError as exc:
            log.warning("сертификат на имя не выдан: %s", exc)
            reasons.append(str(exc))
            name_refused = isinstance(exc, AcmeRefused)
            if name_refused:  # только отказ ACME; сбой сети не запоминаем
                state["name_fail"] = {"ip": address, "until": now + NAME_FAIL_MEMORY}
                save_state(tls, state)
    if require_hostname:
        _remember_total_failure(tls, state, address, require_hostname, name_refused)
        raise AcmeError("нужен сертификат на имя: " + "; ".join(reasons))
    try:
        cert = _issue(listener, tls, {"type": "ip", "value": address}, directory, ca_file,
                      total.remaining())
    except AcmeError as exc:
        log.warning("сертификат на IP не выдан: %s", exc)
        _remember_total_failure(tls, state, address, require_hostname,
                                isinstance(exc, AcmeRefused))
        raise AcmeError("; ".join([*reasons, str(exc)])) from exc
    return _remember(tls, state, cert, address)


def _remember(tls: Path, state: dict[str, Any], cert: Certificate, address: str) -> Certificate:
    state["cert"] = {"host": cert.host, "kind": cert.kind, "ip": address,
                     "not_after": cert.not_after}
    state.pop("all_fail", None)
    save_state(tls, state)
    return cert


def _remember_total_failure(tls: Path, state: dict[str, Any], address: str,
                            require_hostname: bool, refused: bool) -> None:
    """Полная неудача запоминается на час, только если ACME сам отказал."""
    if not refused:
        return
    state["all_fail"] = {"ip": address, "until": time.time() + ALL_FAIL_MEMORY,
                         "require_hostname": require_hostname}
    save_state(tls, state)


# ── Ручная проба ─────────────────────────────────────────────────────────────
def _main(argv: list[str]) -> int:
    """`--staging`: выпуск на staging Let's Encrypt; печатает имя, срок и издателя."""
    if argv != ["--staging"]:
        print("использование: python3 direct_acme.py --staging", file=sys.stderr)
        return 2
    import direct_page  # рядом лежащий модуль

    work = Path(tempfile.mkdtemp(prefix="labops-acme-probe-"))
    try:
        listener = direct_page.open_port()
        try:
            cert = ensure_certificate(listener, work / "tls", directory=STAGING_DIRECTORY)
        finally:
            listener.close()
        expires = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(cert.not_after))
        print(f"имя: {cert.host}\nсрок: {expires}\nиздатель: {cert.issuer}")
        return 0
    except (AcmeError, direct_page.PortError) as exc:
        print(f"не вышло: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
