"""Recorrido paralelo de arboles de directorios.

Dos decisiones sostienen el rendimiento de todo el programa:

1. `os.scandir` en lugar de `os.walk` + `os.stat`. En Windows el `stat` de un
   DirEntry viene precargado desde FindFirstFile, asi que tamano y fecha
   salen sin una sola llamada al sistema adicional. En arboles grandes esa
   sola diferencia vale segundos frente a decenas de segundos.

2. Recorrido por niveles sobre un grupo de hilos. El trabajo es de E/S y
   libera el GIL en cada llamada al sistema, asi que los hilos si escalan,
   sobre todo contra rutas de red donde manda la latencia. El grupo es de
   `app.pool`, abandonable: un recurso de red que deja de responder a mitad
   del recorrido no puede impedir que el programa termine.

Las carpetas excluidas se podan antes de descender: nunca se listan.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field

from .logging_setup import get as get_logger
from .pool import Pool
from .rules import RuleSet

log = get_logger("scanner")

# Temporales del copiador: "<nombre>.umf-tmp-a3f9c1de", y sin el identificador
# en los que dejaron las versiones anteriores. Se describe aqui en vez de
# importarlo de app.copier: el copiador ya importa este modulo y hacerlo al
# reves cerraria el circulo. El patron es estricto a proposito, para no tapar
# un archivo del usuario que resulte llamarse parecido.
TMP_NAME = re.compile(r"\.umf-tmp(-[0-9a-f]{8})?$")


@dataclass(slots=True)
class Entry:
    rel: str
    size: int
    mtime: float


@dataclass
class ScanResult:
    entries: dict[str, Entry] = field(default_factory=dict)
    dir_count: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    # False cuando la fecha de los archivos no se pudo obtener de forma fiable.
    # Solo ocurre contra servidores FTP antiguos, sin MLSD o sin MFMT; quien
    # compara lo mira para no dar por modificado todo el arbol en cada pasada.
    mtime_reliable: bool = True

    @property
    def total_bytes(self) -> int:
        return sum(e.size for e in self.entries.values())


def to_os_path(root: str, rel: str) -> str:
    return os.path.join(root, rel.replace("/", os.sep)) if rel else root


def join_rel(reldir: str, name: str) -> str:
    return f"{reldir}/{name}" if reldir else name


def dir_state(rel: str, rules: RuleSet | None,
              dir_included: bool) -> tuple[bool, bool]:
    """Que hacer con una carpeta: (se desciende, sus archivos ya entran).

    Vive aqui y no dentro del recorrido porque el recorrido por FTP
    (`app.ftp`) aplica las mismas reglas sobre un listado remoto: si cada
    lado las interpretara por su cuenta, un perfil filtraria distinto segun
    el modo de destino.
    """
    if rules is None:
        return True, True
    if rules.dir_excluded(rel):
        return False, False
    return True, dir_included or rules.dir_included(rel)


def file_allowed(rel: str, name: str, rules: RuleSet | None,
                 dir_included: bool) -> bool:
    """Si un archivo entra en el arbol. Ver `dir_state`."""
    if TMP_NAME.search(name):
        # Temporal de una copia en curso o abandonada: no es parte del arbol
        # y no debe salir como sobrante.
        return False
    if rules is None:
        return True
    if rules.file_excluded(rel, name):
        return False
    if rules.has_includes and not dir_included:
        return rules.file_include_match(rel, name)
    return True


def _list_dir(root: str, reldir: str, rules: RuleSet | None, dir_included: bool):
    """Lista un directorio. Devuelve (archivos, subdirectorios, error)."""
    files: list[Entry] = []
    subdirs: list[tuple[str, bool]] = []
    try:
        with os.scandir(to_os_path(root, reldir)) as it:
            for de in it:
                try:
                    # follow_symlinks=False deja fuera enlaces y uniones
                    # (junctions), que en Windows son la via habitual a los
                    # ciclos infinitos de recorrido.
                    if de.is_dir(follow_symlinks=False):
                        rel = join_rel(reldir, de.name)
                        descend, included = dir_state(rel, rules, dir_included)
                        if descend:
                            subdirs.append((rel, included))
                    elif de.is_file(follow_symlinks=False):
                        rel = join_rel(reldir, de.name)
                        if not file_allowed(rel, de.name, rules, dir_included):
                            continue
                        st = de.stat()      # gratis en Windows: ya venia en el listado
                        files.append(Entry(rel, st.st_size, st.st_mtime))
                except OSError:
                    continue                # una entrada ilegible no aborta el listado
    except OSError as exc:
        return files, subdirs, (reldir or ".", str(exc))
    return files, subdirs, None


def scan_tree(
    root: str,
    rules: RuleSet | None = None,
    cancel: threading.Event | None = None,
    workers: int = 16,
    on_progress=None,
    missing_ok: bool = False,
) -> ScanResult:
    """Recorre `root` aplicando `rules` y devuelve el mapa rel -> Entry.

    `on_progress(archivos, carpetas)` se llama cada nivel para alimentar la
    interfaz sin inundarla de eventos. Con `missing_ok` una raiz inexistente
    devuelve un resultado vacio en vez de un error: es lo normal para el
    destino en la primera sincronizacion.
    """
    started = time.monotonic()
    result = ScanResult()
    if not os.path.isdir(root):
        if not missing_ok:
            result.errors.append((root, "La ruta no existe o no es una carpeta"))
        return result

    cancel = cancel or threading.Event()
    level: list[tuple[str, bool]] = [("", not (rules and rules.has_includes))]

    def list_one(item: tuple[str, bool]):
        return _list_dir(root, item[0], rules, item[1])

    with Pool(max(1, workers), "scan", cancel) as pool:
        while level and not cancel.is_set():
            next_level: list[tuple[str, bool]] = []
            for _item, (files, subdirs, error) in pool.map_unordered(list_one, level):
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

    log.debug("recorrido %s: %d archivos, %d carpetas, %d hilos, %.0f ms",
              root, len(result.entries), result.dir_count, workers,
              (time.monotonic() - started) * 1000)
    if result.errors:
        log.warning("recorrido %s: %d carpeta(s) ilegibles", root, len(result.errors))
    return result


def scan_both(
    src_root: str,
    dst_root: str,
    rules: RuleSet | None,
    cancel: threading.Event,
    workers: int,
    on_progress=None,
    dst_scan=None,
) -> tuple[ScanResult, ScanResult]:
    """Recorre origen y destino a la vez.

    Solaparlos importa mucho cuando uno de los dos esta en red: el tiempo
    total pasa a ser el del lado mas lento en vez de la suma de ambos.

    `dst_scan(rules, cancel, workers, on_progress)` sustituye el recorrido del
    destino. Es el punto por donde entra el destino FTP sin que este modulo
    sepa nada de FTP ni la ventana tenga que orquestar dos recorridos.
    """
    counts = {"src": (0, 0), "dst": (0, 0)}
    lock = threading.Lock()

    def report(which):
        def _cb(files, dirs):
            if on_progress is None:
                return
            with lock:
                counts[which] = (files, dirs)
                total_files = counts["src"][0] + counts["dst"][0]
                total_dirs = counts["src"][1] + counts["dst"][1]
            on_progress(total_files, total_dirs)
        return _cb

    half = max(2, workers // 2)
    jobs = [("src", src_root, False), ("dst", dst_root, True)]

    def scan_one(job):
        which, root, missing_ok = job
        if which == "dst" and dst_scan is not None:
            return dst_scan(rules, cancel, half, report(which))
        return scan_tree(root, rules, cancel, half, report(which), missing_ok)

    done: dict[str, ScanResult] = {}
    with Pool(2, "scan-root", cancel) as pool:
        for job, result in pool.map_unordered(scan_one, jobs):
            done[job[0]] = result

    # Un lado puede faltar si se cancelo o si se abandono el hilo. Quien llama
    # comprueba `cancel` antes de comparar, asi que ese resultado vacio no se
    # llega a usar como si el arbol estuviera de verdad vacio.
    return done.get("src", ScanResult()), done.get("dst", ScanResult())
