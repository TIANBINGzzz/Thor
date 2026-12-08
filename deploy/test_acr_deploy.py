"""用 Docker 替身验证 ACR 发布在失败时保留可恢复状态。"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == 'posix' and shutil.which('flock'), 'Linux deployment shell and lock')
class AcrDeployTests(unittest.TestCase):
    def run_deploy(self, status, fail=''):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(self.temp)
        data = root / 'runtime data'
        data.mkdir()
        application = root / 'application.yml'
        application.touch()
        log = root / 'commands'
        log.touch()
        fixtures = {
            'docker': r'''#!/bin/sh
printf '%s\n' "$*" >> "$LOG"
case "$*" in
    "image inspect --format "*)
        echo sha256:target ;;
    "container ls --all "*)
        [ "$FAIL" != listing ] || exit 1
        echo 'test-runtime previous' ;;
    "container ls --quiet"*)
        if [ "$FAIL" = writer ]; then echo competing-writer; fi ;;
    "container inspect "*".RW"*competing-writer)
        echo "$DATA_DIRECTORY" ;;
    "container inspect "*".Mounts"*".Destination"*".Source"*)
        echo "$DATA_DIRECTORY" ;;
    "container inspect "*".Image}}"*)
        echo sha256:previous ;;
    "container inspect "*".State.Running}}"*)
        echo true ;;
    "container inspect "*".State.Health.Status"*candidate)
        if [ "$FAIL" = process ]; then echo 'exited unhealthy'; else echo 'running healthy'; fi ;;
    *" --migration-status")
        [ "$FAIL" != status ] || exit 1
        echo "$STATUS" ;;
    *" backup /maintenance-backup "*)
        [ "$FAIL" != backup ] || exit 1
        for argument do
            case "$argument" in
                *:/maintenance-backup) mkdir "${argument%:/maintenance-backup}/storage" ;;
            esac
        done ;;
    *" upgrade")
        [ "$FAIL" != upgrade ] || exit 1 ;;
    *" --check")
        [ "$FAIL" != check ] || exit 1 ;;
    "create "*)
        echo candidate ;;
esac
''',
            'curl': '#!/bin/sh\n[ "$FAIL" != health ]\n',
            'sleep': '#!/bin/sh\nexit 0\n',
        }
        for name, body in fixtures.items():
            tool = root / name
            tool.write_text(body, encoding='utf-8')
            tool.chmod(0o700)
        env = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
               'DATA_DIRECTORY': str(data), 'LOG': str(log), 'STATUS': status, 'FAIL': fail,
               'CCSDK_MIGRATION_BACKUP_ROOT': str(root / 'backups')}
        env.pop('CCSDK_INITIAL_CONFIG_FILE', None)
        self.command = [
            'sh', Path(__file__).with_name('acr-deploy.sh'),
            'test:new', 'test-runtime', '4310', data, application,
        ]
        self.environment = env
        self.log = log
        result = self.invoke()
        backups = list((root / 'backups').glob('*/storage'))
        return result, log.read_text().splitlines(), backups

    def invoke(self, *args):
        return subprocess.run([*self.command, *args], env=self.environment,
                              text=True, capture_output=True, timeout=10)

    def test_upgrade_backs_up_both_stores_before_starting(self):
        result, calls, backups = self.run_deploy('upgrade-required')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0].parent / 'previous-image').read_text().strip(), 'sha256:previous')
        order = [next(i for i, call in enumerate(calls) if action in call) for action in (
            ' --migration-status', 'stop previous', ' backup /maintenance-backup ', ' upgrade',
            ' --check', 'start candidate')]
        self.assertEqual(order, sorted(order))

    def test_current_schema_validates_without_backing_up(self):
        result, calls, backups = self.run_deploy('up-to-date')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(backups)
        self.assertFalse(any(' upgrade' in call or ' backup ' in call for call in calls))
        self.assertLess(next(i for i, call in enumerate(calls) if call.endswith(' --check')),
                        calls.index('stop previous'))

    def test_status_error_leaves_old_service_running(self):
        result, calls, backups = self.run_deploy('upgrade-required', 'status')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(call.endswith(' --migration-status') for call in calls))
        self.assertNotIn('stop previous', calls)
        self.assertFalse(backups)

    def test_docker_listing_failure_cannot_be_treated_as_no_old_container(self):
        result, calls, backups = self.run_deploy('upgrade-required', 'listing')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(backups)
        self.assertFalse(any(call.endswith(' --migration-status') for call in calls))

    def test_another_running_container_using_the_same_data_prevents_migration(self):
        result, calls, backups = self.run_deploy('upgrade-required', 'writer')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('start previous', calls)
        self.assertFalse(backups)
        self.assertFalse(any(call.endswith(' upgrade') for call in calls))

    def test_backup_failure_restarts_old_service_without_migrating(self):
        result, calls, backups = self.run_deploy('upgrade-required', 'backup')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('start previous', calls)
        self.assertFalse(backups)
        self.assertFalse(any(call.endswith(' upgrade') or call == 'start candidate' for call in calls))

    def test_failed_upgrade_or_new_service_leaves_a_backup_and_old_service_stopped(self):
        for phase in ('upgrade', 'check', 'health'):
            with self.subTest(phase=phase):
                result, calls, backups = self.run_deploy('upgrade-required', phase)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(backups), 1)
                self.assertNotIn('start previous', calls)
                if phase == 'health':
                    self.assertIn('rm -f candidate', calls)
                else:
                    self.assertNotIn('start candidate', calls)

    def test_failed_new_service_can_restart_old_service_when_schema_did_not_change(self):
        result, calls, backups = self.run_deploy('up-to-date', 'health')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('rm -f candidate', calls)
        self.assertIn('start previous', calls)
        self.assertFalse(backups)

    def test_an_unhealthy_candidate_cannot_pass_a_host_probe(self):
        result, calls, _ = self.run_deploy('up-to-date', 'process')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('rm previous', calls)
        self.assertIn('start previous', calls)

    def test_failed_migration_blocks_retry_until_the_original_backup_is_restored(self):
        failed, _, backups = self.run_deploy('upgrade-required', 'upgrade')
        self.assertNotEqual(failed.returncode, 0)
        self.environment['FAIL'] = ''
        self.log.write_text('')
        retry = self.invoke()
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn(str(backups[0].parent), retry.stderr)
        self.assertNotIn(' backup ', self.log.read_text())
        self.log.write_text('')
        restored = self.invoke('restore')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertIn('restore /maintenance-backup --volume-name test-runtime', self.log.read_text())
        self.assertIn('start previous', self.log.read_text())
        retry = self.invoke()
        self.assertEqual(retry.returncode, 0, retry.stderr)
