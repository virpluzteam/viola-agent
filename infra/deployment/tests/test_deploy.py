import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


DEPLOYMENT = Path(__file__).resolve().parents[1]


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.deployment = self.root / "infra" / "deployment"
        self.deployment.mkdir(parents=True)
        for name in ("push_deploy.sh", "deploy_full.sh"):
            shutil.copyfile(DEPLOYMENT / name, self.deployment / name)
        (self.deployment / ".env").write_text("DEPLOYMENT_ID=vm-only\n")
        (self.deployment / ".env").chmod(0o664)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TEST_ROOT": str(self.root),
            "TEST_LOG": str(self.log),
            "VM_REPO_DIR": str(self.root),
        }
        self.command("git", '''
printf 'git %s\\n' "$*" >> "$TEST_LOG"
case "$*" in
  'rev-parse --show-toplevel') printf '%s\\n' "$TEST_ROOT" ;;
  'symbolic-ref --quiet --short HEAD') printf '%s\\n' "${TEST_BRANCH:-main}" ;;
  'remote get-url origin') printf 'git@example.test:repo.git\\n' ;;
  'rev-parse HEAD') printf '%s\\n' "${TEST_COMMIT:-abc123}" ;;
  'diff --cached --quiet') exit "${TEST_NO_CHANGES:-1}" ;;
    'status --porcelain'*) printf '%s' "${TEST_DIRTY:-}" ;;
    'ls-files -- infra/config infra/certs infra/deployment/.env') printf '%s' "${TEST_TRACKED_SECRET:-}" ;;
    check-ignore*) exit "${TEST_IGNORE_EXIT:-0}" ;;
    ls-remote*) exit "${TEST_FETCH_EXIT:-0}" ;;
  push*) exit "${TEST_PUSH_EXIT:-0}" ;;
  pull*) exit "${TEST_PULL_EXIT:-0}" ;;
esac
''')
        self.command("gcloud", '''
printf 'gcloud %s\\n' "$*" >> "$TEST_LOG"
export TEST_BRANCH="${TEST_REMOTE_BRANCH:-main}"
export TEST_COMMIT="${TEST_REMOTE_COMMIT:-abc123}"
for argument in "$@"; do
    case "$argument" in
        --command=*) exec bash -c "${argument#--command=}" ;;
    esac
done
exit 1
''')
        self.command("docker", '''
printf 'docker %s\\n' "$*" >> "$TEST_LOG"
case "$*" in
  *'config --quiet') exit "${TEST_CONFIG_EXIT:-0}" ;;
  *' build') exit "${TEST_BUILD_EXIT:-0}" ;;
esac
''')

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\nset -eu\n" + body)
        path.chmod(0o755)

    def run_script(self, name="push_deploy.sh", check_only=False, **overrides):
        args = ["bash", str(self.deployment / name)]
        if name == "push_deploy.sh":
            args.extend(["--check"] if check_only else ["Deploy test", "--yes"])
        result = subprocess.run(
            args, env={**self.env, **overrides}, text=True, capture_output=True
        )
        calls = self.log.read_text() if self.log.exists() else ""
        return result, calls

    def test_complete_workflow(self):
        result, calls = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = ["gcloud compute ssh", "git ls-remote", "git add -A",
                "git commit -m Deploy test", "git push", "git pull --ff-only origin main",
                    "config --quiet", "--parallel 1 build", "up -d --wait"]
        positions = [calls.index(command) for command in expected]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn(" -f ", calls)
        self.assertEqual((self.deployment / ".env").read_text(), "DEPLOYMENT_ID=vm-only\n")
        self.assertEqual((self.deployment / ".env").stat().st_mode & 0o777, 0o600)

    def test_clean_checkout_skips_commit(self):
        result, calls = self.run_script(TEST_NO_CHANGES="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("git commit", calls)
        self.assertIn("git push", calls)

    def test_push_failure_stops_before_pull(self):
        result, calls = self.run_script(TEST_PUSH_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("git pull", calls)
        self.assertNotIn("config --quiet", calls)

    def test_check_only_does_not_mutate_checkout(self):
        result, calls = self.run_script(check_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.deployment / ".env").stat().st_mode & 0o777, 0o664)
        for command in ("git add", "git commit", "git push", "git pull", " build", "up -d"):
            self.assertNotIn(command, calls)

    def test_preflight_failure_prevents_local_git_changes(self):
        for overrides in ({"TEST_DIRTY": " M file"},
                          {"TEST_REMOTE_BRANCH": "other"},
                          {"TEST_FETCH_EXIT": "1"},
                          {"TEST_IGNORE_EXIT": "1"},
                          {"TEST_TRACKED_SECRET": "infra/certs/private.key"}):
            with self.subTest(overrides=overrides):
                self.log.unlink(missing_ok=True)
                result, calls = self.run_script(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("git add", calls)
                self.assertNotIn("git push", calls)

    def test_remote_guards_prevent_deployment(self):
        for overrides in ({"TEST_DIRTY": " M file"},
                          {"TEST_REMOTE_BRANCH": "other"},
                          {"TEST_REMOTE_COMMIT": "different"},
                          {"TEST_PULL_EXIT": "1"}):
            with self.subTest(overrides=overrides):
                self.log.unlink(missing_ok=True)
                result, calls = self.run_script(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("config --quiet", calls)

    def test_missing_environment_prevents_docker(self):
        (self.deployment / ".env").unlink()
        result, calls = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("docker", calls)

    def test_validation_and_build_failures_prevent_startup(self):
        for variable in ("TEST_CONFIG_EXIT", "TEST_BUILD_EXIT"):
            with self.subTest(variable=variable):
                self.log.unlink(missing_ok=True)
                result, calls = self.run_script("deploy_full.sh", **{variable: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("up -d", calls)


if __name__ == "__main__":
    unittest.main()