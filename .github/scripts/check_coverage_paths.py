"""Fail when coverage.xml cannot map every report entry to exactly one plugin source file."""
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Runtime source paths, relative to the repository root.
SOURCES = (Path('__init__.py'), Path('central_brain'), Path('dashboard/plugin_api.py'))


def expected_sources(root: Path) -> set[str]:
    found = set()
    for entry in SOURCES:
        path = root / entry
        files = [path] if path.is_file() else path.rglob('*.py')
        found |= {file.relative_to(root).as_posix() for file in files if '__pycache__' not in file.parts}
    return found


def problems(report: Path, root: Path) -> list[str]:
    tree = ET.parse(report)
    found = []
    sources = [(node.text or '').strip() for node in tree.iter('source')]
    if sources != ['']:
        found.append(f'expected one empty <source>, got {sources!r}')
    names = [node.get('filename', '') for node in tree.iter('class')]
    found += [f'duplicate entry {name}' for name in sorted({n for n in names if names.count(n) > 1})]
    expected = expected_sources(root)
    found += [f'unexpected entry {name}' for name in sorted(set(names) - expected)]
    found += [f'missing entry {name}' for name in sorted(expected - set(names))]
    return found


def main(argv: list[str]) -> int:
    report = Path(argv[1] if len(argv) > 1 else 'coverage.xml')
    found = problems(report, Path.cwd())
    for line in found:
        print(f'coverage.xml: {line}', file=sys.stderr)
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
