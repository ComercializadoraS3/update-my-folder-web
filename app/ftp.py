"""Destino por FTP: recorrido y copia contra un servidor remoto.

Es la otra mitad de `app.copier` y `app.scanner`: mismas reglas, mismos
contadores, mismos informes, pero hablando FTP en vez de tocar el sistema de
archivos. La ventana elige uno u otro segun el modo del perfil y no distingue
entre ambos mas alla de eso.

Tres decisiones sostienen el modulo:

1. **Una conexion por hilo.** Una conexion FTP es una maquina de estados con
   una sola conversacion en curso: compartirla entre hilos mezcla respuestas y
   corrompe las transferencias. Se abren bajo demanda y se guardan en
   almacenamiento por hilo; los hilos vienen de `app.pool`, que los reutiliza
   durante toda la corrida, asi que no es una conexion por archivo.

2. **Tantos hilos como conexiones permita el servidor, no mas.** El limite aqui
   no lo pone la maquina sino el servidor, que casi siempre corta por IP
   (vsftpd trae 2 de fabrica). De ahi `FtpSettings.max_connections`.

3. **Subida a un temporal y renombrado al final**, igual que la copia local.
   Si se corta la transferencia, el archivo bueno del servidor sigue entero;
   lo que queda a medias es el temporal, que el recorrido ya ignora.

La fecha se conserva con MFMT despues de subir. Sin esa orden el servidor le
pone la hora de la subida y la comparacion por fecha no sirve: en ese caso se
compara solo por tamano (ver `Comparison`/`size_only` en `app.comparer`), que
es lo unico honesto que se puede hacer contra ese servidor.
"""

from __future__ import annotations

import contextlib
import datetime
import ftplib
import os
import posixpath
import queue
import re
import secrets
import threading
import time
from dataclasses import dataclass

from .comparer import Item, Status
from .config import FtpSettings
from .copier import CopyReport, CopyStats
from .logging_setup import get as get_logger
from .pool import Pool
from .rules import RuleSet
from .scanner import Entry, ScanResult, dir_state, file_allowed, join_rel, to_os_path

log = get_logger("ftp")

CHUNK = 1 << 20             # 1 MiB, como la copia local
TMP_PREFIX = ".umf-tmp"
RETRIES = 3
# Intentos de abrir conexion antes de empezar a sospechar. Van aparte de
# RETRIES porque no fallan por el archivo: fallan porque el servidor esta al
# limite de conexiones, y lo que toca es esperar a que otro hilo termine.
CONNECT_RETRIES = 5
# ...pero no para siempre: si en todo este tiempo no avanzo ni un byte por
# ninguna conexion, ya no es que el servidor este ocupado, es que no esta.
CONNECT_STALL = 20.0

# Para cerrar bien la conexion de datos cuando va cifrada, igual que hace
# ftplib en storbinary.
_SSLSocket = getattr(ftplib, "_SSLSocket", None)

# Errores que puede lanzar cualquier operacion FTP. `ftplib.all_errors` ya
# incluye OSError (y con el socket.timeout), error_reply y los error_perm.
FTP_ERRORS = ftplib.all_errors


class FtpError(Exception):
    """Fallo al hablar con el servidor, ya traducido a algo legible."""


def _tmp_suffix() -> str:
    return f"{TMP_PREFIX}-{secrets.token_hex(4)}"


def normalize_dir(remote_dir: str) -> str:
    """Deja el directorio base en forma posix, sin barra final."""
    path = (remote_dir or "/").replace("\\", "/").strip()
    if not path:
        return "/"
    path = posixpath.normpath(path)
    return "/" if path == "." else path


def remote_path(base: str, rel: str) -> str:
    """Ruta remota completa de un elemento del arbol."""
    base = normalize_dir(base)
    if not rel:
        return base
    return posixpath.join(base, rel)


def ancestors(path: str) -> list[str]:
    """La carpeta y las que la contienen, de arriba a abajo, sin la raiz.

    '/web/app/img' -> ['/web', '/web/app', '/web/app/img']
    """
    path = normalize_dir(path)
    if path in ("/", "", "."):
        return []
    parts = [p for p in path.split("/") if p]
    prefix = "/" if path.startswith("/") else ""
    out, current = [], prefix
    for part in parts:
        current = posixpath.join(current, part) if current else part
        out.append(current)
    return out


# ------------------------------------------------------------------- listados

_MONTHS = {m: n for n, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}

_DOS_LINE = re.compile(
    r"^(\d{2})-(\d{2})-(\d{2,4})\s+(\d{2}):(\d{2})([AaPp][Mm])?\s+"
    r"(<DIR>|\d+)\s+(.+)$")


@dataclass(slots=True)
class RemoteEntry:
    name: str
    is_dir: bool
    size: int
    mtime: float


def parse_mdtm(stamp: str) -> float:
    """'20260918093301[.123]' (UTC, como manda el RFC) -> epoch."""
    text = (stamp or "").strip().split(".")[0]
    if len(text) < 14 or not text[:14].isdigit():
        return 0.0
    try:
        moment = datetime.datetime.strptime(text[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return 0.0
    return moment.replace(tzinfo=datetime.timezone.utc).timestamp()


def format_mdtm(epoch: float) -> str:
    """Al reves que `parse_mdtm`: epoch -> el argumento de MFMT, en UTC."""
    moment = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    return moment.strftime("%Y%m%d%H%M%S")


def parse_mlsd(name: str, facts: dict) -> RemoteEntry | None:
    """Una linea de MLSD. Devuelve None para lo que no es archivo ni carpeta."""
    kind = (facts.get("type") or "").lower()
    if kind in ("cdir", "pdir"):
        return None                     # '.' y '..'
    if kind == "dir":
        is_dir = True
    elif kind == "file":
        is_dir = False
    else:
        # Enlaces (type=OS.unix=slink) y demas: se dejan fuera a proposito,
        # igual que el recorrido local no sigue enlaces ni junctions.
        return None
    try:
        size = int(facts.get("size", 0) or 0)
    except ValueError:
        size = 0
    return RemoteEntry(name, is_dir, size, parse_mdtm(facts.get("modify", "")))


def parse_list_line(line: str) -> RemoteEntry | None:
    """Una linea de LIST, en formato unix o DOS.

    Solo se usa contra servidores sin MLSD. La fecha que sale de aqui vale
    para mirarla en pantalla, no para comparar: el formato unix omite el ano
    de los archivos recientes y el DOS trae solo dos digitos. Por eso el
    recorrido marca `mtime_reliable=False` en cuanto cae en este camino.
    """
    line = line.rstrip("\r\n")
    if not line.strip():
        return None

    dos = _DOS_LINE.match(line.strip())
    if dos:
        month, day, year, hour, minute, half, size, name = dos.groups()
        year_n = int(year)
        year_n += 2000 if year_n < 70 else (1900 if year_n < 100 else 0)
        hour_n = int(hour) % 12 if half else int(hour)
        if half and half.lower() == "pm":
            hour_n += 12
        try:
            stamp = datetime.datetime(year_n, int(month), int(day),
                                      hour_n, int(minute)).timestamp()
        except ValueError:
            stamp = 0.0
        is_dir = size == "<DIR>"
        return RemoteEntry(name.strip(), is_dir,
                           0 if is_dir else int(size), stamp)

    if line[0] not in "-dl":
        return None                     # cabeceras 'total 8' y similares
    # 'drwxr-xr-x 2 duenio grupo 4096 Sep 18 09:33 nombre con espacios'. Hay
    # servidores que omiten el grupo, asi que se prueban las dos formas.
    for parts in (line.split(None, 8), line.split(None, 7)):
        if len(parts) < 8:
            continue
        name = parts[-1].strip()
        fields = parts[:-1]
        if len(fields) == 8:
            _perms, _links, _owner, _group, size, month, day, when = fields
        else:
            _perms, _links, _owner, size, month, day, when = fields
        if not size.isdigit() or month[:3].lower() not in _MONTHS:
            continue
        if not name or name in (".", ".."):
            return None
        if line[0] == "l":
            return None                 # enlace simbolico: fuera, como en local
        return RemoteEntry(name, line[0] == "d", int(size),
                           _unix_stamp(month, day, when))
    return None


def _unix_stamp(month: str, day: str, when: str) -> float:
    try:
        now = datetime.datetime.now()
        month_n = _MONTHS[month[:3].lower()]
        if ":" in when:
            hour, minute = (int(x) for x in when.split(":"))
            year = now.year
            stamp = datetime.datetime(year, month_n, int(day), hour, minute)
            if stamp > now + datetime.timedelta(days=1):
                stamp = stamp.replace(year=year - 1)     # es del ano pasado
        else:
            stamp = datetime.datetime(int(when), month_n, int(day))
        return stamp.timestamp()
    except (ValueError, KeyError):
        return 0.0


# ------------------------------------------------------------------ conexion

class Connection:
    """Una conexion FTP viva. No es reentrante: una por hilo."""

    def __init__(self, settings: FtpSettings) -> None:
        self.settings = settings
        self.ftp: ftplib.FTP | None = None
        self.features: set[str] = set()
        self.welcome = ""
        self._mlsd = True
        self._binary = False
        # None mientras no se sepa si renombra sobre un archivo existente.
        self._rename_over: bool | None = None

    # ------------------------------------------------------------- ciclo de vida

    def open(self) -> None:
        s = self.settings
        timeout = max(5.0, float(s.timeout or 30.0))
        ftp = ftplib.FTP_TLS() if s.tls else ftplib.FTP()
        ftp.encoding = s.encoding or "utf-8"
        try:
            ftp.connect(s.host.strip(), int(s.port or 21), timeout)
            ftp.login(s.user, s.password)
            if s.tls:
                # Sin esto los datos viajarian en claro aunque el control vaya
                # cifrado, que es la trampa clasica del FTPS explicito.
                ftp.prot_p()
            ftp.set_pasv(bool(s.passive))
        except FTP_ERRORS as exc:
            try:
                ftp.close()
            except Exception:                           # noqa: BLE001
                pass
            raise FtpError(describe_error(exc)) from exc

        self.ftp = ftp
        self.welcome = (ftp.getwelcome() or "").strip()
        self.features = self._read_features()
        self._mlsd = bool({"MLST", "MLSD"} & self.features)
        if "UTF8" in self.features:
            self._quiet("OPTS UTF8 ON")

    def close(self) -> None:
        ftp, self.ftp = self.ftp, None
        if ftp is None:
            return
        try:
            ftp.quit()
        except Exception:                               # noqa: BLE001
            try:
                ftp.close()
            except Exception:                           # noqa: BLE001
                pass

    @property
    def alive(self) -> bool:
        return self.ftp is not None

    def _read_features(self) -> set[str]:
        """Ordenes opcionales que anuncia el servidor (FEAT, RFC 2389)."""
        try:
            reply = self.ftp.sendcmd("FEAT")
        except FTP_ERRORS:
            return set()                # servidor viejo: se asume lo minimo
        found = set()
        for line in reply.splitlines()[1:]:
            word = line.strip().split(" ")[0].upper()
            if word and not word.startswith("211"):
                found.add(word)
        return found

    def _quiet(self, command: str) -> None:
        try:
            self.ftp.sendcmd(command)
        except FTP_ERRORS:
            pass

    # ------------------------------------------------------------ capacidades

    @property
    def keeps_times(self) -> bool:
        """Si el servidor sabe ponerle a un archivo la fecha del origen."""
        return "MFMT" in self.features

    @property
    def lists_with_mlsd(self) -> bool:
        return self._mlsd

    @property
    def mtime_reliable(self) -> bool:
        """Solo con MLSD (fecha exacta al leer) y MFMT (fecha exacta al subir)
        tiene sentido comparar por fecha."""
        return self._mlsd and self.keeps_times

    # ------------------------------------------------------------------ lectura

    def listdir(self, path: str) -> list[RemoteEntry]:
        """Contenido de una carpeta remota, ya sin '.' ni '..'."""
        if self._mlsd:
            try:
                return [e for e in (parse_mlsd(name, facts) for name, facts
                                    in self.ftp.mlsd(path, facts=["type", "size", "modify"]))
                        if e is not None]
            except ftplib.error_perm as exc:
                if not str(exc).startswith(("50", "55")):
                    raise
                # Anunciado o no, este servidor no lo tiene: se baja a LIST
                # para el resto de la corrida en vez de reintentarlo carpeta
                # por carpeta.
                log.info("el servidor rechazo MLSD (%s); se usara LIST", exc)
                self._mlsd = False

        lines: list[str] = []
        self.ftp.retrlines(f"LIST {path}", lines.append)
        return [e for e in (parse_list_line(line) for line in lines) if e is not None]

    def exists_dir(self, path: str) -> bool:
        try:
            self.ftp.cwd(path)
            return True
        except FTP_ERRORS:
            return False

    def pwd(self) -> str:
        try:
            return self.ftp.pwd()
        except FTP_ERRORS:
            return ""

    # ------------------------------------------------------------- escritura

    def mkdir(self, path: str) -> None:
        """Crea una carpeta. Que ya exista no es un fallo."""
        try:
            self.ftp.mkd(path)
        except ftplib.error_perm:
            pass                        # ya existia, que es el caso normal
        except FTP_ERRORS as exc:
            raise FtpError(describe_error(exc)) from exc

    def makedirs(self, path: str) -> None:
        """Crea la carpeta remota y las que le falten por encima."""
        for parent in ancestors(path):
            self.mkdir(parent)

    def _binary_mode(self) -> None:
        """Fija la transferencia binaria una vez por conexion.

        `storbinary` manda un 'TYPE I' antes de cada archivo, pero el modo es
        estado de la sesion y no del archivo: fijarlo una sola vez ahorra una
        ida y vuelta por archivo, que con miles de archivos pequenos es de lo
        que mas se nota.
        """
        if not self._binary:
            self.ftp.voidcmd("TYPE I")
            self._binary = True

    def store(self, path: str, fileobj, cancel: threading.Event,
              on_bytes) -> None:
        """Sube el archivo. `on_bytes(n)` se llama con cada bloque enviado."""
        self._binary_mode()
        reader = _CancellableReader(fileobj, cancel, on_bytes)
        with self.ftp.transfercmd(f"STOR {path}") as data:
            while True:
                block = reader.read(CHUNK)
                if not block:
                    break
                data.sendall(block)
            if _SSLSocket is not None and isinstance(data, _SSLSocket):
                data.unwrap()           # cierre limpio del TLS, como ftplib
        self.ftp.voidresp()

    def set_mtime(self, path: str, epoch: float) -> bool:
        if not self.keeps_times:
            return False
        try:
            self.ftp.sendcmd(f"MFMT {format_mdtm(epoch)} {path}")
            return True
        except FTP_ERRORS:
            return False

    def rename(self, source: str, target: str, over: bool = False) -> None:
        """Publica el temporal sobre el archivo bueno.

        Hay servidores que renombran sobre un archivo que ya existe y otros
        que lo rechazan, asi que se prueba primero y solo se borra el destino
        si hizo falta: al reves se abriria una ventana en la que el archivo no
        existe.

        Lo que conteste se recuerda (`over` dice que el destino ya estaba).
        Sin eso, contra un servidor de los estrictos cada archivo de un
        redespliegue pagaba un renombrado fallido de mas: dos idas y vueltas
        por archivo para volver a enterarse de lo mismo.
        """
        if over and self._rename_over is False:
            self.delete(target)
            self.ftp.rename(source, target)
            return
        try:
            self.ftp.rename(source, target)
            if over:
                self._rename_over = True
            return
        except ftplib.error_perm:
            if over:
                self._rename_over = False
        self.delete(target)
        self.ftp.rename(source, target)

    def delete(self, path: str) -> bool:
        try:
            self.ftp.delete(path)
            return True
        except FTP_ERRORS:
            return False

    def rmdir(self, path: str) -> bool:
        try:
            self.ftp.rmd(path)
            return True
        except FTP_ERRORS:
            return False


class _CancellableReader:
    """Archivo local visto por `storbinary`, con freno y cuentakilometros.

    `storbinary` lee hasta el final sin preguntar nada; la unica forma de
    cortar una subida a mitad es que la lectura deje de darle datos. Levantar
    la excepcion aqui aborta la transferencia de inmediato, a costa de dejar
    la conexion inservible: quien llama la cierra.
    """

    def __init__(self, fileobj, cancel: threading.Event, on_bytes) -> None:
        self._file = fileobj
        self._cancel = cancel
        self._on_bytes = on_bytes
        self.sent = 0

    def read(self, size: int = CHUNK) -> bytes:
        if self._cancel.is_set():
            raise InterruptedError
        block = self._file.read(size)
        if block:
            self.sent += len(block)
            self._on_bytes(len(block))
        return block


class Session:
    """Conexiones FTP en prestamo, compartidas por todos los hilos.

    Cada hilo pide una para el archivo que le toca y la devuelve al terminar.
    La alternativa —una fija por hilo— se rompe justo cuando el servidor
    limita las conexiones: el hilo que no consigue abrir la suya se queda con
    su archivo en la mano mientras los demas trabajan, y acaba dandolo por
    perdido. Prestadas, el que no puede abrir espera a que otro devuelva la
    suya, y ningun archivo depende de que haya cupo en ese instante.

    El techo ademas baja solo: si el servidor rechaza una conexion nueva
    cuando ya hay otras funcionando, se deja de pedir mas. Poner 16
    conexiones contra un servidor que da 2 deja de ser un error y pasa a ser,
    simplemente, 2.
    """

    def __init__(self, settings: FtpSettings, limit: int = 1) -> None:
        self.settings = settings
        self._limit = max(1, limit)
        self._idle: queue.LifoQueue = queue.LifoQueue()
        self._all: list[Connection] = []
        self._open = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------- prestamo

    def acquire(self, cancel: threading.Event | None = None,
                stats: CopyStats | None = None) -> Connection:
        """Una conexion para usar ahora. Hay que devolverla con `release`."""
        last = "no se pudo conectar"
        attempts = 0
        while cancel is None or not cancel.is_set():
            try:
                return self._idle.get_nowait()
            except queue.Empty:
                pass

            if self._reserve():
                conn = Connection(self.settings)
                try:
                    conn.open()
                except (FtpError, *FTP_ERRORS) as exc:
                    last = describe_error(exc)
                    self._give_back_slot(refused=True)
                    attempts += 1
                    # Sin esta espera, un servidor que rechaza al instante se
                    # llevaria una rafaga de intentos hasta agotar la
                    # paciencia, que es justo lo que no hay que hacerle.
                    time.sleep(min(2.0, 0.25 * attempts))
                else:
                    with self._lock:
                        self._all.append(conn)
                    return conn
            else:
                # Sin cupo: alguna se liberara en cuanto otro hilo termine su
                # archivo. Con espera acotada para poder mirar `cancel`.
                try:
                    return self._idle.get(timeout=0.5)
                except queue.Empty:
                    attempts += 1

            if self._exhausted() and attempts >= CONNECT_RETRIES and (
                    stats is None or stats.stalled_for > CONNECT_STALL):
                # Ni una conexion en pie y nadie avanzando: ya no es que el
                # servidor este ocupado, es que no esta.
                raise FtpError(last)
        raise FtpError("cancelado")

    def release(self, conn: Connection) -> None:
        """Devuelve una conexion sana al grupo."""
        self._idle.put(conn)

    def discard(self, conn: Connection) -> None:
        """Cierra una conexion que quedo inservible y libera su hueco.

        Un fallo a mitad de una transferencia deja la conversacion a medias:
        la respuesta pendiente se leeria como respuesta de la orden
        siguiente, asi que no se puede reutilizar.
        """
        conn.close()
        self._give_back_slot()

    @contextlib.contextmanager
    def use(self, cancel: threading.Event | None = None,
            stats: CopyStats | None = None):
        conn = self.acquire(cancel, stats)
        try:
            yield conn
        except BaseException:
            self.discard(conn)
            raise
        else:
            self.release(conn)

    # ------------------------------------------------------------- interior

    def _reserve(self) -> bool:
        with self._lock:
            if self._open >= self._limit:
                return False
            self._open += 1
            return True

    def _give_back_slot(self, refused: bool = False) -> None:
        with self._lock:
            self._open = max(0, self._open - 1)
            if refused and self._open and self._limit > self._open:
                self._limit = self._open
                log.info("el servidor no admite mas de %d conexion(es) a la vez",
                         self._open)

    def _exhausted(self) -> bool:
        with self._lock:
            return self._open == 0

    @property
    def connections(self) -> int:
        with self._lock:
            return self._open

    # ----------------------------------------------------------------- fin

    def all_reliable(self) -> bool:
        """Si todas las conexiones pudieron leer fechas de fiar.

        Se pregunta al final y no al conectar porque hay servidores que
        anuncian MLSD en FEAT y luego lo rechazan: la verdad se sabe al
        listar la primera carpeta, no antes.
        """
        with self._lock:
            return all(conn.mtime_reliable for conn in self._all)

    def close_all(self) -> None:
        with self._lock:
            connections, self._all = self._all, []
            self._open = 0
        for conn in connections:
            try:
                conn.close()
            except Exception:                           # noqa: BLE001
                pass

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *_exc) -> None:
        self.close_all()


def describe_error(exc: BaseException) -> str:
    """Traduce los fallos mas comunes a algo que se pueda leer sin saber FTP."""
    if isinstance(exc, FtpError):
        return str(exc)
    text = str(exc).strip() or type(exc).__name__
    if isinstance(exc, ftplib.error_perm):
        if text.startswith("530"):
            return f"Usuario o contrasena rechazados ({text})"
        if text.startswith("550"):
            return f"El servidor no permite esa ruta ({text})"
        return f"El servidor rechazo la orden ({text})"
    if isinstance(exc, TimeoutError):
        return "El servidor no respondio a tiempo"
    if isinstance(exc, OSError):
        return f"No se pudo conectar: {text}"
    return text


# ------------------------------------------------------------------ recorrido

def scan_tree(
    settings: FtpSettings,
    rules: RuleSet | None = None,
    cancel: threading.Event | None = None,
    workers: int = 4,
    on_progress=None,
) -> ScanResult:
    """Recorre el arbol remoto igual que `scanner.scan_tree` recorre el local.

    Una carpeta base que todavia no existe no es un error: es lo normal en la
    primera sincronizacion, y se comporta como un destino vacio.
    """
    started = time.monotonic()
    result = ScanResult()
    cancel = cancel or threading.Event()
    base = normalize_dir(settings.remote_dir)

    with Session(settings, workers) as session:
        try:
            first = session.acquire(cancel)
        except (FtpError, *FTP_ERRORS) as exc:
            result.errors.append((settings.describe(with_user=False),
                                  describe_error(exc)))
            return result

        result.mtime_reliable = first.mtime_reliable
        listing = "MLSD" if first.lists_with_mlsd else "LIST"
        exists = first.exists_dir(base)
        session.release(first)
        if not exists:
            log.info("la carpeta remota %s todavia no existe", base)
            return result       # destino vacio: no hay fechas que comparar

        level: list[tuple[str, bool]] = [("", not (rules and rules.has_includes))]

        def list_one(job: tuple[str, bool]):
            reldir, dir_included = job
            if cancel.is_set():
                return [], [], None
            try:
                with session.use(cancel) as conn:
                    entries = conn.listdir(remote_path(base, reldir))
            except (FtpError, *FTP_ERRORS) as exc:
                return [], [], (reldir or ".", describe_error(exc))

            files: list[Entry] = []
            subdirs: list[tuple[str, bool]] = []
            for entry in entries:
                rel = join_rel(reldir, entry.name)
                if entry.is_dir:
                    descend, included = dir_state(rel, rules, dir_included)
                    if descend:
                        subdirs.append((rel, included))
                elif file_allowed(rel, entry.name, rules, dir_included):
                    files.append(Entry(rel, entry.size, entry.mtime))
            return files, subdirs, None

        with Pool(max(1, workers), "ftp-scan", cancel) as pool:
            while level and not cancel.is_set():
                next_level: list[tuple[str, bool]] = []
                for _job, (files, subdirs, error) in pool.map_unordered(list_one, level):
                    if error:
                        result.errors.append(error)
                    for entry in files:
                        result.entries[entry.rel] = entry
                    next_level.extend(subdirs)
                result.dir_count += len(level)
                level = next_level
                if on_progress:
                    on_progress(len(result.entries), result.dir_count)
                if cancel.is_set():
                    pool.abandon()

        result.mtime_reliable = session.all_reliable()

    log.debug("recorrido ftp %s: %d archivos, %d carpetas, %d hilos, %.0f ms "
              "(listado=%s fecha_fiable=%s)", base, len(result.entries),
              result.dir_count, workers, (time.monotonic() - started) * 1000,
              listing, result.mtime_reliable)
    return result


def scanner_for(settings: FtpSettings):
    """Adaptador para `scanner.scan_both(..., dst_scan=...)`."""
    def scan(rules, cancel, workers, on_progress):
        return scan_tree(settings, rules, cancel, workers, on_progress)
    return scan


# ---------------------------------------------------------------------- copia

def _upload_one(item: Item, src_root: str, base: str, session: Session,
                dirs: "_RemoteDirCache", stats: CopyStats,
                cancel: threading.Event, suffix: str) -> tuple[bool, str]:
    src = to_os_path(src_root, item.rel)
    target = remote_path(base, item.rel)
    # Un archivo que no existe en el destino se escribe directamente: el
    # temporal esta para que un corte no se lleve por delante la version
    # buena que ya habia, y aqui no hay ninguna. Ahorra el RNFR+RNTO, que son
    # dos idas y vueltas de las cinco que costaba cada archivo. Si se corta,
    # queda un archivo mas corto que el original y la siguiente pasada lo
    # vuelve a subir por tamano.
    fresh = item.status is Status.NEW
    tmp = target if fresh else target + suffix
    last_error = ""

    for attempt in range(RETRIES):
        if cancel.is_set():
            return False, "cancelado"
        sent = 0

        def count(n: int) -> None:
            nonlocal sent
            sent += n               # para descontarlo si este intento falla
            stats.add_bytes(n)

        try:
            with session.use(cancel, stats) as conn:
                dirs.ensure(conn, posixpath.dirname(target))
                src_stat = os.stat(src)
                with open(src, "rb", buffering=0) as fin:
                    conn.store(tmp, fin, cancel, count)
                if cancel.is_set():
                    # Ultima parada antes de publicar: un hilo abandonado que
                    # termino tarde no debe dejar el archivo puesto cuando la
                    # copia ya se reporto como cancelada.
                    raise InterruptedError
                # La fecha va antes del renombrado: si MFMT falla, el archivo
                # bueno sigue siendo el de antes, no uno con la fecha cambiada.
                conn.set_mtime(tmp, src_stat.st_mtime)
                if not fresh:
                    conn.rename(tmp, target, over=True)
            return True, ""
        except InterruptedError:
            stats.add_bytes(-sent)
            # Cancelando no se espera a abrir otra conexion solo para limpiar:
            # si no hay ninguna libre, lo que quede a medias se arregla en la
            # siguiente pasada, que lo ve mas corto que el original.
            _discard(session, tmp, cancel)
            return False, "cancelado"
        except (FtpError, *FTP_ERRORS) as exc:  # incluye OSError y los cortes de red
            last_error = describe_error(exc)
            stats.add_bytes(-sent)      # no contar dos veces al reintentar
            _discard(session, tmp)
            if attempt < RETRIES - 1 and not cancel.is_set():
                time.sleep(0.5 * (2 ** attempt))
                continue
            return False, last_error
    return False, last_error


def _discard(session: Session, path: str,
             cancel: threading.Event | None = None) -> None:
    """Borra lo que quedo a medias.

    Que no se pueda no es grave: si era un temporal, el recorrido no lo mira
    y el siguiente intento escribe con otro nombre; si era un archivo nuevo a
    medias, la siguiente pasada lo ve mas corto que el original y lo repite.
    """
    try:
        with session.use(cancel) as conn:
            conn.delete(path)
    except Exception:                                   # noqa: BLE001
        pass


class _RemoteDirCache:
    """Evita repetir MKD para la misma carpeta desde varios hilos.

    Contra FTP importa mas que en local: cada carpeta del camino es una ida y
    vuelta por la red. Se anota cada nivel por separado, no solo la carpeta
    pedida, porque si no el arbol de arriba se volveria a crear con cada
    carpeta nueva: para 20 carpetas de dos niveles eso eran 77 ordenes MKD en
    vez de 21.
    """

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def add(self, path: str) -> None:
        with self._lock:
            self._seen.update(ancestors(path))

    def ensure(self, conn: Connection, path: str) -> None:
        path = normalize_dir(path)
        with self._lock:
            if path in self._seen:
                return
            missing = [p for p in ancestors(path) if p not in self._seen]
        for parent in missing:
            # Dos hilos pueden coincidir aqui: el segundo recibe un 550 de
            # "ya existe", que `mkdir` ya se traga.
            conn.mkdir(parent)
        with self._lock:
            self._seen.update(missing)


def run_copy(
    items: list[Item],
    src_root: str,
    settings: FtpSettings,
    *,
    workers: int = 4,
    dry_run: bool = False,
    mirror_delete: bool = False,
    cancel: threading.Event | None = None,
    stats: CopyStats | None = None,
    on_item=None,
) -> CopyReport:
    """Sube los elementos seleccionados al servidor.

    Misma firma y mismo informe que `copier.run_copy`, con la ruta de destino
    sustituida por los datos del servidor.
    """
    cancel = cancel or threading.Event()
    stats = stats or CopyStats()
    report = CopyReport()
    base = normalize_dir(settings.remote_dir)

    to_copy = [i for i in items
               if i.selected and i.status in (Status.NEW, Status.MODIFIED)]
    to_delete = [i for i in items if i.selected and i.status is Status.ORPHAN] \
        if mirror_delete else []

    log.info("copia ftp a %s: %d archivo(s), %s, %d conexion(es), dry_run=%s, "
             "espejo=%s (%d a eliminar)", settings.describe(with_user=False),
             len(to_copy), f"{sum(i.size for i in to_copy) / 1e6:.1f} MB",
             workers, dry_run, mirror_delete, len(to_delete))
    stats.files_total = len(to_copy) + len(to_delete)
    stats.bytes_total = sum(i.size for i in to_copy)
    stats.started = time.monotonic()

    if dry_run:
        for item in to_copy:
            stats.add_bytes(item.size)
            stats.finish_file(True)
            if on_item:
                on_item(item, True, "simulado")
        report.copied = len(to_copy)
        report.bytes_copied = stats.bytes_total
        report.deleted = len(to_delete)
        return report

    dirs = _RemoteDirCache()
    suffix = _tmp_suffix()

    with Session(settings, workers) as session:
        try:
            with session.use(cancel) as first:
                first.makedirs(base)
            dirs.add(base)              # ya esta: que nadie la vuelva a crear
        except (FtpError, *FTP_ERRORS) as exc:
            if cancel.is_set():
                report.cancelled = True     # no llego a empezar, no es un fallo
                return report
            message = describe_error(exc)
            log.error("no se pudo preparar el destino ftp: %s", message)
            raise FtpError(message) from exc

        def upload(item: Item) -> tuple[bool, str]:
            return _upload_one(item, src_root, base, session, dirs, stats,
                               cancel, suffix)

        with Pool(max(1, workers), "ftp-copy", cancel) as pool:
            for item, (ok, message) in pool.map_unordered(upload, to_copy):
                stats.finish_file(ok)
                if ok:
                    report.copied += 1
                    report.bytes_copied += item.size
                elif message == "cancelado":
                    report.cancelled = True
                else:
                    report.errors.append((item.rel, message))
                    log.warning("fallo al subir %s: %s", item.rel, message)
                if on_item:
                    on_item(item, ok, message)
                if cancel.is_set():
                    pool.abandon()
                    break

        if cancel.is_set():
            report.cancelled = True
            return report

        if to_delete:
            _delete_orphans(session, base, to_delete, report, stats, on_item)

    log.info("copia ftp terminada: %d subidos, %d eliminados, %d errores, "
             "%.1f MB en %.1f s", report.copied, report.deleted,
             len(report.errors), report.bytes_copied / 1e6, stats.elapsed)
    return report


def _delete_orphans(session: Session, base: str, to_delete: list[Item],
                    report: CopyReport, stats: CopyStats, on_item) -> None:
    """Borra los sobrantes y recoge las carpetas que quedaron vacias.

    El equivalente local recorre el arbol entero al final; aqui cada listado
    es una ida y vuelta, asi que se prueba a borrar solo las carpetas que
    perdieron algo, subiendo mientras RMD siga funcionando: una carpeta que
    todavia tenga algo dentro simplemente falla y ahi se para.
    """
    parents: set[str] = set()
    try:
        # Los borrados van seguidos y desde un solo hilo: se pide una conexion
        # para toda la tanda en vez de una por archivo.
        with session.use() as conn:
            for item in to_delete:
                path = remote_path(base, item.rel)
                if conn.delete(path):
                    report.deleted += 1
                    stats.add_deleted()
                    parents.add(posixpath.dirname(path))
                else:
                    report.errors.append((item.rel, "no se pudo eliminar"))
                stats.finish_file(True)
                if on_item:
                    on_item(item, True, "eliminado")

            for parent in sorted(parents, key=len, reverse=True):
                current = parent
                while current.startswith(base) and current != base:
                    if not conn.rmdir(current):
                        break           # no estaba vacia: arriba tampoco
                    current = posixpath.dirname(current)
    except (FtpError, *FTP_ERRORS) as exc:
        report.errors.append(("", f"no se pudieron eliminar los sobrantes: "
                                  f"{describe_error(exc)}"))


# ------------------------------------------------------------ prueba manual

def test_connection(settings: FtpSettings) -> tuple[bool, str]:
    """Conecta, mira la carpeta base y cuenta lo que hay.

    Devuelve `(ok, detalle)`. El detalle esta escrito para el usuario: dice
    tambien que soporta el servidor, porque de eso depende si la comparacion
    podra usar la fecha o tendra que conformarse con el tamano.
    """
    if not settings.configured:
        return False, "Falta el servidor."

    started = time.monotonic()
    conn = Connection(settings)
    try:
        conn.open()
    except FtpError as exc:
        return False, str(exc)

    lines: list[str] = []
    ok = True
    try:
        base = normalize_dir(settings.remote_dir)
        if conn.welcome:
            lines.append(conn.welcome.splitlines()[0][:120])
        lines.append(f"Conectado en {(time.monotonic() - started) * 1000:.0f} ms"
                     + (" con TLS." if settings.tls else "."))

        if conn.exists_dir(base):
            try:
                entries = conn.listdir(base)
                files = sum(1 for e in entries if not e.is_dir)
                folders = len(entries) - files
                lines.append(f"Carpeta {base}: {files} archivo(s) y "
                             f"{folders} carpeta(s) en el primer nivel.")
            except FTP_ERRORS as exc:
                ok = False
                lines.append(f"No se pudo listar {base}: {describe_error(exc)}")
        else:
            # No es un fallo: la carpeta se crea en la primera copia. Pero
            # conviene decirlo, porque casi siempre es una ruta mal escrita.
            lines.append(f"La carpeta {base} todavia no existe; se creara al copiar.")

        writable, why, removed = _probe_write(conn, base)
        if writable:
            lines.append("Escritura: correcta.")
            if not removed:
                # Se puede subir pero no borrar: la copia funcionaria y el
                # modo espejo no. Mejor decirlo ahora que descubrirlo con el
                # primer sobrante que no se va.
                lines.append("Aviso: el archivo de prueba no se pudo borrar. "
                             "Con este usuario no funcionara 'Eliminar sobrantes'.")
        else:
            lines.append(f"Escritura: NO se pudo escribir ({why}).")
            if base == "/":
                lines.append("La carpeta remota es la raiz del servidor, que en "
                             "los NAS suele ser de solo lectura: apunta a una "
                             "carpeta compartida (por ejemplo /Public o /Web).")
        ok = ok and writable

        lines.append(f"Listado: {'MLSD' if conn.lists_with_mlsd else 'LIST (servidor antiguo)'}"
                     f"  ·  fecha del origen: {'MFMT' if conn.keeps_times else 'no soportada'}")
        if not conn.mtime_reliable:
            lines.append("Este servidor no conserva la fecha de los archivos, "
                         "asi que la comparacion usara solo el tamano.")
    finally:
        conn.close()

    return ok, "\n".join(lines)


def probe_name() -> str:
    """Nombre del archivo con el que se prueba la escritura.

    Sin punto inicial a proposito: muchos servidores traen un filtro de
    nombres que rechaza los ocultos —ProFTPD en los NAS de QNAP lo trae de
    fabrica, y responde "Forbidden filename"—, y la prueba fallaria por el
    nombre y no por los permisos, que es lo que se queria medir.
    """
    return f"umf-prueba-{secrets.token_hex(4)}.tmp"


def _probe_write(conn: Connection, base: str) -> tuple[bool, str, bool]:
    """Ensaya una copia entera con un archivo diminuto.

    Repite los mismos pasos que una subida de verdad —crear la carpeta,
    escribir el temporal, renombrarlo, borrarlo— y con el temporal llamandose
    igual que los de verdad. Es la unica forma de saber si se puede escribir,
    en vez de deducirlo de los permisos que anuncia el listado, y hace que un
    servidor que rechace ese nombre se vea aqui y no a mitad de la primera
    copia. Devuelve `(pudo escribir, motivo, pudo borrarlo)`.
    """
    import io

    target = remote_path(base, probe_name())
    tmp = target + _tmp_suffix()
    try:
        conn.makedirs(base)
        # Por el mismo camino que una subida de verdad, no por un atajo: si
        # este ensayo no ejercita lo mismo, no prueba nada.
        conn.store(tmp, io.BytesIO(b"update-my-folder"),
                   threading.Event(), lambda _n: None)
    except (FtpError, *FTP_ERRORS) as exc:
        return False, describe_error(exc), True
    try:
        conn.rename(tmp, target)
    except FTP_ERRORS as exc:
        conn.delete(tmp)
        return False, f"sube pero no renombra: {describe_error(exc)}", True
    return True, "", conn.delete(target)
