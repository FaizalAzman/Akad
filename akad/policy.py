"""Operator-side security policy for the dataset readers.

A contract says where its data is. The operator who runs Akad decides what a
contract may reach: which environment variables it may interpolate, which
locations it may read, and which connection and catalog options it may set.
The policy never comes from a contract. It comes from ``AKAD_*`` environment
variables (:meth:`SecurityPolicy.from_env`) or from a :class:`SecurityPolicy`
passed to :class:`akad.DataContractValidator` or :func:`akad.validate`.

Readers look the policy up with :func:`current_policy`, so a custom reader
registered with :func:`akad.register_reader` can apply the same checks without
any change to the :class:`~akad.readers.base.DataReader` interface.
"""
from __future__ import annotations

import contextlib
import fnmatch
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit
from urllib.request import url2pathname

from akad.readers.base import DataReadError

ENV_ALLOWED_ENV_VARS = "AKAD_ALLOWED_ENV_VARS"
ENV_ALLOWED_LOCATIONS = "AKAD_ALLOWED_LOCATIONS"
ENV_ALLOW_URI_OPTIONS = "AKAD_ALLOW_URI_OPTIONS"
ENV_ALLOWED_CONNECTION_PARAMS = "AKAD_ALLOWED_CONNECTION_PARAMS"
ENV_ALLOW_ICEBERG_CATALOG_OVERRIDES = "AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES"

REDACTED = "[REDACTED]"

# Prefix of a run-level error caused by the policy. Such messages are built
# from the contract's own text and the policy, never from data, so redaction
# keeps them: they say which setting to change.
POLICY_REFUSAL = "Refused by the security policy"

# Iceberg catalog property keys that make pyiceberg import a class by name.
# Refused always: no policy setting allows them from a contract.
_ICEBERG_FORBIDDEN = ("impl",)

# Iceberg catalog property keys that say where the catalog or its storage is,
# or how to authenticate to it. A contract that sets them can send the
# operator's stored catalog credentials to a host of its choice, so they are
# refused unless the operator allows catalog overrides.
_ICEBERG_SENSITIVE = (
    "uri", "url", "endpoint", "warehouse", "proxy", "signer", "header",
    "credential", "token", "auth", "secret", "password", "kerberos", "role",
    "access-key", "account-key", "key-id", "ssl", "tls",
)

# SQLAlchemy backends whose "database" part is a local file path.
_FILE_BACKENDS = ("sqlite", "duckdb")

_TRUE = ("1", "true", "yes", "on")


class SecurityPolicyError(DataReadError):
    """A contract asked for something the operator's security policy does not allow."""


def _patterns(value: Iterable[str] | str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    items = value.split(",") if isinstance(value, str) else value
    return tuple(s.strip() for s in items if s and s.strip())


@dataclass(frozen=True)
class SecurityPolicy:
    """What a contract may reach. Set by the operator, never by a contract.

    The default refuses every ``${VAR}`` interpolation, URI options and
    embedded credentials in Parquet locations, query parameters in SQL
    connection strings, and connection or credential keys in Iceberg
    ``catalog_properties``. It reads any location.

    Fields:

    - ``allowed_env_vars``: ``fnmatch`` patterns (case-sensitive) of
      environment variable names a contract may interpolate with ``${NAME}``.
    - ``allowed_locations``: location prefixes a contract may read, local
      directories (``/data/sales``) or URIs (``s3://bucket/sales``). A prefix
      matches whole path segments. ``None`` allows any location.
    - ``allow_uri_options``: allow URI query options
      (``?endpoint_override=...``) and embedded credentials
      (``s3://key:secret@bucket``) in Parquet locations.
    - ``allowed_connection_query_params``: ``fnmatch`` patterns of query
      parameter names a contract may write in a SQL connection string
      (``?sslmode=require``). Parameters that come from the value of an
      allowed environment variable are the operator's and always pass.
    - ``allow_iceberg_catalog_overrides``: allow ``catalog_properties`` keys
      that set where the catalog is or how to authenticate (``uri``,
      ``credential``, ``token``, ...). Keys containing ``impl`` are refused
      always.

    Build it from ``AKAD_*`` environment variables with :meth:`from_env`.
    """

    allowed_env_vars: tuple[str, ...] = ()
    allowed_locations: tuple[str, ...] | None = None
    allow_uri_options: bool = False
    allowed_connection_query_params: tuple[str, ...] = ()
    allow_iceberg_catalog_overrides: bool = False
    _local_prefixes: tuple[str, ...] = field(default=(), init=False, repr=False, compare=False)
    _remote_prefixes: tuple[tuple[str, str, tuple[str, ...]], ...] = field(
        default=(), init=False, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        # Accept lists or a comma-separated string, store tuples so the
        # policy stays hashable and cannot be changed after it is built.
        object.__setattr__(self, "allowed_env_vars", _patterns(self.allowed_env_vars))
        object.__setattr__(
            self, "allowed_connection_query_params", _patterns(self.allowed_connection_query_params),
        )
        if self.allowed_locations is not None:
            prefixes = _patterns(self.allowed_locations)
            local: list[str] = []
            remote: list[tuple[str, str, tuple[str, ...]]] = []
            for prefix in prefixes:
                parsed = _parse_location(prefix)
                if parsed[0] == "local":
                    local.append(parsed[1])
                else:
                    remote.append((parsed[0], parsed[1], parsed[2]))
            object.__setattr__(self, "allowed_locations", prefixes)
            object.__setattr__(self, "_local_prefixes", tuple(local))
            object.__setattr__(self, "_remote_prefixes", tuple(remote))

    # ── construction ────────────────────────────────────────────────────

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SecurityPolicy:
        """Build the policy from ``AKAD_*`` environment variables.

        ``AKAD_ALLOWED_ENV_VARS`` and ``AKAD_ALLOWED_CONNECTION_PARAMS`` take
        comma-separated names or patterns, ``AKAD_ALLOWED_LOCATIONS`` takes
        comma-separated prefixes (unset or empty: any location), and
        ``AKAD_ALLOW_URI_OPTIONS`` and ``AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES``
        take ``1``/``true``/``yes``.
        """
        env = os.environ if environ is None else environ
        locations = _patterns(env.get(ENV_ALLOWED_LOCATIONS))
        return cls(
            allowed_env_vars=_patterns(env.get(ENV_ALLOWED_ENV_VARS)),
            allowed_locations=locations or None,
            allow_uri_options=env.get(ENV_ALLOW_URI_OPTIONS, "").strip().lower() in _TRUE,
            allowed_connection_query_params=_patterns(env.get(ENV_ALLOWED_CONNECTION_PARAMS)),
            allow_iceberg_catalog_overrides=(
                env.get(ENV_ALLOW_ICEBERG_CATALOG_OVERRIDES, "").strip().lower() in _TRUE
            ),
        )

    @classmethod
    def unrestricted(cls) -> SecurityPolicy:
        """A policy that allows everything except Iceberg ``*impl*`` keys.

        Use it only where the contract author and the operator are the same
        person, for example on a developer machine.
        """
        return cls(
            allowed_env_vars=("*",),
            allowed_locations=None,
            allow_uri_options=True,
            allowed_connection_query_params=("*",),
            allow_iceberg_catalog_overrides=True,
        )

    # ── environment variables ───────────────────────────────────────────

    def env_var_allowed(self, name: str) -> bool:
        """True if a contract may interpolate ``${name}``."""
        return any(fnmatch.fnmatchcase(name, p) for p in self.allowed_env_vars)

    def check_env_vars(self, names: Iterable[str], field_name: str = "dataset.connection_string") -> None:
        """Raise :exc:`SecurityPolicyError` naming every variable not allowed."""
        refused = list(dict.fromkeys(n for n in names if not self.env_var_allowed(n)))
        if not refused:
            return
        listed = ", ".join(f"${{{n}}}" for n in refused)
        setting = ",".join(refused)
        raise SecurityPolicyError(
            f"{field_name} references {listed}, which the security policy does not allow. "
            f"A contract can read only environment variables the operator allows: "
            f"set {ENV_ALLOWED_ENV_VARS}={setting} where Akad runs (comma-separated names or "
            f"patterns such as DB_*), or pass SecurityPolicy(allowed_env_vars=({', '.join(map(repr, refused))},))."
        )

    # ── locations ───────────────────────────────────────────────────────

    def check_location(self, location: str, field_name: str = "dataset.location") -> None:
        """Check a file path or URI the contract wants read.

        Refuses URI query options and embedded credentials unless
        ``allow_uri_options`` is set, and anything outside
        ``allowed_locations`` when that is set. Messages never quote the
        location's credentials or option values.
        """
        if "://" in location:
            parts = urlsplit(location)
            if "@" in parts.netloc and not self.allow_uri_options:
                raise SecurityPolicyError(
                    f"{field_name} {safe_location(location)!r} embeds credentials (user:password@). "
                    "Contracts may not carry credentials; give the worker its credentials through its "
                    f"environment instead. To allow them anyway, the operator sets {ENV_ALLOW_URI_OPTIONS}=1."
                )
            if parts.query and not self.allow_uri_options:
                keys = sorted({k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}) or ["?"]
                raise SecurityPolicyError(
                    f"{field_name} {safe_location(location)!r} sets URI options ({', '.join(keys)}). "
                    "These change the filesystem client (for example endpoint_override sends requests, "
                    "signed with the worker's credentials, to another host), so a contract may not set "
                    f"them. To allow them, the operator sets {ENV_ALLOW_URI_OPTIONS}=1."
                )
        if self.allowed_locations is None:
            return
        try:
            _parse_location(location)
        except ValueError as exc:
            raise SecurityPolicyError(
                f"{field_name}: {exc}. Write the path without them; they are refused while "
                f"allowed locations ({ENV_ALLOWED_LOCATIONS}) are set."
            ) from None
        if not self.location_allowed(location):
            raise SecurityPolicyError(
                f"{field_name} {safe_location(location)!r} is outside the locations the security policy "
                f"allows ({', '.join(self.allowed_locations)}). The operator can add a prefix to "
                f"{ENV_ALLOWED_LOCATIONS} (comma-separated)."
            )

    def location_allowed(self, location: str) -> bool:
        """True if *location* lies under one of ``allowed_locations`` (or that is ``None``)."""
        if self.allowed_locations is None:
            return True
        try:
            kind, root, segments = _parse_location(location)
        except ValueError:
            return False
        if kind == "local":
            return any(_under_local(root, prefix) for prefix in self._local_prefixes)
        return any(
            kind == p_kind and root == p_root and segments[: len(p_segments)] == p_segments
            for p_kind, p_root, p_segments in self._remote_prefixes
        )

    # ── SQL ─────────────────────────────────────────────────────────────

    def check_connection_url(
        self,
        connection_string: str,
        from_operator: Sequence[bool] | None = None,
    ) -> None:
        """Check a resolved SQLAlchemy connection string.

        Refuses query parameters not in ``allowed_connection_query_params``
        and, when ``allowed_locations`` is set, file databases (SQLite,
        DuckDB) outside it.

        Only what the contract wrote is checked. ``from_operator[i]`` is True
        when character *i* came from the value of an allowed environment
        variable (see :func:`akad.secrets.interpolate_env_vars`). A query
        parameter or database path made only of such characters is the
        operator's and passes. ``None`` treats every character as written by
        the contract. A string SQLAlchemy cannot parse is left for
        ``create_engine`` to reject.
        """
        from sqlalchemy.engine import make_url

        try:
            url = make_url(connection_string)
        except Exception:
            return

        def written_by_contract(start: int, end: int) -> bool:
            return from_operator is None or not all(from_operator[start:end])

        refused = [
            key for key in _contract_query_keys(connection_string, url.query, written_by_contract)
            if not any(fnmatch.fnmatchcase(key, p) for p in self.allowed_connection_query_params)
        ]
        if refused:
            refused = sorted(set(refused))
            raise SecurityPolicyError(
                f"dataset.connection_string sets query parameter(s) {', '.join(refused)}, which the "
                "security policy does not allow. Query parameters go to the database driver and can "
                "change what it does (for example MySQL local_infile). Put them in the operator's "
                f"environment variable instead, or have the operator set "
                f"{ENV_ALLOWED_CONNECTION_PARAMS}={','.join(refused)}."
            )
        database = url.database
        match = _SQLALCHEMY_URL.match(connection_string)
        database_written = (
            match is None or match.group("database") is None or written_by_contract(*match.span("database"))
        )
        if (
            self.allowed_locations is not None
            and url.get_backend_name() in _FILE_BACKENDS
            and database
            and database != ":memory:"
            and database_written
            and not self.location_allowed(database)
        ):
            raise SecurityPolicyError(
                f"dataset.connection_string opens a {url.get_backend_name()} database file outside the "
                f"locations the security policy allows ({', '.join(self.allowed_locations)}). The "
                f"operator can add a prefix to {ENV_ALLOWED_LOCATIONS} (comma-separated)."
            )

    # ── Iceberg ─────────────────────────────────────────────────────────

    def check_catalog_properties(self, properties: Mapping[str, Any] | None) -> None:
        """Check Iceberg ``catalog_properties`` from a contract. Names keys only, never values."""
        if not properties:
            return
        keys = list(_flatten_keys(properties))
        forbidden = [k for k in keys if any(word in _norm_key(k) for word in _ICEBERG_FORBIDDEN)]
        if forbidden:
            raise SecurityPolicyError(
                f"dataset.catalog_properties sets {', '.join(forbidden)}. Keys containing 'impl' make "
                "pyiceberg import and run a class the contract names, so a contract may never set them. "
                "Configure custom catalog classes in the operator's .pyiceberg.yaml or "
                "PYICEBERG_CATALOG__* environment variables."
            )
        if self.allow_iceberg_catalog_overrides:
            return
        sensitive = [k for k in keys if any(word in _norm_key(k) for word in _ICEBERG_SENSITIVE)]
        if sensitive:
            raise SecurityPolicyError(
                f"dataset.catalog_properties sets {', '.join(sensitive)}. These say where the catalog is "
                "or how to authenticate, and would override the operator's catalog configuration (and "
                "could send its stored credentials elsewhere). Define the catalog in .pyiceberg.yaml or "
                "PYICEBERG_CATALOG__* and refer to it with catalog_name, or have the operator set "
                f"{ENV_ALLOW_ICEBERG_CATALOG_OVERRIDES}=1."
            )


# ── policy in effect ─────────────────────────────────────────────────────────

_CURRENT: ContextVar[SecurityPolicy | None] = ContextVar("akad_security_policy", default=None)


def current_policy() -> SecurityPolicy:
    """The policy in effect: the one set by :func:`use_policy` (as
    :func:`akad.validate` does), else :meth:`SecurityPolicy.from_env`."""
    policy = _CURRENT.get()
    return policy if policy is not None else SecurityPolicy.from_env()


@contextlib.contextmanager
def use_policy(policy: SecurityPolicy) -> Iterator[SecurityPolicy]:
    """Make *policy* the one readers see inside the ``with`` block (this thread or task only)."""
    token = _CURRENT.set(policy)
    try:
        yield policy
    finally:
        _CURRENT.reset(token)


# ── helpers ──────────────────────────────────────────────────────────────────

def safe_location(location: str | None) -> str:
    """*location* with URI credentials and query option values replaced by ``[REDACTED]``.

    ``s3://AK:SK@bucket/k?secret_key=x`` becomes
    ``s3://[REDACTED]@bucket/k?secret_key=[REDACTED]``. Plain paths are returned as is.
    """
    if not location:
        return ""
    if "://" not in location:
        return location
    scheme, _, rest = location.partition("://")
    end = min((i for i in (rest.find(c) for c in "/?#") if i >= 0), default=len(rest))
    authority, tail = rest[:end], rest[end:]
    if "@" in authority:
        authority = f"{REDACTED}@{authority.rpartition('@')[2]}"
    path, sep, query = tail.partition("?")
    if sep:
        keys = [k for k, _ in parse_qsl(query.partition("#")[0], keep_blank_values=True)]
        query = "&".join(f"{k}={REDACTED}" for k in keys) if keys else REDACTED
    return f"{scheme}://{authority}{path}{sep}{query}"


def scrub(text: str, secrets: Iterable[str]) -> str:
    """Replace every string in *secrets* found in *text* with ``[REDACTED]``.

    Strings shorter than four characters are skipped: they are not useful
    secrets, and replacing them everywhere would make the message unreadable.
    """
    for secret in sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def location_secrets(location: str) -> list[str]:
    """The parts of a URI that :func:`safe_location` hides, for :func:`scrub`."""
    if "://" not in location:
        return []
    parts = urlsplit(location)
    found = [location]
    if "@" in parts.netloc:
        userinfo = parts.netloc.rpartition("@")[0]
        found += [userinfo, *userinfo.split(":", 1), unquote(userinfo)]
    found += [v for _, v in parse_qsl(parts.query, keep_blank_values=True)]
    return found


# SQLAlchemy 2.0's own URL pattern (sqlalchemy.engine.url._parse_url), so the
# query part found here is the one SQLAlchemy passes to the driver.
_SQLALCHEMY_URL = re.compile(
    r"""
        (?P<name>[\w\+]+)://
        (?:
            (?P<username>[^:/]*)
            (?::(?P<password>[^@]*))?
        @)?
        (?:
            (?:
                \[(?P<ipv6host>[^/\?]+)\] |
                (?P<ipv4host>[^/:\?]+)
            )?
            (?::(?P<port>[^/\?]*))?
        )?
        (?:/(?P<database>[^\?]*))?
        (?:\?(?P<query>.*))?
        """,
    re.X,
)


def _contract_query_keys(
    connection_string: str,
    parsed_query: Mapping[str, Any],
    written_by_contract: Callable[[int, int], bool],
) -> list[str]:
    """Names of the query parameters whose name contains contract-written text."""
    match = _SQLALCHEMY_URL.match(connection_string)
    if match is None:
        # Not the shape SQLAlchemy parses with its pattern: check every key.
        return list(parsed_query)
    query = match.group("query")
    if query is None:
        return []
    keys: list[str] = []
    pos = match.start("query")
    for segment in query.split("&"):
        pairs = parse_qsl(segment)  # what SQLAlchemy keeps: no blank values
        name_end = pos + len(segment.partition("=")[0])
        if pairs and written_by_contract(pos, name_end):
            keys.append(pairs[0][0])
        pos += len(segment) + 1
    return keys


def catalog_secrets(properties: Mapping[str, Any] | None) -> list[str]:
    """String values of sensitive Iceberg catalog properties, for :func:`scrub`."""
    found: list[str] = []
    for key, value in (properties or {}).items():
        if isinstance(value, Mapping):
            found += catalog_secrets(value)
        elif isinstance(value, str) and any(word in _norm_key(str(key)) for word in _ICEBERG_SENSITIVE):
            found.append(value)
    return found


def _norm_key(key: str) -> str:
    return key.lower().replace("_", "-")


def _flatten_keys(properties: Mapping[str, Any], prefix: str = "") -> Iterator[str]:
    for key, value in properties.items():
        name = f"{prefix}{key}"
        yield name
        if isinstance(value, Mapping):
            yield from _flatten_keys(value, f"{name}.")


_SEGMENT_SPLIT = re.compile(r"[\\/]")


def _local_root(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _parse_location(location: str) -> tuple[str, str, tuple[str, ...]]:
    """Split a location for prefix matching: ``("local", real_path, ())`` or
    ``(scheme, host, path_segments)``. Raises ValueError for a remote path
    with ``.`` or ``..`` segments, which object stores do not resolve the way
    the prefix check would."""
    if "://" not in location:
        return "local", _local_root(location), ()
    parts = urlsplit(location)
    scheme = parts.scheme.lower()
    host = parts.netloc.rpartition("@")[2]
    if scheme == "file" and host in ("", "localhost"):
        return "local", _local_root(url2pathname(parts.path)), ()
    segments = tuple(s for s in _SEGMENT_SPLIT.split(unquote(parts.path)) if s)
    if any(s in (".", "..") for s in segments):
        raise ValueError(f"location path may not contain '.' or '..' segments: {safe_location(location)!r}")
    return scheme, host, segments


def _under_local(path: str, prefix: str) -> bool:
    try:
        return os.path.commonpath([path, prefix]) == prefix
    except ValueError:  # different drives on Windows
        return False
