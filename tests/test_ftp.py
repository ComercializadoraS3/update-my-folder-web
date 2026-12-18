"""Pruebas del destino por FTP, contra un servidor de mentira.

El servidor falso habla el mismo subconjunto del protocolo que el modulo usa
de verdad (MLSD, LIST, STOR, MFMT, RNFR/RNTO, DELE, MKD, RMD) y se puede
configurar sin MLSD o sin MFMT, que es como se comportan los servidores
antiguos. Asi se prueba tambien lo que pasa cuando el servidor no sabe
conservar la fecha, que es el caso que cambia la comparacion entera.
"""

import ftplib
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import ftp as ftpmod                                  # noqa: E402
from app.comparer import Status, compare                       # noqa: E402
from app.config import AppConfig, FtpSettings, Profile         # noqa: E402
from app.copier import CopyStats                               # noqa: E402
from app.rules import RuleSet                                  # noqa: E402
from app.scanner import scan_both, scan_tree                    # noqa: E402

FULL_FEATURES = {"MLST", "MFMT", "UTF8"}


class FakeServer:
    """Arbol remoto en memoria, con bloqueo porque se le habla desde varios hilos."""

    def __init__(self, features=FULL_FEATURES):
        self.features = set(features)
        # Servidor que anuncia MLSD en FEAT y luego lo rechaza: los hay.
        self.mlsd_lies = False
        # ProFTPD trae un PathDenyFilter, y en los NAS de QNAP viene puesto
        # para rechazar los nombres ocultos: "550 Forbidden filename".
        self.deny_hidden = False
        self.deny_delete = False
        # Ordenes recibidas por tipo. Cada una es una ida y vuelta por la red,
        # asi que es la medida de lo que cuesta una copia sin depender de la
        # red que haya debajo.
        self.commands: "Counter[str]" = Counter()
        # Conexiones simultaneas que admite, como el MaxClientsPerHost de
        # ProFTPD. 0 = sin limite.
        self.max_sessions = 0
        self.live = 0
        self.files: dict[str, tuple[bytes, float]] = {}
        self.dirs: set[str] = {"/"}
        self.lock = threading.Lock()
        self.stored: list[str] = []         # cada STOR, en orden
        self.renamed: list[tuple[str, str]] = []

    # ------------------------------------------------------------ utilidades

    def add_file(self, path: str, data: bytes, mtime: float) -> None:
        with self.lock:
            self.files[path] = (data, mtime)
            parent = path.rsplit("/", 1)[0] or "/"
            while parent and parent not in self.dirs:
                self.dirs.add(parent)
                parent = parent.rsplit("/", 1)[0] or "/"

    def children(self, path: str):
        path = path.rstrip("/") or "/"
        prefix = path if path.endswith("/") else path + "/"
        with self.lock:
            files = [(p.rsplit("/", 1)[1], data, mtime)
                     for p, (data, mtime) in self.files.items()
                     if p.startswith(prefix) and "/" not in p[len(prefix):]]
            dirs = [d.rsplit("/", 1)[1] for d in self.dirs
                    if d.startswith(prefix) and d != path and "/" not in d[len(prefix):]]
        return files, dirs


class FakeData:
    """Conexion de datos: lo que `transfercmd` devuelve para un STOR."""

    def __init__(self, server: FakeServer, path: str):
        self.server = server
        self.path = path
        self.chunks: list[bytes] = []

    def sendall(self, block) -> None:
        self.chunks.append(bytes(block))

    def close(self) -> None:
        with self.server.lock:
            self.server.files[self.path] = (b"".join(self.chunks), time.time())
            self.server.stored.append(self.path)

    def __enter__(self) -> "FakeData":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class FakeFTP:
    """Lo justo de `ftplib.FTP` que usa `app.ftp`."""

    server: FakeServer | None = None

    def __init__(self):
        self.encoding = "utf-8"
        self.passive = True
        self.cwd_path = "/"
        self.closed = False

    # ------------------------------------------------------------- conexion

    def connect(self, host, port, timeout):
        if host == "no-existe":
            raise OSError("no se pudo resolver el nombre")
        with self.server.lock:
            if self.server.max_sessions and self.server.live >= self.server.max_sessions:
                raise ftplib.error_temp(
                    "421 Too many connections from your IP address")
            self.server.live += 1
            self.open_session = True

    def login(self, user, password):
        if user == "malo":
            raise ftplib.error_perm("530 Login incorrect")

    def _end_session(self):
        if getattr(self, "open_session", False):
            self.open_session = False
            with self.server.lock:
                self.server.live -= 1

    def set_pasv(self, value):
        self.passive = value

    def getwelcome(self):
        return "220 Servidor de prueba"

    def quit(self):
        self.closed = True
        self._end_session()

    def close(self):
        self.closed = True
        self._end_session()

    # ------------------------------------------------------------- ordenes

    def voidcmd(self, command: str) -> str:
        head = command.split(" ")[0].upper()
        if head == "TYPE":
            self.server.commands["TYPE"] += 1
            return "200 Type set"
        return self.sendcmd(command)

    def transfercmd(self, command: str) -> FakeData:
        head, _, path = command.partition(" ")
        assert head.upper() == "STOR", head
        self.server.commands["STOR"] += 1
        self._check_name(path)
        parent = path.rsplit("/", 1)[0] or "/"
        if parent not in self.server.dirs:
            raise ftplib.error_perm("550 No such directory")
        return FakeData(self.server, path)

    def voidresp(self) -> str:
        return "226 Transfer complete"

    def sendcmd(self, command: str) -> str:
        head = command.split(" ")[0].upper()
        self.server.commands[head] += 1
        if head == "FEAT":
            if not self.server.features:
                raise ftplib.error_perm("500 Unknown command")
            return "211-Features:\n " + "\n ".join(sorted(self.server.features)) + "\n211 End"
        if head == "OPTS":
            return "200 OK"
        if head == "MFMT":
            if "MFMT" not in self.server.features:
                raise ftplib.error_perm("500 Unknown command")
            _cmd, stamp, path = command.split(" ", 2)
            with self.server.lock:
                if path not in self.server.files:
                    raise ftplib.error_perm("550 No such file")
                data, _old = self.server.files[path]
                self.server.files[path] = (data, ftpmod.parse_mdtm(stamp))
            return "213 Modify=" + stamp
        raise ftplib.error_perm("500 Unknown command")

    def pwd(self):
        return self.cwd_path

    def cwd(self, path):
        if path.rstrip("/") not in {d.rstrip("/") for d in self.server.dirs} and path != "/":
            raise ftplib.error_perm("550 Failed to change directory")
        self.cwd_path = path

    def mlsd(self, path="", facts=()):
        if "MLST" not in self.server.features or self.server.mlsd_lies:
            raise ftplib.error_perm("500 Unknown command")
        files, dirs = self.server.children(path)
        yield ".", {"type": "cdir"}
        yield "..", {"type": "pdir"}
        for name in dirs:
            yield name, {"type": "dir", "size": "0", "modify": ftpmod.format_mdtm(0)}
        for name, data, mtime in files:
            yield name, {"type": "file", "size": str(len(data)),
                         "modify": ftpmod.format_mdtm(mtime)}

    def retrlines(self, command: str, callback):
        path = command.split(" ", 1)[1]
        files, dirs = self.server.children(path)
        callback("total 8")
        for name in dirs:
            callback(f"drwxr-xr-x 2 duenio grupo 4096 Sep 18 09:33 {name}")
        for name, data, mtime in files:
            stamp = time.strftime("%b %d %H:%M", time.localtime(mtime))
            callback(f"-rw-r--r-- 1 duenio grupo {len(data)} {stamp} {name}")

    def _check_name(self, path: str) -> None:
        if self.server.deny_hidden and path.rsplit("/", 1)[1].startswith("."):
            raise ftplib.error_perm(f"550 {path}: Forbidden filename")

    def rename(self, source, target):
        self.server.commands["RNFR"] += 1
        self.server.commands["RNTO"] += 1
        self._check_name(target)
        with self.server.lock:
            if source not in self.server.files:
                raise ftplib.error_perm("550 No such file")
            if target in self.server.files:
                # Como los servidores estrictos: renombrar sobre algo que ya
                # existe se rechaza, y el modulo tiene que borrarlo primero.
                raise ftplib.error_perm("550 File exists")
            self.server.files[target] = self.server.files.pop(source)
            self.server.renamed.append((source, target))

    def delete(self, path):
        self.server.commands["DELE"] += 1
        if self.server.deny_delete:
            raise ftplib.error_perm("550 Permission denied")
        with self.server.lock:
            if path not in self.server.files:
                raise ftplib.error_perm("550 No such file")
            del self.server.files[path]

    def mkd(self, path):
        self.server.commands["MKD"] += 1
        with self.server.lock:
            if path in self.server.dirs:
                raise ftplib.error_perm("550 Already exists")
            self.server.dirs.add(path)

    def rmd(self, path):
        with self.server.lock:
            has_content = any(p.startswith(path + "/") for p in self.server.files) or \
                any(d.startswith(path + "/") for d in self.server.dirs)
            if has_content or path not in self.server.dirs:
                raise ftplib.error_perm("550 Directory not empty")
            self.server.dirs.discard(path)


def _refuse_write(_self, _command):
    """Servidor de solo lectura: acepta la orden y niega la transferencia."""
    raise ftplib.error_perm("550 Permission denied")


class FtpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="umf-ftp-"))
        self.src = self.tmp / "origen"
        self.src.mkdir()
        self.cancel = threading.Event()
        self.server = FakeServer()
        FakeFTP.server = self.server
        self.server.dirs.add("/destino")
        patcher = mock.patch.object(ftpmod.ftplib, "FTP", FakeFTP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ utilidades

    def settings(self, **kw) -> FtpSettings:
        return FtpSettings(host="servidor", user="quien", password="clave",
                           remote_dir="/destino", max_connections=3, **kw)

    def write(self, rel: str, text: str, mtime: float | None = None) -> Path:
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def copy(self, items, **kw):
        return ftpmod.run_copy(items, str(self.src), self.settings(),
                               workers=kw.pop("workers", 3),
                               cancel=kw.pop("cancel", self.cancel), **kw)

    def analyze(self, **kw):
        settings = self.settings()
        src_scan, dst_scan = scan_both(str(self.src), "", kw.pop("rules", None),
                                       self.cancel, 4,
                                       dst_scan=ftpmod.scanner_for(settings))
        return compare(src_scan, dst_scan, str(self.src), "", workers=4,
                       cancel=self.cancel,
                       size_only=not dst_scan.mtime_reliable, **kw)


class TestPaths(unittest.TestCase):
    def test_remote_dir_is_normalized(self):
        self.assertEqual(ftpmod.normalize_dir(""), "/")
        self.assertEqual(ftpmod.normalize_dir("/datos/"), "/datos")
        self.assertEqual(ftpmod.normalize_dir("\\datos\\web\\"), "/datos/web")

    def test_relative_paths_use_forward_slashes(self):
        self.assertEqual(ftpmod.remote_path("/datos", "sub/a.txt"), "/datos/sub/a.txt")
        self.assertEqual(ftpmod.remote_path("/datos", ""), "/datos")

    def test_mdtm_round_trip_is_utc(self):
        stamp = "20260918093301"
        self.assertEqual(ftpmod.format_mdtm(ftpmod.parse_mdtm(stamp)), stamp)

    def test_a_broken_mdtm_does_not_raise(self):
        self.assertEqual(ftpmod.parse_mdtm("no es una fecha"), 0.0)
        self.assertEqual(ftpmod.parse_mdtm(""), 0.0)


class TestListings(unittest.TestCase):
    def test_mlsd_keeps_files_and_folders(self):
        entry = ftpmod.parse_mlsd("a.txt", {"type": "file", "size": "12",
                                            "modify": "20260918093301"})
        self.assertFalse(entry.is_dir)
        self.assertEqual(entry.size, 12)
        self.assertEqual(ftpmod.parse_mlsd("sub", {"type": "dir"}).is_dir, True)

    def test_mlsd_drops_dot_dirs_and_links(self):
        for facts in ({"type": "cdir"}, {"type": "pdir"},
                      {"type": "OS.unix=slink:/otro"}):
            self.assertIsNone(ftpmod.parse_mlsd("x", facts))

    def test_unix_listing_with_spaces_in_the_name(self):
        entry = ftpmod.parse_list_line(
            "-rw-r--r--   1 duenio grupo     1234 Sep 18 09:33 con espacios.txt")
        self.assertEqual(entry.name, "con espacios.txt")
        self.assertEqual(entry.size, 1234)
        self.assertFalse(entry.is_dir)

    def test_unix_listing_without_group_column(self):
        entry = ftpmod.parse_list_line(
            "drwxr-xr-x  2 duenio 4096 Jan  5 2024 carpeta")
        self.assertIsNotNone(entry)
        self.assertTrue(entry.is_dir)

    def test_dos_listing(self):
        entry = ftpmod.parse_list_line("09-18-26  09:33AM              1234 datos.bin")
        self.assertEqual((entry.name, entry.size, entry.is_dir), ("datos.bin", 1234, False))
        folder = ftpmod.parse_list_line("09-18-26  09:33AM       <DIR>          carpeta")
        self.assertTrue(folder.is_dir)

    def test_noise_lines_are_ignored(self):
        for line in ("total 8", "", "   "):
            self.assertIsNone(ftpmod.parse_list_line(line))


class TestScan(FtpCase):
    def test_finds_files_at_all_depths(self):
        self.server.add_file("/destino/a.txt", b"1", 1000)
        self.server.add_file("/destino/sub/b.txt", b"22", 2000)
        result = ftpmod.scan_tree(self.settings(), workers=2)
        self.assertEqual(set(result.entries), {"a.txt", "sub/b.txt"})
        self.assertEqual(result.entries["sub/b.txt"].size, 2)
        self.assertEqual(result.entries["a.txt"].mtime, 1000)

    def test_rules_apply_the_same_as_in_local(self):
        self.server.add_file("/destino/a.txt", b"1", 1000)
        self.server.add_file("/destino/obj/b.txt", b"1", 1000)
        self.server.add_file("/destino/c.cs", b"1", 1000)
        result = ftpmod.scan_tree(self.settings(), RuleSet([], ["obj/", "*.cs"]),
                                  workers=2)
        self.assertEqual(set(result.entries), {"a.txt"})

    def test_temporary_uploads_are_not_part_of_the_tree(self):
        self.server.add_file("/destino/a.txt", b"1", 1000)
        self.server.add_file("/destino/a.txt.umf-tmp-a1b2c3d4", b"1", 1000)
        result = ftpmod.scan_tree(self.settings(), workers=2)
        self.assertEqual(set(result.entries), {"a.txt"})

    def test_a_missing_remote_folder_is_not_an_error(self):
        settings = self.settings()
        settings.remote_dir = "/todavia-no"
        result = ftpmod.scan_tree(settings, workers=2)
        self.assertEqual(result.entries, {})
        self.assertEqual(result.errors, [])

    def test_a_server_that_does_not_answer_reports_the_error(self):
        settings = self.settings()
        settings.host = "no-existe"
        result = ftpmod.scan_tree(settings, workers=2)
        self.assertEqual(result.entries, {})
        self.assertEqual(len(result.errors), 1)

    def test_a_server_that_announces_mlsd_and_then_rejects_it(self):
        """La verdad sobre MLSD se sabe al listar, no al leer FEAT.

        Si se creyera lo anunciado, el recorrido daria la fecha por buena
        cuando en realidad salio de un LIST, y la comparacion siguiente
        marcaria como modificado todo el arbol.
        """
        self.server.mlsd_lies = True
        self.server.add_file("/destino/a.txt", b"12345", time.time())
        result = ftpmod.scan_tree(self.settings(), workers=1)
        self.assertEqual(set(result.entries), {"a.txt"})
        self.assertFalse(result.mtime_reliable)

    def test_an_old_server_falls_back_to_list(self):
        self.server.features = set()        # ni MLSD ni MFMT ni FEAT
        self.server.add_file("/destino/a.txt", b"12345", time.time())
        result = ftpmod.scan_tree(self.settings(), workers=1)
        self.assertEqual(set(result.entries), {"a.txt"})
        self.assertEqual(result.entries["a.txt"].size, 5)
        # Sin MLSD ni MFMT la fecha no sirve para comparar, y hay que decirlo.
        self.assertFalse(result.mtime_reliable)


class TestCopy(FtpCase):
    def test_uploads_new_files_with_their_content_and_date(self):
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.write("sub/b.txt", "mundo", mtime=1_700_000_500)
        report = self.copy(self.analyze().items)

        self.assertEqual(report.copied, 2)
        self.assertEqual(report.errors, [])
        self.assertEqual(self.server.files["/destino/a.txt"][0], b"hola")
        self.assertEqual(self.server.files["/destino/sub/b.txt"][0], b"mundo")
        self.assertEqual(self.server.files["/destino/a.txt"][1], 1_700_000_000)

    def test_a_new_file_goes_straight_to_its_name(self):
        """No hay nada que proteger, asi que no se paga el renombrado.

        El temporal existe para que un corte no se lleve por delante la
        version buena que ya habia en el destino; si el archivo no estaba,
        RNFR+RNTO son dos idas y vueltas por archivo a cambio de nada.
        """
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.copy(self.analyze().items)
        self.assertEqual(self.server.stored, ["/destino/a.txt"])
        self.assertEqual(self.server.renamed, [])

    def test_replacing_a_file_still_goes_through_a_temporary(self):
        """Aqui si hay algo que proteger: el archivo bueno del destino.

        Viaja a un temporal y solo al final se renombra, asi que un corte a
        mitad deja el que ya estaba, entero, en vez de medio archivo.
        """
        self.server.add_file("/destino/a.txt", b"viejo", 1_600_000_000)
        self.write("a.txt", "contenido nuevo", mtime=1_700_000_000)
        self.copy(self.analyze().items)
        self.assertTrue(self.server.stored[0].startswith("/destino/a.txt.umf-tmp-"))
        self.assertEqual(self.server.renamed[0][1], "/destino/a.txt")
        self.assertNotIn(self.server.stored[0], self.server.files)

    def test_a_strict_server_is_only_asked_once(self):
        """El servidor de las pruebas no renombra sobre un archivo existente.

        Se entera en el primer archivo y a partir de ahi borra antes de
        renombrar: sin eso, cada archivo de un redespliegue pagaba un
        renombrado fallido de mas, que son dos idas y vueltas por archivo.
        """
        for n in range(5):
            self.server.add_file(f"/destino/archivo{n}.txt", b"viejo", 1_600_000_000)
            self.write(f"archivo{n}.txt", f"contenido nuevo {n}")
        report = self.copy(self.analyze().items, workers=1)
        self.assertEqual(report.copied, 5)
        # 5 renombrados buenos + el unico intento fallido del primero.
        self.assertEqual(self.server.commands["RNTO"], 6)
        for n in range(5):
            self.assertEqual(self.server.files[f"/destino/archivo{n}.txt"][0],
                             f"contenido nuevo {n}".encode())

    def test_the_transfer_mode_is_set_once_per_connection(self):
        """'TYPE I' es estado de la sesion, no de cada archivo.

        ftplib lo manda antes de cada subida; con miles de archivos pequenos
        esa ida y vuelta de mas es de lo que mas se nota.
        """
        for n in range(6):
            self.write(f"archivo{n}.txt", "hola")
        self.copy(self.analyze().items, workers=1)
        self.assertEqual(self.server.commands["TYPE"], 1)
        self.assertEqual(self.server.commands["STOR"], 6)

    def test_each_remote_folder_is_created_once(self):
        """Crear /a/b/c no debe volver a crear /a y /a/b en cada carpeta.

        Cada nivel es una ida y vuelta, y sin recordarlos el arbol de arriba
        se recreaba con cada carpeta nueva.
        """
        for n in range(4):
            self.write(f"uno/dos/tres{n}/archivo.txt", "hola")
        self.copy(self.analyze().items, workers=1)
        # /destino (ya existe), uno, dos y las cuatro hojas: 7 como mucho.
        self.assertLessEqual(self.server.commands["MKD"], 7)
        self.assertEqual(len([p for p in self.server.files]), 4)

    def test_an_existing_file_is_replaced(self):
        self.write("a.txt", "nuevo contenido", mtime=1_700_000_000)
        self.server.add_file("/destino/a.txt", b"viejo", 1_600_000_000)
        self.copy(self.analyze().items)
        self.assertEqual(self.server.files["/destino/a.txt"][0], b"nuevo contenido")

    def test_a_second_run_uploads_nothing(self):
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.write("sub/b.txt", "mundo", mtime=1_700_000_500)
        self.copy(self.analyze().items)
        again = self.analyze()
        self.assertEqual(again.pending, [])
        self.assertEqual(again.same_count, 2)

    def test_the_remote_folders_are_created(self):
        self.write("uno/dos/tres/a.txt", "hola")
        self.copy(self.analyze().items)
        self.assertIn("/destino/uno/dos/tres", self.server.dirs)

    def test_unselected_items_are_skipped(self):
        self.write("a.txt", "hola")
        self.write("b.txt", "adios")
        items = self.analyze().items
        for item in items:
            item.selected = item.rel == "a.txt"
        report = self.copy(items)
        self.assertEqual(report.copied, 1)
        self.assertNotIn("/destino/b.txt", self.server.files)

    def test_dry_run_writes_nothing(self):
        self.write("a.txt", "hola")
        report = self.copy(self.analyze().items, dry_run=True)
        self.assertEqual(report.copied, 1)
        self.assertEqual(self.server.files, {})

    def test_stats_track_bytes_and_files(self):
        self.write("a.txt", "x" * 1000)
        self.write("b.txt", "y" * 500)
        stats = CopyStats()
        self.copy(self.analyze().items, stats=stats)
        self.assertEqual(stats.files_done, 2)
        self.assertEqual(stats.bytes_done, 1500)
        self.assertEqual(stats.bytes_total, 1500)

    def test_cancelling_does_not_publish_the_file(self):
        self.write("a.txt", "x" * 100)
        items = self.analyze().items
        self.cancel.set()
        report = self.copy(items)
        self.assertTrue(report.cancelled)
        self.assertEqual(self.server.files, {})

    def test_a_failed_upload_is_reported_and_does_not_stop_the_rest(self):
        self.write("a.txt", "hola")
        self.write("b.txt", "adios")
        real_transfer = FakeFTP.transfercmd

        def flaky(fake_self, command):
            if "/destino/a.txt" in command:
                raise ftplib.error_perm("550 Permission denied")
            return real_transfer(fake_self, command)

        with mock.patch.object(FakeFTP, "transfercmd", flaky):
            report = self.copy(self.analyze().items, workers=1)
        self.assertEqual(report.copied, 1)
        self.assertEqual([rel for rel, _msg in report.errors], ["a.txt"])
        self.assertIn("/destino/b.txt", self.server.files)

    def test_more_threads_than_the_server_allows_still_copies_everything(self):
        """Pedir mas conexiones de las que el servidor admite no puede fallar.

        El usuario no tiene forma de saber ese numero, y antes cada hilo de
        mas se llevaba por delante un archivo por cada intento. Ahora espera
        turno mientras los demas avancen.
        """
        self.server.max_sessions = 2
        for n in range(8):
            self.write(f"archivo{n}.txt", f"contenido {n}")
        report = self.copy(self.analyze().items, workers=6)
        self.assertEqual(report.copied, 8)
        self.assertEqual(report.errors, [])
        self.assertEqual(len(self.server.files), 8)

    def test_a_server_that_is_down_fails_before_starting(self):
        self.write("a.txt", "hola")
        items = self.analyze().items
        with mock.patch.object(FakeFTP, "connect", side_effect=OSError("caido")):
            with self.assertRaises(ftpmod.FtpError):
                self.copy(items)

    def test_waiting_for_a_free_connection_instead_of_failing(self):
        """Sin cupo se espera turno: la conexion llega cuando otro la suelta."""
        session = ftpmod.Session(self.settings(), limit=1)
        held = session.acquire()
        arrived = []

        waiter = threading.Thread(
            target=lambda: arrived.append(session.acquire(None, CopyStats())),
            daemon=True)
        waiter.start()
        waiter.join(0.4)
        self.assertTrue(waiter.is_alive(), "deberia seguir esperando turno")

        session.release(held)
        waiter.join(5)
        self.assertEqual(arrived, [held])       # le toco la que se libero
        session.close_all()

    def test_giving_up_when_no_connection_stands_and_nobody_advances(self):
        """La paciencia no puede volverse un cuelgue.

        Se espera mientras alguien avance; si no queda ninguna conexion en pie
        y hace rato que no se mueve un byte, hay que rendirse y decirlo.
        """
        session = ftpmod.Session(self.settings(), limit=2)
        stats = CopyStats()
        stats.last_progress -= 3600         # como si no avanzara desde hace rato
        started = time.monotonic()
        with mock.patch.object(FakeFTP, "connect", side_effect=OSError("caido")):
            with self.assertRaises(ftpmod.FtpError):
                session.acquire(threading.Event(), stats)
        self.assertLess(time.monotonic() - started, 30)

    def test_no_temporary_files_are_left_behind(self):
        self.write("a.txt", "hola")
        self.copy(self.analyze().items)
        leftovers = [p for p in self.server.files if ".umf-tmp" in p]
        self.assertEqual(leftovers, [])


class TestMirror(FtpCase):
    def test_orphans_are_deleted_and_empty_folders_collected(self):
        self.write("a.txt", "hola")
        self.server.add_file("/destino/sobrante/viejo.txt", b"x", 1000)
        comparison = self.analyze()
        for item in comparison.items:
            item.selected = True
        report = self.copy(comparison.items, mirror_delete=True)
        self.assertEqual(report.deleted, 1)
        self.assertNotIn("/destino/sobrante/viejo.txt", self.server.files)
        self.assertNotIn("/destino/sobrante", self.server.dirs)

    def test_orphans_survive_without_mirror(self):
        self.write("a.txt", "hola")
        self.server.add_file("/destino/viejo.txt", b"x", 1000)
        self.copy(self.analyze().items)
        self.assertIn("/destino/viejo.txt", self.server.files)


class TestOldServer(FtpCase):
    """Servidor sin MFMT: no sabe ponerle al archivo la fecha del origen."""

    def setUp(self):
        super().setUp()
        self.server.features = {"MLST"}     # lista bien, pero no fija fechas

    def test_the_upload_keeps_the_server_date(self):
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.copy(self.analyze().items)
        self.assertNotEqual(self.server.files["/destino/a.txt"][1], 1_700_000_000)

    def test_a_second_run_does_not_copy_it_all_again(self):
        """Sin MFMT la fecha del destino nunca coincide con la del origen.

        Comparando por fecha, cada pasada volveria a subir el arbol entero;
        por eso el recorrido avisa y la comparacion se queda con el tamano.
        """
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.copy(self.analyze().items)
        again = self.analyze()
        self.assertEqual(again.pending, [])

    def test_a_change_of_size_is_still_detected(self):
        self.write("a.txt", "hola", mtime=1_700_000_000)
        self.copy(self.analyze().items)
        self.write("a.txt", "hola mucho mas larga", mtime=1_700_000_000)
        pending = self.analyze().pending
        self.assertEqual([i.rel for i in pending], ["a.txt"])
        self.assertEqual(pending[0].status, Status.MODIFIED)


class TestConnectionTest(FtpCase):
    def test_a_good_server_reports_what_it_supports(self):
        self.server.add_file("/destino/a.txt", b"x", 1000)
        ok, detail = ftpmod.test_connection(self.settings())
        self.assertTrue(ok, detail)
        self.assertIn("MLSD", detail)
        self.assertIn("MFMT", detail)
        self.assertIn("1 archivo(s)", detail)

    def test_a_wrong_password_is_explained(self):
        settings = self.settings()
        settings.user = "malo"
        ok, detail = ftpmod.test_connection(settings)
        self.assertFalse(ok)
        self.assertIn("rechazados", detail)

    def test_a_server_that_is_not_there(self):
        settings = self.settings()
        settings.host = "no-existe"
        ok, detail = ftpmod.test_connection(settings)
        self.assertFalse(ok)
        self.assertIn("No se pudo conectar", detail)

    def test_an_empty_host_is_caught_before_connecting(self):
        ok, detail = ftpmod.test_connection(FtpSettings())
        self.assertFalse(ok)
        self.assertIn("servidor", detail)

    def test_a_missing_folder_is_announced_not_failed(self):
        settings = self.settings()
        settings.remote_dir = "/todavia-no"
        ok, detail = ftpmod.test_connection(settings)
        self.assertTrue(ok, detail)
        self.assertIn("todavia no existe", detail)

    def test_an_old_server_warns_about_the_comparison(self):
        self.server.features = {"MLST"}
        ok, detail = ftpmod.test_connection(self.settings())
        self.assertTrue(ok, detail)
        self.assertIn("solo el tamano", detail)

    def test_a_server_that_forbids_hidden_names(self):
        """Regresion: el archivo de prueba se llamaba '.umf-tmp-xxxx.probe'.

        ProFTPD, que es lo que corre en los NAS de QNAP, trae un filtro que
        rechaza los nombres que empiezan por punto, asi que la prueba fallaba
        con "Forbidden filename" en servidores donde se podia escribir
        perfectamente.
        """
        self.server.deny_hidden = True
        ok, detail = ftpmod.test_connection(self.settings())
        self.assertTrue(ok, detail)
        self.assertIn("Escritura: correcta", detail)

    def test_the_probe_leaves_no_file_behind(self):
        ftpmod.test_connection(self.settings())
        self.assertEqual(self.server.files, {})

    def test_the_probe_is_not_a_hidden_name(self):
        for _ in range(20):
            self.assertFalse(ftpmod.probe_name().startswith("."))

    def test_copying_works_on_a_server_that_forbids_hidden_names(self):
        """El temporal de una subida no puede empezar por punto tampoco.

        Se comprueba aparte de la prueba de conexion: de nada sirve que el
        boton diga que todo va bien si luego la copia falla archivo por
        archivo contra ese mismo servidor.
        """
        self.server.deny_hidden = True
        self.write("a.txt", "hola", mtime=1_700_000_000)
        report = self.copy(self.analyze().items)
        self.assertEqual((report.copied, report.errors), (1, []))
        self.assertEqual(self.server.files["/destino/a.txt"][0], b"hola")

    def test_a_server_that_uploads_but_does_not_delete(self):
        self.server.deny_delete = True
        ok, detail = ftpmod.test_connection(self.settings())
        self.assertTrue(ok, detail)
        self.assertIn("no se pudo borrar", detail)

    def test_writing_to_the_root_suggests_a_share(self):
        settings = self.settings()
        settings.remote_dir = "/"
        with mock.patch.object(FakeFTP, "transfercmd", _refuse_write):
            ok, detail = ftpmod.test_connection(settings)
        self.assertFalse(ok)
        self.assertIn("carpeta compartida", detail)

    def test_a_read_only_server_fails_the_test(self):
        with mock.patch.object(FakeFTP, "transfercmd", _refuse_write):
            ok, detail = ftpmod.test_connection(self.settings())
        self.assertFalse(ok)
        self.assertIn("NO se pudo escribir", detail)

    def test_a_server_that_uploads_but_refuses_to_rename(self):
        """Algunos servidores dejan escribir y no dejan renombrar.

        La copia lo necesita para reemplazar un archivo que ya existe, asi
        que la prueba lo ensaya y no se limita a subir.
        """
        def refuse(_self, source, target):
            raise ftplib.error_perm("550 Rename denied")

        with mock.patch.object(FakeFTP, "rename", refuse):
            ok, detail = ftpmod.test_connection(self.settings())
        self.assertFalse(ok)
        self.assertIn("no renombra", detail)
        self.assertEqual(self.server.files, {})     # no deja el temporal


class TestProfile(unittest.TestCase):
    def test_a_new_profile_copies_to_a_local_folder(self):
        self.assertEqual(Profile().dest_mode, "local")
        self.assertFalse(Profile().is_ftp)

    def test_the_password_is_not_saved_in_the_clear(self):
        p = Profile()
        p.ftp.host, p.ftp.password = "servidor", "secreta"
        stored = p.to_dict()["ftp"]
        self.assertEqual(stored["password"], "")
        self.assertNotIn("secreta", str(stored))
        self.assertEqual(Profile.from_dict(p.to_dict()).ftp.password, "secreta")

    def test_a_config_from_an_older_version_still_loads(self):
        old = {"name": "Uno", "source": "C:/a", "dest": "C:/b", "threads": 8}
        profile = Profile.from_dict(old)
        self.assertEqual(profile.dest_mode, "local")
        self.assertEqual(profile.ftp, FtpSettings())

    def test_the_whole_config_survives_a_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = AppConfig()
            p = cfg.profiles[0]
            p.dest_mode = "ftp"
            p.ftp = FtpSettings(host="servidor", user="quien", password="clave",
                                remote_dir="/web", tls=True, max_connections=2)
            cfg.save(path)
            self.assertNotIn("clave", path.read_text(encoding="utf-8"))

            loaded = AppConfig.load(path).profiles[0]
            self.assertTrue(loaded.is_ftp)
            self.assertEqual(loaded.ftp.host, "servidor")
            self.assertEqual(loaded.ftp.password, "clave")
            self.assertTrue(loaded.ftp.tls)

    def test_ftp_uses_one_thread_per_allowed_connection(self):
        p = Profile(dest_mode="ftp", threads=32)
        p.ftp.max_connections = 3
        # El valor manual de hilos es para disco y SMB; contra FTP manda lo
        # que el servidor aguanta.
        self.assertEqual(p.workers_for("copy"), 3)
        self.assertEqual(p.workers_for("scan"), 3)

    def test_the_destination_label_names_the_server(self):
        p = Profile(dest_mode="ftp")
        p.ftp = FtpSettings(host="servidor", user="quien", remote_dir="/web")
        self.assertEqual(p.dest_label, "ftp://quien@servidor/web")
        p.ftp.tls = True
        self.assertTrue(p.dest_label.startswith("ftps://"))


class TestLocalIsUntouched(unittest.TestCase):
    """El modo local no cambia por que exista el de FTP."""

    def test_a_local_profile_still_scans_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("hola", encoding="utf-8")
            result = scan_tree(str(root), workers=2)
            self.assertEqual(set(result.entries), {"a.txt"})


if __name__ == "__main__":
    unittest.main()
