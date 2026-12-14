import contextlib
import hashlib
import io
import unittest
from unittest.mock import patch

import upstream as u


BASES = '''
| 目录 | 树内路径 | 上游 | 分支 | 基线 | 补丁数 |
|---|---|---|---|---|---|
| `build_soong` | `build/soong` | https://github.com/LineageOS/android_build_soong | lineage-24.0（测试） | `d40efa6ca919` | 1 |
| 目录 | 树内路径 | 基线 | 补丁数 |
|---|---|---|---|
| `trusty_user_base` | `trusty/user/base` | `165d46c463bd` | 1 |
'''
TABLE = '''pub(super) static VERSIONS: &[(&str, &Profile)] = &[
("620.85.02", &P21),
("621.73.03", &P21),
];'''


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        u.driver_table.cache_clear()
        self.addCleanup(u.driver_table.cache_clear)

    def test_split_driver_exact_versions(self):
        integration, driver = 'a' * 40, 'b' * 40
        files = {
            (u.INTEGRATION, integration, 'vendor-image/pins.env'): f'NVIDIA_PROLAPSE_REF="main {driver}"',
            (u.DRIVER, driver, 'rm/src/compat_data.rs'): TABLE.replace('VERSIONS', 'MEASURED_VERSIONS'),
        }
        output = io.StringIO()
        with patch.object(u, 'content', lambda *args: files[args]), contextlib.redirect_stdout(output):
            u.pinned_driver('开发版', integration, {'621.73.04': 'P1'}, {'621.73.04'})
        self.assertIn('621.73.04：无精确记录', output.getvalue())
        self.assertIn('上游独有：620.85.02 621.73.03；本地独有：621.73.04', output.getvalue())
        self.assertIn(driver, output.getvalue())

    def test_failures_never_claim_coverage(self):
        for fixture in ('HTTP 404', 'HTTP 403 rate limit', '', 'NVIDIA_PROLAPSE_REF="main abc"'):
            with self.subTest(fixture=fixture), patch.object(u, 'content', return_value=fixture), \
                    contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
                u.pinned_driver('稳定版', 'a' * 40, {'621.73.04': 'P1'}, set())
            self.assertNotIn('上游独有：无', output.getvalue())
        for table in ('', TABLE.splitlines()[0] + '\n];', TABLE[:-2], TABLE.replace('621.73.03', '620.85.02')):
            with self.assertRaises(ValueError):
                u.versions(table)

    def test_query_failure_preserves_error(self):
        for reason in ('HTTP 404', 'HTTP 403 rate limit'):
            response = u.subprocess.CompletedProcess([], 1, stdout='{}', stderr=reason)
            with patch.object(u.subprocess, 'run', return_value=response), self.assertRaisesRegex(ValueError, reason):
                u.driver_table('a' * 40)

    def test_map_integrity_and_builtin_conflicts(self):
        builtin = {'620.73.04': 'P21'}
        body = f'620.85.02 {"b" * 40} 620.73.04 {"a" * 64}\n'.encode()
        data = b'NVRM-MAP-1 ' + hashlib.sha256(body).hexdigest().encode() + b'\n' + body
        table = u.local_versions(builtin, data)
        self.assertIn('外置', table['620.85.02'])
        self.assertIn('内置', table['620.73.04'])
        with self.assertRaises(ValueError):
            u.local_versions(builtin, data.replace(b'620.85.02', b'620.85.03'))
        with self.assertRaises(ValueError):
            u.local_versions(table, data)

    def test_unchanged_and_stale(self):
        _, table = u.versions(TABLE)
        self.assertEqual(u.comparison(table, table), '上游独有：无；本地独有：无')
        self.assertIn('已过期', u.cache_state('a' * 40, 'b' * 40, '2026-10-31'))
        self.assertIn('未核实', u.cache_state('a' * 40, None, ''))

    def test_two_tables_and_tag_peeling(self):
        normal, security = u.parse_bases(BASES)
        self.assertEqual(normal[0]['基线'], 'd40efa6ca919')
        base = '165d46c463bd' + '0' * 28
        tags = ('a' * 40 + '\trefs/tags/android-17.0.0_r9^{}\n' + 'b' * 40 +
                '\trefs/tags/android-17.0.0_r10\n' + base + '\trefs/tags/android-17.0.0_r10^{}')
        with patch.object(u, 'git', side_effect=[base, 'refs/tags/android-17.0.0_r1', 'trusty/lib']), \
                patch.object(u, 'run', return_value=tags):
            result = u.baseline(security[0])
        self.assertIn('https://android.googlesource.com/trusty/lib android-17.0.0_r10', result)
        self.assertIn('一致', result)
        with self.assertRaises(ValueError):
            u.parse_bases(BASES.split('| `trusty')[0])

    def test_rewritten_branch_retains_both_sides(self):
        base, common, head = ('a' * 40, 'b' * 40, 'c' * 40)
        data = {'status': 'diverged', 'ahead_by': 1, 'behind_by': 2,
                'merge_base_commit': {'sha': common}, 'commits': [
                    {'sha': head, 'commit': {'message': 'Bluetooth'}, 'parents': [{'sha': common}]}]}
        with patch.object(u, 'api', return_value=data):
            note, changes = u.compare_github('owner/repo', base, head)
        self.assertIn('基线独有 2，上游独有 1', note)
        self.assertEqual(changes, [(head, 'Bluetooth')])

    def test_soong_uses_upstream_ancestor(self):
        base, common, head = ('a' * 40, 'b' * 40, 'c' * 40)
        row = u.parse_bases(BASES)[0][0]
        data = {'status': 'ahead', 'ahead_by': 1, 'commits': [
            {'sha': head, 'commit': {'message': 'Fix build'}, 'parents': [{'sha': common}]}]}
        with patch.object(u, 'git', side_effect=[base, 'refs/remotes/github/lineage-24.0', common, '5']), \
                patch.object(u, 'run', return_value=head), patch.object(u, 'api', return_value=data):
            result = u.baseline(row)
        self.assertIn(f'共同基点 {common}', result)
        self.assertIn('Fix build', result)


if __name__ == '__main__':
    unittest.main()
