import json
import tempfile
import unittest
from pathlib import Path

from training.train_mlx import convert_rows, make_config, memory_limit, check_lengths, parser
from training.serve_mlx import server_command


class MLXPreparationTests(unittest.TestCase):
    def test_chat_format_keeps_system_prompt_and_answer(self):
        row = {'prompt': [{'role': 'system', 'content': 'rules'}, {'role': 'user', 'content': 'goal'}],
               'completion': [{'role': 'assistant', 'content': 'proof'}]}
        result = convert_rows([row])[0]
        self.assertEqual([m['role'] for m in result['messages']], ['system', 'user', 'assistant'])
        self.assertNotIn('prompt', result)  # avoid MLX interpreting list as plain string
        row['completion'].append({'role': 'assistant', 'content': 'extra'})
        with self.assertRaises(ValueError):
            convert_rows([row])

    def test_default_profile_masks_answers_and_preserves_memory(self):
        args = parser().parse_args([])
        config = make_config(args, Path('/tmp/run'))
        self.assertTrue(config['mask_prompt'])
        self.assertTrue(config['grad_checkpoint'])
        self.assertEqual(config['batch_size'], 1)
        self.assertEqual(config['grad_accumulation_steps'], 4)
        self.assertEqual(config['lora_parameters']['rank'], 8)
        self.assertFalse(config['trust_remote_code'])
        args.steps = 3
        with self.assertRaises(ValueError):
            make_config(args, Path('/tmp/run'))

    def test_memory_cap_leaves_room_for_os(self):
        device = {'memory_size': 16 * 1024**3, 'max_recommended_working_set_size': 11 * 1024**3}
        self.assertEqual(memory_limit(device, 8), 8 * 1024**3)
        for request in (0, -1, 11, 16):
            with self.assertRaises(ValueError):
                memory_limit(device, request)

    def test_no_silent_proof_truncation_or_empty_loss_mask(self):
        class Dataset:
            def __init__(self, item): self.item = item
            def __len__(self): return 1
            def __getitem__(self, i): return self.item
            def process(self, row): return row
        self.assertEqual(check_lengths(Dataset(([1, 2, 3, 4], 2)), 4)['max'], 4)
        with self.assertRaisesRegex(ValueError, '자르지'):
            check_lengths(Dataset(([1, 2, 3, 4], 2)), 3)
        with self.assertRaisesRegex(ValueError, '마스크'):
            check_lengths(Dataset(([1, 2], 2)), 4)

    def test_serve_uses_completed_run_snapshot_and_localhost(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); base = root / 'base'; base.mkdir()
            adapter = root / 'adapter'; adapter.mkdir()
            (adapter / 'adapters.safetensors').write_bytes(b'test')
            manifest = {'status': 'completed', 'device': {'backend': 'Metal GPU'}, 'config': {'model': str(base)}}
            path = root / 'training_manifest.json'; path.write_text(json.dumps(manifest))
            command = server_command(root)
            self.assertIn(str(base), command)
            self.assertIn('127.0.0.1', command)
            self.assertNotIn('0.0.0.0', command)
            manifest['status'] = 'failed'; path.write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                server_command(root)


if __name__ == '__main__':
    unittest.main()
