import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

spec = importlib.util.spec_from_file_location('updater', 'scripts/update-aur.py')
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)

class UpdateTests(unittest.TestCase):
    def test_list(self):
        self.assertEqual(updater.names('# comment\nfoo-git # note\nbar\n'), ['foo-git', 'bar'])

    def test_reject_invalid_and_duplicate(self):
        for text in ['../foo', 'foo\nfoo', 'foo; true', '-option', 'foo bar']:
            with self.assertRaises(ValueError):
                updater.names(text)

    def test_snapshot_digest(self):
        self.assertEqual(updater.digest({'a': b'1', 'b': b'2'}), updater.digest({'b': b'2', 'a': b'1'}))
        self.assertNotEqual(updater.digest({'a': b'1'}), updater.digest({'a': b'2'}))


class DeletionTests(unittest.TestCase):
    def test_missing_bases_require_exact_match_and_keep_split_packages(self):
        info = {'version': 5, 'type': 'multiinfo', 'resultcount': 2, 'results': [
            {'Name': 'normal', 'PackageBase': 'normal'},
            {'Name': 'removed', 'PackageBase': 'different-base'},
        ]}
        with patch.object(updater, 'aur_rpc', side_effect=[
            info, ['split', 'split-git'], ['removed-git'],
        ]) as rpc:
            self.assertEqual(updater.missing_bases(['normal', 'split', 'removed']), ['removed'])
        self.assertEqual(rpc.call_args.args[0], {'type': 'suggest-pkgbase', 'arg': 'removed'})

    def test_rpc_failure_prevents_proposals_even_after_a_missing_base(self):
        empty_info = b'{"version":5,"type":"multiinfo","resultcount":0,"results":[]}'
        for response in (URLError('unreachable'), io.BytesIO(b'<html>blocked</html>'),
                         io.BytesIO(b'{"type":"error","error":"rate limit"}')):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'aur.txt').write_text('missing\nunchecked\n')
                with (patch.dict(updater.os.environ, {'GITHUB_REPOSITORY': 'owner/repo'}),
                      patch.object(updater.Path, 'cwd', return_value=root),
                      patch.object(updater, 'urlopen', side_effect=[
                          io.BytesIO(empty_info), io.BytesIO(b'[]'), response,
                      ]),
                      patch.object(updater, 'propose_removal') as propose):
                    with self.assertRaisesRegex(RuntimeError, 'AUR RPC'):
                        updater.check_deletions()
                    propose.assert_not_called()

    def test_truncated_package_base_suggestions_fail(self):
        with patch.object(updater, 'aur_rpc', side_effect=[
            {'version': 5, 'type': 'multiinfo', 'resultcount': 0, 'results': []},
            [f'missing-{i}' for i in range(20)],
        ]):
            with self.assertRaisesRegex(RuntimeError, 'truncated'):
                updater.missing_bases(['missing'])

    def test_removal_proposal_recovers_after_pr_creation_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'checkout'
            remote = str(Path(tmp) / 'remote.git')
            root.mkdir()
            git = updater.run
            git('git', 'init', '-qb', 'master', cwd=root)
            git('git', 'config', 'user.name', 'Test', cwd=root)
            git('git', 'config', 'user.email', 'test@example.invalid', cwd=root)
            (root / 'aur.txt').write_text('# Keep this\nexample # remove this entry\nother\n')
            for base in ('example', 'other'):
                recipe = root / 'packages' / 'aur' / base / 'PKGBUILD'
                recipe.parent.mkdir(parents=True)
                recipe.write_text(f'pkgname={base}\n')
                lock = root / updater.lock_path(base)
                lock.parent.mkdir(exist_ok=True)
                lock.write_text('{}\n')
            git('git', 'add', '.', cwd=root)
            git('git', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture', cwd=root)
            git('git', 'clone', '-q', '--bare', str(root), remote)

            pr_attempts = []

            def run(*args, cwd=None):
                if args[:3] == ('gh', 'pr', 'list'):
                    return json.dumps([{'number': 42}] if len(pr_attempts) == 2 else [])
                if args[:3] == ('gh', 'pr', 'create'):
                    pr_attempts.append(args)
                    if len(pr_attempts) == 1:
                        raise subprocess.CalledProcessError(1, 'gh pr create')
                    return 'https://github.com/owner/repo/pull/42'
                if args[:2] == ('git', 'commit'):
                    args = ('git', '-c', 'commit.gpgsign=false', *args[1:])
                return git(*(remote if arg == 'https://github.com/owner/repo.git' else arg for arg in args),
                           cwd=cwd)

            branch = 'aur-remove/example'
            with patch.object(updater, 'run', side_effect=run):
                with self.assertRaises(subprocess.CalledProcessError):
                    updater.propose_removal(root, 'owner/repo', 'example')
                first = git('git', 'rev-parse', branch, cwd=remote)
                updater.propose_removal(root, 'owner/repo', 'example')
                updater.propose_removal(root, 'owner/repo', 'example')
            self.assertEqual(len(pr_attempts), 2)
            self.assertEqual(git('git', 'rev-parse', branch, cwd=remote), first)
            self.assertEqual(git('git', 'show', f'{branch}:aur.txt', cwd=remote), '# Keep this\nother')
            self.assertEqual(git('git', 'diff', '--name-status', f'master..{branch}', cwd=remote).splitlines(),
                             ['D\t.aur-locks/example.json', 'M\taur.txt', 'D\tpackages/aur/example/PKGBUILD'])
            self.assertEqual(git('git', 'status', '--porcelain', cwd=root), '')


class ProposalRecoveryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'checkout'
        self.repo.mkdir()
        self.remote = str(self.root / 'remote.git')
        self.git('init', '-q', '-b', 'master')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'README').write_text('Initial state\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Initial state')
        self.git('clone', '--bare', '-q', str(self.repo), self.remote)
        self.git('remote', 'add', 'origin', self.remote)
        self.git('fetch', '-q', 'origin')
        self.git('checkout', '-qb', 'aur-update/example')

    def git(self, *args):
        return updater.run('git', *args, cwd=self.repo)

    def proposal(self, message='aur-bot: example upstream1'):
        import json
        package = self.repo / 'packages/aur/example'
        package.mkdir(parents=True, exist_ok=True)
        (package / 'PKGBUILD').write_text('pkgname=example\n')
        (self.repo / '.aur-locks').mkdir(exist_ok=True)
        (self.repo / '.aur-locks/example.json').write_text(json.dumps({'commit': 'upstream1'}))
        self.git('add', '.')
        self.git('commit', '-qm', message)
        self.git('push', '-q', 'origin', 'aur-update/example')
        return self.git('rev-parse', 'HEAD')

    def state(self, commit='upstream1', existing=None):
        return updater.proposal_state(self.repo, self.remote, 'aur-update/example',
                                      'example', commit, existing or [])

    def test_new_branch(self):
        self.assertEqual(self.state(), ('', False))

    def test_orphaned_branch_reused_after_pr_creation_failure(self):
        head = self.proposal()
        self.assertEqual(self.state(), (head, True))
        from unittest.mock import patch
        with patch.object(updater, 'run') as call:
            updater.ensure_pr('owner/repo', 'aur-update/example', 'example', 'upstream1', [])
        self.assertEqual(call.call_args.args[:3], ('gh', 'pr', 'create'))

    def test_orphaned_branch_updated_with_explicit_lease(self):
        head = self.proposal()
        self.assertEqual(self.state('upstream2'), (head, False))

    def test_human_edits_are_preserved(self):
        self.proposal()
        (self.repo / 'packages/aur/example/notes').write_text('human change')
        self.git('add', '.')
        self.git('commit', '-qm', 'Manual edits')
        self.git('push', '-q', 'origin', 'aur-update/example')
        with self.assertRaisesRegex(ValueError, 'human edits'):
            self.state()

    def test_concurrent_branch_change_rejected(self):
        self.proposal()
        with self.assertRaisesRegex(ValueError, 'changed during update'):
            self.state(existing=[{'headRefOid': '0' * 40}])

    def test_existing_pr_is_edited(self):
        from unittest.mock import patch
        with patch.object(updater, 'run') as call:
            updater.ensure_pr('owner/repo', 'aur-update/example', 'example', 'upstream1', [{'number': 42}])
        self.assertEqual(call.call_args.args[:4], ('gh', 'pr', 'edit', '42'))

    def test_upstream_git_compare_links_in_pr_body(self):
        from unittest.mock import patch
        old, new = 'a' * 40, 'b' * 40
        source = 'checkout::git+https://github.com/OWNER/REPO.git?signed#branch=main'
        for existing in ([], [{'number': 42}]):
            with self.subTest(existing=existing), patch.object(updater, 'run') as call:
                updater.ensure_pr('owner/repo', 'branch', 'example-git', 'recipe', existing,
                                  {source: new}, {source: old})
                args = call.call_args.args
                body = args[args.index('--body') + 1]
                self.assertIn(f'https://github.com/OWNER/REPO/compare/{old}..{new}', body)
        for url in ('git+https://github.com/OWNER/REPO', 'git+git://github.com/OWNER/REPO.git',
                    'git+ssh://git@github.com/OWNER/REPO.git', 'git+git@github.com:OWNER/REPO.git'):
            self.assertEqual(updater.upstream_compare(url, old, new),
                             f'https://github.com/OWNER/REPO/compare/{old}..{new}')
        self.assertIsNone(updater.upstream_compare(source, None, new))
        self.assertIsNone(updater.upstream_compare(source, new, new))
        self.assertIsNone(updater.upstream_compare('git+https://example.com/OWNER/REPO', old, new))

    def test_compare_links_for_other_forges(self):
        old, new = 'a' * 40, 'b' * 40
        for source, expected in [
            ('alias::git+https://gitlab.com/group/subgroup/repo.git#branch=main',
             f'https://gitlab.com/group/subgroup/repo/-/compare/{old}...{new}?straight=true'),
            ('git+ssh://git@gitlab.com/group/repo.git',
             f'https://gitlab.com/group/repo/-/compare/{old}...{new}?straight=true'),
            ('git+https://codeberg.org/owner/repo.git',
             f'https://codeberg.org/owner/repo/compare/{old}...{new}'),
            ('git+git@gitea.com:owner/repo.git',
             f'https://gitea.com/owner/repo/compare/{old}...{new}'),
            ('git+ssh://git@code.forgejo.org:2222/owner/repo.git',
             f'https://code.forgejo.org/owner/repo/compare/{old}...{new}'),
        ]:
            with self.subTest(source=source):
                self.assertEqual(updater.upstream_compare(source, old, new), expected)
        from unittest.mock import patch
        with patch.object(updater.json, 'loads', return_value={'git.example.org': 'gitlab'}):
            self.assertEqual(updater.upstream_compare('git+https://git.example.org/group/subgroup/repo.git', old, new),
                             f'https://git.example.org/group/subgroup/repo/-/compare/{old}...{new}?straight=true')

    def test_master_advance_preserves_same_upstream_proposal(self):
        head = self.proposal()
        self.git('checkout', '-q', 'master')
        (self.repo / 'README').write_text('Updated master')
        self.git('add', 'README')
        self.git('commit', '-qm', 'Update master')
        self.git('push', '-q', 'origin', 'master')
        self.git('fetch', '-q', 'origin')
        self.assertEqual(self.state(), (head, True))
        self.assertEqual(self.state(), (head, True))
        self.assertEqual(self.git('ls-remote', '--heads', self.remote, 'aur-update/example').split()[0], head)

    def test_legacy_shared_lock_same_revision_is_preserved(self):
        import json
        self.proposal()
        self.git('rm', '.aur-locks/example.json')
        (self.repo / 'aur-lock.json').write_text(json.dumps({'example': {'commit': 'upstream1'}}))
        self.git('add', '.')
        self.git('commit', '-qm', 'aur-bot: example legacy metadata')
        self.git('push', '-q', 'origin', 'aur-update/example')
        self.assertEqual(self.state(), (self.git('rev-parse', 'HEAD'), True))

    def test_independent_package_imports_merge_without_conflicts(self):
        import json
        self.proposal()
        self.git('checkout', '-q', 'master')
        self.git('checkout', '-qb', 'aur-update/other')
        (self.repo / '.aur-locks').mkdir(exist_ok=True)
        (self.repo / '.aur-locks/other.json').write_text(json.dumps({'commit': 'other1'}))
        other = self.repo / 'packages/aur/other'
        other.mkdir(parents=True)
        (other / 'PKGBUILD').write_text('pkgname=other')
        self.git('add', '.')
        self.git('commit', '-qm', 'aur-bot: other import')
        self.git('checkout', '-q', 'master')
        self.git('merge', '--no-edit', 'aur-update/example')
        self.git('merge', '--no-edit', 'aur-update/other')
        for base in ('example', 'other'):
            self.assertTrue((self.repo / updater.lock_path(base)).exists())
            self.assertTrue((self.repo / 'packages/aur' / base / 'PKGBUILD').exists())


class SymlinkImportTests(unittest.TestCase):
    def test_git_symlink_import_lock_and_build_fingerprint(self):
        import tempfile
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path('scripts').resolve()))
        import reuse
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source'
            source.mkdir()
            updater.run('git', 'init', '-q', cwd=source)
            updater.run('git', 'config', 'user.name', 'Test', cwd=source)
            updater.run('git', 'config', 'user.email', 'test@example.invalid', cwd=source)
            (source / 'LICENSE').write_text('license')
            (source / 'LICENSES').mkdir()
            (source / 'LICENSES/0BSD.txt').symlink_to('../LICENSE')
            (source / 'broken').symlink_to('missing')
            (source / 'script with spaces').write_text('#!/bin/sh\n')
            (source / 'script with spaces').chmod(0o755)
            updater.run('git', 'add', '.', cwd=source)
            updater.run('git', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture', cwd=source)
            files, modes = updater.read_aur_tree(source)
            target = Path(tmp) / 'target'
            target.mkdir()
            updater.write_tree(target, files, modes)
            self.assertEqual((target / 'LICENSES/0BSD.txt').readlink(), Path('../LICENSE'))
            self.assertEqual((target / 'LICENSES/0BSD.txt').read_text(), 'license')
            self.assertTrue((target / 'script with spaces').stat().st_mode & 0o111)
            first = updater.digest(updater.tree(target))
            first_build = reuse.fingerprint(target, 'build')
            (target / 'broken').unlink()
            (target / 'broken').symlink_to('another-missing')
            self.assertNotEqual(first, updater.digest(updater.tree(target)))
            self.assertNotEqual(first_build, reuse.fingerprint(target, 'build'))

    def test_unsafe_symlinks_are_rejected(self):
        import tempfile
        from pathlib import Path
        for links in ({'link': b'/etc/passwd'}, {'link': b'../outside'},
                      {'a': b'b', 'b': b'a'}):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    updater.write_tree(Path(tmp), links, {name: 0o120000 for name in links})


class IgnoredTrackedFilesTests(unittest.TestCase):
    def test_force_stage_and_append_repair(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            updater.run('git', 'init', '-q', '-b', 'master', cwd=checkout)
            updater.run('git', 'config', 'user.name', 'Test', cwd=checkout)
            updater.run('git', 'config', 'user.email', 'test@example.invalid', cwd=checkout)
            target = checkout / 'packages/aur/example'
            target.mkdir(parents=True)
            for name, data in {'.gitignore': '*\n!PKGBUILD\n!.SRCINFO\n!.gitignore\n',
                               'PKGBUILD': 'pkgname=example', '.SRCINFO': 'pkgbase = example',
                               'example.desktop': 'desktop', 'example.sh': 'script'}.items():
                (target / name).write_text(data)
            lock = checkout / updater.lock_path('example')
            lock.parent.mkdir()
            lock.write_text(json.dumps({'commit': 'upstream1', 'digest': updater.digest(updater.tree(target))}))
            updater.run('git', 'add', '.', cwd=checkout)
            updater.run('git', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'aur-bot: example upstream1', cwd=checkout)
            original = updater.run('git', 'rev-parse', 'HEAD', cwd=checkout)
            updater.run('git', 'fetch', '.', 'master', cwd=checkout)
            self.assertFalse(updater.proposal_complete(checkout, 'example'))
            updater.stage_snapshot(checkout, 'example')
            updater.run('git', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'aur-bot: example repair', cwd=checkout)
            self.assertEqual(updater.run('git', 'rev-parse', 'HEAD^', cwd=checkout), original)
            updater.run('git', 'fetch', '.', 'master', cwd=checkout)
            self.assertTrue(updater.proposal_complete(checkout, 'example'))
            files, _ = updater.read_aur_tree(checkout, 'HEAD', 'packages/aur/example')
            self.assertIn('example.desktop', files)
            self.assertIn('example.sh', files)
