import json
import logging
import os
from contextlib import suppress

VSCODE_INSTALL_ROOTS = (
    r"%LOCALAPPDATA%\Programs\Microsoft VS Code",
    r"%ProgramFiles%\Microsoft VS Code",
)


def get_state_db_path() -> str:
    product_json_path = find_vscode_product_json()
    try:
        if product_json_path and os.path.exists(product_json_path):
            with open(product_json_path, encoding="utf-8") as f:
                product = json.load(f)

            shared_folder = product.get("sharedDataFolderName")
            if shared_folder:
                shared_path = os.path.join(os.path.expanduser("~"), shared_folder, "sharedStorage", "state.vscdb")

                if os.path.exists(shared_path):
                    return shared_path
    except Exception as e:
        logging.error("Shared storage detection failed: %s", e)

    return os.path.expandvars(r"%APPDATA%\Code\User\globalStorage\state.vscdb")


def find_vscode_product_json() -> str | None:
    candidates: list[tuple[float, str]] = []

    for raw_root in VSCODE_INSTALL_ROOTS:
        base_path = os.path.expandvars(raw_root)
        if not os.path.isdir(base_path):
            continue

        try:
            direct_product = os.path.join(base_path, "resources", "app", "product.json")
            if os.path.isfile(direct_product):
                with suppress(OSError):
                    candidates.append((os.path.getmtime(direct_product), direct_product))

            for name in os.listdir(base_path):
                full_path = os.path.join(base_path, name)
                product_path = os.path.join(full_path, "resources", "app", "product.json")
                if os.path.isfile(product_path):
                    with suppress(OSError):
                        candidates.append((os.path.getmtime(product_path), product_path))
        except OSError as e:
            logging.error("Failed to locate VSCode product.json in %s: %s", base_path, e)

    if not candidates:
        return None

    candidates.sort(reverse=True)
    return candidates[0][1]
