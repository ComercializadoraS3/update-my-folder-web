"""Configuracion persistente en %APPDATA%/UpdateMyFolder/config.json.

El archivo guarda una lista de perfiles con nombre, de modo que el mismo
ejecutable sirva para varios pares origen/destino sin reconfigurar nada.
La escritura es atomica (temporal + os.replace) para que un cierre abrupto
no deje la configuracion corrupta.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .version import APP_NAME


def data_dir() -> Path:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return data_dir() / "config.json"


def log_dir() -> Path:
    path = data_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_workers() -> int:
    """Mas hilos que nucleos: el trabajo es de E/S y pasa el tiempo esperando
    al disco o a la red, no calculando."""
    return min(32, (os.cpu_count() or 4) * 4)


def is_network_path(path: str) -> bool:
    """True para rutas UNC o unidades de red mapeadas."""
    if not path:
        return False
    try:
        full = os.path.abspath(path)
    except (OSError, ValueError):
        return False
    if full.startswith(os.sep * 2):                 # \\servidor\recurso
        return True
    drive = os.path.splitdrive(full)[0]
    if not drive or os.name != "nt":
        return False
    try:
        import ctypes
        DRIVE_REMOTE = 4
        return ctypes.windll.kernel32.GetDriveTypeW(drive + os.sep) == DRIVE_REMOTE
    except Exception:                               # noqa: BLE001
        return False


def auto_workers(kind: str, *paths: str) -> int:
    """Hilos recomendados segun donde vivan las rutas.

    Medido en este proyecto sobre disco local: el recorrido no gana nada con
    hilos (os.scandir ya es tan rapido que solo se paga el coste de coordinar
    los hilos), mientras que la copia si escala hasta unas 2.4x. En red manda
    la latencia por operacion, y ahi ambos casos ganan mucho con mas hilos.

    Por eso el valor por defecto depende de si algun extremo es de red, en vez
    de ser un numero fijo. El usuario puede forzar el suyo en Configuracion.
    """
    remote = any(is_network_path(p) for p in paths if p)
    cpu = os.cpu_count() or 4
    if kind == "scan":
        return 24 if remote else min(4, cpu)
    return 32 if remote else min(16, cpu * 2)       # copia


# Canal de actualizacion por defecto. Se deja escrito en el codigo para que una
# instalacion nueva encuentre las versiones sin que nadie configure nada; el
# usuario puede apuntar a otro repositorio o a un manifest.json propio desde
# Configuracion -> Avanzado.
#
# Un campo vacio significa "sin configurar", no "desactivado": vuelve a este
# valor al cargar. Es lo que permite que una instalacion antigua, cuyo
# config.json guarda la URL en blanco de cuando no habia canal, empiece a
# recibir actualizaciones con solo instalar una version nueva. Para no buscar
# actualizaciones esta la casilla auto_check_updates.
DEFAULT_UPDATE_URL = "https://github.com/ComercializadoraS3/update-my-folder-web"


# Omisiones con las que nace todo perfil nuevo: codigo fuente, temporales y
# archivos de estado que cada instalacion genera por su cuenta. Copiarlos de un
# entorno a otro no aporta nada y en algunos casos (web.config, log.config)
# pisa la configuracion propia del destino.
DEFAULT_EXCLUDE = [
    "*.cs",
    "*.tmp",
    "*.rpt",
    "*.pdb",
    "*.rsp",
    "web.config",
    "lastreorg.dat",
    "client.log",
    "lastcalltree.info",
    "log.config",
    "/reorgs/",
    "/PublicTempStorage/",
    "/PrivateTempStorage/",
]


# ------------------------------------------------------- contrasenas guardadas
#
# El archivo de configuracion es texto plano en %APPDATA%, asi que la
# contrasena del FTP se guarda cifrada con DPAPI: solo la descifra la misma
# cuenta de Windows en la misma maquina. Copiar el config.json a otro equipo
# se lleva el resto de los ajustes, pero no la contrasena, que es exactamente
# lo que se quiere. Fuera de Windows no hay DPAPI y solo queda ofuscarla; se
# marca con otro prefijo para no fingir que esta protegida.

_DPAPI = "dpapi:"
_PLAIN = "b64:"


def _dpapi(name: str, data: bytes) -> bytes | None:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    func = getattr(crypt32, name)
    func.restype = wintypes.BOOL
    if not func(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(out)):
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(secret: str) -> str:
    """Devuelve la contrasena lista para guardarse en el archivo."""
    if not secret:
        return ""
    raw = secret.encode("utf-8")
    if os.name == "nt":
        try:
            blob = _dpapi("CryptProtectData", raw)
            if blob:
                return _DPAPI + base64.b64encode(blob).decode("ascii")
        except Exception:                               # noqa: BLE001
            pass
    return _PLAIN + base64.b64encode(raw).decode("ascii")


def unprotect(stored: str) -> str:
    """Lee lo que dejo `protect`. Devuelve "" si ya no se puede descifrar."""
    if not stored:
        return ""
    try:
        if stored.startswith(_DPAPI):
            blob = base64.b64decode(stored[len(_DPAPI):])
            raw = _dpapi("CryptUnprotectData", blob) if os.name == "nt" else None
            return raw.decode("utf-8") if raw else ""
        if stored.startswith(_PLAIN):
            return base64.b64decode(stored[len(_PLAIN):]).decode("utf-8")
    except Exception:                                   # noqa: BLE001
        return ""
    return stored           # escrita a mano en el archivo, sin cifrar


@dataclass
class FtpSettings:
    host: str = ""
    port: int = 21
    user: str = ""
    password: str = ""
    remote_dir: str = "/"
    tls: bool = False               # FTPS explicito (AUTH TLS)
    passive: bool = True
    timeout: float = 30.0
    # La palanca que mas se nota: cada conexion sube un archivo a la vez, y
    # contra un servidor con latencia la mayor parte del tiempo se va en
    # esperar respuestas, no en transmitir. Un hilo que no consigue conectar
    # espera turno en vez de fallar (ver `_connect` en app.ftp), asi que
    # pasarse no rompe nada: simplemente no acelera mas.
    max_connections: int = 8
    encoding: str = "utf-8"

    @property
    def configured(self) -> bool:
        return bool(self.host.strip())

    def describe(self, with_user: bool = True) -> str:
        scheme = "ftps" if self.tls else "ftp"
        host = self.host or "(sin servidor)"
        port = "" if self.port in (0, 21) else f":{self.port}"
        who = f"{self.user}@" if (with_user and self.user) else ""
        path = self.remote_dir if self.remote_dir.startswith("/") else "/" + self.remote_dir
        return f"{scheme}://{who}{host}{port}{path}"

    def to_dict(self) -> dict:
        raw = asdict(self)
        raw["password"] = ""            # nunca en claro en el archivo
        raw["password_enc"] = protect(self.password)
        return raw

    @classmethod
    def from_dict(cls, raw: dict) -> "FtpSettings":
        known = {f for f in cls.__dataclass_fields__}
        settings = cls(**{k: v for k, v in raw.items() if k in known})
        stored = raw.get("password_enc") or ""
        if stored:
            settings.password = unprotect(stored)
        return settings


@dataclass
class Profile:
    name: str = "Predeterminado"
    source: str = ""
    dest: str = ""
    # "local" (carpeta o recurso de red) o "ftp". Cada modo guarda su destino
    # por separado, asi que alternar entre los dos no pierde el otro.
    dest_mode: str = "local"
    ftp: FtpSettings = field(default_factory=FtpSettings)
    include: list[str] = field(default_factory=list)
    # Una copia por perfil: la lista es editable y no debe compartirse entre
    # perfiles ni mutar la constante.
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    copy_all: bool = False
    verify_content: bool = False
    dry_run: bool = False
    mirror_delete: bool = False
    threads: int = 32            # 0 = automatico
    mtime_tolerance: float = 2.0

    @property
    def is_ftp(self) -> bool:
        return self.dest_mode == "ftp"

    @property
    def dest_label(self) -> str:
        """Como se nombra el destino en la ventana, los avisos y el registro."""
        return self.ftp.describe() if self.is_ftp else self.dest

    def workers_for(self, kind: str) -> int:
        """Hilos a usar para 'scan' o 'copy'. `threads` > 0 fuerza el valor."""
        if self.is_ftp:
            # Contra FTP el limite no lo pone la maquina sino el servidor: un
            # hilo por conexion permitida y ni uno mas. Por eso el valor manual
            # de hilos, pensado para disco y SMB, no manda aqui.
            return max(1, self.ftp.max_connections)
        if self.threads > 0:
            return self.threads
        return auto_workers(kind, self.source, self.dest)

    @property
    def worker_count(self) -> int:
        return self.workers_for("copy")

    @classmethod
    def from_dict(cls, raw: dict) -> "Profile":
        known = {f for f in cls.__dataclass_fields__}
        profile = cls(**{k: v for k, v in raw.items() if k in known and k != "ftp"})
        profile.ftp = FtpSettings.from_dict(raw.get("ftp") or {})
        if profile.dest_mode not in ("local", "ftp"):
            profile.dest_mode = "local"
        return profile

    def to_dict(self) -> dict:
        raw = asdict(self)
        raw["ftp"] = self.ftp.to_dict()
        return raw


@dataclass
class AppConfig:
    profiles: list[Profile] = field(default_factory=lambda: [Profile()])
    active_profile: str = "Predeterminado"
    update_url: str = DEFAULT_UPDATE_URL
    auto_check_updates: bool = True
    appearance: str = "system"      # system | light | dark
    max_rows_display: int = 5000
    # Solo el tamano ("1120x740"), no la posicion: la ventana arranca siempre
    # centrada. Las versiones anteriores guardaban aqui la geometria completa;
    # la ventana descarta esa parte al leerla.
    window_geometry: str = ""

    # ---------------------------------------------------------------- perfiles
    def active(self) -> Profile:
        for p in self.profiles:
            if p.name == self.active_profile:
                return p
        if not self.profiles:
            self.profiles.append(Profile())
        self.active_profile = self.profiles[0].name
        return self.profiles[0]

    def profile_names(self) -> list[str]:
        return [p.name for p in self.profiles]

    def unique_name(self, base: str) -> str:
        existing = set(self.profile_names())
        if base not in existing:
            return base
        n = 2
        while f"{base} ({n})" in existing:
            n += 1
        return f"{base} ({n})"

    # ------------------------------------------------------------ persistencia
    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        path = path or config_path()
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Configuracion ilegible: se conserva a un lado y se arranca limpio
            # en vez de impedir que la aplicacion abra.
            try:
                path.replace(path.with_suffix(".json.bad"))
            except OSError:
                pass
            return cls()
        cfg = cls()
        cfg.profiles = [Profile.from_dict(p) for p in raw.get("profiles", [])] or [Profile()]
        cfg.active_profile = raw.get("active_profile", cfg.profiles[0].name)
        cfg.update_url = raw.get("update_url") or DEFAULT_UPDATE_URL
        cfg.auto_check_updates = bool(raw.get("auto_check_updates", True))
        cfg.appearance = raw.get("appearance", "system")
        cfg.max_rows_display = int(raw.get("max_rows_display", 5000))
        cfg.window_geometry = raw.get("window_geometry", "")
        return cfg

    def save(self, path: Path | None = None) -> None:
        path = path or config_path()
        payload = {
            "version": 1,
            "profiles": [p.to_dict() for p in self.profiles],
            "active_profile": self.active_profile,
            "update_url": self.update_url,
            "auto_check_updates": self.auto_check_updates,
            "appearance": self.appearance,
            "max_rows_display": self.max_rows_display,
            "window_geometry": self.window_geometry,
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def install_root() -> Path:
    """Carpeta raiz de la instalacion (la que contiene 'versions').

    Empaquetado:  <raiz>/versions/<version>/UpdateMyFolder.exe
    Desarrollo:   la carpeta del repositorio.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if exe_dir.parent.name.lower() == "versions":
            return exe_dir.parent.parent
        return exe_dir
    return Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))
