"""Check module dependency boundaries without devices or API access."""
import ast
import builtins
import symtable
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ('recorder_settings', 'recorder_utils', 'audio_recorder', 'transcriber',
           'ui_widgets', 'recorder_app', 'recording_safety', 'silent_recording',
           'recording_io', 'recording_jobs', 'recording_library', 'transcript_store',
           'speech_timing', 'api_pipeline')


class ModuleBoundaryTests(unittest.TestCase):
    def test_dependencies_have_no_cycle(self):
        edges = {}
        for name in MODULES:
            tree = ast.parse((ROOT / (name + '.py')).read_text(encoding='utf-8'))
            edges[name] = {n.module for n in tree.body if isinstance(n, ast.ImportFrom)
                           and n.module in MODULES}
        visited, active = set(), set()
        def visit(name):
            self.assertNotIn(name, active, f'Circular import through {name}')
            if name in visited:
                return
            active.add(name)
            for dependency in edges[name]:
                visit(dependency)
            active.remove(name)
            visited.add(name)
        for name in MODULES:
            visit(name)

    def test_audio_and_transcription_do_not_import_gui(self):
        for name in (name for name in MODULES if name not in ('recorder_app', 'ui_widgets')):
            tree = ast.parse((ROOT / (name + '.py')).read_text(encoding='utf-8'))
            imported = []
            for node in tree.body:
                if isinstance(node, ast.Import):
                    imported += [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    imported.append(node.module)
            self.assertFalse(set(imported) & {'tkinter', 'customtkinter', 'PIL', 'recorder_app', 'ui_widgets'}, name)

    def test_global_dependencies_are_explicit(self):
        for name in MODULES:
            text = (ROOT / (name + '.py')).read_text(encoding='utf-8')
            tree = ast.parse(text)
            bound = set(dir(builtins)) | {'__file__', '__name__'}
            def bindings(node):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    bound.update(a.asname or a.name.split('.')[0] for a in node.names)
                elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    bound.add(node.name)
                elif isinstance(node, ast.Assign):
                    bound.update(n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name))
                elif isinstance(node, ast.Try):
                    for child in node.body + node.orelse + node.finalbody:
                        bindings(child)
                    for handler in node.handlers:
                        for child in handler.body:
                            bindings(child)
            for node in tree.body:
                bindings(node)
            needed = set()
            def references(table):
                needed.update(s.get_name() for s in table.get_symbols() if s.is_global() and s.is_referenced())
                for child in table.get_children():
                    references(child)
            references(symtable.symtable(text, name + '.py', 'exec'))
            self.assertEqual(needed - bound, set(), f'Unbound globals in {name}')

    def test_entry_point_is_small_and_unique(self):
        text = (ROOT / '録音.py').read_text(encoding='utf-8')
        tree = ast.parse(text)
        self.assertLessEqual(len(text.splitlines()), 15)
        self.assertFalse(any(isinstance(n, (ast.ClassDef, ast.FunctionDef)) for n in tree.body))
        expected = {'AudioRecorder': 'audio_recorder', 'Transcriber': 'transcriber',
                    'GradientButton': 'ui_widgets', 'App': 'recorder_app'}
        found = {}
        for module in MODULES:
            for node in ast.parse((ROOT / (module + '.py')).read_text(encoding='utf-8')).body:
                if isinstance(node, ast.ClassDef) and node.name in expected:
                    self.assertNotIn(node.name, found)
                    found[node.name] = module
        self.assertEqual(found, expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
