"""Dialogo de configuracion: perfiles, reglas y ajustes avanzados."""

from __future__ import annotations

import copy
import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

from ..comparer import format_size
from ..config import (DEFAULT_EXCLUDE, AppConfig, FtpSettings, Profile,
                      config_path, data_dir, log_dir)
from ..rules import RuleSet, compile_rule
from ..scanner import scan_tree
from ..version import APP_TITLE, __version__
from .theme import apply_treeview_style

MODES = {"Carpeta local o de red": "local", "Servidor FTP": "ftp"}
MODE_LABELS = {v: k for k, v in MODES.items()}

SYNTAX_HELP = (
    "*.cs            todos los archivos con esa extension, a cualquier profundidad\n"
    "ejemplo.cs      solo los archivos con ese nombre exacto\n"
    "/reorgs/        la carpeta 'reorgs' en la raiz del origen\n"
    "reorgs/         cualquier carpeta llamada 'reorgs', a cualquier profundidad\n"
    "/src/app/*.cs   ruta anclada a la raiz, con comodin\n"
    "**/obj/         igual que 'obj/'\n\n"
    "Un patron por linea. Las lineas que empiezan con # son comentarios.\n"
    "Si la lista de inclusion esta vacia entra todo. La omision siempre gana."
)


class ConfigDialog(ctk.CTkToplevel):
    def __init__(self, parent, config: AppConfig):
        super().__init__(parent)
        self.cfg = config
        self.parent = parent
        self.editing = config.active().name

        self.title("Configuracion")
        self.geometry("900x680")
        self.minsize(820, 620)
        self.transient(parent)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self.tabs = ctk.CTkTabview(self)
        self.tabs.grid(row=0, column=0, sticky="nsew", padx=14, pady=(14, 0))
        for name in ("Perfiles y rutas", "FTP", "Reglas", "Avanzado"):
            self.tabs.add(name)

        self._build_profiles(self.tabs.tab("Perfiles y rutas"))
        self._build_ftp(self.tabs.tab("FTP"))
        self._build_rules(self.tabs.tab("Reglas"))
        self._build_advanced(self.tabs.tab("Avanzado"))

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=1, column=0, sticky="ew", padx=14, pady=12)
        footer.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(footer, text=f"Configuracion: {config_path()}",
                     anchor="w", text_color=("gray45", "gray60")).grid(
            row=0, column=0, sticky="w")
        ctk.CTkButton(footer, text="Cerrar", width=120, command=self.close).grid(
            row=0, column=1)

        self.load_profile(self.editing)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(120, self.grab_set)      # tras dibujarse, para no parpadear

    # ------------------------------------------------------------------ perfiles

    def _build_profiles(self, tab) -> None:
        tab.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(tab, text="Perfil", font=("Segoe UI Semibold", 13)).grid(
            row=0, column=0, sticky="w", padx=8, pady=(12, 6))
        self.profile_menu = ctk.CTkOptionMenu(
            tab, values=self.cfg.profile_names(), width=260, command=self.on_switch)
        self.profile_menu.grid(row=0, column=1, sticky="w", pady=(12, 6))

        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=1, column=1, sticky="w", pady=(0, 14))
        for col, (text, command) in enumerate((
                ("Nuevo", self.new_profile),
                ("Duplicar", self.duplicate_profile),
                ("Renombrar", self.rename_profile),
                ("Eliminar", self.delete_profile))):
            ctk.CTkButton(buttons, text=text, width=104, fg_color="transparent",
                          border_width=1, command=command).grid(
                row=0, column=col, padx=(0, 8))

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()

        ctk.CTkLabel(tab, text="Ruta de origen", anchor="w").grid(
            row=2, column=0, sticky="w", padx=8, pady=(10, 0))
        source_row = ctk.CTkFrame(tab, fg_color="transparent")
        source_row.grid(row=2, column=1, sticky="ew", pady=(10, 0))
        source_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(source_row, textvariable=self.source_var, height=34).grid(
            row=0, column=0, sticky="ew")
        ctk.CTkButton(source_row, text="Examinar", width=100,
                      command=lambda: self.browse(self.source_var)).grid(
            row=0, column=1, padx=(8, 0))
        ctk.CTkLabel(tab, text="De donde se leen los archivos.", anchor="w",
                     text_color=("gray45", "gray60")).grid(
            row=3, column=1, sticky="w", pady=(2, 0))

        ctk.CTkLabel(tab, text="Destino", anchor="w").grid(
            row=4, column=0, sticky="w", padx=8, pady=(18, 0))
        self.mode_buttons = ctk.CTkSegmentedButton(
            tab, values=list(MODES), command=self.on_mode_change)
        self.mode_buttons.grid(row=4, column=1, sticky="w", pady=(18, 0))

        ctk.CTkLabel(tab, text="Ruta de destino", anchor="w").grid(
            row=5, column=0, sticky="w", padx=8, pady=(10, 0))
        dest_row = ctk.CTkFrame(tab, fg_color="transparent")
        dest_row.grid(row=5, column=1, sticky="ew", pady=(10, 0))
        dest_row.grid_columnconfigure(0, weight=1)
        self.dest_entry = ctk.CTkEntry(dest_row, textvariable=self.dest_var, height=34)
        self.dest_entry.grid(row=0, column=0, sticky="ew")
        self.dest_browse = ctk.CTkButton(dest_row, text="Examinar", width=100,
                                         command=lambda: self.browse(self.dest_var))
        self.dest_browse.grid(row=0, column=1, padx=(8, 0))
        self.dest_hint = ctk.CTkLabel(tab, text="", anchor="w", justify="left",
                                      text_color=("gray45", "gray60"))
        self.dest_hint.grid(row=6, column=1, sticky="w", pady=(2, 0))

        ctk.CTkLabel(
            tab, justify="left", anchor="w", text_color=("gray45", "gray60"),
            text=("Cada perfil guarda sus propias rutas, reglas y opciones.\n"
                  "Se aplican en cuanto cierras esta ventana y quedan guardados "
                  "para la proxima vez que abras el programa.")).grid(
            row=8, column=1, sticky="w", pady=(24, 0))

    def load_profile(self, name: str) -> None:
        self.editing = name
        p = self._profile()
        self.profile_menu.configure(values=self.cfg.profile_names())
        self.profile_menu.set(name)
        self.source_var.set(p.source)
        self.dest_var.set(p.dest)
        self.mode_buttons.set(MODE_LABELS.get(p.dest_mode, MODE_LABELS["local"]))
        self.host_var.set(p.ftp.host)
        self.port_var.set(str(p.ftp.port or 21))
        self.user_var.set(p.ftp.user)
        self.password_var.set(p.ftp.password)
        self.remote_dir_var.set(p.ftp.remote_dir or "/")
        self.tls_var.set(p.ftp.tls)
        self.passive_var.set(p.ftp.passive)
        self.connections_var.set(str(p.ftp.max_connections))
        self.ftp_timeout_var.set(str(p.ftp.timeout))
        self._show_test("")
        self.refresh_mode()
        self.include_box.delete("1.0", "end")
        self.include_box.insert("1.0", "\n".join(p.include))
        self.exclude_box.delete("1.0", "end")
        self.exclude_box.insert("1.0", "\n".join(p.exclude))
        self.threads_var.set(str(p.threads or 0))
        self.tolerance_var.set(str(p.mtime_tolerance))
        self.validate_rules()

    def _profile(self) -> Profile:
        for p in self.cfg.profiles:
            if p.name == self.editing:
                return p
        return self.cfg.profiles[0]

    def flush(self) -> None:
        """Vuelca el contenido de los widgets al perfil que se esta editando."""
        p = self._profile()
        p.source = self.source_var.get().strip()
        p.dest = self.dest_var.get().strip()
        p.dest_mode = MODES.get(self.mode_buttons.get(), "local")
        p.ftp = self._ftp_from_widgets()
        p.include = _lines(self.include_box.get("1.0", "end"))
        p.exclude = _lines(self.exclude_box.get("1.0", "end"))
        p.threads = _as_int(self.threads_var.get(), 0, low=0, high=256)
        p.mtime_tolerance = _as_float(self.tolerance_var.get(), 2.0, low=0.0, high=3600.0)
        self.cfg.max_rows_display = _as_int(self.rows_var.get(), 5000, low=500, high=200_000)
        self.cfg.update_url = self.update_url_var.get().strip()
        self.cfg.auto_check_updates = bool(self.auto_update_var.get())

    def on_switch(self, name: str) -> None:
        self.flush()
        self.cfg.active_profile = name
        self.load_profile(name)

    def new_profile(self) -> None:
        name = _ask_text(self, "Nuevo perfil", "Nombre del perfil:")
        if not name:
            return
        self.flush()
        profile = Profile(name=self.cfg.unique_name(name))
        self.cfg.profiles.append(profile)
        self.cfg.active_profile = profile.name
        self.load_profile(profile.name)

    def duplicate_profile(self) -> None:
        self.flush()
        source = self._profile()
        # Copia profunda: con una superficial el clon compartiria las listas de
        # reglas y los datos del FTP con el original, y editar uno cambiaria
        # el otro sin que se note hasta la siguiente copia.
        clone = copy.deepcopy(source)
        clone.name = self.cfg.unique_name(f"{source.name} copia")
        self.cfg.profiles.append(clone)
        self.cfg.active_profile = clone.name
        self.load_profile(clone.name)

    def rename_profile(self) -> None:
        current = self._profile()
        name = _ask_text(self, "Renombrar perfil", "Nuevo nombre:", current.name)
        if not name or name == current.name:
            return
        self.flush()
        current.name = self.cfg.unique_name(name)
        self.cfg.active_profile = current.name
        self.load_profile(current.name)

    def delete_profile(self) -> None:
        if len(self.cfg.profiles) == 1:
            messagebox.showinfo(APP_TITLE, "Debe existir al menos un perfil.", parent=self)
            return
        current = self._profile()
        if not messagebox.askokcancel(
                APP_TITLE, f"Eliminar el perfil '{current.name}'?", parent=self):
            return
        self.cfg.profiles.remove(current)
        self.cfg.active_profile = self.cfg.profiles[0].name
        self.load_profile(self.cfg.active_profile)

    def browse(self, var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(initialdir=var.get() or None, parent=self)
        if chosen:
            var.set(os.path.normpath(chosen))

    def on_mode_change(self, _choice: str = "") -> None:
        self.refresh_mode()

    def refresh_mode(self) -> None:
        """Deja a la vista cual de los dos destinos manda.

        Los dos siguen guardados en el perfil: cambiar de modo no borra la
        ruta local ni los datos del servidor, solo elige cual se usa.
        """
        ftp = MODES.get(self.mode_buttons.get(), "local") == "ftp"
        state = "disabled" if ftp else "normal"
        self.dest_entry.configure(state=state)
        self.dest_browse.configure(state=state)
        if ftp:
            self.dest_hint.configure(
                text="El destino es el servidor de la pestana FTP; la ruta local "
                     "queda guardada por si vuelves a este modo.")
        else:
            self.dest_hint.configure(text="A donde se copian. Se crea si no existe.")
        self.ftp_status.configure(
            text="" if ftp else "Este perfil copia a una carpeta; los datos de "
                                "abajo quedan guardados pero no se usan.")

    # ----------------------------------------------------------------- ftp

    def _build_ftp(self, tab) -> None:
        tab.grid_columnconfigure(1, weight=1)

        self.host_var = tk.StringVar()
        self.port_var = tk.StringVar(value="21")
        self.user_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.remote_dir_var = tk.StringVar(value="/")
        self.tls_var = tk.BooleanVar(value=False)
        self.passive_var = tk.BooleanVar(value=True)
        self.connections_var = tk.StringVar(value="4")
        self.ftp_timeout_var = tk.StringVar(value="30")

        row = 0

        def line(label: str, fill, hint: str = "") -> None:
            """Una fila: etiqueta a la izquierda y sus campos a la derecha.

            Los campos se crean dentro del marco de la fila —`fill(marco)`—
            para poder poner dos en la misma linea, como el servidor y el
            puerto: la pestana entera tiene que caber sin barra de
            desplazamiento en la ventana de 900x680.
            """
            nonlocal row
            ctk.CTkLabel(tab, text=label, anchor="w").grid(
                row=row, column=0, sticky="w", padx=8, pady=(10, 0))
            holder = ctk.CTkFrame(tab, fg_color="transparent")
            holder.grid(row=row, column=1, sticky="w", pady=(10, 0))
            fill(holder)
            row += 1
            if hint:
                ctk.CTkLabel(tab, text=hint, anchor="w", justify="left",
                             text_color=("gray45", "gray60")).grid(
                    row=row, column=1, sticky="w")
                row += 1

        def entry(parent, variable: tk.StringVar, width: int, column: int = 0,
                  show: str = "") -> None:
            box = ctk.CTkEntry(parent, textvariable=variable, width=width, height=32)
            if show:
                box.configure(show=show)
            box.grid(row=0, column=column, padx=(0 if column == 0 else 10, 0))

        def pair(variable, width, label, second, second_width):
            def fill(parent) -> None:
                entry(parent, variable, width)
                ctk.CTkLabel(parent, text=label).grid(row=0, column=1, padx=(16, 0))
                entry(parent, second, second_width, column=2)
            return fill

        line("Servidor", pair(self.host_var, 300, "Puerto", self.port_var, 80),
             "Nombre o IP, sin 'ftp://'. El puerto es 21 salvo que el servidor "
             "use otro.")
        line("Usuario", lambda parent: entry(parent, self.user_var, 300))
        line("Contrasena",
             lambda parent: entry(parent, self.password_var, 300, show="*"),
             "Se guarda cifrada con la cuenta de Windows: el archivo de "
             "configuracion no sirve en otro equipo.")
        line("Carpeta remota", lambda parent: entry(parent, self.remote_dir_var, 300),
             "Raiz del destino dentro del servidor. Se crea si no existe.")

        checks = ctk.CTkFrame(tab, fg_color="transparent")
        checks.grid(row=row, column=1, sticky="w", pady=(12, 0))
        ctk.CTkCheckBox(checks, text="FTPS explicito (AUTH TLS)",
                        variable=self.tls_var).grid(row=0, column=0, sticky="w")
        ctk.CTkCheckBox(checks, text="Modo pasivo",
                        variable=self.passive_var).grid(row=0, column=1, padx=(24, 0),
                                                        sticky="w")
        row += 1
        ctk.CTkLabel(tab, anchor="w", justify="left", text_color=("gray45", "gray60"),
                     text="Sin TLS la contrasena y los archivos viajan en claro. "
                          "El modo pasivo es el que atraviesa cortafuegos y NAT.").grid(
            row=row, column=1, sticky="w", pady=(2, 0))
        row += 1

        line("Conexiones",
             pair(self.connections_var, 80, "Espera (s)", self.ftp_timeout_var, 80),
             "Conexiones simultaneas: es lo que mas acelera la copia. Si pides mas de "
             "las que admite el servidor se usan las que haya.\nLa espera es lo que "
             "se le aguanta al servidor antes de dar una operacion por perdida.")

        actions = ctk.CTkFrame(tab, fg_color="transparent")
        actions.grid(row=row, column=1, sticky="w", pady=(16, 0))
        self.test_button = ctk.CTkButton(actions, text="Probar conexion", width=170,
                                         command=self.test_ftp)
        self.test_button.grid(row=0, column=0)
        self.ftp_status = ctk.CTkLabel(actions, text="", anchor="w",
                                       text_color=("gray45", "gray60"))
        self.ftp_status.grid(row=0, column=1, padx=(12, 0))
        row += 1

        self.test_output = ctk.CTkTextbox(tab, height=100, font=("Consolas", 11),
                                          fg_color=("gray92", "gray14"))
        self.test_output.grid(row=row, column=0, columnspan=2, sticky="ew",
                              padx=8, pady=(12, 8))
        self.test_output.configure(state="disabled")
        tab.grid_rowconfigure(row, weight=1)

    def _ftp_from_widgets(self) -> FtpSettings:
        return FtpSettings(
            host=self.host_var.get().strip(),
            port=_as_int(self.port_var.get(), 21, low=1, high=65535),
            user=self.user_var.get().strip(),
            password=self.password_var.get(),
            remote_dir=self.remote_dir_var.get().strip() or "/",
            tls=bool(self.tls_var.get()),
            passive=bool(self.passive_var.get()),
            timeout=_as_float(self.ftp_timeout_var.get(), 30.0, low=5.0, high=600.0),
            max_connections=_as_int(self.connections_var.get(), 4, low=1, high=16),
        )

    def test_ftp(self) -> None:
        """Conecta de verdad contra el servidor y cuenta que encontro.

        Va en un hilo aparte porque un servidor que no contesta tarda lo que
        diga el tiempo de espera, y durante ese rato la ventana tiene que
        seguir respondiendo.
        """
        settings = self._ftp_from_widgets()
        if not settings.configured:
            self._show_test("Escribe primero el servidor.")
            return

        self.test_button.configure(state="disabled", text="Probando...")
        self.ftp_status.configure(text="")
        self._show_test(f"Conectando con {settings.describe()} ...")
        self._test_result: tuple[bool, str] | None = None

        def work():
            from ..ftp import test_connection
            try:
                self._test_result = test_connection(settings)
            except Exception as exc:                    # noqa: BLE001
                self._test_result = (False, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True, name="ftp-test").start()
        self.after(200, self._poll_test)

    def _poll_test(self) -> None:
        result = getattr(self, "_test_result", None)
        if result is None:
            self.after(200, self._poll_test)
            return
        ok, detail = result
        self.test_button.configure(state="normal", text="Probar conexion")
        self.ftp_status.configure(
            text="Conexion correcta." if ok else "No se pudo usar el servidor.",
            text_color=("#1a7f37", "#4ac26b") if ok else ("#a40e26", "#ff7b72"))
        self._show_test(detail)

    def _show_test(self, text: str) -> None:
        self.test_output.configure(state="normal")
        self.test_output.delete("1.0", "end")
        if text:
            self.test_output.insert("1.0", text)
        self.test_output.configure(state="disabled")

    # -------------------------------------------------------------------- reglas

    def _build_rules(self, tab) -> None:
        tab.grid_columnconfigure((0, 1), weight=1)
        tab.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(tab, text="Incluir  (vacio = todo)",
                     font=("Segoe UI Semibold", 13), anchor="w").grid(
            row=0, column=0, sticky="w", padx=8, pady=(12, 4))
        ctk.CTkLabel(tab, text="Omitir  (gana sobre incluir)",
                     font=("Segoe UI Semibold", 13), anchor="w").grid(
            row=0, column=1, sticky="w", padx=8, pady=(12, 4))

        self.include_box = ctk.CTkTextbox(tab, font=("Consolas", 12), undo=True)
        self.include_box.grid(row=1, column=0, sticky="nsew", padx=(8, 6))
        self.exclude_box = ctk.CTkTextbox(tab, font=("Consolas", 12), undo=True)
        self.exclude_box.grid(row=1, column=1, sticky="nsew", padx=(6, 8))
        for box in (self.include_box, self.exclude_box):
            box.bind("<KeyRelease>", lambda _e: self.validate_rules())

        self.rules_status = ctk.CTkLabel(tab, text="", anchor="w")
        self.rules_status.grid(row=2, column=0, columnspan=2, sticky="w", padx=8, pady=(8, 0))

        actions = ctk.CTkFrame(tab, fg_color="transparent")
        actions.grid(row=3, column=0, columnspan=2, sticky="ew", padx=8, pady=(6, 0))
        ctk.CTkButton(actions, text="Probar reglas contra el origen", width=250,
                      command=self.test_rules).grid(row=0, column=0)
        ctk.CTkButton(actions, text="Preajuste .NET", width=140, fg_color="transparent",
                      border_width=1,
                      command=lambda: self.apply_preset(_PRESET_DOTNET)).grid(
            row=0, column=1, padx=8)
        ctk.CTkButton(actions, text="Preajuste web", width=140, fg_color="transparent",
                      border_width=1,
                      command=lambda: self.apply_preset(_PRESET_WEB)).grid(row=0, column=2)
        # Los perfiles nuevos ya traen estas omisiones; el boton esta para
        # recuperarlas en un perfil viejo o despues de vaciar la lista.
        ctk.CTkButton(actions, text="Omisiones por defecto", width=180,
                      fg_color="transparent", border_width=1,
                      command=lambda: self.apply_preset(DEFAULT_EXCLUDE)).grid(
            row=0, column=3, padx=8)

        help_box = ctk.CTkTextbox(tab, height=170, font=("Consolas", 11),
                                  fg_color=("gray92", "gray14"))
        help_box.grid(row=4, column=0, columnspan=2, sticky="ew", padx=8, pady=(12, 8))
        help_box.insert("1.0", SYNTAX_HELP)
        help_box.configure(state="disabled")

    def apply_preset(self, patterns: list[str]) -> None:
        existing = _lines(self.exclude_box.get("1.0", "end"))
        merged = existing + [p for p in patterns if p not in existing]
        self.exclude_box.delete("1.0", "end")
        self.exclude_box.insert("1.0", "\n".join(merged))
        self.validate_rules()

    def validate_rules(self) -> None:
        problems: list[str] = []
        counts = []
        for label, box in (("incluir", self.include_box), ("omitir", self.exclude_box)):
            patterns = _lines(box.get("1.0", "end"))
            valid = 0
            for pattern in patterns:
                try:
                    if compile_rule(pattern):
                        valid += 1
                except Exception:                           # noqa: BLE001
                    problems.append(f"{label}: {pattern}")
            counts.append(valid)
        if problems:
            self.rules_status.configure(
                text="Patrones no validos -> " + ", ".join(problems[:4]),
                text_color=("#a40e26", "#ff7b72"))
        else:
            self.rules_status.configure(
                text=f"{counts[0]} regla(s) de inclusion, {counts[1]} de omision.",
                text_color=("gray40", "gray65"))

    def test_rules(self) -> None:
        self.flush()
        p = self._profile()
        if not os.path.isdir(p.source):
            messagebox.showwarning(
                APP_TITLE, "Configura primero una ruta de origen valida.", parent=self)
            return
        RulesTester(self, p)

    # ------------------------------------------------------------------ avanzado

    def _build_advanced(self, tab) -> None:
        tab.grid_columnconfigure(1, weight=1)
        row = 0

        def field(label: str, hint: str, variable: tk.StringVar, width: int = 120):
            nonlocal row
            ctk.CTkLabel(tab, text=label, anchor="w").grid(
                row=row, column=0, sticky="w", padx=8, pady=(12, 0))
            ctk.CTkEntry(tab, textvariable=variable, width=width, height=32).grid(
                row=row, column=1, sticky="w", pady=(12, 0))
            ctk.CTkLabel(tab, text=hint, anchor="w",
                         text_color=("gray45", "gray60")).grid(
                row=row + 1, column=1, sticky="w")
            row += 2

        self.threads_var = tk.StringVar(value="0")
        self.tolerance_var = tk.StringVar(value="2.0")
        self.rows_var = tk.StringVar(value=str(self.cfg.max_rows_display))
        self.update_url_var = tk.StringVar(value=self.cfg.update_url)

        field("Hilos", "0 = automatico: pocos hilos en disco local (donde no aportan) "
                       "y muchos en rutas de red (donde manda la latencia).",
              self.threads_var)
        field("Tolerancia de fecha (s)",
              "Diferencia de fecha que se considera igual. 2 s cubre FAT32 y desfases de red.",
              self.tolerance_var)
        field("Filas maximas en pantalla",
              "Limite visual. La copia siempre usa la lista completa.", self.rows_var)
        field("URL de actualizacion",
              "Repositorio de GitHub (https://github.com/org/repo) o manifest.json propio.",
              self.update_url_var, width=520)

        self.auto_update_var = tk.BooleanVar(value=self.cfg.auto_check_updates)
        ctk.CTkCheckBox(tab, text="Comprobar actualizaciones al iniciar",
                        variable=self.auto_update_var).grid(
            row=row, column=1, sticky="w", pady=(14, 0))
        row += 1

        ctk.CTkLabel(tab, text="Apariencia", anchor="w").grid(
            row=row, column=0, sticky="w", padx=8, pady=(14, 0))
        self.appearance_menu = ctk.CTkOptionMenu(
            tab, values=["Sistema", "Claro", "Oscuro"], width=160,
            command=self.on_appearance)
        self.appearance_menu.set({"system": "Sistema", "light": "Claro",
                                  "dark": "Oscuro"}.get(self.cfg.appearance, "Sistema"))
        self.appearance_menu.grid(row=row, column=1, sticky="w", pady=(14, 0))
        row += 1

        folders = ctk.CTkFrame(tab, fg_color="transparent")
        folders.grid(row=row, column=1, sticky="w", pady=(24, 0))
        ctk.CTkButton(folders, text="Abrir carpeta de configuracion", width=230,
                      fg_color="transparent", border_width=1,
                      command=lambda: os.startfile(data_dir())).grid(row=0, column=0)
        ctk.CTkButton(folders, text="Abrir registros", width=150,
                      fg_color="transparent", border_width=1,
                      command=lambda: os.startfile(log_dir())).grid(
            row=0, column=1, padx=8)
        row += 1

        ctk.CTkLabel(tab, text=f"{APP_TITLE} v{__version__}",
                     text_color=("gray45", "gray60")).grid(
            row=row, column=1, sticky="w", pady=(20, 0))

    def on_appearance(self, choice: str) -> None:
        mapping = {"Sistema": "system", "Claro": "light", "Oscuro": "dark"}
        self.cfg.appearance = mapping[choice]
        ctk.set_appearance_mode(self.cfg.appearance)
        apply_treeview_style()

    # -------------------------------------------------------------------- cierre

    def close(self) -> None:
        self.flush()
        self.cfg.save()
        self.grab_release()
        self.destroy()


class RulesTester(ctk.CTkToplevel):
    """Muestra que archivos entran y cuales quedan fuera con las reglas actuales.

    Depurar patrones a ciegas es la forma mas rapida de copiar de menos sin
    darse cuenta, asi que conviene poder verlos aplicados sobre el arbol real.
    """

    def __init__(self, parent, profile: Profile):
        super().__init__(parent)
        self.title("Probar reglas")
        self.geometry("880x600")
        self.transient(parent)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self.cancel = threading.Event()

        ctk.CTkLabel(self, text=f"Origen: {profile.source}", anchor="w").grid(
            row=0, column=0, sticky="ew", padx=14, pady=(14, 4))
        self.summary = ctk.CTkLabel(self, text="Recorriendo...", anchor="w",
                                    font=("Segoe UI Semibold", 13))
        self.summary.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))

        frame = ctk.CTkFrame(self)
        frame.grid(row=2, column=0, sticky="nsew", padx=14)
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)
        apply_treeview_style()
        self.tree = ttk.Treeview(frame, columns=("estado", "ruta", "tam"),
                                 show="headings", style="UMF.Treeview")
        for key, text, width in (("estado", "Resultado", 110),
                                 ("ruta", "Ruta relativa", 560),
                                 ("tam", "Tamano", 100)):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, stretch=(key == "ruta"))
        self.tree.column("tam", anchor="e")
        self.tree.tag_configure("ENTRA", foreground="#1a7f37")
        self.tree.tag_configure("FUERA", foreground="#8b949e")
        scroll = ctk.CTkScrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        scroll.grid(row=0, column=1, sticky="ns", padx=(2, 8), pady=8)

        ctk.CTkButton(self, text="Cerrar", width=120, command=self.close).grid(
            row=3, column=0, sticky="e", padx=14, pady=12)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.result: dict | None = None
        threading.Thread(target=self._work, args=(profile,), daemon=True).start()
        self.after(150, self._poll)

    def _work(self, profile: Profile) -> None:
        rules = RuleSet(profile.include, profile.exclude)
        # Dos recorridos: uno con reglas y otro sin ellas. La diferencia es
        # exactamente lo que las reglas estan descartando.
        filtered = scan_tree(profile.source, rules, self.cancel, profile.workers_for("scan"))
        everything = scan_tree(profile.source, None, self.cancel, profile.workers_for("scan"))
        self.result = {"filtered": filtered, "all": everything}

    def _poll(self) -> None:
        if self.result is None:
            self.after(150, self._poll)
            return
        kept = self.result["filtered"].entries
        total = self.result["all"].entries
        dropped = [e for rel, e in total.items() if rel not in kept]

        self.summary.configure(
            text=f"Entran {len(kept):,} de {len(total):,} archivos  ·  "
                 f"{format_size(sum(e.size for e in kept.values()))}  ·  "
                 f"quedan fuera {len(dropped):,}")

        for entry in list(kept.values())[:1500]:
            self.tree.insert("", "end", tags=("ENTRA",),
                             values=("ENTRA", entry.rel.replace("/", os.sep),
                                     format_size(entry.size)))
        for entry in dropped[:1500]:
            self.tree.insert("", "end", tags=("FUERA",),
                             values=("fuera", entry.rel.replace("/", os.sep),
                                     format_size(entry.size)))

    def close(self) -> None:
        self.cancel.set()
        self.destroy()


# ------------------------------------------------------------------- utilidades

_PRESET_DOTNET = ["bin/", "obj/", ".vs/", "packages/", "*.user", "*.suo",
                  "TestResults/", "*.pdb"]
_PRESET_WEB = ["node_modules/", "dist/", "build/", ".git/", ".cache/",
               "*.log", "coverage/"]


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _as_int(text: str, fallback: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(float(text))))
    except (TypeError, ValueError):
        return fallback


def _as_float(text: str, fallback: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(text)))
    except (TypeError, ValueError):
        return fallback


def _ask_text(parent, title: str, prompt: str, initial: str = "") -> str:
    dialog = ctk.CTkInputDialog(title=title, text=prompt)
    if initial:
        try:
            dialog._entry.insert(0, initial)
        except Exception:                                   # noqa: BLE001
            pass
    value = dialog.get_input()
    return (value or "").strip()
