"""The automatic patch update with rollback (D-145, stage 1; ``scripts/server/security_update.py``): the choice of the
target (same release line, all severe advisories fixed, re-asked at OSV.dev), one attempt per target, only the chosen
packages installed (wheel only, no dependencies), the checks, the switch, the rollback, the locked case and the report.
No command runs: the runner and the finder are recorded stand-ins; the venv is a temporary folder."""

import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase as DjangoTestCase

from leg_platform.accounts.models import LogNotificationSettings, SecurityEvent
from leg_platform.tests.test_server_scripts import load
from leg_platform.vulnerabilities import advisories

security_update = load("security_update")
server_common = security_update.server_common


def finding(package="django", installed="6.1.4", advisory="GHSA-aaaa-bbbb-cccc", score=9.8, fixed=("6.1.5",)):
    return advisories.Finding(package=package, installed=installed, advisory=advisory, aliases=("CVE-2026-0001",),
                              score=score, vector="", confidentiality_high=True, fixed=fixed)


class PlanTests(TestCase):
    PACKAGES = {"django": "6.1.4", "requests": "2.32.0"}

    def test_the_highest_line_fix_of_all_severe_advisories(self):
        chosen = security_update.plan(
            [finding(fixed=("6.1.5",)), finding(advisory="GHSA-2", fixed=("6.1.7", "6.2.1")),
             finding(advisory="GHSA-low", score=4.0, fixed=("6.1.9",))],
            set(), self.PACKAGES,
        )
        self.assertEqual(chosen, {"django": ("6.1.4", "6.1.7", ["GHSA-2", "GHSA-aaaa-bbbb-cccc"])})

    def test_no_update_when_one_severe_advisory_has_no_fix_in_the_line(self):
        chosen = security_update.plan([finding(), finding(advisory="GHSA-2", fixed=("6.2.0",))], set(), self.PACKAGES)
        self.assertEqual(chosen, {})

    def test_below_severe_and_accepted_are_never_installed(self):
        self.assertEqual(security_update.plan([finding(score=6.9)], set(), self.PACKAGES), {})
        self.assertEqual(security_update.plan([finding()], {"CVE-2026-0001"}, self.PACKAGES), {})

    def test_a_target_that_is_severe_itself_moves_to_its_own_fix(self):
        def finder(packages):
            version = packages["django"]
            return [finding(installed=version, advisory="GHSA-new", fixed=("6.1.6",))] if version == "6.1.5" else []

        confirmed = security_update.confirm_targets({"django": ("6.1.4", "6.1.5", ["A"])}, set(), finder)
        self.assertEqual(confirmed, {"django": ("6.1.4", "6.1.6", ["A"])})

    def test_a_target_without_a_clean_fix_is_dropped(self):
        def finder(packages):
            return [finding(installed=packages["django"], advisory="GHSA-new", fixed=())]

        self.assertEqual(security_update.confirm_targets({"django": ("6.1.4", "6.1.5", ["A"])}, set(), finder), {})


class Runner:
    """Records the commands; the codes come from ``fail`` (a word of the command line -> exit code)."""

    def __init__(self, test, fail=None):
        self.test = test
        self.calls = []
        self.fail = fail or {}

    def __call__(self, arguments, check=False, timeout=None):
        arguments = list(arguments)
        self.calls.append(arguments)
        if arguments[0] == security_update.CP:
            shutil.copytree(arguments[-2], arguments[-1], symlinks=True)
        if "install" in arguments and "pip" in arguments:
            self.test.write_metadata(Path(arguments[0]).parent.parent, "django", arguments[-1].split("==")[1])
        for word, code in self.fail.items():
            if word in arguments:
                if isinstance(code, list):
                    return SimpleNamespace(returncode=code.pop(0) if code else 0)
                return SimpleNamespace(returncode=code)
        return SimpleNamespace(returncode=0)

    def joined(self):
        return [" ".join(call) for call in self.calls]


class UpdaterTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.venv = self.folder / "venv"
        (self.venv / "bin").mkdir(parents=True)
        self.write_metadata(self.venv, "django", "6.1.4")
        self.attempts = self.folder / "attempts.json"
        self.state = self.folder / "locked"
        self.accepted = self.folder / "accepted"

    def write_metadata(self, venv, name, version):
        site = Path(venv) / "lib" / "python3.12" / "site-packages"
        for old in site.glob(f"{name}-*.dist-info") if site.exists() else []:
            shutil.rmtree(old)
        info = site / f"{name}-{version}.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")

    def updater(self, runner, findings=None):
        findings = findings if findings is not None else [finding()]

        def finder(packages):
            return [f for f in findings if packages.get(f.package) == f.installed]

        return security_update.Updater(runner=runner, finder=finder, sleep=lambda seconds: None, venv=self.venv,
                                       attempts_file=self.attempts, accepted_file=self.accepted, state=self.state)

    def installed(self, venv=None):
        return advisories.installed_packages([server_common.site_packages(venv or self.venv)])

    def test_success_installs_only_the_target_switches_and_reports(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertEqual(self.installed(self.folder / "venv.prev")["django"], "6.1.4")
        install = next(call for call in runner.calls if "install" in call and "pip" in call)
        self.assertEqual(install[-1], "django==6.1.5")
        for flag in ("--no-deps", "--only-binary=:all:", "--isolated", "--no-cache-dir"):
            self.assertIn(flag, install)
        self.assertNotIn("--upgrade", install)
        joined = runner.joined()
        self.assertTrue(any("check --deploy --fail-level WARNING" in line for line in joined))
        self.assertTrue(any("migrate --check --database=default" in line for line in joined))
        self.assertTrue(any("probe_login_page" in line for line in joined))
        self.assertTrue(any("security_update_report succeeded django 6.1.4 6.1.5 GHSA-aaaa-bbbb-cccc" in line
                            for line in joined))
        self.assertEqual(json.loads(self.attempts.read_text())["django==6.1.5"]["result"], "succeeded")

    def test_a_target_is_tried_once(self):
        self.updater(Runner(self, fail={"check": 1})).main()
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(runner.calls, [])

    def test_a_failed_check_keeps_the_old_venv_and_never_stops_a_service(self):
        runner = Runner(self, fail={"migrate": 1})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertFalse((self.folder / "venv.new").exists())
        self.assertFalse(any(call[:2] == [server_common.SYSTEMCTL, "stop"] for call in runner.calls))
        self.assertTrue(any("--step migrate-check" in line for line in runner.joined()))

    def test_a_failed_install_reports_the_step(self):
        runner = Runner(self, fail={"--only-binary=:all:": 1})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertTrue(any("security_update_report failed" in line and "--step install" in line
                            for line in runner.joined()))

    def test_no_login_page_rolls_back(self):
        # The probe of the new venv fails every time; after the rollback the old one answers.
        runner = Runner(self, fail={"probe_login_page": [1] * 9 + [0]})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertEqual(self.installed(self.folder / "venv.failed")["django"], "6.1.5")
        self.assertTrue(any("security_update_report rolled-back" in line for line in runner.joined()))

    def test_while_locked_it_installs_but_starts_nothing(self):
        self.state.write_text("{}", encoding="utf-8")
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertFalse(any(call[0] == server_common.SYSTEMCTL for call in runner.calls))
        self.assertTrue(any("installed-locked" in line for line in runner.joined()))

    def test_nothing_to_do_runs_nothing(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner, findings=[finding(score=5.0)]).main(), 0)
        self.assertEqual(runner.calls, [])

    def test_a_failed_check_of_osv_runs_nothing(self):
        def broken(packages):
            raise advisories.CheckError("down")

        runner = Runner(self)
        updater = security_update.Updater(runner=runner, finder=broken, venv=self.venv, attempts_file=self.attempts,
                                          accepted_file=self.accepted, state=self.state)
        self.assertEqual(updater.main(), 0)
        self.assertEqual(runner.calls, [])

    def test_shebangs_of_the_built_venv_point_to_the_final_path(self):
        built, final = self.folder / "venv.new", self.folder / "venv"
        (built / "bin").mkdir(parents=True)
        script = built / "bin" / "django-admin"
        script.write_bytes(f"#!{built}/bin/python3\nimport x\n".encode())
        other = built / "bin" / "other"
        other.write_bytes(b"#!/usr/bin/env python3\n")
        security_update.fix_shebangs(built / "bin", built, final)
        self.assertEqual(script.read_bytes(), f"#!{final}/bin/python3\nimport x\n".encode())
        self.assertEqual(other.read_bytes(), b"#!/usr/bin/env python3\n")


class ReportCommandTests(DjangoTestCase):
    def setUp(self):
        LogNotificationSettings.objects.update_or_create(pk=1, defaults={"email": "security.admin@example.org"})

    def test_success_is_recorded_and_mailed(self):
        call_command("security_update_report", "succeeded", "django", "6.1.4", "6.1.5", "GHSA-aaaa-bbbb-cccc")
        event = SecurityEvent.objects.get(event=SecurityEvent.Event.SECURITY_UPDATE_SUCCEEDED)
        self.assertTrue(event.long_retention)
        self.assertEqual(len(mail.outbox), 1)
        for text in ("django", "6.1.4", "6.1.5", "GHSA-aaaa-bbbb-cccc"):
            self.assertIn(text, mail.outbox[0].body)

    def test_a_failure_names_the_step(self):
        call_command("security_update_report", "failed", "django", "6.1.4", "6.1.5", "GHSA-a", "--step", "install")
        self.assertTrue(SecurityEvent.objects.filter(event=SecurityEvent.Event.SECURITY_UPDATE_FAILED).exists())
        self.assertEqual(len(mail.outbox), 1)

    def test_arguments_outside_the_patterns_are_refused(self):
        for arguments in (
            ("succeeded", "Django;rm", "6.1.4", "6.1.5", "GHSA-a"),
            ("succeeded", "django", "6.1.4", "6.2.0", "GHSA-a"),
            ("succeeded", "django", "6.1.4", "6.1.5", "../x"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(CommandError):
                call_command("security_update_report", *arguments)
        self.assertFalse(SecurityEvent.objects.exists())

    def test_an_unknown_result_or_step_is_refused(self):
        with self.assertRaises(CommandError):
            call_command("security_update_report", "great", "django", "6.1.4", "6.1.5", "GHSA-a")
        with self.assertRaises(CommandError):
            call_command("security_update_report", "failed", "django", "6.1.4", "6.1.5", "GHSA-a", "--step", "x")


class ProbeTests(TestCase):
    def test_200_passes_and_anything_else_fails(self):
        from leg_platform.accounts.management.commands import probe_login_page

        for status, ok in ((200, True), (302, False), (500, False)):
            connection = mock.Mock()
            connection.getresponse.return_value = SimpleNamespace(status=status)
            with self.subTest(status=status), mock.patch.object(
                probe_login_page.http.client, "HTTPConnection", return_value=connection
            ):
                if ok:
                    call_command("probe_login_page")
                else:
                    with self.assertRaises(CommandError):
                        call_command("probe_login_page")
                headers = connection.request.call_args.kwargs["headers"]
                self.assertEqual(headers["X-Forwarded-Proto"], "https")
                self.assertEqual(connection.request.call_args.args[0], "GET")
