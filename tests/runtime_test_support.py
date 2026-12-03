# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Locate packaged runtime implementations and inspect their imports without executing them."""

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_SOURCES = tuple(sorted((REPO_ROOT / 'localcamhub_app').rglob('*.py')))
RUNTIME_MODULES = {path.stem: path for path in RUNTIME_SOURCES if path.name != '__init__.py'}
RUNTIME_PACKAGES = {
    '.'.join(path.parent.relative_to(REPO_ROOT).parts)
    for path in RUNTIME_SOURCES if path.name == '__init__.py'
}


def runtime_source(name):
    return RUNTIME_MODULES[name.removesuffix('.py')]


def module_name(name):
    return '.'.join(runtime_source(name).relative_to(REPO_ROOT).with_suffix('').parts)


def imported_names(node):
    """Return runtime module stems and external module names for an import node."""
    if isinstance(node, ast.Import):
        return {
            alias.name.rsplit('.', 1)[-1] if alias.name.startswith('localcamhub_app.') else alias.name
            for alias in node.names
        }
    if isinstance(node, ast.ImportFrom):
        if node.module is None or node.module in RUNTIME_PACKAGES:
            return {alias.name for alias in node.names}
        if node.level or node.module.startswith('localcamhub_app.'):
            return {node.module.rsplit('.', 1)[-1]}
        return {node.module}
    return set()


def imports_in(tree):
    return {name for node in ast.walk(tree) for name in imported_names(node)}
