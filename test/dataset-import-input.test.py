#!/usr/bin/env python3
from contextlib import closing
from pathlib import Path
import errno
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.storage.sqlite_store import TraceStore  # noqa: E402
from evaluation.datasets import add_example, create_dataset, export_jsonl, get_dataset, import_jsonl  # noqa: E402


class DatasetImportInput(unittest.TestCase):
    def test_raw_text_survives_filename_probe_failures(self):
        text = json.dumps({'type': 'example', 'inputs': {'text': 'x' * 5000}}) + '\n'
        for error in [OSError(errno.ENAMETOOLONG, 'too long'), ValueError('invalid path')]:
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
                store = TraceStore(Path(folder) / 'test.db')
                try:
                    with patch.object(Path, 'is_file', side_effect=error):
                        result = import_jsonl(store, text)
                    self.assertEqual(result['imported'], 1)
                    self.assertEqual(result['skipped'], 0)
                finally:
                    store.close()

    def test_file_input_still_reads_file(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            source = Path(folder) / 'input.jsonl'
            source.write_text(json.dumps({'type': 'example', 'inputs': {'task': 'fixture'}}) + '\n')
            store = TraceStore(Path(folder) / 'test.db')
            try:
                self.assertEqual(import_jsonl(store, str(source))['imported'], 1)
                with patch.object(Path, 'read_text', side_effect=PermissionError('fixture')):
                    with self.assertRaises(PermissionError):
                        import_jsonl(store, str(source))
            finally:
                store.close()

    def test_import_skips_non_object_rows_and_keeps_later_examples(self):
        rows = [
            {'type': 'dataset', 'name': 'mixed'},
            {'type': 'example', 'inputs': {'task': 'before'}},
            None, [], 'text', 42, False,
            {'type': 'example', 'inputs': {'task': 'after'}},
        ]
        text = '\n'.join(json.dumps(row) for row in rows)
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            with closing(TraceStore(Path(folder) / 'test.db')) as store:
                result = import_jsonl(store, text)
                self.assertEqual((result['imported'], result['skipped']), (2, 5))
                dataset = get_dataset(store, result['dataset_id'])
                assert dataset is not None
                self.assertEqual(dataset['name'], 'mixed')
                self.assertCountEqual([ex['inputs']['task'] for ex in dataset['examples']],
                                      ['before', 'after'])

    def test_export_round_trips_empty_inputs(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            with closing(TraceStore(Path(folder) / 'test.db')) as store:
                dataset = create_dataset(store, 'expected-only')
                expected = {'tests_pass': True}
                metadata = {'source_trace_id': 'fixture'}
                add_example(store, dataset['dataset_id'], {}, expected, metadata)
                exported = export_jsonl(store, dataset['dataset_id'])
                invalid = [
                    {'type': 'example'},
                    {'type': 'example', 'inputs': None},
                    {'type': 'example', 'inputs': []},
                ]
                result = import_jsonl(store, exported + '\n'.join(map(json.dumps, invalid)))
                self.assertEqual((result['imported'], result['skipped']), (1, 3))
                imported = get_dataset(store, result['dataset_id'])
                assert imported is not None
                example, = imported['examples']
                self.assertEqual((example['inputs'], example['expected'], example['metadata']),
                                 ({}, expected, metadata))

    def test_export_round_trips_unicode_separators(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            with closing(TraceStore(Path(folder) / 'test.db')) as store:
                dataset = create_dataset(store, '段落\u2029测试', 'first\u2028second')
                inputs = {'task': 'one\u2028two\u2029three\u0085four'}
                expected = {'answer': 'a\u2028b'}
                metadata = {'note': 'a\u2029b'}
                add_example(store, dataset['dataset_id'], inputs, expected, metadata)
                exported = export_jsonl(store, dataset['dataset_id'])
                crlf = exported.replace('\n', '\r\n')
                source = Path(folder) / 'export.jsonl'
                source.write_bytes(crlf.encode('utf-8'))
                for kind, data in [('LF text', exported.rstrip('\n')), ('CRLF text', crlf), ('CRLF file', str(source))]:
                    with self.subTest(kind=kind):
                        result = import_jsonl(store, data)
                        self.assertEqual((result['imported'], result['skipped']), (1, 0))
                        imported = get_dataset(store, result['dataset_id'])
                        assert imported is not None
                        self.assertEqual(imported['name'], dataset['name'])
                        self.assertEqual(imported['description'], dataset['description'])
                        example, = imported['examples']
                        self.assertEqual((example['inputs'], example['expected'], example['metadata']),
                                         (inputs, expected, metadata))


if __name__ == '__main__':
    unittest.main(verbosity=2)
