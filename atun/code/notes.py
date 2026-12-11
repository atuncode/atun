"""Project notes: a plain markdown file the user can read, edit and commit (.atun/notes.md), one bullet per note.

Notes used to live inside the SQLite index. The index is a rebuildable cache; what people want to read and keep belongs in a file."""
import re
from pathlib import Path
from typing import List, Tuple

HEADER = "# atun notes about this project\n\nOne bullet per note. Edit freely: atun reads this file at the start of every session.\n\n"


class Notes:
    def __init__(self, root: Path):
        self.file = Path(root) / ".atun" / "notes.md"

    def _bullets(self) -> List[str]:
        try:
            return [m.group(1).strip() for m in re.finditer(r"^- (.+)$", self.file.read_text(), re.M)]
        except OSError:
            return []

    def _save(self, items: List[str]) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(HEADER + "".join(f"- {t}\n" for t in items))

    def list(self) -> List[Tuple[int, str]]:
        return list(enumerate(self._bullets(), 1))

    def add(self, text: str) -> int:
        text = " ".join(text.split())[:500]
        items = self._bullets()
        if text in items:
            return items.index(text) + 1
        items.append(text)
        self._save(items)
        return len(items)

    def forget(self, number: int) -> bool:
        items = self._bullets()
        if not 1 <= number <= len(items):
            return False
        del items[number - 1]
        self._save(items)
        return True

    def text(self, max_chars: int = 1200) -> str:
        out, used = [], 0
        for n, t in self.list():
            if used + len(t) > max_chars:
                break
            out.append(f"- [{n}] {t}")
            used += len(t) + 6
        return "\n".join(out)

    def import_legacy(self, rows: List[str]) -> int:
        """Notes that older versions kept in the SQLite index: copied once, when the markdown file does not exist yet."""
        if self.file.exists() or not rows:
            return 0
        self._save(list(dict.fromkeys(" ".join(r.split())[:500] for r in rows)))
        return len(rows)
