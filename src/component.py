import json
import logging
import os
import shutil
import gc
import csv
import time
import copy
import multiprocessing

from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
    PRAGUE_TZ_SAFE = ZoneInfo("Europe/Prague")
except Exception:  # noqa – Python < 3.9 nebo chybějící tzdata
    PRAGUE_TZ_SAFE = None

from keboola.component.base import ComponentBase
from keboola.component.exceptions import UserException
from keboola.csvwriter import ElasticDictWriter

from client.os_client import OpenSearchClient
from legacy_client.legacy_es_client import LegacyClient
from client.ssh_utils import SomeSSHException, get_private_key
from sshtunnel import SSHTunnelForwarder, BaseSSHTunnelForwarderError
from opensearchpy import OpenSearch

# Configuration keys
KEY_GROUP_DB = 'db'
KEY_DB_HOSTNAME = 'hostname'
KEY_DB_PORT = 'port'
KEY_QUERY = 'request_body'
KEY_INDEX_NAME = 'index_name'
KEY_STORAGE_TABLE = 'storage_table'
KEY_PRIMARY_KEYS = 'primary_keys'
KEY_INCREMENTAL = 'incremental'
KEY_GROUP_AUTH = 'authentication'
KEY_AUTH_TYPE = 'auth_type'
KEY_USERNAME = 'username'
KEY_PASSWORD = '#password'
KEY_API_KEY_ID = 'api_key_id'
KEY_API_KEY = '#api_key'
KEY_BEARER = '#bearer'
KEY_SCHEME = 'scheme'
KEY_TIME_WINDOW = 'time_window_minutes'
KEY_SIZE = 'size'
KEY_DAILY_COUNTS = "daily_counts"
KEY_GROUP_DATE = 'date'
KEY_DATE_APPEND = 'append_date'
KEY_DATE_FORMAT = 'format'
KEY_DATE_SHIFT = 'shift'
KEY_DATE_TZ = 'time_zone'
DATE_PLACEHOLDER = '{{date}}'
DEFAULT_DATE = '5 minutes'
DEFAULT_DATE_FORMAT = '%Y-%m-%d'
DEFAULT_TZ = 'UTC'

KEY_SSH = "ssh_options"
KEY_USE_SSH = "enabled"
KEY_SSH_KEYS = "keys"
KEY_SSH_PRIVATE_KEY = "#private"
KEY_SSH_USERNAME = "user"
KEY_SSH_TUNNEL_HOST = "sshHost"
KEY_SSH_TUNNEL_PORT = "sshPort"

LOCAL_BIND_ADDRESS = "127.0.0.1"
RSA_HEADER = "-----BEGIN RSA PRIVATE KEY-----"
PRAGUE_TZ = PRAGUE_TZ_SAFE

REQUIRED_PARAMETERS = [KEY_GROUP_DB]

# ---------------------------------------------------------------------------
# Paralelní stahování (volitelné). Bez skupiny "parallel" nebo s workers = 1
# komponenta funguje přesně jako dřív (jeden scroll, ElasticDictWriter).
# ---------------------------------------------------------------------------
KEY_PARALLEL = "parallel"              # skupina parametrů
KEY_PARALLEL_WORKERS = "workers"       # počet procesů; 1 = původní chování (jedno vlákno)
KEY_PARALLEL_SLICES = "slices"         # starý název parametru workers (zpětná kompatibilita)
KEY_PARALLEL_WINDOW = "window_minutes"  # délka časového úseku pro jeden úkol (výchozí 60)
KEY_PARALLEL_HEADERS = "part_headers"  # True = hlavička v každém partu (jen lokálně, NE pro Keboolu)
KEY_PARALLEL_COLUMNS = "columns"       # volitelný pevný seznam sloupců
KEY_PARALLEL_SAMPLE = "sample_size"    # kolik dokumentů projít pro zjištění sloupců
KEY_PARALLEL_ON_NEW = "on_new_columns"  # "fail" | "ignore"
KEY_PARALLEL_MAX_BYTES = "max_part_bytes"  # 0 = jeden výstupní soubor (výchozí); >0 = party po max. N bajtech
DEFAULT_MAX_PART_BYTES = 0
KEY_PARALLEL_DATE_SUFFIX = "date_suffix"  # True = název výstupu + _YYYYMMDD-YYYYMMDD (jen lokálně)
KEY_PARALLEL_VERIFY = "verify_counts"          # True = po každém úseku porovnat počet s OpenSearch count
KEY_PARALLEL_FAIL_MISMATCH = "fail_on_count_mismatch"  # True = při nesouladu skončit chybou
KEY_TIMEOUT = "timeout_seconds"
KEY_HTTP_COMPRESS = "http_compress"
KEY_PARALLEL_BACKEND = "backend"  # "auto" (Keboola = vlákna, lokálně = procesy) | "thread" | "process"
KEY_PROGRESS_LOG = "progress_log_every"  # průběžný výpis po N dokumentech; 0 = vypnuto
DEFAULT_PROGRESS_LOG = 100000

csv.field_size_limit(10 * 1024 * 1024)


class FastOpenSearchClient(OpenSearchClient):
    """OpenSearchClient s nastavitelným timeoutem, kompresí a uklízením scrollu."""

    def __init__(self, hosts: list, scheme: str = None, http_auth: tuple = None, api_key: tuple = None,
                 timeout: int = 30, http_compress: bool = False):
        options = {"hosts": hosts, "timeout": timeout, "retry_on_timeout": True, "max_retries": 5,
                   "http_compress": http_compress}
        if scheme == "https":
            options.update({"verify_certs": False, "ssl_show_warn": False})
        if http_auth:
            options.update({"http_auth": http_auth})
        elif api_key:
            options.update({"api_key": api_key})
        OpenSearch.__init__(self, **options)

    def extract_data(self, index_name: str, query: dict, scroll_size: int = 1000):
        response = self.search(index=index_name, size=scroll_size, scroll="5m", body=query)
        scroll_id = response.get("_scroll_id")
        # počet dokumentů ve snímku dat, se kterým scroll pracuje (jen s track_total_hits = přesný)
        total = response.get("hits", {}).get("total")
        if isinstance(total, dict):
            total = total.get("value") if total.get("relation", "eq") == "eq" else None
        self.last_snapshot_total = total
        # Scroll se ručně neruší (účet na to nemá právo -> 403); OpenSearch ho smaže sám po 5 min.
        while response["hits"]["hits"]:
            for r in self._process_response(response):
                yield r
            response = self.scroll(scroll_id=scroll_id, scroll="5m")
            scroll_id = response.get("_scroll_id", scroll_id)


def _find_range(obj, field="@timestamp"):
    """Najde v dotazu (i vnořeně v bool/filter/must) podmínku range pro dané pole."""
    if isinstance(obj, dict):
        rng = obj.get("range")
        if isinstance(rng, dict) and isinstance(rng.get(field), dict):
            return rng[field]
        for v in obj.values():
            found = _find_range(v, field)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_range(v, field)
            if found:
                return found
    return None


def build_date_suffix(query, field="@timestamp"):
    """
    Vrátí např. '_20261001-20261003' podle range filtru.
    Konec 'lt' (nebo 'lte' přesně o půlnoci) se bere jako předchozí den,
    tj. gte 2026-10-01 / lt 2026-10-04 -> _20261001-20261003.
    Pro relativní data (now-1d apod.) vrátí None.
    """
    from datetime import timedelta
    rng = _find_range(query, field)
    if not rng:
        return None
    start = rng.get("gte", rng.get("gt"))
    end_key = "lt" if "lt" in rng else "lte"
    end = rng.get(end_key)
    if not (isinstance(start, str) and isinstance(end, str)):
        return None
    try:
        d_from = datetime.fromisoformat(start.replace("Z", "")[:19])
        d_to = datetime.fromisoformat(end.replace("Z", "")[:19])
    except ValueError:
        return None
    if (d_to.hour, d_to.minute, d_to.second) == (0, 0, 0) and d_to > d_from:
        d_to = d_to - timedelta(days=1)
    return f"_{d_from:%Y%m%d}-{d_to:%Y%m%d}"


def make_client(cfg: dict) -> FastOpenSearchClient:
    return FastOpenSearchClient(**cfg)


# ---------------------------------------------------------------------------
# Paralelní stahování podle časových úseků
#  - rozsah @timestamp z dotazu se rozdělí na úseky (window_minutes)
#  - každý proces stahuje celé úseky obyčejným scrollem (stejně rychle jako původní verze)
#  - řádky posílá hlavnímu procesu, který je zapisuje do souborů po max. 2 GB
#    => počet souborů ~ celková velikost / 2 GB, ne počet procesů ani úseků
# ---------------------------------------------------------------------------
_WORKER_QUEUE = None
CHUNK_BYTES = 1024 * 1024  # velikost dávky posílané zapisovači (malá kvůli paměti v Keboole)


class _Stopped(Exception):
    """Hlavní proces/vlákno ukončilo stahování (chyba jinde) – worker má skončit."""


def _put(q, item, stop=None):
    """put do fronty; u vláken s pravidelnou kontrolou, zda se nemá skončit (aby nic nezůstalo viset)."""
    if stop is None:
        q.put(item)
        return
    import queue as queue_mod
    while True:
        try:
            q.put(item, timeout=1)
            return
        except queue_mod.Full:
            if stop.is_set():
                raise _Stopped()


def memory_info():
    """' (memory N MB)' podle RSS procesu, pokud je k dispozici psutil."""
    try:
        import psutil
        return f" (memory {psutil.Process().memory_info().rss / 1024 / 1024:.0f} MB)"
    except Exception:  # noqa
        return ""


def _init_worker(queue):
    global _WORKER_QUEUE
    _WORKER_QUEUE = queue
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("opensearch").setLevel(logging.WARNING)
    csv.field_size_limit(10 * 1024 * 1024)


def _parse_dt(value):
    return datetime.fromisoformat(str(value).replace("Z", "")[:19])


_DATE_MATH_RE = None


def resolve_date_math(value, tz_name=None, now_utc=None):
    """
    Převede relativní datum ve formátu OpenSearch date math na pevné datum (bez zóny, v čase tz_name).
    Podporuje: now, now-25h, now+1d, now-1d/d, now/h, kombinace (now-1d-6h/h).
    Jednotky: y, M, w, d, h, H, m, s. Zaokrouhlení /X zaokrouhluje dolů (pro gte/lt i lte se chová jako
    začátek jednotky – stejně jako u gte; u lte je proto vhodnější použít lt).
    Hodnota, která nezačíná 'now', se vrátí beze změny.
    """
    import re
    from datetime import timedelta, timezone
    global _DATE_MATH_RE
    if not isinstance(value, str) or not value.strip().lower().startswith("now"):
        return value
    if _DATE_MATH_RE is None:
        _DATE_MATH_RE = re.compile(r"([+-])(\d+)([yMwdhHms])|/([yMwdhHms])")
    expr = value.strip()[3:]
    tz = timezone.utc
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
        except Exception:  # noqa
            raise UserException(f"Unknown time_zone '{tz_name}' in the range filter.")
    now = (now_utc or datetime.now(timezone.utc)).astimezone(tz)

    pos = 0
    dt = now
    for m in _DATE_MATH_RE.finditer(expr):
        if m.start() != pos:
            raise UserException(f"Unsupported date math expression: '{value}'.")
        pos = m.end()
        if m.group(4):  # zaokrouhlení
            u = m.group(4)
            if u == "y":
                dt = dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
            elif u == "M":
                dt = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            elif u == "w":
                dt = (dt - timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            elif u == "d":
                dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
            elif u in ("h", "H"):
                dt = dt.replace(minute=0, second=0, microsecond=0)
            elif u == "m":
                dt = dt.replace(second=0, microsecond=0)
            elif u == "s":
                dt = dt.replace(microsecond=0)
            dt = dt.replace(tzinfo=None).replace(tzinfo=tz)  # znovu přiřadit zónu (změna času)
            continue
        sign = 1 if m.group(1) == "+" else -1
        n, u = int(m.group(2)) * sign, m.group(3)
        if u in ("h", "H", "m", "s"):
            # absolutní posun (v UTC) – správně i přes změnu letního času
            sec = {"h": 3600, "H": 3600, "m": 60, "s": 1}[u] * n
            dt = (dt.astimezone(timezone.utc) + timedelta(seconds=sec)).astimezone(tz)
        else:
            # kalendářní posun v místním čase
            naive = dt.replace(tzinfo=None)
            if u == "d":
                naive += timedelta(days=n)
            elif u == "w":
                naive += timedelta(weeks=n)
            else:
                months = n * (12 if u == "y" else 1)
                y, mo = divmod(naive.month - 1 + months, 12)
                import calendar
                year, month = naive.year + y, mo + 1
                day = min(naive.day, calendar.monthrange(year, month)[1])
                naive = naive.replace(year=year, month=month, day=day)
            dt = naive.replace(tzinfo=tz)
    if pos != len(expr):
        raise UserException(f"Unsupported date math expression: '{value}'.")
    return dt.replace(tzinfo=None, microsecond=0).isoformat()


def resolve_relative_range(query, field="@timestamp", now_utc=None):
    """V kopii dotazu nahradí relativní hranice rozsahu pevnými daty. Vrací (dotaz, popis změny nebo None)."""
    q = copy.deepcopy(query)
    rng = _find_range(q, field)
    if not rng:
        return q, None
    tz_name = rng.get("time_zone")
    changes = []
    for k in ("gte", "gt", "lte", "lt"):
        v = rng.get(k)
        if isinstance(v, str) and v.strip().lower().startswith("now"):
            rng[k] = resolve_date_math(v, tz_name, now_utc)
            changes.append(f"{k}: {v} -> {rng[k]}")
    return q, (", ".join(changes) + f" (time_zone {tz_name or 'UTC'})") if changes else None


def split_time_windows(query, window_minutes, field="@timestamp"):
    """Vrátí seznam dotazů – jeden na každý časový úsek. Hranice se nepřekrývají."""
    from datetime import timedelta
    rng = _find_range(query, field)
    if not rng:
        raise UserException(f"Parallel mode needs a range filter on '{field}' in request_body.")
    start = rng.get("gte", rng.get("gt"))
    end_key = "lt" if "lt" in rng else "lte"
    end = rng.get(end_key)
    try:
        d_from, d_to = _parse_dt(start), _parse_dt(end)
    except (TypeError, ValueError):
        raise UserException(f"Parallel mode needs absolute dates or 'now'-based date math in the '{field}' "
                            f"range (got gte={start}, {end_key}={end}).")
    if d_to <= d_from:
        raise UserException("Range end must be after range start.")

    step = timedelta(minutes=window_minutes)
    windows = []
    cur = d_from
    while cur < d_to:
        nxt = min(cur + step, d_to)
        q = copy.deepcopy(query)
        r = _find_range(q, field)
        for k in ("gte", "gt", "lte", "lt"):
            r.pop(k, None)
        r["gte"] = start if cur == d_from else cur.isoformat()
        if nxt == d_to:
            r[end_key] = end            # poslední úsek zachová původní konec (lt/lte)
        else:
            r["lt"] = nxt.isoformat()
        windows.append((cur.strftime("%Y-%m-%d %H:%M"), q))
        cur = nxt
    return windows


def extract_window_worker(window_label, client_cfg, index_name, query, page_size, columns, verify=True,
                          out_queue=None, stop=None):
    """Stáhne jeden časový úsek a posílá CSV řádky (bytes) do fronty hlavního procesu."""
    import io
    q = copy.deepcopy(query)
    q["size"] = page_size
    q.setdefault("sort", ["_doc"])
    if verify:
        q["track_total_hits"] = True  # přesný počet ve snímku scrollu pro kontrolu počtů
    q_out = out_queue if out_queue is not None else _WORKER_QUEUE
    known = set(columns)
    unknown = {}
    doc_count = 0
    try:
        if stop is not None and stop.is_set():
            return
        client = make_client(client_cfg)
        buf = io.StringIO()
        wr = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
        for doc in client.extract_data(index_name, q, page_size):
            for k in doc.keys() - known:
                unknown[k] = unknown.get(k, 0) + 1
            wr.writerow(doc)
            doc_count += 1
            if buf.tell() >= CHUNK_BYTES:
                _put(q_out, ("data", buf.getvalue().encode("utf-8")), stop)
                buf.seek(0)
                buf.truncate()
        if buf.tell():
            _put(q_out, ("data", buf.getvalue().encode("utf-8")), stop)
        expected = None
        if verify:
            # Počet ze stejného snímku dat jako scroll – logy, které přibudou během běhu (úseky blízko "teď"),
            # nezpůsobí falešný nesoulad. Bez přesného počtu ve snímku záložně samostatný count.
            snapshot = getattr(client, "last_snapshot_total", None)
            if snapshot is not None:
                expected = int(snapshot)
            else:
                expected = int(client.count(index=index_name, body={"query": q["query"]})["count"])
        _put(q_out, ("done", window_label, doc_count, unknown, expected), stop)
    except _Stopped:
        return
    except Exception as e:  # noqa
        import traceback
        try:
            _put(q_out, ("error", window_label, f"{e}\n{traceback.format_exc()}"), stop)
        except _Stopped:
            return


class RotatingPartWriter:
    """
    Zapisuje dávky bytes hlavním procesem.
     - single_file zadán: vše do jednoho souboru (výchozí – stejný výstup jako bez paralelizace),
     - jinak do part_001.csv, part_002.csv… ve složce out_dir, každý max. max_bytes.
    """

    def __init__(self, out_dir, suffix, header_bytes, max_bytes, single_file=None):
        self.single_file = single_file
        self.out_dir, self.suffix = out_dir, suffix
        self.header_bytes, self.max_bytes = header_bytes, max_bytes
        self.f = None
        self.size = 0
        self.file_no = 0

    def _open_next(self):
        if self.f:
            self.f.close()
        self.file_no += 1
        path = self.single_file or os.path.join(self.out_dir, f"part_{self.file_no:03d}{self.suffix}.csv")
        self.f = open(path, "wb")
        self.size = 0
        if self.header_bytes:
            self.f.write(self.header_bytes)
            self.size = len(self.header_bytes)

    def write(self, chunk: bytes):
        if self.f is None:
            self._open_next()
        if not self.single_file and self.max_bytes and self.size + len(chunk) > self.max_bytes \
                and self.size > len(self.header_bytes):
            self._open_next()
        self.f.write(chunk)
        self.size += len(chunk)

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


class Component(ComponentBase):
    def __init__(self):
        super().__init__()
        logging.getLogger("opensearch").setLevel(logging.WARNING)
        self.ssh_tunnel = None
        self.client_cfg = None
        self._parallel_sliced = False

    def build_query(self, params):
        """
        Builds the query for OpenSearch.

        - If request_body is provided and non-empty, use it as custom query.
        - If request_body is empty or missing, use a default range query.
        """
        if KEY_QUERY in params and params[KEY_QUERY]:
            if isinstance(params[KEY_QUERY], str):
                logging.info("Custom query provided as string, loading JSON.")
                query = json.loads(params[KEY_QUERY])
            else:
                logging.info("Custom query provided as object, using it directly.")
                query = params[KEY_QUERY]
            query.setdefault("size", params.get(KEY_SIZE, 1000))
            logging.info(f"Using custom query with size={query['size']}")
            return query

        # Default query fallback
        minutes = params.get(KEY_TIME_WINDOW, 5)
        size = params.get(KEY_SIZE, 1000)
        logging.info(
            f"No valid custom query provided, generating default query for the last {minutes} minutes with size={size}")
        return {
            "size": size,
            "query": {
                "range": {
                    "@timestamp": {
                        "gte": f"now-{minutes}m",
                        "lte": "now"
                    }
                }
            }
        }

    def get_client(self, params: dict) -> OpenSearchClient:
        auth_params = params.get(KEY_GROUP_AUTH)
        if not auth_params:
            return self.get_client_legacy(params)

        db_params = params.get(KEY_GROUP_DB)
        db_hostname = db_params.get(KEY_DB_HOSTNAME)
        db_port = db_params.get(KEY_DB_PORT)
        scheme = params.get(KEY_SCHEME, "http")

        if self.ssh_tunnel is not None and self.ssh_tunnel.is_active:
            local_host, local_port = self.ssh_tunnel.local_bind_address
            logging.info(f"SSH Tunnel is active. Using local_bind_address: {local_host}:{local_port}")
            db_hostname, db_port = local_host, local_port
        else:
            logging.info(f"SSH Tunnel is inactive or not configured, "
                         f"using direct connection to {db_hostname}:{db_port}")

        auth_type = auth_params.get(KEY_AUTH_TYPE, False)
        if auth_type not in ["basic", "api_key", "bearer", "no_auth"]:
            raise UserException(f"Invalid auth_type: {auth_type}")

        setup = {"host": db_hostname, "port": db_port, "scheme": scheme}

        logging.info(f"The component will use {auth_type} type authorization.")

        # Konfigurace klienta se ukládá, aby si ji mohly převzít paralelní procesy
        par = params.get(KEY_PARALLEL, {}) or {}
        client_cfg = {
            "hosts": [setup],
            "scheme": scheme,
            "timeout": int(par.get(KEY_TIMEOUT, params.get(KEY_TIMEOUT, 30))),
            "http_compress": bool(par.get(KEY_HTTP_COMPRESS, params.get(KEY_HTTP_COMPRESS, False))),
        }

        if auth_type == "basic":
            username = auth_params.get(KEY_USERNAME)
            password = auth_params.get(KEY_PASSWORD)
            if not (username and password):
                raise UserException("You must specify both username and password for basic type authorization")
            client_cfg["http_auth"] = (username, password)

        elif auth_type == "api_key":
            client_cfg["api_key"] = (auth_params.get(KEY_API_KEY_ID), auth_params.get(KEY_API_KEY))

        elif auth_type == "no_auth":
            pass

        else:
            raise UserException(f"Unsupported auth_type: {auth_type}")

        # Hlavní klient je stejný jako v původní verzi; client_cfg používají jen paralelní procesy
        self.client_cfg = client_cfg
        if auth_type == "basic":
            client = OpenSearchClient([setup], scheme, http_auth=client_cfg["http_auth"])
        elif auth_type == "api_key":
            client = OpenSearchClient([setup], scheme, api_key=client_cfg["api_key"])
        else:
            client = OpenSearchClient([setup], scheme)

        try:
            if not client.ping(error_trace=True):
                raise UserException(f"Connection to OpenSearch instance {db_hostname}:{db_port} failed.")
        except Exception as e:
            raise UserException(f"Connection to OpenSearch instance {db_hostname}:{db_port} failed. {str(e)}")

        return client

    @staticmethod
    def build_daily_counts_query(settings):
        try:
            days = int(settings.get("days", 30))
        except (TypeError, ValueError):
            raise UserException(
                "daily_counts.days must be an integer."
            )

        if days < 1:
            raise UserException(
                "daily_counts.days must be greater than zero."
            )

        timestamp_field = settings.get(
            "timestamp_field",
            "@timestamp"
        )

        time_zone = settings.get(
            "time_zone",
            "Europe/Prague"
        )

        include_current_day = settings.get(
            "include_current_day",
            False
        )

        if include_current_day:
            start_offset = days - 1

            if start_offset == 0:
                range_start = "now/d"
            else:
                range_start = f"now-{start_offset}d/d"

            range_end = "now+1d/d"
            bound_max = "now/d"

        else:
            range_start = f"now-{days}d/d"
            range_end = "now/d"
            bound_max = "now-1d/d"

        return {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                timestamp_field: {
                                    "gte": range_start,
                                    "lt": range_end,
                                    "time_zone": time_zone
                                }
                            }
                        }
                    ]
                }
            },
            "aggs": {
                "logs_by_day": {
                    "date_histogram": {
                        "field": timestamp_field,
                        "calendar_interval": "day",
                        "time_zone": time_zone,
                        "format": "yyyy-MM-dd",
                        "min_doc_count": 0,
                        "extended_bounds": {
                            "min": range_start,
                            "max": bound_max,
                        },
                        "hard_bounds": {
                            "min": range_start,
                            "max": range_end
                        }
                    }
                }
            }
        }

    def write_daily_counts(
        self,
        client,
        index_name,
        settings,
        main_table_name
    ):
        table_name = (
            settings
            .get(
                "storage_table",
                f"{main_table_name}-daily-count"
            )
            .strip()
        )

        if table_name == main_table_name:
            raise UserException(
                "Daily count table must have a different name "
                "than the main output table."
            )

        incremental = settings.get(
            "incremental",
            True
        )

        fail_on_incomplete = settings.get(
            "fail_on_incomplete_result",
            True
        )

        query = self.build_daily_counts_query(
            settings
        )

        logging.info(
            f"Loading daily document counts for "
            f"index '{index_name}'."
        )
        logging.info(
            f"Daily count query: {json.dumps(query)}"
        )

        response = client.search(
            index=index_name,
            body=query,
            request_cache=False
        )

        timed_out = bool(
            response.get("timed_out", False)
        )

        shards = response.get("_shards", {})

        shards_total = int(
            shards.get("total", 0) or 0
        )
        shards_successful = int(
            shards.get("successful", 0) or 0
        )
        shards_skipped = int(
            shards.get("skipped", 0) or 0
        )
        shards_failed = int(
            shards.get("failed", 0) or 0
        )

        logging.info(
            f"Daily count query shards: total={shards_total}, successful={shards_successful}, "
            f"skipped={shards_skipped}, failed={shards_failed}."
        )

        result_status = (
            "INCOMPLETE"
            if timed_out or shards_failed > 0
            else "OK"
        )

        if result_status == "INCOMPLETE":
            message = (
                "Daily count query returned an incomplete "
                f"result: timed_out={timed_out}, "
                f"failed_shards={shards_failed}."
            )

            if fail_on_incomplete:
                raise UserException(message)

            logging.warning(message)

        try:
            buckets = response[
                "aggregations"
            ][
                "logs_by_day"
            ][
                "buckets"
            ]
        except KeyError as exc:
            raise UserException(
                "Daily count response does not contain "
                "aggregations.logs_by_day.buckets."
            ) from exc

        columns = [
            "index_name",
            "log_date",
            "source_document_count",
            "updated_at_prague"
        ]

        daily_table = self.create_out_table_definition(
            table_name,
            primary_key=[
                "index_name",
                "log_date"
            ],
            incremental=incremental
        )

        updated_at_prague = datetime.now(
            PRAGUE_TZ
        ).isoformat()

        with ElasticDictWriter(
                daily_table.full_path,
                columns
        ) as writer:
            for bucket in buckets:
                writer.writerow({
                    "index_name":
                        index_name,
                    "log_date":
                        bucket["key_as_string"],
                    "source_document_count":
                        bucket["doc_count"],
                    "updated_at_prague":
                        updated_at_prague
                })

            writer.writeheader()

        total_documents = sum(
            int(bucket["doc_count"])
            for bucket in buckets
        )

        logging.info(
            f"Daily count table prepared: "
            f"{len(buckets)} days, "
            f"{total_documents} documents."
        )

        return daily_table

    def run(self):
        self.validate_configuration_parameters(REQUIRED_PARAMETERS)
        params = self.configuration.parameters
        scroll_size = params.get("scroll_size", 1000)

        out_table_name = params.get(KEY_STORAGE_TABLE, "").strip() or "ex-opensearch-result"
        logging.info(f"Using output table name: {out_table_name}")

        user_defined_pk = params.get(KEY_PRIMARY_KEYS, [])
        incremental = params.get(KEY_INCREMENTAL, False)

        index_name = params.get(KEY_INDEX_NAME)
        query = self.build_query(params)
        logging.info(f"Extracting data from index: {index_name}")

        range_query = query.get('query', {}).get('range', {})
        if range_query:
            for field, condition in range_query.items():
                gte = condition.get('gte', 'not specified')
                lte = condition.get('lte', 'not specified')
                logging.info(f"Time range on field '{field}': from {gte} to {lte}")

        logging.info(f"Full query: {json.dumps(query)}")

        statefile = self.get_state_file()

        ssh_options = params.get(KEY_SSH)
        if ssh_options and ssh_options.get(KEY_USE_SSH, False):
            self._create_and_start_ssh_tunnel(ssh_options, params)

        if self.ssh_tunnel is not None and self.ssh_tunnel.is_active:
            logging.info(f"SSH Tunnel is active. Local bind address: {self.ssh_tunnel.local_bind_address}")
        else:
            logging.info("SSH Tunnel is not active or not configured, using direct connection.")

        client = self.get_client(params)

        temp_folder = os.path.join(self.data_folder_path, "temp")
        os.makedirs(temp_folder, exist_ok=True)

        columns = statefile.get(out_table_name, [])
        out_table = self.create_out_table_definition(out_table_name, primary_key=user_defined_pk,
                                                     incremental=incremental)

        doc_count = 0
        out_path = out_table.full_path
        import_started_at = datetime.now(PRAGUE_TZ)
        import_timer = time.perf_counter()
        logging.info(f"Import start: {import_started_at.strftime('%d.%m.%Y %H:%M:%S')}")
        daily_table = None
        unknown = {}
        try:
            progress_every = max(int(params.get(KEY_PROGRESS_LOG, DEFAULT_PROGRESS_LOG) or 0), 0)
        except (TypeError, ValueError):
            raise UserException(f"{KEY_PROGRESS_LOG} must be an integer (0 = off).")
        self._progress_every = progress_every
        parallel_settings = params.get(KEY_PARALLEL, {}) or {}
        n_slices = int(parallel_settings.get(KEY_PARALLEL_WORKERS,
                                             parallel_settings.get(KEY_PARALLEL_SLICES, 1)) or 1)
        if n_slices > 1:
            logging.info(f"Parallel extraction enabled: {n_slices} worker processes "
                         f"(CPU count: {multiprocessing.cpu_count()}).")
        daily_settings = params.get(
            KEY_DAILY_COUNTS,
            {}
        )

        try:
            if daily_settings.get(
                    "enabled",
                    False
            ):
                daily_table = self.write_daily_counts(
                    client=client,
                    index_name=index_name,
                    settings=daily_settings,
                    main_table_name=out_table_name
                )

            if n_slices > 1:
                doc_count, final_columns, unknown, out_path = self.extract_parallel(
                    client, index_name, query, scroll_size, columns,
                    out_table.full_path, n_slices, parallel_settings
                )
            else:
                with ElasticDictWriter(
                        out_table.full_path,
                        columns
                ) as wr:
                    for result in client.extract_data(
                            index_name,
                            query,
                            scroll_size
                    ):
                        wr.writerow(result)
                        doc_count += 1

                        if doc_count % 1000 == 0:
                            gc.collect()  # beze změny oproti původní verzi (paměť)
                        if progress_every and doc_count % progress_every == 0:
                            logging.info(
                                f"Downloaded {doc_count} "
                                f"documents so far...{memory_info()}"
                            )

                    wr.writeheader()
                final_columns = wr.fieldnames

        except Exception as e:
            raise UserException(
                "Error occurred while extracting data "
                f"from OpenSearch: {e}"
            ) from e

        finally:
            if (
                    self.ssh_tunnel is not None
                    and self.ssh_tunnel.is_active
            ):
                logging.info("Stopping SSH Tunnel.")
                self.ssh_tunnel.stop()

        import_ended_at = datetime.now(PRAGUE_TZ)
        duration_seconds = int(time.perf_counter() - import_timer)
        duration_hours, remainder = divmod(duration_seconds, 3600)
        duration_minutes, duration_seconds = divmod(remainder, 60)
        duration_formatted = f"{duration_hours:02d}:{duration_minutes:02d}:{duration_seconds:02d}"

        file_size_mb = self._path_size(out_path) / (1024 * 1024)
        file_size_formatted = f"{file_size_mb:,.2f}".replace(",", " ")

        logging.info(f"Import end: {import_ended_at.strftime('%d.%m.%Y %H:%M:%S')}")
        logging.info(f"Duration: {duration_formatted}")
        logging.info(f"File size: {file_size_formatted} MB")
        logging.info(f"Total downloaded documents: {doc_count}")

        if n_slices > 1 and self._parallel_sliced:
            # Slicovaná tabulka: složka s party + manifest se seznamem sloupců
            self._write_sliced_manifest(out_path, final_columns, user_defined_pk, incremental)
        elif out_path != out_table.full_path:
            # jeden soubor, ale s datumovým suffixem v názvu (jen lokálně)
            self._write_sliced_manifest(out_path, None, user_defined_pk, incremental)
        else:
            self.write_manifest(out_table)
        if daily_table is not None:
            self.write_manifest(daily_table)

        # Nové sloupce se uloží do state, aby je příští běh už znal
        statefile[out_table_name] = list(final_columns) + [c for c in unknown if c not in final_columns]
        self.write_state_file(statefile)
        self.cleanup(temp_folder)

        if getattr(self, "_count_check_error", None):
            raise UserException(self._count_check_error)

        if unknown:
            msg = (f"{len(unknown)} column(s) appeared that were not known before the extraction "
                   f"and were NOT written: {sorted(unknown)}. They were saved to the state file, "
                   f"so the next run will include them.")
            if str(parallel_settings.get(KEY_PARALLEL_ON_NEW, "fail")).lower() == "fail":
                raise UserException(msg)
            logging.warning(msg)

    def extract_parallel(self, client, index_name, query, scroll_size, state_columns,
                         out_path, n_workers, settings):
        """Paralelní stahování po časových úsecích, zápis do souborů po max. max_part_bytes."""
        # 0) Relativní rozsah (now-25h …) převést jednou na pevná data – všechny úseky i kontrola
        #    počtů pak pracují se stejným rozsahem
        query, resolved = resolve_relative_range(query)
        if resolved:
            logging.info(f"Relative range resolved: {resolved}")
        write_header = bool(settings.get(KEY_PARALLEL_HEADERS, False))
        sample_size = int(settings.get(KEY_PARALLEL_SAMPLE, 1000))
        max_bytes = int(settings.get(KEY_PARALLEL_MAX_BYTES, DEFAULT_MAX_PART_BYTES) or 0)

        # 1) Sloupce: state + volitelný seznam z konfigurace + vzorek dat
        columns = list(state_columns or [])
        for c in settings.get(KEY_PARALLEL_COLUMNS, []) or []:
            if c not in columns:
                columns.append(c)
        if sample_size > 0:
            sample_q = copy.deepcopy(query)
            sample_q["size"] = sample_size
            resp = client.search(index=index_name, body=sample_q)
            for hit in resp["hits"]["hits"]:
                for c in client.flatten_json(hit["_source"]).keys():
                    if c not in columns:
                        columns.append(c)
        if not columns:
            raise UserException("Could not determine output columns (empty state, no 'columns', empty sample).")
        logging.info(f"Parallel extraction will write {len(columns)} columns.")

        # 2) Volitelný datumový suffix (jen lokálně – v Keboole musí být název výstupu stále stejný)
        suffix = ""
        if settings.get(KEY_PARALLEL_DATE_SUFFIX, False):
            if os.environ.get("KBC_PROJECTID"):
                logging.warning("date_suffix is ignored when running in Keboola.")
            else:
                suffix = build_date_suffix(query) or ""
                if suffix:
                    out_path = f"{out_path}{suffix}"
                    logging.info(f"Date suffix applied, output folder: {out_path}")
                else:
                    logging.warning("date_suffix: no absolute @timestamp range found in the query, "
                                    "output name left unchanged.")

        # 3) Výstup: jeden CSV soubor (max_part_bytes = 0, výchozí) nebo složka s party (slicovaná tabulka)
        sliced = max_bytes > 0
        self._parallel_sliced = sliced
        if os.path.isfile(out_path):
            os.remove(out_path)
        elif os.path.isdir(out_path):
            shutil.rmtree(out_path)
        if sliced:
            os.makedirs(out_path)
        else:
            write_header = True   # jeden soubor má vždy hlavičku – stejně jako původní výstup

        # 4) Rozdělení na časové úseky
        window_minutes = int(settings.get(KEY_PARALLEL_WINDOW, 60))
        windows = split_time_windows(query, window_minutes)
        page_size = int(query.get("size", scroll_size))
        verify = bool(settings.get(KEY_PARALLEL_VERIFY, True))
        logging.info(f"Range split into {len(windows)} window(s) of {window_minutes} min, "
                     f"{n_workers} worker process(es), page size {page_size}.")

        # 5) Hlavní proces zapisuje, procesy stahují
        header_bytes = b""
        if write_header:
            import io
            hb = io.StringIO()
            csv.DictWriter(hb, fieldnames=columns, lineterminator="\n").writeheader()
            header_bytes = hb.getvalue().encode("utf-8")
        writer = RotatingPartWriter(out_path, suffix, header_bytes, max_bytes,
                                    single_file=None if sliced else out_path)

        total = 0
        unknown = {}
        checks = []
        done = 0
        progress_every = getattr(self, "_progress_every", DEFAULT_PROGRESS_LOG)
        next_log = progress_every
        backend = str(settings.get(KEY_PARALLEL_BACKEND, "auto")).lower()
        if backend not in ("auto", "thread", "process"):
            raise UserException("parallel.backend must be one of: auto, thread, process.")
        if backend == "auto":
            # v Keboole vlákna (malý paměťový limit – jedna kopie Pythonu), lokálně procesy
            backend = "thread" if os.environ.get("KBC_PROJECTID") else "process"
        logging.info(f"Parallel backend: {backend}.")

        def create_pool(kind):
            if kind == "thread":
                import queue as queue_mod
                import threading
                from concurrent.futures import ThreadPoolExecutor
                ev = threading.Event()
                qu = queue_mod.Queue(maxsize=n_workers * 2)
                return ThreadPoolExecutor(max_workers=n_workers), qu, ev, {"out_queue": qu, "stop": ev}
            # "spawn" i na Linuxu: čisté procesy bez zděděných vláken (SSH tunel, logging)
            ctx = multiprocessing.get_context("spawn")
            qu = ctx.Queue(maxsize=n_workers * 2)
            return (ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx, initializer=_init_worker,
                                        initargs=(qu,)), qu, None, {})

        pool, queue, stop, extra = create_pool(backend)

        def submit_all():
            return [pool.submit(extract_window_worker, label, self.client_cfg, index_name,
                                q, page_size, columns, verify, **extra) for label, q in windows]

        failed = True
        try:
            try:
                futures = submit_all()
            except OSError as e:
                if backend != "process":
                    raise
                # např. Windows + virtualenv: nový proces Pythonu nejde spustit -> vlákna
                logging.warning(f"Cannot start worker processes ({e}); falling back to threads.")
                pool.shutdown(wait=False, cancel_futures=True)
                backend = "thread"
                pool, queue, stop, extra = create_pool(backend)
                futures = submit_all()
            while done < len(windows):
                try:
                    msg = queue.get(timeout=30)
                except Exception:  # queue.Empty – zkontrolovat, jestli nějaký proces nespadl
                    for fut in futures:
                        if fut.done() and fut.exception():
                            raise UserException(f"Worker process failed: {fut.exception()}")
                    continue
                kind = msg[0]
                if kind == "data":
                    writer.write(msg[1])
                elif kind == "done":
                    _, label, cnt, unk, expected = msg
                    done += 1
                    checks.append((label, expected, cnt))
                    if expected is not None and expected != cnt:
                        logging.warning(f"COUNT MISMATCH in window {label}: OpenSearch {expected}, downloaded {cnt}.")
                    total += cnt
                    for k, v in unk.items():
                        unknown[k] = unknown.get(k, 0) + v
                    logging.info(f"Window {label} finished ({cnt} docs) – {done}/{len(windows)} windows, "
                                 f"{total} docs, {writer.file_no} file(s).{memory_info()}")
                elif kind == "error":
                    for fut in futures:
                        fut.cancel()
                    raise UserException(f"Extraction of window {msg[1]} failed: {msg[2]}")
                if progress_every and total >= next_log:
                    logging.info(f"Downloaded {total} documents so far...{memory_info()}")
                    next_log = (total // progress_every + 1) * progress_every
            failed = False
        finally:
            writer.close()
            if failed:
                # procesy mohou čekat na plnou frontu – ukončit je natvrdo
                if stop is not None:
                    stop.set()
                    pool.shutdown(wait=True, cancel_futures=True)
                else:
                    for proc in list(getattr(pool, "_processes", {}).values()):
                        proc.terminate()
                    pool.shutdown(wait=False, cancel_futures=True)
            else:
                pool.shutdown(wait=True)

        logging.info(f"Written {writer.file_no} file(s) to {out_path}.")
        if verify:
            self._report_counts(checks, out_path, settings)
        return total, columns, unknown, out_path

    def _report_counts(self, checks, out_path, settings):
        """Souhrn kontroly po dnech (den = datum začátku úseku v časové zóně dotazu)."""
        days = {}
        bad_windows = []
        for label, expected, cnt in checks:
            d = days.setdefault(label[:10], [0, 0, 0])
            d[0] += expected
            d[1] += cnt
            d[2] += 1
            if expected != cnt:
                bad_windows.append(f"{label} (expected {expected}, got {cnt})")

        logging.info("Count check per day (OpenSearch vs. downloaded):")
        rows = []
        for day in sorted(days):
            exp, got, n = days[day]
            status = "OK" if exp == got else "MISMATCH"
            logging.info(f"  {day}: expected {exp:>12,}  downloaded {got:>12,}  diff {got - exp:>+8,}  {status}"
                         .replace(",", " "))
            rows.append({"day": day, "expected": exp, "downloaded": got, "diff": got - exp,
                         "windows": n, "status": status})
        exp_total = sum(r["expected"] for r in rows)
        got_total = sum(r["downloaded"] for r in rows)
        logging.info(f"  TOTAL: expected {exp_total:,}  downloaded {got_total:,}".replace(",", " "))

        # Lokálně uložit i CSV s výsledkem (v Keboole ne – soubor v out/tables by se nahrál jako tabulka)
        if not os.environ.get("KBC_PROJECTID"):
            check_path = f"{out_path}.check.csv"
            with open(check_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["day", "expected", "downloaded", "diff", "windows", "status"])
                w.writeheader()
                w.writerows(rows)
            logging.info(f"Count check saved to {check_path}")

        if bad_windows:
            msg = (f"Count check failed for {len(bad_windows)} window(s): " + "; ".join(bad_windows) +
                   ". Re-download these time ranges.")
            if settings.get(KEY_PARALLEL_FAIL_MISMATCH, True):
                self._count_check_error = msg
            else:
                logging.warning(msg)
        else:
            logging.info("Count check OK – all windows match OpenSearch.")

    @staticmethod
    def _write_sliced_manifest(table_path, columns, primary_key, incremental):
        manifest = {
            "primary_key": list(primary_key or []),
            "incremental": bool(incremental),
        }
        if columns:
            manifest["columns"] = list(columns)
        with open(f"{table_path}.manifest", "w", encoding="utf-8") as f:
            json.dump(manifest, f)

    @staticmethod
    def _path_size(path):
        if os.path.isdir(path):
            return sum(os.path.getsize(os.path.join(path, p)) for p in os.listdir(path))
        return os.path.getsize(path)

    @staticmethod
    def is_valid_rsa(rsa_key):
        if not rsa_key.startswith(RSA_HEADER):
            return False, "RSA key does not start with the correct header."
        if "\n" not in rsa_key:
            return False, "RSA key does not contain newline characters."
        return True, ""

    def _create_and_start_ssh_tunnel(self, ssh_options, params):
        ssh_username = ssh_options.get(KEY_SSH_USERNAME)
        private_key = ssh_options.get(KEY_SSH_KEYS, {}).get(KEY_SSH_PRIVATE_KEY)
        ssh_tunnel_host = ssh_options.get(KEY_SSH_TUNNEL_HOST)
        ssh_tunnel_port = ssh_options.get(KEY_SSH_TUNNEL_PORT, 22)

        db_params = params.get(KEY_GROUP_DB)
        db_hostname = db_params.get(KEY_DB_HOSTNAME)
        db_port = int(db_params.get(KEY_DB_PORT))

        if not private_key.startswith(RSA_HEADER) or "\n" not in private_key:
            raise UserException("Invalid RSA private key.")

        try:
            private_key = get_private_key(private_key, None)
        except SomeSSHException as e:
            raise UserException(e) from e

        self.ssh_tunnel = SSHTunnelForwarder(
            ssh_address_or_host=(ssh_tunnel_host, ssh_tunnel_port),
            ssh_username=ssh_username,
            ssh_pkey=private_key,
            remote_bind_address=(db_hostname, db_port),
            local_bind_address=(LOCAL_BIND_ADDRESS, 0),
            allow_agent=False
        )

        try:
            self.ssh_tunnel.start()
        except BaseSSHTunnelForwarderError as e:
            raise UserException("Failed to establish SSH connection. Recheck all SSH configuration parameters") from e

        logging.info("SSH tunnel is enabled and started.")

    @staticmethod
    def run_legacy_client():
        client = LegacyClient()
        client.run()

    @staticmethod
    def cleanup(temp_folder):
        shutil.rmtree(temp_folder)


if __name__ == "__main__":
    try:
        comp = Component()
        comp.execute_action()
    except UserException as exc:
        logging.exception(exc)
        exit(1)
    except Exception as exc:
        logging.exception(exc)
        exit(2)
