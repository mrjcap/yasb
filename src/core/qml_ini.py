"""Write .qmlls.ini and .qmllint.ini, where qmlls and qmllint read their QML import paths from."""

import os
import tempfile
from contextlib import suppress
from pathlib import Path

from PyQt6.QtCore import QLibraryInfo

from settings import QML_IMPORT_PATH, QML_TYPES_PATH

HEADER = "; Written by YASB. Run yasbc write-qml-ini again if you move YASB or this folder.\n"

QML_INI_FILES = {
    ".qmlls.ini": "importPaths",
    ".qmllint.ini": "AdditionalQmlImportPaths",
}


def import_paths() -> str:
    """Return Qt's QML folder, YASB's QML folder and the generated qmltypes folder, joined with ';'."""
    qt = QLibraryInfo.path(QLibraryInfo.LibraryPath.QmlImportsPath)
    return ";".join(Path(path).as_posix() for path in (qt, QML_IMPORT_PATH, QML_TYPES_PATH))


def _setting(key: str, value: str) -> str:
    return f'{key}="{value}"'


def write_qml_ini(folder: Path) -> None:
    """Write both files to folder atomically, replacing any that are already there."""
    paths = import_paths()
    folder.mkdir(parents=True, exist_ok=True)
    for name, key in QML_INI_FILES.items():
        target = folder / name
        content = f"{HEADER}\n[General]\n{_setting(key, paths)}\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=folder,
                prefix=f".{name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(content)
                tmp.flush()
            os.replace(tmp_path, target)
            tmp_path = None
        except BaseException:
            if tmp_path is not None:
                with suppress(OSError):
                    os.unlink(tmp_path)
            raise
