"""Every named import in the dashboard's ES modules must resolve to a real export.

A single unresolved import stops the browser from running the page script at
all, which leaves the page blank and stuck on "Syncing".
"""

import os
import re
import unittest

JS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "js")
IMPORT_RE = re.compile(r"import\s*\{([^}]*)\}\s*from\s*'([^']+)'")
EXPORT_RE = re.compile(r"^export\s+(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][\w$]*)", re.M)


def _js_files() -> list[str]:
    return sorted(
        os.path.join(root, name)
        for root, _dirs, names in os.walk(JS_DIR)
        for name in names
        if name.endswith(".js")
    )


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class StaticImportTests(unittest.TestCase):
    def test_every_named_import_resolves_to_an_export(self):
        missing = []
        for path in _js_files():
            for names, source in IMPORT_RE.findall(_read(path)):
                target = os.path.normpath(os.path.join(os.path.dirname(path), source))
                exported = set(EXPORT_RE.findall(_read(target)))
                for name in filter(None, (n.strip() for n in names.split(","))):
                    if name not in exported:
                        missing.append(f"{os.path.relpath(path, JS_DIR)}: {name} from {source}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
