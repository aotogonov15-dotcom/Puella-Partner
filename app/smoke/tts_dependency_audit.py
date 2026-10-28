"""Offline review evidence, never admission or a completeness certificate.

Callers choose an explicitly authorized, bounded tree. No environment discovery,
package import, model read, PE load or dependency execution occurs here. Reports
may contain private paths: keep them in the caller's private evidence scope.
"""
import ast
from dataclasses import dataclass
import hashlib
from pathlib import Path
import stat


@dataclass(frozen=True)
class SourceSite:
    line: int
    kind: str
    target: str
    deferred: bool


@dataclass(frozen=True)
class PythonEvidence:
    sha256: str
    sites: tuple[SourceSite, ...]


def inspect_python(data: bytes) -> PythonEvidence:
    """Record ALL imports/calls, including unrecognized aliases and wrappers.

    This is a syntactic ledger, not a resolver/call graph. Conditions, class
    bodies, decorators, generators and reflective code require source review.
    Keeping every call avoids silently declaring an unfamiliar API harmless.
    """
    tree = ast.parse(data)
    sites = []

    def target(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return target(node.value) + '.' + node.attr
        return '<computed>'

    def walk(node, deferred=False):
        if isinstance(node, ast.Import):
            sites.extend(SourceSite(node.lineno, 'import', a.name, deferred) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = '.' * node.level + (node.module or '')
            sites.extend(SourceSite(node.lineno, 'from', name + ':' + a.name, deferred) for a in node.names)
        elif isinstance(node, ast.Call):
            sites.append(SourceSite(node.lineno, 'call', target(node.func), deferred))
        # Defaults, annotations and decorators run when a function is defined.
        # Only the body is delayed. Class bodies retain their enclosing phase.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for field, value in ast.iter_fields(node):
                values = value if isinstance(value, list) else [value]
                for child in values:
                    if isinstance(child, ast.AST):
                        walk(child, deferred or field == 'body')
        else:
            for child in ast.iter_child_nodes(node):
                walk(child, deferred)

    walk(tree)
    return PythonEvidence(hashlib.sha256(data).hexdigest(),
                          tuple(sorted(sites, key=lambda s: (s.line, s.kind, s.target))))


@dataclass(frozen=True)
class TreeEvidence:
    root: Path
    files: frozenset[Path]
    unpinned: frozenset[Path]
    absent: frozenset[Path]

    @property
    def inventory_matches(self):
        """Only this tree's name coverage; NOT dependency completeness."""
        return not self.unpinned and not self.absent


def audit_search_tree(root, pinned_paths) -> TreeEvidence:
    """Census every regular file without suffix/RECORD/hidden-file exclusions.

    Names/metadata only: no file body reads. Missing roots, permission errors,
    reparse/symlink/special entries fail instead of returning a partial census.
    This unretained offline observation does not prove namespace stability; the
    existing retained identity/hash scopes remain mandatory in parent/worker.
    """
    from app.smoke.tts_source_pin import lexical_path
    root = lexical_path(root)

    def facts(path):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('search tree alias refused')
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError('search tree special file refused')
        return info

    for parent in (*reversed(root.parents), root):
        if not stat.S_ISDIR(facts(parent).st_mode):
            raise ValueError('search root is not a directory')
    declared = set()
    for value in pinned_paths:
        path = lexical_path(value)
        if path.is_relative_to(root):
            if path in declared:
                raise ValueError('duplicate search tree pin')
            declared.add(path)
    files, pending = set(), [root]
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            info = facts(path)
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            else:
                files.add(path)
    return TreeEvidence(root, frozenset(files), frozenset(files - declared),
                        frozenset(declared - files))
