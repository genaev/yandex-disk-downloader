#!/usr/bin/env python3
"""
Графическая оболочка (Qt / PySide6) для YandexCLI.py — скачивание
публичных файлов и папок с Яндекс Диска по ссылке.

Сам YandexCLI.py не изменяется: класс YandexDiskDownloader импортируется
и расширяется (отмена, прогресс, запуск curl без консольного окна).
"""
import os
import shutil
import subprocess
import sys
import threading
import time as _real_time

from PySide6.QtCore import QLibraryInfo, QLocale, QSettings, Qt, QThread, QTimer, QTranslator, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication, QIcon, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

# Для отладки: подмена адреса API (например, на локальный тестовый сервер).
_API_OVERRIDE = os.environ.get("YANDEX_GUI_API_BASE")

# Сертификаты из хранилища Windows (корпоративные прокси и т.п.), если доступно.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import YandexCLI as ycli

if _API_OVERRIDE:
    ycli.YandexDiskDownloader.API_BASE = _API_OVERRIDE

APP_NAME = "Yandex Disk Downloader"
APP_VERSION = "1.0"


def resource_path(name: str) -> str:
    """Путь к файлу рядом со скриптом или внутри собранного exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def find_curl():
    """curl.exe, положенный рядом с программой, иначе системный (есть в Windows 10/11)."""
    exe_dir = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    for cand in (os.path.join(exe_dir, "curl", "curl.exe"), os.path.join(exe_dir, "curl.exe")):
        if os.path.isfile(cand):
            return cand
    return shutil.which("curl")


def human_size(n) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(n) < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024


# ---------------------------------------------------------------------------
# Отмена: все паузы в YandexCLI идут через time.sleep — подменяем модуль time
# внутри YandexCLI на обёртку, которая прерывает ожидание по запросу отмены.
# ---------------------------------------------------------------------------
class DownloadCancelled(BaseException):
    """BaseException, чтобы его не перехватывали `except Exception` в YandexCLI."""


class _CancellableTime:
    def __init__(self):
        self.cancel_event = threading.Event()

    def sleep(self, seconds):
        if self.cancel_event.wait(max(0.0, float(seconds))):
            raise DownloadCancelled()

    def __getattr__(self, name):  # monotonic, time и т.д.
        return getattr(_real_time, name)


_ctime = _CancellableTime()
ycli.time = _ctime


class GuiDownloader(ycli.YandexDiskDownloader):
    def __init__(self, *args, curl_path=None, on_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.curl_path = curl_path
        self.use_curl = bool(kwargs.get("use_curl", True)) and bool(curl_path)
        self.on_file = on_file
        self.current_tmp = None
        self.current_expected = None
        self.files_done = 0
        self.files_skipped = 0
        self.bytes_done = 0

    def _check_cancel(self):
        if _ctime.cancel_event.is_set():
            raise DownloadCancelled()

    def _download_file(self, public_key, item_path, save_path, expected_size=None, item=None):
        self._check_cancel()
        if self._file_ok(save_path, expected_size):
            self.files_skipped += 1
            return super()._download_file(public_key, item_path, save_path, expected_size, item)
        self.current_tmp = save_path + ".part"
        self.current_expected = int(expected_size) if expected_size else None
        if self.on_file:
            self.on_file(os.path.basename(save_path), self.current_expected)
        try:
            super()._download_file(public_key, item_path, save_path, expected_size, item)
        finally:
            self.current_tmp = None
        self.files_done += 1
        try:
            self.bytes_done += os.path.getsize(save_path)
        except OSError:
            pass

    def _download_with_curl(self, href, tmp_path):
        """Как в YandexCLI, но без консольного окна и с возможностью отмены."""
        before = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        cmd = [
            self.curl_path, "-fL", "-sS",
            "--retry", "0",
            "-C", "-",
            "--connect-timeout", "30",
            "--keepalive-time", "30",
            "-o", tmp_path,
            href,
        ]
        ycli.log(f"  curl resume from {before} bytes -> {tmp_path}")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, text=True, creationflags=flags,
        )
        out = err = ""
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if _ctime.cancel_event.is_set():
                    proc.kill()
                    proc.communicate()
                    raise DownloadCancelled()
        after = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        if proc.returncode == 0:
            return after
        tail = (err or out or "").strip()[-300:].replace("\r", "\n")
        raise RuntimeError(f"curl code={proc.returncode} got={after} (+{after - before}): {tail}")

    def _download_with_requests(self, href, tmp_path):
        existing = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        headers = {}
        mode = "wb"
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
            mode = "ab"
            ycli.log(f"  Resuming from byte {existing}")
        self._throttle()
        with self.session.get(href, stream=True, timeout=(30, 60), headers=headers) as r:
            if existing > 0 and r.status_code == 200:
                mode = "wb"
                ycli.log("  Server ignored Range; restarting from 0")
            elif existing > 0 and r.status_code not in (200, 206):
                r.raise_for_status()
            elif existing == 0:
                r.raise_for_status()
            with open(tmp_path, mode) as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    self._check_cancel()
                    if chunk:
                        f.write(chunk)


# ---------------------------------------------------------------------------
# Поток загрузки
# ---------------------------------------------------------------------------
class DownloadWorker(QThread):
    log_line = Signal(str)
    file_started = Signal(str, object)   # имя, ожидаемый размер (int|None)
    done = Signal(str, str)              # статус: ok|cancel|error, сообщение

    def __init__(self, params: dict, parent=None):
        super().__init__(parent)
        self.params = params
        self.downloader = None

    def cancel(self):
        _ctime.cancel_event.set()

    def run(self):
        _ctime.cancel_event.clear()
        ycli.log = self.log_line.emit
        p = self.params
        try:
            self.downloader = GuiDownloader(
                p["link"],
                p["dest"],
                path=p["path"] or None,
                request_pause_s=p["pause"],
                max_retries=p["max_retries"],
                max_resume_attempts=p["max_resume"],
                use_curl=p["use_curl"],
                curl_path=p["curl_path"],
                on_file=self.file_started.emit,
            )
            self.downloader.download()
            d = self.downloader
            msg = f"Готово. Скачано файлов: {d.files_done}"
            if d.files_skipped:
                msg += f", пропущено (уже были): {d.files_skipped}"
            msg += f", объём: {human_size(d.bytes_done)}."
            self.done.emit("ok", msg)
        except DownloadCancelled:
            self.done.emit("cancel", "Загрузка остановлена. Недокачанные файлы (.part) "
                                     "докачаются при следующем запуске.")
        except Exception as e:  # noqa: BLE001
            self.done.emit("error", str(e))


# ---------------------------------------------------------------------------
# Главное окно
# ---------------------------------------------------------------------------
class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        icon_path = resource_path("app.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self.settings = QSettings("Ksitest", "YandexDiskDownloader")
        self.curl_path = find_curl()
        self.worker = None
        self._speed_prev = None
        self._build_ui()
        self._load_settings()
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._update_progress)
        self.resize(780, 560)

    # --- интерфейс ---------------------------------------------------------
    def _build_ui(self):
        root = QVBoxLayout(self)

        grid = QGridLayout()
        grid.addWidget(QLabel("Ссылка:"), 0, 0)
        self.link_edit = QLineEdit()
        self.link_edit.setPlaceholderText("https://disk.yandex.ru/d/…  — публичная ссылка на файл или папку")
        self.link_edit.setClearButtonEnabled(True)
        grid.addWidget(self.link_edit, 0, 1)
        self.paste_btn = QPushButton("Вставить")
        self.paste_btn.clicked.connect(self._paste_link)
        grid.addWidget(self.paste_btn, 0, 2)

        grid.addWidget(QLabel("Сохранить в:"), 1, 0)
        self.dest_edit = QLineEdit()
        grid.addWidget(self.dest_edit, 1, 1)
        self.browse_btn = QPushButton("Обзор…")
        self.browse_btn.clicked.connect(self._browse)
        grid.addWidget(self.browse_btn, 1, 2)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        # дополнительные параметры (свёрнуты)
        self.adv_toggle = QToolButton()
        self.adv_toggle.setText("Дополнительные параметры")
        self.adv_toggle.setCheckable(True)
        self.adv_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.adv_toggle.setArrowType(Qt.RightArrow)
        self.adv_toggle.setStyleSheet("QToolButton { border: none; }")
        self.adv_toggle.toggled.connect(self._toggle_adv)
        root.addWidget(self.adv_toggle)

        self.adv_box = QGroupBox()
        form = QFormLayout(self.adv_box)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("например /subfolder — скачать только часть общей папки")
        form.addRow("Путь внутри ресурса:", self.path_edit)
        self.pause_spin = QDoubleSpinBox()
        self.pause_spin.setRange(0.0, 60.0)
        self.pause_spin.setSingleStep(0.5)
        self.pause_spin.setValue(1.0)
        self.pause_spin.setSuffix(" с")
        form.addRow("Пауза между запросами к API:", self.pause_spin)
        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(1, 100)
        self.retries_spin.setValue(12)
        form.addRow("Повторов запроса к API:", self.retries_spin)
        self.resume_spin = QSpinBox()
        self.resume_spin.setRange(1, 1000)
        self.resume_spin.setValue(40)
        form.addRow("Попыток докачки файла:", self.resume_spin)
        self.curl_check = QCheckBox("Качать через curl (надёжнее для больших файлов)")
        if self.curl_path:
            self.curl_check.setChecked(True)
            self.curl_check.setToolTip(self.curl_path)
        else:
            self.curl_check.setChecked(False)
            self.curl_check.setEnabled(False)
            self.curl_check.setText("curl не найден — используется встроенный загрузчик")
        form.addRow("", self.curl_check)
        self.adv_box.setVisible(False)
        root.addWidget(self.adv_box)

        # кнопки
        btns = QHBoxLayout()
        self.start_btn = QPushButton("Скачать")
        self.start_btn.setDefault(True)
        self.start_btn.setMinimumWidth(120)
        self.start_btn.clicked.connect(self._start)
        self.cancel_btn = QPushButton("Остановить")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.open_btn = QPushButton("Открыть папку")
        self.open_btn.clicked.connect(self._open_dest)
        btns.addWidget(self.start_btn)
        btns.addWidget(self.cancel_btn)
        btns.addStretch(1)
        btns.addWidget(self.open_btn)
        root.addLayout(btns)

        # прогресс
        self.file_label = QLabel("Готов к работе")
        self.file_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.file_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setFormat("")
        root.addWidget(self.progress)
        self.stats_label = QLabel("")
        root.addWidget(self.stats_label)

        # лог
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.Monospace)
        mono.setPointSize(9)
        self.log_view.setFont(mono)
        root.addWidget(self.log_view, 1)

    def _toggle_adv(self, on):
        self.adv_box.setVisible(on)
        self.adv_toggle.setArrowType(Qt.DownArrow if on else Qt.RightArrow)

    def _paste_link(self):
        text = QGuiApplication.clipboard().text().strip()
        if text:
            self.link_edit.setText(text)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Папка для сохранения", self.dest_edit.text() or os.path.expanduser("~"))
        if d:
            self.dest_edit.setText(os.path.normpath(d))

    def _open_dest(self):
        d = self.dest_edit.text().strip()
        if d and os.path.isdir(d):
            QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    # --- настройки ---------------------------------------------------------
    def _load_settings(self):
        s = self.settings
        default_dest = os.path.join(os.path.expanduser("~"), "Downloads")
        self.dest_edit.setText(s.value("dest", default_dest))
        self.link_edit.setText(s.value("link", ""))
        self.pause_spin.setValue(float(s.value("pause", 1.0)))
        self.retries_spin.setValue(int(s.value("max_retries", 12)))
        self.resume_spin.setValue(int(s.value("max_resume", 40)))
        if self.curl_path:
            self.curl_check.setChecked(s.value("use_curl", "true") in (True, "true"))

    def _save_settings(self):
        s = self.settings
        s.setValue("dest", self.dest_edit.text().strip())
        s.setValue("link", self.link_edit.text().strip())
        s.setValue("pause", self.pause_spin.value())
        s.setValue("max_retries", self.retries_spin.value())
        s.setValue("max_resume", self.resume_spin.value())
        if self.curl_path:
            s.setValue("use_curl", self.curl_check.isChecked())

    # --- загрузка ----------------------------------------------------------
    def _set_running(self, running):
        for w in (self.link_edit, self.dest_edit, self.browse_btn, self.paste_btn, self.adv_box, self.start_btn):
            w.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    def _start(self):
        link = self.link_edit.text().strip()
        dest = self.dest_edit.text().strip()
        if not link:
            QMessageBox.warning(self, APP_NAME, "Вставьте публичную ссылку на Яндекс Диск.")
            return
        if "yandex" not in link and "yadi.sk" not in link:
            if QMessageBox.question(self, APP_NAME, "Ссылка не похожа на ссылку Яндекс Диска. Продолжить?") != QMessageBox.Yes:
                return
        if not dest:
            QMessageBox.warning(self, APP_NAME, "Выберите папку для сохранения.")
            return
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            QMessageBox.critical(self, APP_NAME, f"Не удалось создать папку:\n{e}")
            return
        self._save_settings()

        params = dict(
            link=link,
            dest=dest,
            path=self.path_edit.text().strip(),
            pause=self.pause_spin.value(),
            max_retries=self.retries_spin.value(),
            max_resume=self.resume_spin.value(),
            use_curl=self.curl_check.isChecked() and bool(self.curl_path),
            curl_path=self.curl_path,
        )
        self.log_view.clear()
        self.progress.setValue(0)
        self.progress.setFormat("")
        self.stats_label.setText("")
        self.file_label.setText("Получение информации о ресурсе…")
        self._started_at = _real_time.monotonic()
        self.worker = DownloadWorker(params, self)
        self.worker.log_line.connect(self._append_log)
        self.worker.file_started.connect(self._on_file_started)
        self.worker.done.connect(self._on_done)
        self._set_running(True)
        self.worker.start()
        self.timer.start()

    def _cancel(self):
        if self.worker and self.worker.isRunning():
            self.cancel_btn.setEnabled(False)
            self.file_label.setText("Остановка…")
            self.worker.cancel()

    def _append_log(self, text):
        self.log_view.appendPlainText(text)
        self.log_view.moveCursor(QTextCursor.End)

    def _on_file_started(self, name, expected):
        self._cur_name = name
        self._cur_expected = expected
        self._speed_prev = None
        self.file_label.setText(f"Файл: {name}")
        if expected:
            self.progress.setRange(0, 1000)
        else:
            self.progress.setRange(0, 0)  # неизвестный размер — «бегущая» полоса

    def _update_progress(self):
        if not self.worker or not self.worker.downloader:
            return
        d = self.worker.downloader
        tmp = d.current_tmp
        elapsed = _real_time.monotonic() - self._started_at
        self.stats_label.setText(
            f"Скачано файлов: {d.files_done}"
            + (f"  ·  пропущено: {d.files_skipped}" if d.files_skipped else "")
            + f"  ·  {human_size(d.bytes_done)}  ·  прошло {int(elapsed // 60)}:{int(elapsed % 60):02d}"
        )
        if not tmp:
            return
        try:
            got = os.path.getsize(tmp)
        except OSError:
            got = 0
        now = _real_time.monotonic()
        speed_txt = ""
        if self._speed_prev:
            t0, b0 = self._speed_prev
            if now - t0 >= 2.0:
                spd = max(0, got - b0) / (now - t0)
                self._speed = spd
                self._speed_prev = (now, got)
        else:
            self._speed_prev = (now, got)
            self._speed = None
        if getattr(self, "_speed", None) is not None:
            speed_txt = f"  ·  {human_size(self._speed)}/с"
        exp = d.current_expected
        if exp:
            frac = min(1.0, got / exp) if exp else 0
            self.progress.setValue(int(frac * 1000))
            self.progress.setFormat(f"{frac * 100:.1f}%  —  {human_size(got)} из {human_size(exp)}{speed_txt}")
        else:
            self.progress.setFormat(f"{human_size(got)}{speed_txt}")

    def _on_done(self, status, msg):
        self.timer.stop()
        self._update_progress()
        self._set_running(False)
        self.progress.setRange(0, 1000)
        if status == "ok":
            self.progress.setValue(1000)
            self.progress.setFormat("100%")
            self.file_label.setText(msg)
            self._append_log(msg)
        elif status == "cancel":
            self.file_label.setText("Остановлено")
            self._append_log(msg)
        else:
            self.file_label.setText("Ошибка")
            self._append_log(f"ОШИБКА: {msg}")
            QMessageBox.critical(self, APP_NAME, f"Ошибка загрузки:\n\n{msg}")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            if QMessageBox.question(self, APP_NAME, "Идёт загрузка. Остановить и выйти?") != QMessageBox.Yes:
                event.ignore()
                return
            self.worker.cancel()
            self.worker.wait(15000)
        self._save_settings()
        event.accept()


def main():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Ksitest.YandexDiskDownloader")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    tr = QTranslator(app)  # русские надписи в стандартных диалогах Qt (Да/Нет, Отмена)
    if tr.load(QLocale("ru_RU"), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(tr)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
